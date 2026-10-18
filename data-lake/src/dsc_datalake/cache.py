"""The read-through cache: return what's stored, and fetch only what's missing.

For each key, `Cache.get` follows the same steps:

1. Read the cache entry to see what's stored.
2. If everything asked for is stored and fresh, read it and return it. That's a cache hit.
3. Otherwise log a cache miss, lock the item, and look again, because another process may have
   just fetched it. Then fetch only what's missing, check the data, and save it.
4. Read what's stored and return the rows that were asked for.

Datasets that list each other in `fetched_with` (like stock prices and corporate actions) are
handled as one group: one source call fills all of them, and they are always saved together.
"""

from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any

import pandas as pd
import pyarrow as pa

from dsc_datalake.cache_entry import ENTRY_FILE_NAME, CacheEntry, StoredRange, add_stored_range
from dsc_datalake.checks import DataCheckError, Problem, find_problems, fix_column_types
from dsc_datalake.dataset import FETCHED_AT, CacheMode, Dataset, key_label
from dsc_datalake.date_ranges import (
    ONE_DAY,
    DateRange,
    find_missing_ranges,
    merge_ranges,
    overlap,
    span,
    to_date,
)
from dsc_datalake.settings import Settings
from dsc_datalake.sources.source import FetchRequest, Source, SourceError
from dsc_datalake.storage.folder_names import key_to_folder_name
from dsc_datalake.storage.storage import Storage

logger = logging.getLogger("dsc_datalake")

CACHE_POLICIES = ("normal", "refresh", "offline")
"""normal: use what's stored and fetch what's missing. refresh: always fetch again.
offline: never fetch; raise CacheMissError if something isn't stored."""

ERROR_POLICIES = ("raise", "skip")
"""raise: if any key fails, raise an error listing them. skip: return the keys that worked."""

REJECTED_FOLDER = "_rejected"
SUMMARY_COLUMNS = ["key", "stored_from", "stored_to", "rows", "last_fetched_at", "is_current"]

Clock = Callable[[], datetime]


class CacheMissError(Exception):
    """With cache="offline": the data asked for isn't stored."""


class FetchFailedError(Exception):
    """Some keys couldn't be fetched. `failures` maps each key to the error it got."""

    def __init__(self, dataset_name: str, failures: dict[str, Exception]):
        self.failures = failures
        lines = "\n".join(f"  {key}: {error}" for key, error in failures.items())
        super().__init__(f"Couldn't get {dataset_name} for {len(failures)} key(s):\n{lines}")


@dataclass
class StoredItem:
    """What's stored for one key of one dataset."""

    entry: CacheEntry | None
    """None when nothing usable is stored."""
    rows: pd.DataFrame


