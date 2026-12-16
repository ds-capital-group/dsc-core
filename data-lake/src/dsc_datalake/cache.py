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

import hashlib
import logging
import time
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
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
from dsc_datalake.revisions import (
    ID,
    DataIntegrityError,
    HistoryUnavailableError,
    RevisionStore,
    revision_folder,
    timestamp,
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
SUMMARY_WORKERS = 16
SUMMARY_COLUMNS = ["key", "stored_from", "stored_to", "rows", "last_fetched_at", "is_current"]

Clock = Callable[[], datetime]
SessionClose = Callable[[str, date, str], datetime | None]
"""(segment, day, cache policy) -> that session's aware close time, or None when unknown/closed."""


class CacheMissError(Exception):
    """With cache="offline": the data asked for isn't stored."""


class FetchFailedError(Exception):
    """Some keys couldn't be fetched. `failures` maps each key to the error it got."""

    def __init__(self, dataset_name: str, failures: dict[str, Exception]):
        self.failures = failures
        lines = "\n".join(f"  {key}: {error}" for key, error in failures.items())
        super().__init__(f"Couldn't get {dataset_name} for {len(failures)} key(s):\n{lines}")


class ReadOnlyLakeError(PermissionError):
    """The call has to change the lake, but its storage credential can only read."""


@dataclass
class StoredItem:
    """What's stored for one key of one dataset."""

    entry: CacheEntry | None
    """None when nothing usable is stored."""
    rows: pd.DataFrame
    selection: dict | None = None


@dataclass
class FetchBatch:
    tables: dict[str, pd.DataFrame]
    receipt: dict


class Cache:
    """Reads stored data and fills in what's missing. `DataLake` is the friendly front door."""

    def __init__(
        self,
        storage: Storage,
        settings: Settings,
        clock: Clock,
        session_close: SessionClose | None = None,
    ):
        self.storage = storage
        self.settings = settings
        self.clock = clock
        self.session_close = session_close
        self.revisions = RevisionStore(storage, clock)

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
            with self._lock(source, group[0], key, "deleting"):
                items = self._load_group(group, source, key)
                self._adopt_legacy(group, source, key, items)
                self.revisions.publish(revision_folder(group[0], source, key), {}, reason="delete")
                for dataset in group:
                    _log(
                        logging.INFO,
                        "cache_deleted",
                        dataset,
                        key,
                        source,
                        "removed from current view; previous version retained",
                    )

    def summary(self, dataset: Dataset, source: Source) -> pd.DataFrame:
        """A table with one row per stored key: which days are stored, how many rows, and when."""
        folder = f"{dataset.name}/{source.name}"
        manifest_root = revision_folder(dataset, source)

        def read(name: str) -> dict | None:
            # New items have no mutable per-dataset entry. Find their key in a kept manifest.
            document = self.revisions.resolve(f"{manifest_root}/{name}")
            data = (
                document["entries"].get(dataset.name)
                if document
                else self.storage.read_json(f"{folder}/{name}/{ENTRY_FILE_NAME}")
            )
            if data is None:
                return None
            entry = CacheEntry.from_json(data)
            stored = entry.span()
            return {
                "key": key_label(entry.key),
                "stored_from": stored.start if stored else None,
                "stored_to": stored.end if stored else None,
                "rows": entry.row_count,
                "last_fetched_at": entry.last_fetched_at(),
                "is_current": _is_current(entry, dataset, source),
            }

        # A dataset can have thousands of keys, each a round trip or two to remote storage.
        with ThreadPoolExecutor(max_workers=SUMMARY_WORKERS) as pool:
            rows = [
                row for row in pool.map(read, self.storage.list_folders(folder)) if row is not None
            ]
        return pd.DataFrame(rows, columns=SUMMARY_COLUMNS)

    def snapshot(self, group, source, keys) -> str:
        """Pin a coherent selection of stored keys; no fetching and no retention exemption."""
        dataset = group[0]
        selection = []
        # Acquire in a stable order so overlapping multi-key pins cannot deadlock.
        ordered = sorted(keys, key=lambda key: key_to_folder_name(key, dataset.key_columns))
        with ExitStack() as stack:
            for key in ordered:
                stack.enter_context(self._lock(source, dataset, key, "pinning"))
            for key in ordered:
                items = self._load_group(group, source, key)
                if any(item.entry is None for item in items.values()):
                    raise CacheMissError(f"{dataset.name} {key_label(key)} is not stored")
                self._adopt_legacy(group, source, key, items)
                folder = revision_folder(dataset, source, key)
                document = self.revisions.resolve(folder)
                selection.append(
                    {"folder": folder, "revision_id": document["revision_id"], "key": key}
                )
            snapshot_id = uuid.uuid4().hex
            self.storage.write_json(
                f"_snapshots/{snapshot_id}.json",
                {
                    "format_version": 1,
                    "snapshot_id": snapshot_id,
                    "source": source.name,
                    "datasets": sorted(d.name for d in group),
                    "created_at": self._now().isoformat(),
                    "selection": selection,
                    "retention": "all_versions",
                },
            )
        return snapshot_id

    def bundle_snapshot(self, kind: str, components: dict[str, str | None], **details) -> str:
        """Pin several existing pins as one ID, e.g. session files plus their calendar.

        The bundle only references component pins; each keeps its own retention. It has no
        datasets of its own, so `get(..., snapshot_id=bundle)` refuses it.
        """
        snapshot_id = uuid.uuid4().hex
        self.storage.write_json(
            f"_snapshots/{snapshot_id}.json",
            {
                "format_version": 1,
                "snapshot_id": snapshot_id,
                "kind": kind,
                "source": "bundle",
                "datasets": [],
                "selection": [],
                "components": components,
                "created_at": self._now().isoformat(),
                "retention": "all_versions",
                **details,
            },
        )
        return snapshot_id

    def selection_revision(self, part: dict) -> tuple[str | None, datetime | None]:
        """The group revision ID and commit time behind one read selection, if it has one."""
        if "revision_id" not in part:
            return None, None
        document = self.storage.read_json(f"{part['folder']}/{part['revision_id']}.json")
        if document is None:
            raise DataIntegrityError(f"Missing committed manifest {part['revision_id']}")
        return part["revision_id"], timestamp(document["published_at"])

    def has_history(self, dataset: Dataset, source: Source, key: dict) -> bool:
        """True if `key` has ever been committed (a head exists), even if deleted since."""
        return self.revisions.head(revision_folder(dataset, source, key)) is not None

    def snapshot_info(self, snapshot_id):
        if not isinstance(snapshot_id, str) or ID.fullmatch(snapshot_id) is None:
            raise ValueError("snapshot_id must be a 32-character hexadecimal identifier")
        document = self.storage.read_json(f"_snapshots/{snapshot_id}.json")
        if document is None:
            raise HistoryUnavailableError(f"Unknown snapshot {snapshot_id}")
        if document.get("format_version") != 1:
            raise ValueError("Unsupported snapshot pin format")
        return document

    def historical(
        self, dataset, source, keys, start, end, *, snapshot_id=None, as_of=None, on_error="raise"
    ):
        if snapshot_id is not None:
            pin = self.snapshot_info(snapshot_id)
            if dataset.name not in pin["datasets"] or source.name != pin["source"]:
                raise ValueError("Snapshot does not contain this dataset/source")
            selection = pin["selection"]
        else:
            cutoff = timestamp(as_of)
            selection = [
                {
                    "folder": revision_folder(dataset, source, key),
                    "as_of": cutoff.isoformat(),
                    "key": key,
                }
                for key in keys
            ]
        return self.read_selection(dataset, source, keys, start, end, selection, on_error=on_error)

    def read_selection(self, dataset, source, keys, start, end, selection, *, on_error="raise"):
        _check_policies("offline", on_error)
        wanted = None
        if dataset.cache_mode is CacheMode.DATE_RANGE:
            if start is None or end is None:
                raise ValueError(f"{dataset.name} needs a start and an end date")
            wanted = DateRange(to_date(start), to_date(end))
        elif start is not None or end is not None:
            raise ValueError("Snapshot datasets do not take dates")

        def read_one(key):
            for part in selection:
                if "legacy_entries" in part:
                    data = part["legacy_entries"].get(dataset.name)
                    if data is not None and data["key"] == key and data["source"] == source.name:
                        entry = CacheEntry.from_json(data)
                        item = StoredItem(entry, self.revisions.read(dataset, entry), part)
                        break
                elif part["key"] == key and part["folder"] == revision_folder(dataset, source, key):

                    def load(document, part=part):
                        data = document["entries"].get(dataset.name)
                        if data is None:
                            raise HistoryUnavailableError(
                                f"{dataset.name} was deleted in this revision"
                            )
                        entry = CacheEntry.from_json(data)
                        resolved = {
                            "folder": part["folder"],
                            "key": key,
                            "revision_id": document["revision_id"],
                        }
                        return StoredItem(entry, self.revisions.read(dataset, entry), resolved)

                    item = self.revisions.read_retained(
                        part["folder"],
                        load,
                        revision_id=part.get("revision_id"),
                        as_of=timestamp(part["as_of"]) if "as_of" in part else None,
                    )
                    break
            else:
                raise HistoryUnavailableError(
                    f"Requested snapshot does not include {key_label(key)}"
                )
            if wanted is not None:
                missing = find_missing_ranges(wanted, item.entry.stored_days())
                if missing:
                    raise CacheMissError(f"Historical coverage missing: {_describe(missing)}")
            return self._result({dataset.name: item}, dataset, wanted)

        return _join_rows(dataset, self._for_each_key(dataset, keys, read_one, on_error))

    def read_stored(self, group, source, key, *, snapshot_id=None, as_of=None):
        """Every stored row of each group member for one key, with no range-coverage check.

        For sparse observation datasets, whose stored days have gaps a range read would reject.
        Historical selection follows the same pin/as_of rules as `historical` and never fetches.
        """
        dataset = group[0]
        folder = revision_folder(dataset, source, key)
        if snapshot_id is None and as_of is None:
            items = self._load_group(group, source, key)
            return {name: item.rows.copy() for name, item in items.items()}
        if snapshot_id is not None:
            pin = self.snapshot_info(snapshot_id)
            if dataset.name not in pin["datasets"] or source.name != pin["source"]:
                raise ValueError("Snapshot does not contain this dataset/source")
            part = next(
                (p for p in pin["selection"] if p.get("key") == key and p.get("folder") == folder),
                None,
            )
            if part is None:
                raise HistoryUnavailableError(
                    f"Requested snapshot does not include {key_label(key)}"
                )
            selector = {"revision_id": part["revision_id"]}
        else:
            selector = {"as_of": timestamp(as_of)}

        def load(document):
            if not document["entries"]:
                raise HistoryUnavailableError(f"{dataset.name} was deleted in this revision")
            result = {}
            for member in group:
                data = document["entries"].get(member.name)
                if data is None:
                    result[member.name] = member.empty_frame()
                    continue
                result[member.name] = self.revisions.read(member, CacheEntry.from_json(data))
                result[member.name].attrs["_dsc_committed_at"] = timestamp(document["published_at"])
            return result

        return self.revisions.read_retained(folder, load, **selector)

    def history(self, dataset, source, keys):
        rows = []
        for key in keys:
            for document in self.revisions.retained(revision_folder(dataset, source, key)):
                entry = document["entries"].get(dataset.name)
                rows.append(
                    {
                        "key": key_label(key),
                        "revision_id": document["revision_id"],
                        "published_at": document["published_at"],
                        "reason": document["reason"],
                        "rows": entry["row_count"] if entry else 0,
                        "receipts": document["receipts"],
                    }
                )
        return pd.DataFrame(
            rows, columns=["key", "revision_id", "published_at", "reason", "rows", "receipts"]
        )

    def receipts(self, dataset, source, keys):
        rows = []
        for key in keys:
            folder = f"{revision_folder(dataset, source, key)}/receipts"
            for receipt_id in self.storage.list_folders(folder):
                receipt = self.storage.read_json(f"{folder}/{receipt_id}/receipt.json")
                if receipt is not None:
                    receipt["payload_folder"] = f"{folder}/{receipt_id}"
                    existing = self.storage.list_files(receipt["payload_folder"])
                    receipt["payload_retained"] = all(
                        p["file"] in existing for p in receipt["payloads"]
                    )
                    rows.append(receipt)
        return sorted(rows, key=lambda receipt: receipt["received_at"])

    def prune(self, dataset, source, keys):
        for key in keys:
            with self._lock(source, dataset, key, "pruning"):
                self.revisions.prune(revision_folder(dataset, source, key))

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
                except (
                    SourceError,
                    DataCheckError,
                    CacheMissError,
                    HistoryUnavailableError,
                ) as error:
                    failures[key_label(key)] = error

        if failures and on_error == "raise":
            if all(isinstance(error, HistoryUnavailableError) for error in failures.values()):
                raise HistoryUnavailableError("\n".join(str(error) for error in failures.values()))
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
        last_complete_day = self._last_complete_day(dataset, source, key, now, cache)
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
                return self._result(items, dataset, wanted)
            if cache == "offline":
                self._read_offline(dataset, items[dataset.name], key, wanted)
                return self._result(items, dataset, wanted)
            _log(
                logging.INFO,
                "cache_miss",
                dataset,
                key,
                source,
                f"need {_describe(needed)}",
                missing=[str(days) for days in needed],
            )

        with self._lock(source, dataset, key, "refreshing" if cache == "refresh" else "fetching"):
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
                    self._cleanup_failed(dataset, source, key)
                    _log(logging.WARNING, "fetch_failed", dataset, key, source, str(error))
                    raise
                items = self._load_group(group, source, key)
        return self._result(items, dataset, wanted)

    def _last_complete_day(
        self, dataset: Dataset, source: Source, key: dict[str, str], now: datetime, cache: str
    ) -> date:
        """The fixed daily cutoff, delayed until the key's session has closed and published."""
        day = dataset.last_complete_day(now)
        if self.session_close is None or dataset.session_segment is None:
            return day
        segment = dataset.session_segment(key)
        if segment is None:
            return day
        close = self.session_close(segment, day, cache)
        if close is not None and now < close + dataset.publication_lag:
            _log(
                logging.INFO,
                "cutoff_delayed",
                dataset,
                key,
                source,
                f"{segment} session on {day} closes {close.isoformat()}; waiting for publication",
            )
            return day - ONE_DAY
        return day

    def _read_offline(
        self, dataset: Dataset, item: StoredItem, key: dict[str, str], wanted: DateRange
    ) -> pd.DataFrame:
        """cache="offline" never fetches. Days that are stored but due a re-check are still returned."""
        stored = item.entry.stored_days() if item.entry else []
        missing = find_missing_ranges(wanted, stored)
        if missing:
            raise CacheMissError(f"{dataset.name} {key_label(key)}: {_describe(missing)}")
        return self._result({dataset.name: item}, dataset, wanted)

    def _get_snapshot(
        self, dataset: Dataset, source: Source, key: dict[str, str], cache: str
    ) -> pd.DataFrame:
        """Like `_get_one_key`, for SNAPSHOT datasets: the whole item is stored and replaced."""
        item = self._load_item(dataset, source, key)
        fresh = item.entry is not None and not item.entry.is_snapshot_stale(dataset, self._now())
        if cache == "offline":
            if item.entry is None:
                raise CacheMissError(f"{dataset.name} {key_label(key)} isn't stored")
            return self._result({dataset.name: item}, dataset)
        if cache == "normal" and fresh:
            _log(logging.DEBUG, "cache_hit", dataset, key, source, "the snapshot is stored")
            return self._result({dataset.name: item}, dataset)

        event = "cache_refresh" if cache == "refresh" else "cache_miss"
        _log(logging.INFO, event, dataset, key, source, "fetching the snapshot")
        with self._lock(source, dataset, key, "refreshing" if cache == "refresh" else "fetching"):
            item = self._load_item(dataset, source, key)
            fresh = item.entry is not None and not item.entry.is_snapshot_stale(
                dataset, self._now()
            )
            if cache == "refresh" or not fresh:
                started = time.monotonic()
                try:
                    batch = self._fetch([dataset], source, key, None)
                except (SourceError, DataCheckError) as error:
                    self._cleanup_failed(dataset, source, key)
                    _log(logging.WARNING, "fetch_failed", dataset, key, source, str(error))
                    raise
                now = self._now()
                rows = batch.tables[dataset.name].assign(**{FETCHED_AT: pd.Timestamp(now)})
                self._adopt_legacy([dataset], source, key, {dataset.name: item})
                entry = self.revisions.stage(dataset, source, key, rows, snapshot_fetched_at=now)
                self.revisions.publish(
                    revision_folder(dataset, source, key),
                    {dataset.name: entry},
                    receipts=[batch.receipt["receipt_id"]],
                )
                _log_saved(dataset, key, source, len(rows), "the snapshot", started)
                item = self._load_item(dataset, source, key)
        return self._result({dataset.name: item}, dataset)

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
            batch = self._fetch(group, source, key, days)
            tables = batch.tables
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
                batch = self._fetch(group, source, key, everything)
                tables = batch.tables
                if tables[guide.name].empty:
                    # A source that suddenly has nothing for days we had stored is more likely
                    # broken than right, so keep what's stored instead of replacing it with nothing.
                    raise SourceError(
                        f"{source.name} returned no rows for {everything}, although rows were "
                        "stored for those days before; keeping the stored data"
                    )
                self._save(group, source, key, batch, everything, items, replace_all=True)
                _log_saved(group[0], key, source, len(tables[group[0].name]), everything, started)
                return
            self._save(group, source, key, batch, days, items)
            _log_saved(group[0], key, source, len(tables[group[0].name]), days, started)
            items = self._load_group(group, source, key)

    def _fetch(
        self, group: list[Dataset], source: Source, key: dict[str, str], days: DateRange | None
    ) -> FetchBatch:
        """Ask the source for `days`, then check what came back. Raises if anything is wrong."""
        request = FetchRequest(
            datasets=tuple(dataset.name for dataset in group),
            key=dict(key),
            start=days.start if days else None,
            end=days.end if days else None,
        )
        try:
            result = source.fetch(request)
        except SourceError as error:
            if error.payload is not None:
                self._save_rejected_payload(group[0], source, key, error)
            raise
        receipt = self.revisions.receipt(group[0], source, request, result)
        if result.complete is not True:
            raise SourceError(
                f"{source.name} returned an incomplete response; no coverage published"
            )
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
        return FetchBatch(tables, receipt)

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
                    warning=problem.message,
                    rows=len(problem.bad_rows),
                    rows_by_day=_rows_by_day(problem, dataset),
                )
        errors = [problem for problem in problems if problem.is_error]
        if errors:
            self._save_rejected_rows(dataset, source, key, errors)
            raise DataCheckError(dataset.name, errors)

    def _save_rejected_payload(
        self, dataset: Dataset, source: Source, key: dict[str, str], error: SourceError
    ) -> None:
        """Keep the bytes a source refused, once per content, then drop them from the error.

        Named by SHA-256 so retrying the same bad file adds nothing. A failure to save is
        logged and swallowed: the caller re-raises the source's own error, which matters more.
        """
        payload, error.payload = error.payload, None
        sha256 = hashlib.sha256(payload).hexdigest()
        folder = f"{REJECTED_FOLDER}/{_item_folder(dataset, source, key)}"
        try:
            if f"{sha256}.bin" not in self.storage.list_files(folder):
                self.storage.write_bytes(f"{folder}/{sha256}.bin", payload)
                self.storage.write_json(
                    f"{folder}/{sha256}.json",
                    {
                        "dataset": dataset.name,
                        "source": source.name,
                        "key": key,
                        "error": type(error).__name__,
                        "reason": getattr(error, "reason", None) or str(error),
                        "source_uri": error.source_uri,
                        "sha256": sha256,
                        "size": len(payload),
                        "received_at": self._now().isoformat(),
                    },
                )
            _log(
                logging.ERROR,
                "payload_rejected",
                dataset,
                key,
                source,
                f"refused bytes saved to {folder}/{sha256}.bin",
            )
        except Exception as save_error:  # never hide the source's error behind a storage one
            _log(
                logging.WARNING,
                "rejected_save_failed",
                dataset,
                key,
                source,
                f"couldn't save refused bytes ({type(save_error).__name__}: {save_error})",
            )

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
        batch: FetchBatch,
        days: DateRange,
        items: dict[str, StoredItem],
        *,
        replace_all=False,
    ) -> None:
        """Stage affected period partitions, then publish every group member in one commit."""
        self._adopt_legacy(group, source, key, items)
        now = timestamp(batch.receipt["received_at"])
        entries = {}
        for dataset in group:
            new_rows = batch.tables[dataset.name].assign(**{FETCHED_AT: pd.Timestamp(now)})
            item = items[dataset.name]
            if replace_all or item.entry is None:
                rows, old_ranges = new_rows, []
            else:
                kept_rows = item.rows
                if not dataset.append_observations:
                    kept_rows = kept_rows[~_in_range(kept_rows, dataset, days)]
                rows = _join_rows(dataset, [kept_rows, new_rows])
                if dataset.append_observations and rows.duplicated(dataset.unique_columns).any():
                    rows = rows.drop_duplicates(subset=dataset.columns.names, ignore_index=True)
                    self._check(dataset, source, key, rows)
                old_ranges = item.entry.stored_ranges
            ranges = add_stored_range(old_ranges, StoredRange(days.start, days.end, now), dataset)
            entries[dataset.name] = self.revisions.stage(
                dataset,
                source,
                key,
                rows,
                stored_ranges=ranges,
                old=item.entry if not replace_all else None,
                changed=days,
            )
        self.revisions.publish(
            revision_folder(group[0], source, key), entries, receipts=[batch.receipt["receipt_id"]]
        )

    def _cleanup_failed(self, dataset, source, key):
        try:
            self.revisions.sweep(revision_folder(dataset, source, key))
        except (OSError, DataIntegrityError) as error:
            # Never let cleanup hide the fetch's own error; a damaged old version is found by
            # verify_lake, not here.
            logger.warning(
                "Failed-response payload cleanup deferred (%s); retry lake.prune", error,
                extra={"event": "cleanup_deferred"},
            )  # fmt: skip

    def _adopt_legacy(self, group, source, key, items) -> None:
        folder = revision_folder(group[0], source, key)
        if self.revisions.head(folder) is not None:
            return
        entries = {}
        for dataset in group:
            entry = items[dataset.name].entry
            if entry is not None:
                entry.storage_folder = _item_folder(dataset, source, key)
                entry.file_hashes = {
                    name: hashlib.sha256(
                        self.storage.read_bytes(f"{entry.storage_folder}/{name}")
                    ).hexdigest()
                    for name in entry.files
                }
                # Legacy files have no partition metadata. The next stage rewrites them once.
                entries[dataset.name] = entry
        if entries:
            self.revisions.publish(folder, entries, reason="legacy_adoption")

    def _load_group(self, group, source, key) -> dict[str, StoredItem]:
        folder = revision_folder(group[0], source, key)
        for _attempt in range(3):
            document = self.revisions.resolve(folder)
            try:
                if document is None:
                    items = {d.name: self._load_legacy(d, source, key) for d in group}
                else:
                    selection = {
                        "folder": folder,
                        "revision_id": document["revision_id"],
                        "key": key,
                    }
                    items = {}
                    for dataset in group:
                        data = document["entries"].get(dataset.name)
                        entry = CacheEntry.from_json(data) if data else None
                        if entry is not None and not _is_current(entry, dataset, source):
                            _log(
                                logging.INFO,
                                "cache_outdated",
                                dataset,
                                key,
                                source,
                                "stored with another dataset version or source settings",
                            )
                            entry = None
                        item = self._read_usable(entry, dataset, source)
                        item.selection = selection
                        items[dataset.name] = item
                stored_days = [
                    item.entry.stored_days() if item.entry else [] for item in items.values()
                ]
                if any(days != stored_days[0] for days in stored_days):
                    _log(
                        logging.WARNING,
                        "cache_out_of_step",
                        group[0],
                        key,
                        source,
                        "datasets fetched together hold different days; fetching together again",
                    )
                    return {d.name: StoredItem(None, d.empty_frame()) for d in group}
                return items
            except FileNotFoundError:
                # A prune after a newer commit may have removed what an unlocked reader was loading.
                head = self.revisions.head(folder)
                if document is None or head["current"] == document["revision_id"]:
                    raise
        raise RuntimeError("Cache changed repeatedly while reading; retry the request")

    def _load_legacy(self, dataset, source, key) -> StoredItem:
        data = self.storage.read_json(f"{_item_folder(dataset, source, key)}/{ENTRY_FILE_NAME}")
        entry = CacheEntry.from_json(data) if data else None
        if entry is None or not _is_current(entry, dataset, source):
            return StoredItem(None, dataset.empty_frame())
        # Preserve all group entries in a transient read view, even before adoption.
        return self._read_usable(entry, dataset, source)

    def _read_usable(self, entry, dataset, source) -> StoredItem:
        """Read a current entry's rows, or nothing if the source refuses its older rows."""
        if entry is None:
            return StoredItem(None, dataset.empty_frame())
        rows = self.revisions.read(dataset, entry)
        if entry.source_settings != source.settings() and not source.accepts_older_rows(rows):
            return StoredItem(None, dataset.empty_frame())
        return StoredItem(entry, rows)

    def _load_item(self, dataset, source, key) -> StoredItem:
        # Single-member path is used only for standalone snapshots and refresh span lookup.
        return self._load_group([dataset], source, key)[dataset.name]

    def _result(self, items, dataset, wanted=None) -> pd.DataFrame:
        item = items[dataset.name]
        rows = _rows_between(item.rows, dataset, wanted) if wanted else item.rows.copy()
        selection = item.selection
        if selection is None:
            selection = {
                "legacy_entries": {name: i.entry.to_json() for name, i in items.items() if i.entry}
            }
        rows.attrs["_dsc_selection"] = [selection]
        return rows

    @contextmanager
    def _lock(self, source: Source, dataset: Dataset, key: dict[str, str], action: str):
        """One lock per source and key, shared by all the datasets that source fills for that key.

        Only work that changes the lake takes it, so a credential that can't write is refused
        here, before anything is downloaded. `action` says in that error what was attempted.
        """
        lock = self.storage.lock(f"{source.name}/{key_to_folder_name(key, dataset.key_columns)}")
        try:
            lock.__enter__()
        except PermissionError as error:
            reason = "isn't stored or is out of date, and " if action == "fetching" else ""
            raise ReadOnlyLakeError(
                f"{dataset.name} {key_label(key)} {reason}needs {action}, but this lake is "
                "read-only: its storage credential can't write. Use cache='offline' for what is "
                "stored, or ask whoever runs the lake to update it"
            ) from error
        with ExitStack() as held:
            held.push(lock.__exit__)
            yield

    def _now(self) -> datetime:
        return self.clock().astimezone(UTC)


