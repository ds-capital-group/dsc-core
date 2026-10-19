"""DataLake: the one class you use.

    from dsc_datalake import DataLake

    lake = DataLake()
    prices = lake.get("stock_daily_prices", keys=["RELIANCE"], start="2024-01-01", end="2024-12-31")

Ask for data with `get`. If it's stored, it comes straight from storage. If it isn't, the lake
logs a cache miss, fetches only the missing part from the dataset's source, stores it and
returns it.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterable
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pandas as pd

from dsc_datalake.cache import Cache, CacheMissError, FetchFailedError, logger
from dsc_datalake.dataset import NAME_PATTERN, Dataset, ReadRequest
from dsc_datalake.datasets import STOCK_DAILY_PRICES
from dsc_datalake.datasets import add_built_in_datasets as add_built_ins
from dsc_datalake.datasets.exchange_calendar import (
    DEFAULT_PUBLICATION_LAG,
    EXCHANGE_CALENDAR,
    ExpiryAdjustment,
    NextSession,
    SessionUnknownError,
    adjust_expiry,
    as_known_at,
    daily_completeness,
    next_session,
)
from dsc_datalake.datasets.indian_stocks import clean_symbol
from dsc_datalake.datasets.security_master import (
    SECURITY_MASTER,
    SecurityIdentity,
    resolve_security,
)
from dsc_datalake.date_ranges import to_date
from dsc_datalake.registry import load_registry, unresolved_governance
from dsc_datalake.settings import Settings
from dsc_datalake.sources.nse_calendar_evidence import (
    EXCEPTIONS_REVIEWED_THROUGH,
    EXPIRY_NOTICES,
)
from dsc_datalake.sources.source import Source
from dsc_datalake.storage.local_storage import LocalStorage
from dsc_datalake.storage.storage import Storage

Keys = str | dict[str, str] | Iterable[str | dict[str, str]] | None


class DataLake:
    """Ask for data and get it from storage, fetching only what's missing."""

    def __init__(
        self,
        root: str | Path | None = None,
        *,
        settings: Settings | None = None,
        storage: Storage | None = None,
        clock: Callable[[], datetime] | None = None,
        add_built_in_datasets: bool = True,
    ):
        """
        Args:
            root: Folder to store data in. Defaults to DSC_DATALAKE_ROOT, or ~/lake-data.
            settings: Other settings. Defaults to reading DSC_DATALAKE_* environment variables.
            storage: Where to store files. Defaults to LocalStorage in `root`.
            clock: Returns the current time. Only tests need to change this.
            add_built_in_datasets: Add the Indian stock datasets that come with the lake.
        """
        settings = settings or Settings.from_environment()
        if root is not None:
            settings = replace(settings, root=Path(root).expanduser())
        self.settings = settings
        self.storage = storage or LocalStorage(
            settings.root, lock_timeout_seconds=settings.lock_timeout_seconds
        )
        self._clock = clock or _utc_now
        self._cache = Cache(self.storage, settings, self._clock, self._session_close)
        self._datasets: dict[str, tuple[Dataset, Source]] = {}
        self._warned: set[tuple] = set()
        self._warned_lock = threading.Lock()
        if add_built_in_datasets:
            add_built_ins(self)

    def __repr__(self) -> str:
        return f"DataLake({self.storage!r})"

    # ----- Datasets -----

    def add_dataset(self, dataset: Dataset, source: Source) -> None:
        """Make a dataset available, filled by `source`.

        Logs `governance_unverified` once per process when the onboarding registry does not
        show a resolved owner, permitted use (license and rights evidence) and Ready status.
        """
        if not NAME_PATTERN.match(source.name or ""):
            raise ValueError(
                f"Source name {source.name!r} must use only lowercase letters, digits and _"
            )
        if dataset.name in self._datasets:
            raise ValueError(f"A dataset called {dataset.name!r} has already been added")
        self._datasets[dataset.name] = (dataset, source)
        _warn_unverified_governance(dataset.name)

    def list_datasets(self) -> pd.DataFrame:
        """A table of every dataset this lake knows, with its source and how it is cached."""
        rows = [
            {
                "dataset": dataset.name,
                "source": source.name,
                "cache_mode": dataset.cache_mode.value,
                "key_columns": dataset.key_columns,
                "fetched_with": dataset.fetched_with,
                "description": dataset.description,
            }
            for dataset, source in self._datasets.values()
        ]
        columns = ["dataset", "source", "cache_mode", "key_columns", "fetched_with", "description"]
        return pd.DataFrame(rows, columns=columns)

    # ----- Getting data -----

    def get(
        self,
        dataset: str,
        keys: Keys = None,
        start: str | date | None = None,
        end: str | date | None = None,
        *,
        cache: str = "normal",
        on_error: str = "raise",
        snapshot_id: str | None = None,
        as_of: str | datetime | None = None,
        **options: Any,
    ) -> pd.DataFrame:
        """Return rows of `dataset`, fetching and storing whatever isn't stored yet.

        Args:
            dataset: The dataset's name, e.g. "stock_daily_prices".
            keys: What to get, e.g. ["RELIANCE", "TCS"]. Leave out for datasets without keys.
            start, end: First and last day wanted, both included (DATE_RANGE datasets only).
            cache: "normal" uses what's stored and fetches what's missing. "refresh" always
                fetches again. "offline" never fetches and raises CacheMissError instead.
            on_error: "raise" raises FetchFailedError if any key fails. "skip" returns the
                keys that worked and logs the ones that didn't.
            snapshot_id: Pin currently retained group revisions; never fetches missing history.
            as_of: Select the retained version recorded by an aware timestamp. Mutually
                exclusive with snapshot_id. Only current and previous versions are readable.
            **options: Extra options for the dataset's after-read step, e.g. adjust="total_return".

        Returns:
            A DataFrame with the dataset's columns plus `fetched_at`, sorted by the unique columns.
            Days are pandas timestamps at midnight, without a time zone.
        """
        found, source = self._find(dataset)
        if options and found.after_read is None:
            raise TypeError(f"{found.name} doesn't take extra options: {sorted(options)}")
        group = self._group(found, source)
        made_keys = self._make_keys(found, keys)
        if snapshot_id is not None and as_of is not None:
            raise ValueError("Use snapshot_id or as_of, not both")
        if snapshot_id is not None or as_of is not None:
            if cache not in ("normal", "offline"):
                raise ValueError("Historical reads never refresh or fetch")
            frame = self._cache.historical(
                found,
                source,
                made_keys,
                start,
                end,
                snapshot_id=snapshot_id,
                as_of=as_of,
                on_error=on_error,
            )
        else:
            frame = self._cache.get(
                group, source, made_keys, start, end, cache=cache, on_error=on_error
            )
        selection = frame.attrs.pop("_dsc_selection", [])
        if found.after_read is not None:

            def read_related(name, *, keys, start, end):
                related, related_source = self._find(name)
                return self._cache.read_selection(
                    related,
                    related_source,
                    self._make_keys(related, keys),
                    start,
                    end,
                    selection,
                    on_error=on_error,
                )

            frame = found.after_read(
                frame,
                ReadRequest(lake=self, cache=cache, options=options, read_related=read_related),
            )
        frame.attrs.pop("_dsc_selection", None)
        return frame

    def get_stock_prices(
        self,
        symbols: Keys,
        start: str | date,
        end: str | date,
        *,
        adjust: str = "none",
        cache: str = "normal",
        on_error: str = "raise",
        snapshot_id: str | None = None,
        as_of: str | datetime | None = None,
    ) -> pd.DataFrame:
        """Daily prices for Indian stocks: a shortcut for `get("stock_daily_prices", ...)`.

        Args:
            symbols: e.g. ["RELIANCE", "TCS", "BSE:INFY"]. Without an exchange, NSE is used.
            start, end: First and last day wanted, both included.
            adjust: "none" gives Yahoo's prices, which already include splits and bonus issues.
                "total_return" also adjusts for dividends.
            cache, on_error: As for `get`.
        """
        return self.get(
            STOCK_DAILY_PRICES,
            keys=symbols,
            start=start,
            end=end,
            cache=cache,
            on_error=on_error,
            adjust=adjust,
            snapshot_id=snapshot_id,
            as_of=as_of,
        )

    def get_security_master(
        self,
        on: str | date | None = None,
        *,
        cache: str = "normal",
        snapshot_id: str | None = None,
        as_of: str | datetime | None = None,
    ) -> pd.DataFrame:
        """Equity identity evidence for one observation date; defaults to today in India.

        A missing historical day fails rather than substituting today's security list.
        No age refresh or daily job is used. Missing current-day evidence fetches on demand.
        """
        dataset, _ = self._find(SECURITY_MASTER)
        day = to_date(on) if on is not None else self._clock().astimezone(dataset.timezone).date()
        return self.get(
            SECURITY_MASTER, start=day, end=day, cache=cache, snapshot_id=snapshot_id, as_of=as_of
        )

    def resolve_security(
        self,
        identifier: str,
        on: str | date,
        *,
        exchange: str = "NSE",
        series: str | None = None,
        cache: str = "normal",
        snapshot_id: str | None = None,
        as_of: str | datetime | None = None,
    ) -> SecurityIdentity:
        """Resolve dated symbol/ISIN evidence, refusing missing or ambiguous identities.

        This is separate from the legacy Yahoo symbol cleaner and does not change price keys.
        Historical knowledge selection uses the same retained snapshot/as_of rules as get.
        """
        frame = self.get_security_master(on, cache=cache, snapshot_id=snapshot_id, as_of=as_of)
        return resolve_security(
            frame, identifier, on, exchange=exchange, series=series, known_at=as_of
        )

    def get_exchange_calendar(
        self,
        start: str | date,
        end: str | date,
        *,
        segments: str | Iterable[str] = ("CM", "FO"),
        known_at: str | datetime | None = None,
        cache: str = "normal",
        snapshot_id: str | None = None,
        as_of: str | datetime | None = None,
    ) -> pd.DataFrame:
        """NSE session evidence per segment and India date, up to today.

        A normal miss fetches whole calendar years once and reuses them for every instrument.
        `known_at` hides evidence NSE had not yet published at that moment; `as_of` and
        `snapshot_id` select the lake's own retained revisions. Dates after today are not
        returned: future schedules can still change.
        """
        dataset, _ = self._find(EXCHANGE_CALENDAR)
        first, last = to_date(start), to_date(end)
        if first > last:
            raise ValueError("start must not be after end")
        wanted = {segments} if isinstance(segments, str) else set(segments)
        if not wanted <= {"CM", "FO"}:
            raise ValueError("segments must be 'CM' and/or 'FO'")
        fetch_first, fetch_last = first, last
        if snapshot_id is None and as_of is None and cache != "offline":
            today = self._clock().astimezone(dataset.timezone).date()
            fetch_first = date(first.year, 1, 1)
            fetch_last = max(fetch_first, min(date(last.year, 12, 31), today))
        frame = self.get(
            EXCHANGE_CALENDAR,
            start=fetch_first,
            end=fetch_last,
            cache=cache,
            snapshot_id=snapshot_id,
            as_of=as_of,
        )
        days = frame["session_date"]
        frame = frame.loc[
            days.between(pd.Timestamp(first), pd.Timestamp(last)) & frame["segment"].isin(wanted)
        ].reset_index(drop=True)
        self._warn_unverified_calendar(frame)
        return as_known_at(frame, known_at) if known_at is not None else frame

    def next_session(
        self,
        available_at: str | datetime,
        *,
        segment: str = "CM",
        known_at: str | datetime | None = None,
        cache: str = "normal",
    ) -> NextSession:
        """The first NSE session opening strictly after `available_at`, e.g. for earnings.

        Results published Friday 19:00 map to the next session, never Friday's close. Raises
        SessionUnknownError when an unknown day comes first, and ValueError when the answer
        lies after today, which the calendar does not store.
        """
        dataset, _ = self._find(EXCHANGE_CALENDAR)
        moment = pd.Timestamp(available_at)
        if moment.tzinfo is None:
            raise ValueError("available_at must be timezone-aware")
        day = moment.tz_convert(dataset.timezone).date()
        today = self._clock().astimezone(dataset.timezone).date()
        if day > today:
            raise ValueError("available_at is in the future; the calendar stops at today")
        calendar = self.get_exchange_calendar(
            day, min(day + timedelta(days=14), today), segments=segment, cache=cache
        )
        try:
            return next_session(calendar, moment, segment=segment, known_at=known_at)
        except SessionUnknownError:
            if calendar["session_date"].max() >= pd.Timestamp(today):
                if (calendar["trading_status"] != "unknown").all():
                    raise ValueError(
                        "The next session is after today; the calendar stops at today"
                    ) from None
            raise

    def expiry_session(
        self,
        underlying: str,
        scheduled: str | date,
        *,
        known_at: str | datetime | None = None,
        cache: str = "normal",
    ) -> ExpiryAdjustment:
        """Where an NSE FO contract scheduled for `scheduled` actually expires, with evidence.

        Uses circular-confirmed adjustments first, then the previous regular FO session.
        Raises SessionUnknownError when the calendar can't decide, and ValueError for future
        dates, which the calendar never stores.
        """
        dataset, _ = self._find(EXCHANGE_CALENDAR)
        day = to_date(scheduled)
        if day > self._clock().astimezone(dataset.timezone).date():
            raise ValueError("Future expiries can't be checked; the calendar stops at today")
        calendar = self.get_exchange_calendar(
            day - timedelta(days=14), day, segments="FO", cache=cache
        )
        return adjust_expiry(calendar, underlying, day, notices=EXPIRY_NOTICES, known_at=known_at)

    def daily_completeness(
        self,
        symbols: Keys,
        start: str | date,
        end: str | date,
        *,
        segment: str = "CM",
        publication_lag: timedelta = DEFAULT_PUBLICATION_LAG,
        cache: str = "normal",
    ) -> pd.DataFrame:
        """Classify each symbol and date as present, closed, missing, awaiting publication, ...

        Combines stored daily bars with session evidence. "missing" means an open session with
        no bar after the expected publication time; the calendar cannot say whether that is a
        missing report or an instrument suspension. See `daily_completeness` for all statuses.
        """
        names = [symbols] if isinstance(symbols, str | dict) else list(symbols or [])
        cleaned = list(dict.fromkeys(clean_symbol(str(name)) for name in names))
        if not cleaned:
            raise ValueError("daily_completeness needs at least one symbol")
        if any(not name.startswith("NSE:") for name in cleaned):
            raise ValueError("daily_completeness uses the NSE calendar; pass NSE symbols only")
        calendar = self.get_exchange_calendar(start, end, segments=segment, cache=cache)
        bars = self.get_stock_prices(cleaned, start, end, cache=cache)
        return daily_completeness(
            calendar,
            bars,
            cleaned,
            self._clock(),
            segment=segment,
            publication_lag=publication_lag,
        )

    def snapshot(self, dataset: str, keys: Keys = None) -> str:
        """Pin currently stored keys, including their fetched-together partners. Never fetches.

        Each pinned key expires when its group revision leaves the current-plus-previous window.
        """
        found, source = self._find(dataset)
        return self._cache.snapshot(
            self._group(found, source), source, self._make_keys(found, keys)
        )

    def snapshot_info(self, snapshot_id: str) -> dict:
        """Return the immutable pin metadata; data availability follows retention, not pin age."""
        return self._cache.snapshot_info(snapshot_id)

    def history(self, dataset: str, keys: Keys = None) -> pd.DataFrame:
        """List the current and previous committed revision for each key."""
        found, source = self._find(dataset)
        return self._cache.history(found, source, self._make_keys(found, keys))

    def receipts(self, dataset: str, keys: Keys = None) -> list[dict]:
        """List response receipts, including whether original payloads are still retained."""
        found, source = self._find(dataset)
        return self._cache.receipts(found, source, self._make_keys(found, keys))

    def prune(self, dataset: str, keys: Keys = None) -> None:
        """Retry cleanup: keep only current and previous data/payloads. Pins do not extend retention."""
        found, source = self._find(dataset)
        self._cache.prune(found, source, self._make_keys(found, keys))

    def refresh(self, dataset: str, keys: Keys = None) -> None:
        """Fetch everything stored for `keys` again, ignoring what's stored."""
        found, source = self._find(dataset)
        self._cache.refresh(self._group(found, source), source, self._make_keys(found, keys))

    def delete(self, dataset: str, keys: Keys = None) -> None:
        """Remove what's stored for `keys`.

        Datasets fetched together are deleted together, e.g. deleting a stock's prices also
        deletes its corporate actions.
        """
        found, source = self._find(dataset)
        self._cache.delete(self._group(found, source), source, self._make_keys(found, keys))

    def summary(self, dataset: str) -> pd.DataFrame:
        """A table with one row per stored key: which days are stored, how many rows, and when."""
        found, source = self._find(dataset)
        return self._cache.summary(found, source)

    # ----- Helpers -----

    def _warn_once(self, key: tuple, event: str, message: str, **details: Any) -> None:
        with self._warned_lock:
            if key in self._warned:
                return
            self._warned.add(key)
        logger.warning(
            "%s: %s",
            event,
            message,
            extra={"event": event, "dataset": EXCHANGE_CALENDAR, **details},
        )

    def _warn_unverified_calendar(self, frame: pd.DataFrame) -> None:
        """Call out calendar rows that the reviewed evidence cannot vouch for."""
        if frame.empty:
            return
        horizon = pd.Timestamp(EXCEPTIONS_REVIEWED_THROUGH)
        if (frame["session_date"] > horizon).any():
            self._warn_once(
                ("calendar_review_stale",),
                "calendar_review_stale",
                f"dates after {horizon.date()} have not had their circulars reviewed; new "
                "special sessions, hour changes or short-notice holidays may be missing until "
                "the calendar owner re-audits (docs/catalogue.md#ownership-and-permitted-use)",
                reviewed_through=str(horizon.date()),
            )
        unknown = frame.loc[frame["trading_status"] == "unknown", "session_date"]
        for year, days in unknown.groupby(unknown.dt.year):
            self._warn_once(
                ("calendar_unverified", year),
                "calendar_unverified",
                f"{len(days)} {year} session rows are unknown (no reviewed evidence); "
                "they are not treated as closed",
                year=int(year),
                rows=len(days),
            )
        changed = frame.loc[
            (frame["status_basis"] == "conflicting_evidence")
            | (
                frame["exceptions_reviewed"]
                & (frame["trading_status"] == "closed")
                & frame["status_available_at"].isna()
            )
        ]
        for _, row in changed.iterrows():
            day = row["session_date"].date()
            self._warn_once(
                ("calendar_unreviewed_change", day, row["segment"]),
                "calendar_unreviewed_change",
                f"NSE's holiday list for {row['segment']} {day} differs from the reviewed "
                "circular evidence; the calendar owner must review and update "
                "nse_calendar_evidence",
                day=str(day),
                segment=row["segment"],
            )

    def _session_close(self, segment: str, day: date, cache: str) -> datetime | None:
        """Close time of an open session from stored or on-demand calendar evidence.

        Returns None (keep the fixed cutoff) when there is no calendar, the day is closed or
        unknown, hours are unreviewed-missing, or the calendar can't be read. An offline price
        read never triggers a calendar download.
        """
        if EXCHANGE_CALENDAR not in self._datasets:
            return None
        policy = "offline" if cache == "offline" else "normal"
        try:
            rows = self.get_exchange_calendar(day, day, segments=segment, cache=policy)
        except (FetchFailedError, CacheMissError) as error:
            logger.warning(
                "calendar_unavailable: %s %s: %s; using the fixed daily cutoff",
                segment,
                day,
                error,
                extra={"event": "calendar_unavailable", "dataset": EXCHANGE_CALENDAR},
            )
            return None
        if rows.empty or rows["trading_status"].iloc[0] != "open":
            return None
        close = rows["close_utc"].iloc[0]
        return None if pd.isna(close) else close.to_pydatetime()

    def _find(self, name: str) -> tuple[Dataset, Source]:
        try:
            return self._datasets[name]
        except KeyError:
            known = ", ".join(sorted(self._datasets)) or "none"
            raise KeyError(f"No dataset called {name!r}. Known datasets: {known}") from None

    def _group(self, dataset: Dataset, source: Source) -> list[Dataset]:
        """The dataset, followed by the datasets that are fetched together with it."""
        group = [dataset]
        for name in dataset.fetched_with:
            partner, partner_source = self._find(name)
            if partner_source is not source:
                raise ValueError(
                    f"{dataset.name} and {name} are fetched together, so they must use the same source"
                )
            if (
                partner.key_columns != dataset.key_columns
                or partner.keep_one_continuous_range != dataset.keep_one_continuous_range
            ):
                raise ValueError(
                    f"{dataset.name} and {name} are fetched together, so they need the same "
                    "key_columns and keep_one_continuous_range"
                )
            if set([partner.name, *partner.fetched_with]) != set(
                [dataset.name, *dataset.fetched_with]
            ):
                raise ValueError("Fetched-together datasets must declare the same complete group")
            if partner.cache_mode != dataset.cache_mode:
                raise ValueError("Fetched-together datasets must use the same cache mode")
            group.append(partner)
        return group

    @staticmethod
    def _make_keys(dataset: Dataset, keys: Keys) -> list[dict[str, str]]:
        """Turn the keys the user passed into standard keys, without duplicates."""
        if not dataset.key_columns:
            if keys not in (None, [], ()):
                raise ValueError(f"{dataset.name} is stored as a single item and doesn't take keys")
            return [{}]
        if keys is None:
            raise ValueError(f"{dataset.name} needs keys ({', '.join(dataset.key_columns)})")
        if isinstance(keys, str | dict):
            keys = [keys]
        made: list[dict[str, str]] = []
        for value in keys:
            key = dataset.make_key(value)
            if key not in made:
                made.append(key)
        if not made:
            raise ValueError(f"{dataset.name} needs at least one key")
        return made


def to_wide(
    frame: pd.DataFrame, column: str, *, key_column: str = "symbol", date_column: str = "date"
) -> pd.DataFrame:
    """One row per day and one column per key, e.g. closing prices with one column per stock."""
    return frame.pivot(index=date_column, columns=key_column, values=column).sort_index()


def _utc_now() -> datetime:
    return datetime.now(UTC)


_GOVERNANCE_WARNED: set[str] = set()
_GOVERNANCE_LOCK = threading.Lock()


def _warn_unverified_governance(name: str) -> None:
    with _GOVERNANCE_LOCK:
        if name in _GOVERNANCE_WARNED:
            return
        _GOVERNANCE_WARNED.add(name)
    try:
        missing = unresolved_governance(load_registry().get(name))
    except ValueError as error:
        missing = [f"registry unreadable: {error}"]
    if missing:
        logger.warning(
            "governance_unverified: %s: ownership and permitted use are not verified (%s); "
            "see docs/catalogue.md#ownership-and-permitted-use",
            name,
            ", ".join(missing),
            extra={"event": "governance_unverified", "dataset": name, "missing": missing},
        )