class Cache:
    """Reads stored data and fills in what's missing. `DataLake` is the friendly front door."""

    def __init__(self, storage: Storage, settings: Settings, clock: Clock):
        self.storage = storage
        self.settings = settings
        self.clock = clock

    # ----- Called by DataLake -----

    def get(
        self,
        group: list[Dataset],
        source: Source,
        keys: list[dict[str, str]],
        start: str | date | None,
        end: str | date | None,
        *,
        cache: str,
        on_error: str,
    ) -> pd.DataFrame:
        """Return the rows of `group[0]` for `keys`, fetching whatever is missing.

        `group` is the dataset asked for, followed by any datasets fetched together with it.
        """
        dataset = group[0]
        _check_policies(cache, on_error)
        wanted = None
        if dataset.cache_mode is CacheMode.DATE_RANGE:
            if start is None or end is None:
                raise ValueError(f"{dataset.name} needs a start and an end date")
            wanted = DateRange(to_date(start), to_date(end))
        elif start is not None or end is not None:
            raise ValueError(f"{dataset.name} is a snapshot, so it doesn't take start or end dates")

        frames = self._for_each_key(
            dataset,
            keys,
            lambda key: self._get_one_key(group, source, key, wanted, cache),
            on_error,
        )
        return _join_rows(dataset, frames)

    def refresh(self, group: list[Dataset], source: Source, keys: list[dict[str, str]]) -> None:
        """Fetch everything that's stored for `keys` again."""
        dataset = group[0]

        def refresh_one(key: dict[str, str]) -> pd.DataFrame:
            if dataset.cache_mode is CacheMode.SNAPSHOT:
                return self._get_snapshot(dataset, source, key, "refresh")
            entry = self._load_item(dataset, source, key).entry
            stored = entry.span() if entry else None
            if stored is None:
                _log(
                    logging.INFO, "cache_refresh", dataset, key, source, "nothing stored to refresh"
                )
                return dataset.empty_frame()
            return self._get_one_key(group, source, key, stored, "refresh")

        self._for_each_key(dataset, keys, refresh_one, on_error="raise")

    def delete(self, group: list[Dataset], source: Source, keys: list[dict[str, str]]) -> None:
        """Delete what's stored for `keys`, in this dataset and in the datasets fetched with it."""
        for key in keys:
            with self._lock(source, group[0], key):
                for dataset in group:
                    folder = _item_folder(dataset, source, key)
                    # Remove the entry first: without it, any files left behind are ignored.
                    self.storage.delete_file(f"{folder}/{ENTRY_FILE_NAME}")
                    self.storage.delete_folder(folder)
                    _log(logging.INFO, "cache_deleted", dataset, key, source, "deleted")

    def summary(self, dataset: Dataset, source: Source) -> pd.DataFrame:
        """A table with one row per stored key: which days are stored, how many rows, and when."""
        folder = f"{dataset.name}/{source.name}"
        rows = []
        for name in self.storage.list_folders(folder):
            data = self.storage.read_json(f"{folder}/{name}/{ENTRY_FILE_NAME}")
            if data is None:
                continue
            entry = CacheEntry.from_json(data)
            stored = entry.span()
            rows.append(
                {
                    "key": key_label(entry.key),
                    "stored_from": stored.start if stored else None,
                    "stored_to": stored.end if stored else None,
                    "rows": entry.row_count,
                    "last_fetched_at": entry.last_fetched_at(),
                    "is_current": _is_current(entry, dataset, source),
                }
            )
        return pd.DataFrame(rows, columns=SUMMARY_COLUMNS)

    # ----- One key at a time -----

    def _for_each_key(
        self,
        dataset: Dataset,
        keys: list[dict[str, str]],
        work: Callable[[dict[str, str]], pd.DataFrame],
        on_error: str,
    ) -> list[pd.DataFrame]:
        """Run `work` for every key, a few at a time, and collect the results in key order."""
        results = []
        failures: dict[str, Exception] = {}
        workers = max(1, min(self.settings.max_parallel_fetches, len(keys)))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [(key, pool.submit(work, key)) for key in keys]
            for key, future in futures:
                try:
                    results.append(future.result())
                except (SourceError, DataCheckError, CacheMissError) as error:
                    failures[key_label(key)] = error

        if failures and on_error == "raise":
            if all(isinstance(error, CacheMissError) for error in failures.values()):
                details = "\n".join(f"  {error}" for error in failures.values())
                raise CacheMissError(
                    f"Not stored, and cache='offline' forbids fetching:\n{details}"
                )
            raise FetchFailedError(dataset.name, failures)
        for label, error in failures.items():
            logger.warning(
                "skipped: %s %s: %s",
                dataset.name,
                label,
                error,
                extra={"event": "skipped", "dataset": dataset.name, "key": label},
            )
        return results

    def _get_one_key(
        self,
        group: list[Dataset],
        source: Source,
        key: dict[str, str],
        wanted: DateRange | None,
        cache: str,
    ) -> pd.DataFrame:
        """Return the rows for one key, fetching what's missing first."""
        dataset = group[0]
        if dataset.cache_mode is CacheMode.SNAPSHOT:
            return self._get_snapshot(dataset, source, key, cache)

        now = self._now()
        # Never ask for days that aren't complete yet, so a half-finished day is never stored.
        last_complete_day = dataset.last_complete_day(now)
        if wanted.start > last_complete_day:
            return dataset.empty_frame()
        wanted = DateRange(wanted.start, min(wanted.end, last_complete_day))

        if cache == "refresh":
            _log(logging.INFO, "cache_refresh", dataset, key, source, f"fetching {wanted} again")
        else:
            items = self._load_group(group, source, key)
            needed = self._needed_days(group, items, wanted, now)
            if not needed:
                _log(logging.DEBUG, "cache_hit", dataset, key, source, f"{wanted} is stored")
                return _rows_between(items[dataset.name].rows, dataset, wanted)
            if cache == "offline":
                return self._read_offline(dataset, items[dataset.name], key, wanted)
            _log(
                logging.INFO,
                "cache_miss",
                dataset,
                key,
                source,
                f"need {_describe(needed)}",
                missing=[str(days) for days in needed],
            )

        with self._lock(source, dataset, key):
            # Look again: another process may have fetched this while we waited for the lock.
            items = self._load_group(group, source, key)
            if cache == "refresh":
                needed = [wanted]
            else:
                needed = self._needed_days(group, items, wanted, now)
            if needed:
                try:
                    self._fill(group, source, key, items, needed)
                except (SourceError, DataCheckError) as error:
                    _log(logging.WARNING, "fetch_failed", dataset, key, source, str(error))
                    raise
                items = self._load_group(group, source, key)
        return _rows_between(items[dataset.name].rows, dataset, wanted)

    def _read_offline(
        self, dataset: Dataset, item: StoredItem, key: dict[str, str], wanted: DateRange
    ) -> pd.DataFrame:
        """cache="offline" never fetches. Days that are stored but due a re-check are still returned."""
        stored = item.entry.stored_days() if item.entry else []
        missing = find_missing_ranges(wanted, stored)
        if missing:
            raise CacheMissError(f"{dataset.name} {key_label(key)}: {_describe(missing)}")
        return _rows_between(item.rows, dataset, wanted)

    def _get_snapshot(
        self, dataset: Dataset, source: Source, key: dict[str, str], cache: str
    ) -> pd.DataFrame:
        """Like `_get_one_key`, for SNAPSHOT datasets: the whole item is stored and replaced."""
        item = self._load_item(dataset, source, key)
        fresh = item.entry is not None and not item.entry.is_snapshot_stale(dataset, self._now())
        if cache == "offline":
            if item.entry is None:
                raise CacheMissError(f"{dataset.name} {key_label(key)} isn't stored")
            return item.rows
        if cache == "normal" and fresh:
            _log(logging.DEBUG, "cache_hit", dataset, key, source, "the snapshot is stored")
            return item.rows

        event = "cache_refresh" if cache == "refresh" else "cache_miss"
        _log(logging.INFO, event, dataset, key, source, "fetching the snapshot")
        with self._lock(source, dataset, key):
            item = self._load_item(dataset, source, key)
            fresh = item.entry is not None and not item.entry.is_snapshot_stale(
                dataset, self._now()
            )
            if cache == "refresh" or not fresh:
                started = time.monotonic()
                try:
                    tables = self._fetch([dataset], source, key, None)
                except (SourceError, DataCheckError) as error:
                    _log(logging.WARNING, "fetch_failed", dataset, key, source, str(error))
                    raise
                now = self._now()
                rows = tables[dataset.name].assign(**{FETCHED_AT: pd.Timestamp(now)})
                self._write_item(dataset, source, key, rows, snapshot_fetched_at=now)
                _log_saved(dataset, key, source, len(rows), "the snapshot", started)
                item = self._load_item(dataset, source, key)
        return item.rows

    # ----- Working out what to fetch -----

    def _needed_days(
        self,
        group: list[Dataset],
        items: dict[str, StoredItem],
        wanted: DateRange,
        now: datetime,
    ) -> list[DateRange]:
        """Days in `wanted` that are missing, or due to be fetched again, in any dataset of the group."""
        needed = []
        for dataset in group:
            entry = items[dataset.name].entry
            needed += find_missing_ranges(wanted, entry.stored_days() if entry else [])
            if entry is not None and dataset.revalidate_cached:
                for stale in entry.stale_days(dataset, now):
                    part = overlap(stale, wanted)
                    if part is not None:
                        needed.append(part)
        return merge_ranges(needed)

    def _plan_continuous_fetch(
        self, dataset: Dataset, item: StoredItem, needed: list[DateRange]
    ) -> DateRange:
        """One range to fetch that keeps the stored days in a single unbroken stretch.

        It covers every needed day, fills any gap up to the days already stored, and reaches a few
        rows into the stored days, so they can be compared (see `_history_was_rewritten`).
        """
        start, end = needed[0].start, needed[-1].end
        stored = item.entry.span() if item.entry else None
        if stored is None:
            return DateRange(start, end)

        # Fill the gap between what's stored and what's asked for.
        start = min(start, stored.end + ONE_DAY)
        end = max(end, stored.start - ONE_DAY)

        # Reach into the stored days by a few final rows on each side that has stored data.
        final_days = _final_row_days(dataset, item)
        earlier = [day for day in final_days if day < start]
        later = [day for day in final_days if day > end]
        if earlier:
            start = earlier[-dataset.history_check_rows :][0]
        if later:
            end = later[: dataset.history_check_rows][-1]
        return DateRange(start, end)

    def _history_was_rewritten(
        self,
        group: list[Dataset],
        items: dict[str, StoredItem],
        tables: dict[str, pd.DataFrame],
        days: DateRange,
    ) -> bool:
        """Compare re-fetched days with the stored ones. True if the source has changed them.

        Yahoo rewrites a stock's whole price history after a split or bonus issue. If we then only
        stored the new days, old and new prices would sit side by side on different bases.
        """
        for dataset in group:
            item = items[dataset.name]
            if not dataset.history_check_columns or item.entry is None or item.rows.empty:
                continue
            stored_days = item.rows[dataset.date_column].dt.date
            replaced = stored_days.between(days.start, days.end)
            if replaced.all():
                continue  # Every stored row is being replaced, so nothing old can be left mixed in.

            to_compare = item.rows[replaced & stored_days.isin(_final_row_days(dataset, item))]
            if to_compare.empty:
                # Nothing final to compare against, so we can't confirm history is unchanged.
                return True
            compared = to_compare.merge(
                tables[dataset.name],
                on=dataset.unique_columns,
                how="left",
                suffixes=("_stored", "_fetched"),
                indicator=True,
            )
            if (compared["_merge"] == "left_only").any():
                return True  # Days we had stored are gone from the source.
            for column in dataset.history_check_columns:
                stored_values = compared[f"{column}_stored"]
                fetched_values = compared[f"{column}_fetched"]
                limit = dataset.history_check_tolerance * stored_values.abs()
                if ((fetched_values - stored_values).abs() > limit).any():
                    return True
        return False

    # ----- Fetching, checking and saving -----

    def _fill(
        self,
        group: list[Dataset],
        source: Source,
        key: dict[str, str],
        items: dict[str, StoredItem],
        needed: list[DateRange],
    ) -> None:
        """Fetch the needed days, check them and save them. Called while holding the item's lock."""
        guide = _guide_dataset(group)
        if guide.keep_one_continuous_range:
            fetches = [self._plan_continuous_fetch(guide, items[guide.name], needed)]
        else:
            fetches = needed

        for days in fetches:
            started = time.monotonic()
            tables = self._fetch(group, source, key, days)
            if guide.keep_one_continuous_range and self._history_was_rewritten(
                group, items, tables, days
            ):
                stored_spans = [item.entry.span() for item in items.values() if item.entry]
                everything = span([days] + [stored for stored in stored_spans if stored])
                _log(
                    logging.WARNING,
                    "history_rewritten",
                    guide,
                    key,
                    source,
                    f"the source changed days we had stored (a split or bonus issue?), "
                    f"so fetching {everything} again",
                )
                tables = self._fetch(group, source, key, everything)
                if tables[guide.name].empty:
                    # A source that suddenly has nothing for days we had stored is more likely
                    # broken than right, so keep what's stored instead of replacing it with nothing.
                    raise SourceError(
                        f"{source.name} returned no rows for {everything}, although rows were "
                        "stored for those days before; keeping the stored data"
                    )
                self._save(group, source, key, tables, everything, items=None)
                _log_saved(group[0], key, source, len(tables[group[0].name]), everything, started)
                return
            self._save(group, source, key, tables, days, items)
            _log_saved(group[0], key, source, len(tables[group[0].name]), days, started)
            items = self._load_group(group, source, key)

    def _fetch(
        self, group: list[Dataset], source: Source, key: dict[str, str], days: DateRange | None
    ) -> dict[str, pd.DataFrame]:
        """Ask the source for `days`, then check what came back. Raises if anything is wrong."""
        request = FetchRequest(
            datasets=tuple(dataset.name for dataset in group),
            key=dict(key),
            start=days.start if days else None,
            end=days.end if days else None,
        )
        result = source.fetch(request)
        tables = {}
        for dataset in group:
            if dataset.name not in result.tables:
                raise SourceError(f"{source.name} didn't return {dataset.name}")
            frame = fix_column_types(result.tables[dataset.name], dataset)
            if days is not None:
                # Keep only the days we asked for; anything else the source sent is dropped.
                frame = _rows_between(frame, dataset, days)
            self._check(dataset, source, key, frame)
            tables[dataset.name] = frame
        return tables

    def _check(
        self, dataset: Dataset, source: Source, key: dict[str, str], frame: pd.DataFrame
    ) -> None:
        """Log warnings, and reject the data (raising DataCheckError) if there are errors."""
        problems = find_problems(frame, dataset, key)
        for problem in problems:
            if not problem.is_error:
                _log(
                    logging.WARNING,
                    "data_warning",
                    dataset,
                    key,
                    source,
                    f"{problem.message} ({_describe_rows(problem, dataset)})",
                )
        errors = [problem for problem in problems if problem.is_error]
        if errors:
            self._save_rejected_rows(dataset, source, key, errors)
            raise DataCheckError(dataset.name, errors)

    def _save_rejected_rows(
        self, dataset: Dataset, source: Source, key: dict[str, str], errors: list[Problem]
    ) -> None:
        """Keep rejected rows in `_rejected/` so someone can see what went wrong."""
        frames = [
            problem.bad_rows.assign(problem=problem.message)
            for problem in errors
            if not problem.bad_rows.empty
        ]
        if not frames:
            return
        rows = pd.concat(frames, ignore_index=True)
        stamp = self._now().strftime("%Y%m%dT%H%M%SZ")
        folder = f"{REJECTED_FOLDER}/{_item_folder(dataset, source, key)}"
        path = f"{folder}/{stamp}-{uuid.uuid4().hex[:8]}.parquet"
        self.storage.write_table(path, pa.Table.from_pandas(rows, preserve_index=False))
        _log(logging.ERROR, "data_rejected", dataset, key, source, f"bad rows saved to {path}")

    def _save(
        self,
        group: list[Dataset],
        source: Source,
        key: dict[str, str],
        tables: dict[str, pd.DataFrame],
        days: DateRange,
        items: dict[str, StoredItem] | None,
    ) -> None:
        """Save freshly fetched rows for `days` in every dataset of the group.

        With `items=None`, everything stored before is replaced. The old cache entries are then
        removed first: if the program stops half-way, nothing looks stored and the next request
        starts afresh, instead of finding new prices next to old corporate actions.
        """
        now = self._now()
        if items is None:
            for dataset in group:
                self.storage.delete_file(f"{_item_folder(dataset, source, key)}/{ENTRY_FILE_NAME}")

        for dataset in group:
            new_rows = tables[dataset.name].assign(**{FETCHED_AT: pd.Timestamp(now)})
            item = items[dataset.name] if items is not None else None
            if item is None or item.entry is None:
                rows, old_ranges = new_rows, []
            else:
                kept_rows = item.rows[~_in_range(item.rows, dataset, days)]
                rows = _join_rows(dataset, [kept_rows, new_rows])
                old_ranges = item.entry.stored_ranges
            stored_ranges = add_stored_range(
                old_ranges, StoredRange(days.start, days.end, now), dataset
            )
            self._write_item(dataset, source, key, rows, stored_ranges=stored_ranges)

    def _write_item(
        self,
        dataset: Dataset,
        source: Source,
        key: dict[str, str],
        rows: pd.DataFrame,
        *,
        stored_ranges: list[StoredRange] | None = None,
        snapshot_fetched_at: datetime | None = None,
    ) -> None:
        """Save one item: a new data file first, then the cache entry pointing to it, then tidy up."""
        folder = _item_folder(dataset, source, key)
        file_name = f"data-{uuid.uuid4().hex}.parquet"
        self.storage.write_table(f"{folder}/{file_name}", dataset.to_table(rows))
        entry = CacheEntry(
            dataset=dataset.name,
            dataset_version=dataset.version,
            source=source.name,
            source_settings=source.settings(),
            key=dict(key),
            files=[file_name],
            row_count=len(rows),
            updated_at=self._now(),
            stored_ranges=list(stored_ranges or []),
            snapshot_fetched_at=snapshot_fetched_at,
        )
        # Writing the entry is the single step that makes the new data visible.
        self.storage.write_json(f"{folder}/{ENTRY_FILE_NAME}", entry.to_json())

        # Remove files the entry no longer lists: older data, and leftovers from a crash.
        for name in self.storage.list_files(folder):
            if name != ENTRY_FILE_NAME and name not in entry.files:
                try:
                    self.storage.delete_file(f"{folder}/{name}")
                except OSError:
                    # Someone may be reading it right now. It will be removed on the next save.
                    logger.debug("couldn't remove old file %s/%s yet", folder, name)

    # ----- Reading what's stored -----

    def _load_group(
        self, group: list[Dataset], source: Source, key: dict[str, str]
    ) -> dict[str, StoredItem]:
        """Load the stored items of every dataset in the group."""
        items = {dataset.name: self._load_item(dataset, source, key) for dataset in group}
        stored_days = [item.entry.stored_days() if item.entry else [] for item in items.values()]
        if any(days != stored_days[0] for days in stored_days):
            # Datasets fetched together must always hold the same days. If they don't (say the
            # program stopped between saving one and the next), start this key afresh.
            _log(
                logging.WARNING,
                "cache_out_of_step",
                group[0],
                key,
                source,
                "datasets fetched together hold different days, so they will be fetched again",
            )
            items = {dataset.name: StoredItem(None, dataset.empty_frame()) for dataset in group}
        return items

    def _load_item(self, dataset: Dataset, source: Source, key: dict[str, str]) -> StoredItem:
        """Load the cache entry and rows stored for one key of one dataset."""
        folder = _item_folder(dataset, source, key)
        for _attempt in range(3):
            data = self.storage.read_json(f"{folder}/{ENTRY_FILE_NAME}")
            if data is None:
                return StoredItem(None, dataset.empty_frame())
            entry = CacheEntry.from_json(data)
            if not _is_current(entry, dataset, source):
                _log(
                    logging.INFO,
                    "cache_outdated",
                    dataset,
                    key,
                    source,
                    "stored with another dataset version or source settings, so it will be fetched again",
                )
                return StoredItem(None, dataset.empty_frame())
            try:
                tables = [self.storage.read_table(f"{folder}/{name}") for name in entry.files]
            except FileNotFoundError:
                # Another process saved newer data between our two reads. Read the new entry.
                continue
            table = pa.concat_tables(tables) if tables else dataset.stored_schema.empty_table()
            return StoredItem(entry, dataset.to_frame(table))
        raise RuntimeError(f"{folder} kept changing while being read; please try again")

    def _lock(self, source: Source, dataset: Dataset, key: dict[str, str]):
        """One lock per source and key, shared by all the datasets that source fills for that key."""
        return self.storage.lock(f"{source.name}/{key_to_folder_name(key, dataset.key_columns)}")

    def _now(self) -> datetime:
        return self.clock().astimezone(UTC)


