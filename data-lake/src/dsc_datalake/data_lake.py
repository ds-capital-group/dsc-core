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
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pandas as pd

from dsc_datalake.cache import Cache, CacheMissError, FetchFailedError, logger
from dsc_datalake.checks import DataCheckError
from dsc_datalake.dataset import NAME_PATTERN, Dataset, ReadRequest, key_label
from dsc_datalake.datasets import STOCK_DAILY_PRICES
from dsc_datalake.datasets import add_built_in_datasets as add_built_ins
from dsc_datalake.datasets.adjustment_factors import (
    adjust_prices,
    event_factors,
    reference_prices,
)
from dsc_datalake.datasets.corporate_actions import (
    CAPITAL_EVENTS,
    CORPORATE_ACTION_NOTICES,
    CORPORATE_ACTION_OBSERVATION_LOG,
    CORPORATE_ACTION_OBSERVATIONS,
    CorporateActionLedger,
    ReviewedTerms,
    build_ledger,
    empty_ledger,
)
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
from dsc_datalake.datasets.nse_bhavcopy import NSE_CM_BHAVCOPY
from dsc_datalake.datasets.nse_equity_prices import (
    ARCHIVE_MISSING_OPEN,
    ARCHIVE_MISSING_UNKNOWN,
    CALENDAR_FIRST_YEAR,
    CLOSED,
    DEFAULT_EQUITY_SERIES,
    FAILED_STATUSES,
    FETCH_FAILED,
    FUTURE,
    HISTORY_UNAVAILABLE,
    IDENTITY_MODES,
    INVALID_FILE,
    NOT_IN_SNAPSHOT,
    NOT_STORED,
    NOT_YET_AVAILABLE,
    NSE_EQUITY_PRICES,
    SESSION_COLUMNS,
    STORED_EMPTY,
    UNKNOWN_NOT_PROBED,
    UNKNOWN_NOT_STORED,
    UNRESOLVED_STATUSES,
    VALID,
    NseEquityCoverage,
    build_bars,
    build_coverage,
    check_identity,
    describe_failures,
    match_session,
    normalize_identifiers,
    normalize_series,
)
from dsc_datalake.datasets.security_master import (
    SECURITY_MASTER,
    SecurityIdentity,
    UnknownIdentityError,
    resolve_security,
)
from dsc_datalake.date_ranges import to_date
from dsc_datalake.registry import load_registry, unresolved_governance
from dsc_datalake.revisions import HistoryUnavailableError
from dsc_datalake.settings import Settings
from dsc_datalake.sources.nse_bhavcopy import (
    INDIA,
    PUBLICATION_LAG,
    PUBLISHED_AFTER,
    ArchiveMissingError,
    InvalidArchiveError,
    SessionNotFinalError,
)
from dsc_datalake.sources.nse_calendar_evidence import (
    EXCEPTIONS_REVIEWED_THROUGH,
    EXPIRY_NOTICES,
)
from dsc_datalake.sources.source import Source, SourceError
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

    # ----- Corporate actions and adjustment factors -----

    def get_corporate_action_ledger(
        self,
        symbols: Keys,
        start: str | date | None = None,
        end: str | date | None = None,
        *,
        known_at: str | datetime | None = None,
        include_history: bool = False,
        cache: str = "normal",
        on_error: str = "raise",
        snapshot_id: str | None = None,
        as_of: str | datetime | None = None,
    ) -> CorporateActionLedger:
        """NSE corporate actions and entitlements whose ex-date falls in [start, end].

        The query axis is the ex-date (else record date, else book-closure start); leave out
        start/end for a symbol's whole history. NSE is observed at most once per India day per
        symbol, and only when the window reaches the latest stored observation's day: an old
        window is answered from what's stored. `cache="refresh"` re-observes today to pick up
        corrections deliberately. `known_at` hides what wasn't available yet; `as_of` and
        `snapshot_id` pick the lake's own retained revisions. Never fetches for those.
        """
        observations, source = self._find(CORPORATE_ACTION_OBSERVATIONS)
        group = self._group(observations, source)
        keys = self._make_keys(observations, symbols)
        first = to_date(start) if start is not None else None
        last = to_date(end) if end is not None else None
        if first is not None and last is not None and first > last:
            raise ValueError("start must not be after end")
        historical = snapshot_id is not None or as_of is not None
        if historical and cache not in ("normal", "offline"):
            raise ValueError("Historical reads never refresh or fetch")
        if cache not in ("normal", "refresh", "offline"):
            raise ValueError("cache must be 'normal', 'refresh' or 'offline'")
        failed: set[str] = set()
        if not historical and cache != "offline":
            today = self._clock().astimezone(observations.timezone).date()
            needed = []
            for key in keys:
                # The log has a row for every observation, including those that found nothing.
                log = self._cache.read_stored(group, source, key)[CORPORATE_ACTION_OBSERVATION_LOG]
                latest = None if log.empty else log["observation_date"].max().date()
                if (
                    cache == "refresh"
                    or latest is None
                    or (latest < today and (last is None or last >= latest))
                ):
                    needed.append(key)
            if needed:
                try:
                    self.get(
                        CORPORATE_ACTION_OBSERVATIONS,
                        keys=needed,
                        start=today,
                        end=today,
                        cache="refresh" if cache == "refresh" else "normal",
                    )
                except FetchFailedError as error:
                    if on_error == "raise":
                        raise
                    failed = set(error.failures)
        frames, notices, logs = [], [], []
        for key in keys:
            if key_label(key) in failed:
                continue
            stored = self._cache.read_stored(
                group, source, key, snapshot_id=snapshot_id, as_of=as_of
            )
            if stored[CORPORATE_ACTION_OBSERVATION_LOG].empty and cache == "offline":
                if on_error == "raise":
                    raise CacheMissError(
                        f"No corporate-action observation stored for {key_label(key)}"
                    )
                continue
            frames.append(stored[CORPORATE_ACTION_OBSERVATIONS])
            notices.append(stored[CORPORATE_ACTION_NOTICES])
            logs.append(stored[CORPORATE_ACTION_OBSERVATION_LOG])
        frames = [f for f in frames if not f.empty]
        if not frames:
            return empty_ledger()
        notice_frames = [f for f in notices if not f.empty]
        log_frames = [f for f in logs if not f.empty]
        ledger = build_ledger(
            pd.concat(frames, ignore_index=True),
            pd.concat(notice_frames, ignore_index=True) if notice_frames else notices[0],
            pd.concat(log_frames, ignore_index=True) if log_frames else None,
            known_at=known_at,
            include_history=include_history,
        )
        actions = ledger.actions
        when = (
            actions["ex_date"].fillna(actions["record_date"]).fillna(actions["book_closure_start"])
        )
        keep = pd.Series(True, index=actions.index)
        if first is not None:
            keep &= when >= pd.Timestamp(first)
        if last is not None:
            keep &= when <= pd.Timestamp(last)
        actions = actions[keep].reset_index(drop=True)
        rows = ledger.entitlements
        rows = rows[
            rows.set_index(["action_id", "revision"]).index.isin(
                actions.set_index(["action_id", "revision"]).index
            )
        ].reset_index(drop=True)
        return CorporateActionLedger(actions, rows)

    def get_bhavcopy(
        self,
        session: str | date,
        *,
        cache: str = "normal",
        snapshot_id: str | None = None,
        as_of: str | datetime | None = None,
    ) -> pd.DataFrame:
        """NSE's raw CM bhavcopy for one session, fetched once and shared by every instrument.

        Empty for a session the calendar shows closed. Prices are never adjusted.
        """
        return self.get(
            NSE_CM_BHAVCOPY,
            keys=to_date(session).isoformat(),
            cache=cache,
            snapshot_id=snapshot_id,
            as_of=as_of,
        )

    # ----- Official NSE daily equity prices -----

    def get_nse_equity_prices(
        self,
        identifiers: str | Iterable[str],
        start: str | date,
        end: str | date,
        *,
        by: str = "symbol",
        series: str | Iterable[str] = DEFAULT_EQUITY_SERIES,
        identity: str = "strict",
        probe_unknown_weekends: bool = False,
        cache: str = "normal",
        on_error: str = "raise",
        snapshot_id: str | None = None,
        as_of: str | datetime | None = None,
    ) -> pd.DataFrame:
        """Official, unadjusted NSE daily equity bars for [start, end], both included.

        Built from the shared `nse_cm_bhavcopy` session files: each missing session is fetched
        once and reused for every instrument, query and process. Days the CM calendar shows
        closed are not fetched. `by` is "symbol" (the ticker as published each day), "isin" or
        "instrument_id" (follow one ISIN through renames). `series` defaults to EQ, BE and BZ,
        and rows whose ISIN isn't an equity share (ETFs, debt, preference shares...) are left
        out. Failed sessions raise (or are skipped with on_error="skip"); calendar-unknown days
        without a file are logged as `session_coverage_unresolved`. See
        `nse_equity_coverage` for the full picture and `docs/usage.md` for the columns.
        """
        if on_error not in ("raise", "skip"):
            raise ValueError("on_error must be 'raise' or 'skip'")
        if identity not in IDENTITY_MODES:
            raise ValueError(f"identity must be one of {IDENTITY_MODES}, not {identity!r}")
        run = self._nse_equity_run(
            identifiers,
            start,
            end,
            by=by,
            series=series,
            probe_unknown_weekends=probe_unknown_weekends,
            cache=cache,
            snapshot_id=snapshot_id,
            as_of=as_of,
        )
        sessions = run["sessions"]
        failed = sessions[sessions["file_status"].isin(FAILED_STATUSES)]
        if not failed.empty:
            if on_error == "raise":
                raise _session_failure(failed, run["errors"])
            for day, reason in describe_failures(failed).items():
                logger.warning(
                    "skipped: %s %s: %s",
                    NSE_CM_BHAVCOPY,
                    day,
                    reason,
                    extra={"event": "skipped", "dataset": NSE_CM_BHAVCOPY, "key": day},
                )
        unresolved = sessions[sessions["file_status"].isin(UNRESOLVED_STATUSES)]
        if not unresolved.empty:
            counts = unresolved["file_status"].value_counts().to_dict()
            logger.warning(
                "session_coverage_unresolved: %s day(s) have no file and no proof of closure "
                "(%s); they are not filled. See nse_equity_coverage",
                len(unresolved),
                ", ".join(f"{k}={v}" for k, v in sorted(counts.items())),
                extra={
                    "event": "session_coverage_unresolved",
                    "dataset": NSE_CM_BHAVCOPY,
                    "days": [str(d.date()) for d in unresolved["date"]],
                },
            )
        presence = run["presence"]
        no_isin = presence[presence["instrument_status"] == "isin_not_in_file"]
        if not no_isin.empty:
            message = (
                f"{no_isin['date'].nunique()} session file(s) have no ISIN column (NSE files "
                f"before 22-Jun-2011), so by={run['by']!r} can't find {sorted(set(no_isin['query']))} "
                "there; query by='symbol' with identity='unresolved' for those dates"
            )
            if identity == "strict":
                raise UnknownIdentityError(message)
            logger.warning(
                "session_coverage_unresolved: %s",
                message,
                extra={"event": "session_coverage_unresolved", "dataset": NSE_CM_BHAVCOPY},
            )
        if identity == "strict":
            check_identity(run["bars"], run["by"])
        return run["bars"]

    def nse_equity_coverage(
        self,
        identifiers: str | Iterable[str],
        start: str | date,
        end: str | date,
        *,
        by: str = "symbol",
        series: str | Iterable[str] = DEFAULT_EQUITY_SERIES,
        probe_unknown_weekends: bool = False,
        cache: str = "normal",
        snapshot_id: str | None = None,
        as_of: str | datetime | None = None,
    ) -> NseEquityCoverage:
        """What `get_nse_equity_prices` would find, without raising for failed sessions.

        Same fetching rules as the price call (cache="offline" never fetches). Reports every
        day's calendar status and file outcome, each instrument's presence per valid file,
        identity status and first/last observed dates. Observed dates are not listing dates.
        """
        run = self._nse_equity_run(
            identifiers,
            start,
            end,
            by=by,
            series=series,
            probe_unknown_weekends=probe_unknown_weekends,
            cache=cache,
            snapshot_id=snapshot_id,
            as_of=as_of,
            strict_calendar=False,
        )
        return build_coverage(
            run["queries"],
            run["sessions"],
            run["presence"],
            run["bars"],
            by=run["by"],
            series=run["series"],
            limitations=run["notes"],
        )

    def snapshot_nse_equity_prices(self, start: str | date, end: str | date) -> str:
        """Pin every stored session file in [start, end] together with the CM calendar.

        Never fetches: run the price query first. Raises CacheMissError when no session file
        in the range is stored. Read the pin with `get_nse_equity_prices(..., snapshot_id=pin)`
        for any identifiers within the range. Each part follows normal two-version retention,
        so a pin expires when a pinned session file or the calendar is replaced twice.
        """
        first, last = to_date(start), to_date(end)
        if first > last:
            raise ValueError("start must not be after end")
        dataset, source = self._find(NSE_CM_BHAVCOPY)
        stored = self._cache.summary(dataset, source)
        sessions = sorted(
            key
            for key, current in zip(stored["key"], stored["is_current"], strict=True)
            if bool(current) and first <= date.fromisoformat(key) <= last
        )
        if not sessions:
            raise CacheMissError(
                f"No NSE session file is stored for {first} to {last}; run "
                "get_nse_equity_prices for the range first"
            )
        files = self._cache.snapshot([dataset], source, [{"session": s} for s in sessions])
        calendar = None
        if EXCHANGE_CALENDAR in self._datasets:
            try:
                calendar = self.snapshot(EXCHANGE_CALENDAR)
            except CacheMissError:
                calendar = None
        return self._cache.bundle_snapshot(
            NSE_EQUITY_PRICES,
            {NSE_CM_BHAVCOPY: files, EXCHANGE_CALENDAR: calendar},
            start=first.isoformat(),
            end=last.isoformat(),
            sessions=sessions,
        )

    def _nse_equity_run(
        self,
        identifiers,
        start,
        end,
        *,
        by,
        series,
        probe_unknown_weekends,
        cache,
        snapshot_id,
        as_of,
        strict_calendar=True,
    ) -> dict:
        """Plan every day, read or fetch its session file, and match the identifiers.

        A weekday the calendar doesn't show closed is *required*: offline or historical reads
        that lack its file fail. A 404 for it is a failure when the calendar shows it open or
        couldn't be read, and unresolved only when the calendar says unknown (or, before 2011,
        has nothing). Weekends without calendar proof stay unresolved.
        """
        queries = normalize_identifiers(identifiers, by)
        selected = normalize_series(series)
        first, last = to_date(start), to_date(end)
        if first > last:
            raise ValueError("start must not be after end")
        if cache not in ("normal", "refresh", "offline"):
            raise ValueError("cache must be 'normal', 'refresh' or 'offline'")
        if snapshot_id is not None and as_of is not None:
            raise ValueError("Use snapshot_id or as_of, not both")
        if (snapshot_id is not None or as_of is not None) and cache == "refresh":
            raise ValueError("Historical reads never refresh or fetch")
        dataset, source = self._find(NSE_CM_BHAVCOPY)
        pin = None
        mode = cache
        if snapshot_id is not None:
            pin = self._cache.snapshot_info(snapshot_id)
            if pin.get("kind") != NSE_EQUITY_PRICES:
                raise ValueError("Use a pin from snapshot_nse_equity_prices")
            if first < date.fromisoformat(pin["start"]) or last > date.fromisoformat(pin["end"]):
                raise ValueError(
                    f"The pin covers {pin['start']} to {pin['end']}; {first} to {last} is outside"
                )
            mode = "snapshot"
        elif as_of is not None:
            mode = "as_of"
        now = self._clock()
        historical = mode in ("snapshot", "as_of")
        # Like other historical reads, pinned/as_of reads don't clip to today: a day without
        # retained coverage fails instead of being reported as "future".
        today = date.max if historical else now.astimezone(dataset.timezone).date()
        calendar, notes, unavailable = self._cm_calendar(
            first, min(last, today), mode=mode, pin=pin, as_of=as_of, strict=strict_calendar
        )
        pinned = set(pin["sessions"]) if pin else set()

        def plan(day: date) -> dict:
            row = calendar.get(day)
            if row is not None:
                status = row["trading_status"]
            elif day.year < CALENDAR_FIRST_YEAR:
                status = "no_nse_calendar"
            elif day.year in unavailable or EXCHANGE_CALENDAR not in self._datasets:
                status = "calendar_unavailable"
            else:
                status = "unknown"
            record = {
                "date": pd.Timestamp(day),
                "calendar_status": status,
                "session_type": row["session_type"] if row is not None else None,
                "session_open_utc": row["open_utc"] if row is not None else pd.NaT,
                "session_close_utc": row["close_utc"] if row is not None else pd.NaT,
                "file_status": None,
                "detail": None,
            }
            if day > today:
                record["file_status"] = FUTURE
            elif status == "closed":
                record["file_status"] = CLOSED
            elif day == today and not _session_final(now, status, record["session_close_utc"]):
                record["file_status"] = NOT_YET_AVAILABLE
                record["detail"] = "today's file is final only after 18:30 and close + 3 hours"
            return record

        def read(record: dict) -> tuple[dict, pd.DataFrame | None, Exception | None]:
            day = record["date"].date()
            key = {"session": day.isoformat()}
            status = record["calendar_status"]
            weekday = day.weekday() < 5
            known_open = status == "open"
            expected = known_open or (status == "calendar_unavailable" and weekday)
            required = known_open or weekday
            try:
                if mode == "snapshot":
                    if day.isoformat() not in pinned:
                        record["file_status"] = NOT_IN_SNAPSHOT if required else UNKNOWN_NOT_STORED
                        return record, None, None
                    frame = self._cache.historical(
                        dataset,
                        source,
                        [key],
                        None,
                        None,
                        snapshot_id=pin["components"][NSE_CM_BHAVCOPY],
                    )
                elif mode == "as_of":
                    frame = self._cache.historical(dataset, source, [key], None, None, as_of=as_of)
                else:
                    policy = mode
                    if mode != "offline" and not required and not probe_unknown_weekends:
                        policy = "offline"
                    try:
                        frame = self._cache.get(
                            [dataset], source, [key], None, None, cache=policy, on_error="raise"
                        )
                    except CacheMissError:
                        if policy == "offline" and mode != "offline":
                            record["file_status"] = UNKNOWN_NOT_PROBED
                            record["detail"] = "calendar-unknown weekend; probe_unknown_weekends"
                            return record, None, None
                        raise
            except FetchFailedError as failure:
                error = next(iter(failure.failures.values()))
                record["file_status"] = _failure_status(error, expected)
                record["detail"] = str(error)
                return record, None, error
            except CacheMissError as error:
                record["file_status"] = NOT_STORED if required else UNKNOWN_NOT_STORED
                record["detail"] = "not stored; cache='offline' never fetches"
                return record, None, error
            except HistoryUnavailableError as error:
                # A key with any stored history had, or may have had, a file the read can't
                # reproduce; only a never-stored unknown weekend is merely unresolved.
                kept = mode == "snapshot" or self._cache.has_history(dataset, source, key)
                if required or kept:
                    record["file_status"] = HISTORY_UNAVAILABLE
                else:
                    record["file_status"] = UNKNOWN_NOT_STORED
                record["detail"] = str(error)
                return record, None, error
            parts = frame.attrs.pop("_dsc_selection", [])
            revision_id, published_at = self._cache.selection_revision(parts[0])
            record["revision_id"] = revision_id
            record["available_at"] = pd.Timestamp(published_at) if published_at else pd.NaT
            if frame.empty:
                record["file_status"] = STORED_EMPTY
                record["detail"] = "stored empty when the calendar showed the day closed"
                return record, None, None
            first_row = frame.iloc[0]
            record.update(
                file_status=VALID,
                file_format=first_row["file_format"],
                rows_in_file=len(frame),
                evidence_url=first_row["evidence_url"],
                evidence_sha256=first_row["evidence_sha256"],
                fetched_at=first_row["fetched_at"],
            )
            return record, frame, None

        days = [first + timedelta(days=n) for n in range((last - first).days + 1)]
        planned = [plan(day) for day in days]
        todo = [record for record in planned if record["file_status"] is None]
        workers = max(1, min(self.settings.max_parallel_fetches, len(todo) or 1))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(read, todo))
        errors: dict[str, Exception] = {}
        matched, presence = [], []
        for record, frame, error in results:
            if error is not None and record["file_status"] in FAILED_STATUSES:
                errors[str(record["date"].date())] = error
            if frame is None:
                continue
            rows, found = match_session(frame, queries, by, selected)
            matched.append(rows)
            presence += [dict(p, date=record["date"]) for p in found]
        sessions = pd.DataFrame(planned).reindex(columns=SESSION_COLUMNS)
        sessions["rows_in_file"] = sessions["rows_in_file"].astype("Int64")
        presence_frame = pd.DataFrame(
            presence,
            columns=["query", "date", "instrument_status", "symbols", "series", "isins", "bars"],
        )
        bars = build_bars(matched, sessions, presence_frame, by=by)
        return {
            "queries": queries,
            "by": by,
            "series": selected,
            "sessions": sessions,
            "presence": presence_frame,
            "bars": bars,
            "errors": errors,
            "notes": notes,
        }

    def _cm_calendar(self, first: date, last: date, *, mode, pin, as_of, strict=True):
        """CM calendar rows by date for the range, read year by year under the same mode.

        Returns (rows, notes, unavailable years). A missing or failed year adds a note; its
        weekdays are then treated as expected sessions. An expired pinned or as_of calendar
        raises HistoryUnavailableError (never replaced by today's) unless `strict=False`, which
        the coverage report uses to report it instead.
        """
        rows: dict[date, dict] = {}
        notes: list[str] = []
        unavailable: set[int] = set()
        if last < first:
            return rows, notes, unavailable
        if EXCHANGE_CALENDAR not in self._datasets:
            notes.append("No exchange calendar in this lake: every day is calendar-unavailable.")
            return rows, notes, unavailable
        for year in range(first.year, last.year + 1):
            a, b = max(first, date(year, 1, 1)), min(last, date(year, 12, 31))
            if year < CALENDAR_FIRST_YEAR:
                notes.append(f"{year}: NSE publishes no holiday master; days are calendar-unknown.")
                continue
            try:
                if mode == "snapshot":
                    calendar_pin = pin["components"].get(EXCHANGE_CALENDAR)
                    if calendar_pin is None:
                        notes.append(f"{year}: the calendar was not stored when pinned.")
                        unavailable.add(year)
                        continue
                    frame = self.get_exchange_calendar(
                        a, b, segments="CM", snapshot_id=calendar_pin
                    )
                elif mode == "as_of":
                    frame = self.get_exchange_calendar(a, b, segments="CM", as_of=as_of)
                else:
                    policy = "offline" if mode == "offline" else "normal"
                    frame = self.get_exchange_calendar(a, b, segments="CM", cache=policy)
            except (FetchFailedError, CacheMissError, HistoryUnavailableError) as error:
                if isinstance(error, HistoryUnavailableError) and strict:
                    raise
                notes.append(f"{year}: CM calendar unavailable ({type(error).__name__}).")
                unavailable.add(year)
                continue
            for record in frame.to_dict("records"):
                rows[record["session_date"].date()] = record
        return rows, notes, unavailable

    def get_adjustment_factors(
        self,
        symbols: Keys,
        start: str | date | None = None,
        end: str | date | None = None,
        *,
        convention: str = "total_return",
        known_at: str | datetime | None = None,
        reviewed_terms: Iterable[ReviewedTerms] = (),
        extraordinary_threshold: float | None = None,
        verify_identity: bool = False,
        cache: str = "normal",
        on_error: str = "raise",
        snapshot_id: str | None = None,
        as_of: str | datetime | None = None,
    ) -> pd.DataFrame:
        """Per-event price and volume factors for NSE symbols under one convention.

        Cash dividends (and reviewed rights) take their raw reference close from the ex-date
        bhavcopy, fetched on demand once per session. `verify_identity=True` also fetches the
        ex-date files for share events, so each factor carries the ISIN NSE reported that day.
        See `adjustment_factors.event_factors` for the columns and statuses.
        """
        reviewed = list(reviewed_terms)
        ledger = self.get_corporate_action_ledger(
            symbols,
            start,
            end,
            known_at=known_at,
            cache=cache,
            on_error=on_error,
            snapshot_id=snapshot_id,
            as_of=as_of,
        )
        rows = ledger.entitlements
        dataset, _ = self._find(NSE_CM_BHAVCOPY)
        today = self._clock().astimezone(dataset.timezone).date()
        needs = rows["record_status"].eq("active") & rows["ex_date"].notna()
        if not verify_identity:
            cash = rows["entitlement_type"].eq("cash_dividend") & rows["status"].eq("supported")
            if convention == "special_dividend_adjusted":
                cash &= rows["dividend_kind"].eq("special") | (extraordinary_threshold is not None)
            elif convention == "split_adjusted":
                cash &= False
            capital = rows["entitlement_type"].isin(CAPITAL_EVENTS)
            needs &= cash | capital
        sessions = sorted(
            {
                pd.Timestamp(d).date()
                for d in rows.loc[needs, "ex_date"]
                if pd.Timestamp(d).date() <= today
            }
        )
        policy = "offline" if snapshot_id is not None else cache
        if policy == "refresh":
            policy = "normal"
        files: dict[str, pd.DataFrame | Exception] = {}
        for session in sessions:
            try:
                files[session.isoformat()] = self.get_bhavcopy(
                    session, cache=policy, as_of=None if snapshot_id else as_of
                )
            except (FetchFailedError, CacheMissError, HistoryUnavailableError) as error:
                if on_error == "raise":
                    raise
                files[session.isoformat()] = error
        isins = dict(zip(ledger.actions["action_id"], ledger.actions["reported_isin"], strict=True))
        reference = reference_prices(rows, files, isins)
        return event_factors(
            rows,
            reference,
            convention=convention,
            reviewed_terms=reviewed,
            extraordinary_threshold=extraordinary_threshold,
        )

    def get_adjusted_prices(
        self,
        symbols: Keys,
        start: str | date,
        end: str | date,
        *,
        convention: str = "total_return",
        prices: pd.DataFrame | None = None,
        price_basis: str | None = None,
        anchor: str | date | None = None,
        known_at: str | datetime | None = None,
        reviewed_terms: Iterable[ReviewedTerms] = (),
        extraordinary_threshold: float | None = None,
        on_unresolved: str = "raise",
        cache: str = "normal",
    ) -> pd.DataFrame:
        """Prices with adjusted columns next to the raw ones, using NSE ledger factors.

        Without `prices`, uses Yahoo `stock_daily_prices`, whose basis is provider_adjusted
        (Yahoo's own split/bonus and some rights/demerger factors): share factors are then
        recorded as already applied and only dividends are added. Caller-supplied prices must
        declare `price_basis` ("raw" for exchange prices such as the NSE bhavcopy).
        Adjusted input is rejected.
        """
        if prices is None:
            if price_basis not in (None, "provider_adjusted"):
                raise ValueError("Yahoo prices are provider_adjusted")
            prices = self.get_stock_prices(symbols, start, end, cache=cache)
            price_basis = "provider_adjusted"
        elif price_basis is None:
            raise ValueError("Declare price_basis for caller-supplied prices, e.g. 'raw'")
        elif prices.attrs.get("dsc_frame") != NSE_EQUITY_PRICES:  # adjust_prices names the fix
            names = [symbols] if isinstance(symbols, str | dict) else list(symbols or [])
            requested = {clean_symbol(str(name)) for name in names}
            given = set(prices["symbol"].dropna().astype(str)) if "symbol" in prices else set()
            if not given <= requested:
                # Factors are fetched for `symbols` only; other price symbols would silently
                # get none and come back labelled adjusted.
                raise ValueError(
                    f"prices['symbol'] {sorted(given - requested)} isn't among the requested "
                    f"symbols {sorted(requested)}; use the same NSE:<current symbol> for both"
                )
        last = max(to_date(end), to_date(anchor)) if anchor is not None else to_date(end)
        factors = self.get_adjustment_factors(
            symbols,
            start,
            last,
            convention=convention,
            known_at=known_at,
            reviewed_terms=reviewed_terms,
            extraordinary_threshold=extraordinary_threshold,
            cache=cache,
        )
        return adjust_prices(
            prices,
            factors,
            price_basis=price_basis,
            convention=convention,
            anchor=anchor,
            on_unresolved=on_unresolved,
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

    def _current_nse_listing(self, ticker: str) -> list[dict] | None:
        """Today's NSE security-master rows for a ticker: [] if unlisted, None if unknown.

        Proves only that the symbol is listed today. It is never used for past identity.
        """
        if SECURITY_MASTER not in self._datasets:
            return None
        try:
            master = self.get_security_master()
        except (FetchFailedError, CacheMissError):
            return None
        rows = master[(master["exchange"] == "NSE") & (master["symbol"] == ticker)]
        return [
            {
                "series": row.series,
                "isin": row.isin,
                "instrument_id": row.instrument_id,
                "listing_id": row.listing_id,
            }
            for row in rows.itertuples()
        ]

    def _cm_session_row(self, day: date) -> tuple[str, datetime | None]:
        """CM trading status and close for one day; ("unknown", None) when it can't be read."""
        if EXCHANGE_CALENDAR not in self._datasets or day.year < CALENDAR_FIRST_YEAR:
            return "unknown", None
        try:
            rows = self.get_exchange_calendar(day, day, segments="CM")
        except (FetchFailedError, CacheMissError):
            return "unknown", None
        if rows.empty:
            return "unknown", None
        close = rows["close_utc"].iloc[0]
        return rows["trading_status"].iloc[0], None if pd.isna(close) else close.to_pydatetime()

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


def _session_final(now: datetime, status: str, close) -> bool:
    """Today's file can be final: the source's own rule, applied before asking it."""
    if now.astimezone(INDIA).time() < PUBLISHED_AFTER:
        return False
    if pd.notna(close):
        return now >= close + PUBLICATION_LAG
    return status == "closed"


def _failure_status(error: Exception, known_open: bool) -> str:
    if isinstance(error, SessionNotFinalError):
        return NOT_YET_AVAILABLE
    if isinstance(error, ArchiveMissingError):
        return ARCHIVE_MISSING_OPEN if known_open else ARCHIVE_MISSING_UNKNOWN
    if isinstance(error, InvalidArchiveError | DataCheckError):
        return INVALID_FILE
    return FETCH_FAILED


def _session_failure(failed: pd.DataFrame, errors: dict[str, Exception]) -> Exception:
    """One error for every failed session, of the type the rest of the lake raises."""
    details = describe_failures(failed)
    lines = "\n".join(f"  {day}: {reason}" for day, reason in details.items())
    statuses = set(failed["file_status"])
    if statuses == {NOT_STORED}:
        return CacheMissError(f"Not stored, and cache='offline' forbids fetching:\n{lines}")
    if statuses <= {NOT_IN_SNAPSHOT, HISTORY_UNAVAILABLE}:
        return HistoryUnavailableError(f"Pinned or as_of session files unavailable:\n{lines}")
    return FetchFailedError(
        NSE_CM_BHAVCOPY,
        {day: errors.get(day) or SourceError(reason) for day, reason in details.items()},
    )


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