# ----- Small helpers -----


def _check_policies(cache: str, on_error: str) -> None:
    if cache not in CACHE_POLICIES:
        raise ValueError(f"cache must be one of {CACHE_POLICIES}, not {cache!r}")
    if on_error not in ERROR_POLICIES:
        raise ValueError(f"on_error must be one of {ERROR_POLICIES}, not {on_error!r}")


def _is_current(entry: CacheEntry, dataset: Dataset, source: Source) -> bool:
    """True if the entry has this dataset version and source settings the source still reads."""
    return entry.dataset_version == dataset.version and source.accepts_settings(
        entry.source_settings
    )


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
    selections = [
        selection for frame in frames for selection in frame.attrs.get("_dsc_selection", [])
    ]
    frames = [frame for frame in frames if not frame.empty]
    if not frames:
        rows = dataset.empty_frame()
    else:
        rows = pd.concat(frames, ignore_index=True).sort_values(
            dataset.unique_columns, ignore_index=True
        )
    if selections:
        rows.attrs["_dsc_selection"] = selections
    return rows


def _describe(ranges: list[DateRange]) -> str:
    return ", ".join(str(days) for days in ranges)


def _describe_rows(problem: Problem, dataset: Dataset) -> str:
    """E.g. "3 rows, e.g. 2025-01-02, 2025-01-03" for log messages."""
    count = len(problem.bad_rows)
    if dataset.date_column is None or problem.bad_rows.empty:
        return f"{count} rows"
    examples = ", ".join(str(day.date()) for day in problem.bad_rows[dataset.date_column].head(3))
    return f"{count} rows, e.g. {examples}"


def _rows_by_day(problem: Problem, dataset: Dataset) -> dict[str, int]:
    """Bad rows per day, for counting warnings by day; empty when rows carry no date."""
    if dataset.date_column is None or problem.bad_rows.empty:
        return {}
    days = pd.to_datetime(problem.bad_rows[dataset.date_column], errors="coerce").dropna()
    return {str(day.date()): int(n) for day, n in days.value_counts().sort_index().items()}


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