# ----- Small helpers -----


def _check_policies(cache: str, on_error: str) -> None:
    if cache not in CACHE_POLICIES:
        raise ValueError(f"cache must be one of {CACHE_POLICIES}, not {cache!r}")
    if on_error not in ERROR_POLICIES:
        raise ValueError(f"on_error must be one of {ERROR_POLICIES}, not {on_error!r}")


def _is_current(entry: CacheEntry, dataset: Dataset, source: Source) -> bool:
    """True if the entry was stored with this dataset version and these source settings."""
    return entry.dataset_version == dataset.version and entry.source_settings == source.settings()


def _guide_dataset(group: list[Dataset]) -> Dataset:
    """The dataset whose stored rows decide what to fetch: the one with history checks, if any."""
    return next((dataset for dataset in group if dataset.history_check_columns), group[0])


def _item_folder(dataset: Dataset, source: Source, key: dict[str, str]) -> str:
    return f"{dataset.name}/{source.name}/{key_to_folder_name(key, dataset.key_columns)}"


def _final_row_days(dataset: Dataset, item: StoredItem) -> list[date]:
    """The sorted days of stored rows that are final (not provisional)."""
    if item.entry is None or item.rows.empty:
        return []
    settled = item.entry.settled_days(dataset)
    days = sorted(set(item.rows[dataset.date_column].dt.date))
    return [day for day in days if any(part.contains(day) for part in settled)]


def _in_range(rows: pd.DataFrame, dataset: Dataset, days: DateRange) -> pd.Series:
    """True for each row whose day is within `days`."""
    return rows[dataset.date_column].between(pd.Timestamp(days.start), pd.Timestamp(days.end))


def _rows_between(rows: pd.DataFrame, dataset: Dataset, days: DateRange) -> pd.DataFrame:
    return rows[_in_range(rows, dataset, days)].reset_index(drop=True)


def _join_rows(dataset: Dataset, frames: list[pd.DataFrame]) -> pd.DataFrame:
    """Put several frames of the same dataset together, sorted by the unique columns."""
    frames = [frame for frame in frames if not frame.empty]
    if not frames:
        return dataset.empty_frame()
    rows = pd.concat(frames, ignore_index=True)
    return rows.sort_values(dataset.unique_columns, ignore_index=True)


def _describe(ranges: list[DateRange]) -> str:
    return ", ".join(str(days) for days in ranges)


def _describe_rows(problem: Problem, dataset: Dataset) -> str:
    """E.g. "3 rows, e.g. 2025-01-02, 2025-01-03" for log messages."""
    count = len(problem.bad_rows)
    if dataset.date_column is None or problem.bad_rows.empty:
        return f"{count} rows"
    examples = ", ".join(str(day.date()) for day in problem.bad_rows[dataset.date_column].head(3))
    return f"{count} rows, e.g. {examples}"


def _log(
    level: int,
    event: str,
    dataset: Dataset,
    key: dict[str, str],
    source: Source,
    message: str,
    **details: Any,
) -> None:
    """Log one cache event, e.g. "cache_miss: stock_daily_prices NSE:TCS (yahoo_finance): need ...".

    The event name and details are also attached as fields, so the logs can later be sent
    somewhere as JSON without changing this code.
    """
    label = key_label(key)
    logger.log(
        level,
        "%s: %s %s (%s): %s",
        event,
        dataset.name,
        label,
        source.name,
        message,
        extra={
            "event": event,
            "dataset": dataset.name,
            "key": label,
            "source": source.name,
            **details,
        },
    )


def _log_saved(
    dataset: Dataset,
    key: dict[str, str],
    source: Source,
    row_count: int,
    days: DateRange | str,
    started: float,
) -> None:
    seconds = time.monotonic() - started
    _log(
        logging.INFO,
        "cache_saved",
        dataset,
        key,
        source,
        f"saved {row_count} rows for {days} in {seconds:.1f}s",
        rows=row_count,
        seconds=round(seconds, 3),
    )
