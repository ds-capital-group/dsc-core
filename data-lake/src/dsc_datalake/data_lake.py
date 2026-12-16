"""DataLake: the one class you use.

    from dsc_datalake import DataLake

    lake = DataLake()
    prices = lake.get("stock_daily_prices", keys=["RELIANCE"], start="2024-01-01", end="2024-12-31")

Ask for data with `get`. If it's stored, it comes straight from storage. If it isn't, the lake
logs a cache miss, fetches only the missing part from the dataset's source, stores it and
returns it.
"""

from __future__ import annotations

import json
import math
import numbers
import threading
import warnings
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
    CONVENTIONS,
    FACTOR_VERSION,
    add_factor_context,
    adjust_prices,
    event_factors,
    merge_terms,
    reference_prices,
)
from dsc_datalake.datasets.corporate_actions import (
    CAPITAL_EVENTS,
    CORPORATE_ACTION_NOTICES,
    CORPORATE_ACTION_OBSERVATION_LOG,
    CORPORATE_ACTION_OBSERVATIONS,
    PARSER_VERSION,
    CorporateActionLedger,
    PriceAdjustmentTerms,
    ReviewedTerms,
    build_ledger,
    empty_ledger,
    fact_symbol,
)
from dsc_datalake.datasets.equity_coverage import (
    COVERAGE_VERSION,
    ActionCoverageWarning,
    check_coverage_mode,
    coverage_windows,
    enforce_coverage,
    factor_availability,
    row_coverage,
)
from dsc_datalake.datasets.equity_identity import (
    IDENTITY_VERSION,
    aliases_on,
    identity_aliases,
    lineage_of,
    lineage_table,
    security_lineages,
    session_facts,
)
from dsc_datalake.datasets.equity_prices import (
    ADJUSTED_COLUMNS,
    ADJUSTED_EQUITY_PRICES,
    ADJUSTMENTS,
    EQUITY_PRICES,
    SERIES_PRIORITY,
    MigrationError,
    add_identity_columns,
    add_source_times,
    apply_known_at,
    bridge_lineages,
    check_identifiers,
    flag_after_skipped,
    select_series,
    terms_digest,
)
from dsc_datalake.datasets.equity_returns import RETURN_COLUMNS, cash_total_returns
from dsc_datalake.datasets.equity_warnings import (
    missing_rows_message,
    other_symbols,
    read_days,
    short_queries,
    stale_actions_message,
    warn_incomplete,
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
from dsc_datalake.datasets.fo_contract_specs import (
    BEFORE_ARCHIVE,
    BEFORE_SEGMENT,
    FO_SEGMENT_FROM,
    FO_SESSION_COLUMNS,
    FO_UNRESOLVED_STATUSES,
    NOT_REQUESTED,
    PREVIOUS_SESSION_UNKNOWN,
    FoContract,
    FoContractCoverage,
    alias_intervals,
    build_specs,
    contracts_frame,
    find_amendments,
    merge_observations,
    previous_open_session,
    resolve_stock_underlyings,
    session_open,
    to_moment,
)
from dsc_datalake.datasets.fo_rolls import (
    CONTINUOUS_SCHEMA,
    FUTURES,
    NSE_CONTINUOUS_FUTURES,
    NSE_FO_ROLL_MAP,
    ROLL_MAP_SCHEMA,
    ROLL_VERSION,
    ROLL_WARMUP_DAYS,
    ROLLS_FROM,
    STOCK_FUTURES_FOLLOW_UP,
    RollInputs,
    build_continuous_futures,
    build_roll_map,
    check_continuous_options,
    check_roll_options,
    empty_frame,
    frame_attrs,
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
    INCOMPLETE_DOWNLOAD,
    INVALID_FILE,
    NOT_IN_SNAPSHOT,
    NOT_STORED,
    NOT_YET_AVAILABLE,
    NSE_EQUITY_PRICES,
    PROVIDER_GAP_REVIEWED,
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
from dsc_datalake.datasets.nse_fo_contracts import (
    FO_CONTRACT_ID,
    FO_CONTRACT_KEY,
    INSTRUMENTS,
    NSE_FO_CONTRACT_MASTER,
    NSE_FO_CONTRACTS,
    NSE_FO_SESSION_CONTRACTS,
    OPTION_TYPES,
    PRODUCT_TYPES,
    strike_decimal,
    strike_paise,
)
from dsc_datalake.datasets.nse_fo_contracts import (
    clean_symbol as clean_fo_symbol,
)
from dsc_datalake.datasets.nse_fo_contracts import contract_id as fo_contract_id
from dsc_datalake.datasets.nse_fo_prices import (
    NSE_FO_PRICES,
    SPEC_JOIN_COLUMNS,
    FoPriceCoverage,
    build_fo_bars,
    build_fo_price_coverage,
)
from dsc_datalake.datasets.nse_price_quality import assess_price_quality, check_price_quality_mode
from dsc_datalake.datasets.price_jumps import (
    POSSIBLE_MISSED_ACTION,
    unlisted_gaps,
    with_unexplained_jumps,
)
from dsc_datalake.datasets.security_master import (
    SECURITY_MASTER,
    AmbiguousIdentityError,
    SecurityIdentity,
    UnknownIdentityError,
    resolve_security,
    security_id,
)
from dsc_datalake.datasets.symbol_lineage import (
    CURRENTLY_LISTED,
    FOLLOWED,
    ISIN_CHANGED,
    ISIN_FROM,
    ISIN_VERIFIED,
    LINEAGE_COLUMNS,
    LINEAGE_VERIFIED,
    LINEAGE_VERSION,
    NO_ISIN,
    NOT_RENAMED,
    NOT_TRADED_NEAR_RENAME,
    NSE_SYMBOL_CHANGES,
    SEARCH_DAYS,
    rename_chain,
)
from dsc_datalake.datasets.symbol_lineage import NOT_STORED as HOP_NOT_STORED
from dsc_datalake.date_ranges import to_date
from dsc_datalake.evidence.manifest import EquityEvidence, EvidenceError, load_equity_evidence
from dsc_datalake.point_in_time import PointInTimeLake
from dsc_datalake.registry import load_registry, unresolved_governance
from dsc_datalake.revisions import HistoryUnavailableError, IncompatibleVersionError
from dsc_datalake.settings import Settings, StorageConfigError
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
from dsc_datalake.sources.nse_fo_contracts import MASTER_ARCHIVE_FROM
from dsc_datalake.sources.nse_fo_evidence import FO_EVIDENCE_VERSION
from dsc_datalake.sources.nse_fo_evidence import REVIEWED_THROUGH as FO_REVIEWED_THROUGH
from dsc_datalake.sources.nse_http import IncompleteDownloadError
from dsc_datalake.sources.source import Source, SourceError, UnknownKeyError
from dsc_datalake.storage.local_storage import LocalStorage
from dsc_datalake.storage.storage import Storage
from dsc_datalake.temporal import (
    SessionEvidenceConflictError,
    SourceAvailabilityUnknownError,
    to_utc,
)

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
        equity_evidence: EquityEvidence | None = None,
    ):
        """
        Args:
            root: Folder to store data in. Defaults to DSC_DATALAKE_ROOT, or ~/lake-data.
                Giving a root always uses that folder, even when Azure is configured.
            settings: Other settings. Defaults to reading DSC_DATALAKE_* environment variables
                and the `.env` file (see settings.py).
            storage: Where to store files. Defaults to Azure Blob Storage when the settings
                have Azure credentials, else LocalStorage in `root`.
            clock: Returns the current time. Only tests need to change this.
            add_built_in_datasets: Add the Indian stock datasets that come with the lake.
            equity_evidence: Reviewed equity evidence. Defaults to the manifest packaged with
                the library; only tests and evidence reviewers need to change this.
        """
        # A given root or storage decides alone, so broken Azure settings can't block it.
        chosen = root is not None or storage is not None
        settings = settings or Settings.from_environment(azure=not chosen)
        if root is not None:
            settings = replace(settings, root=Path(root).expanduser(), azure=None)
        self.settings = settings
        if storage is not None:
            reason = "storage given"
        elif settings.azure is not None:
            storage, reason = _azure_storage(settings), "Azure settings"
        else:
            storage = LocalStorage(
                settings.root, lock_timeout_seconds=settings.lock_timeout_seconds
            )
            reason = "root given" if root is not None else "no Azure settings"
        self.storage = storage
        files = [str(f) for f in settings.env_files]
        logger.info(
            "storage_selected: %r (%s; .env files read: %s)",
            storage,
            reason,
            ", ".join(files) or "none",
            extra={
                "event": "storage_selected",
                "storage": repr(storage),
                "reason": reason,
                "env_files": files,
            },
        )
        self._clock = clock or _utc_now
        self._equity_evidence = equity_evidence
        self._horizon: date | None = None
        """Set by `at()`: renames effective after this India date are not followed."""
        self._cache = Cache(self.storage, settings, self._clock, self._session_close)
        self._datasets: dict[str, tuple[Dataset, Source]] = {}
        self._warned: set[tuple] = set()
        self._warned_lock = threading.Lock()
        if add_built_in_datasets:
            add_built_ins(self)

    def __repr__(self) -> str:
        return f"DataLake({self.storage!r})"

    def at(self, moment: str | datetime) -> PointInTimeLake:
        """The lake as it stood at a timezone-aware `moment`, for backtests without lookahead.

        `lake.at("2024-11-10T09:00+05:30").get_equity_prices("TCS", "2024-01-01")` returns only
        what was public then, before any later correction. See point_in_time.py.
        """
        return PointInTimeLake(self, moment)

    def _with_storage(
        self, storage: Storage, clock: Callable[[], datetime], *, horizon=None
    ) -> DataLake:
        """This lake's datasets and evidence, read through another storage and clock. With a
        `horizon` (a moment), evidence and renames are limited to what was public by then."""
        evidence = self.equity_evidence
        other = DataLake(
            settings=self.settings,
            storage=storage,
            clock=clock,
            add_built_in_datasets=False,
            equity_evidence=evidence.known_by(horizon) if horizon is not None else evidence,
        )
        if horizon is not None:
            other._horizon = horizon.tz_convert(INDIA).date()
        other._datasets = dict(self._datasets)
        return other

    @property
    def equity_evidence(self) -> EquityEvidence:
        """The reviewed equity evidence this lake applies (see docs/implementation.md)."""
        if self._equity_evidence is None:
            self._equity_evidence = load_equity_evidence()
        return self._equity_evidence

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
        if source.name in ("kalshi", "kalshi_fixture"):
            from dsc_datalake.sources.kalshi import _KalshiSource, kalshi_window

            if type(source) is _KalshiSource:
                if len(made_keys) != 1 or start is None or end is None:
                    raise ValueError(
                        "Kalshi reads require one market and explicit UTC start/end dates"
                    )
                start, end = kalshi_window(start, end, self._clock())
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

    def get_kalshi_candles(
        self,
        market: str,
        start: str | date,
        end: str | date,
        *,
        cache: str = "normal",
        snapshot_id: str | None = None,
        as_of: str | datetime | None = None,
    ) -> pd.DataFrame:
        """Read native 1m Kalshi rows over up to seven completed UTC days, both included."""
        from dsc_datalake.datasets.kalshi import KALSHI_MINUTE_CANDLES

        return self.get(
            KALSHI_MINUTE_CANDLES,
            keys=market,
            start=start,
            end=end,
            cache=cache,
            snapshot_id=snapshot_id,
            as_of=as_of,
        )

    def get_kalshi_market_observations(
        self,
        market: str,
        start: str | date,
        end: str | date,
        *,
        cache: str = "normal",
        snapshot_id: str | None = None,
        as_of: str | datetime | None = None,
    ) -> pd.DataFrame:
        """Read captured metadata and window coverage, not reconstructed historical facts."""
        from dsc_datalake.datasets.kalshi import KALSHI_MARKET_OBSERVATIONS

        return self.get(
            KALSHI_MARKET_OBSERVATIONS,
            keys=market,
            start=start,
            end=end,
            cache=cache,
            snapshot_id=snapshot_id,
            as_of=as_of,
        )

    def get_kalshi_window(
        self, market: str, start: str | date, end: str | date, *, cache: str = "normal"
    ) -> tuple[pd.DataFrame, pd.DataFrame]:
        """Read candles and their companion observations from one retained group revision."""
        from dsc_datalake.datasets.kalshi import KALSHI_MARKET_OBSERVATIONS, KALSHI_MINUTE_CANDLES
        from dsc_datalake.sources.kalshi import kalshi_window

        candles, source = self._find(KALSHI_MINUTE_CANDLES)
        observations, _ = self._find(KALSHI_MARKET_OBSERVATIONS)
        first, last = kalshi_window(start, end, self._clock())
        keys = self._make_keys(candles, market)
        if len(keys) != 1:
            raise ValueError("Kalshi windows require exactly one market")
        group = self._group(candles, source)
        rows = self._cache.get(group, source, keys, first, last, cache=cache, on_error="raise")
        selected = rows.attrs.pop("_dsc_selection", [])
        facts = self._cache.read_selection(observations, source, keys, first, last, selected)
        facts.attrs.pop("_dsc_selection", None)
        return rows, facts

    def get_stock_prices(
        self,
        symbols: Keys,
        start: str | date,
        end: str | date,
        *,
        adjust: str = "none",
        quarantine: str | None = None,
        cache: str = "normal",
        on_error: str = "raise",
        snapshot_id: str | None = None,
        as_of: str | datetime | None = None,
        **options: Any,
    ) -> pd.DataFrame:
        """Deprecated: use `get_equity_prices` (NSE) or `get_yahoo_prices` (Yahoo, BSE).

        NSE symbols are answered by `get_equity_prices`. `adjust="none"` used to mean Yahoo's
        split- and bonus-adjusted prices, so it maps to "split_adjusted"; the convention names
        ("split_adjusted", "special_dividend_adjusted", "total_return") pass through.
        `close` is now the raw NSE close and the adjusted values are in `adj_close` etc.;
        `symbol` is the bare NSE ticker ("RELIANCE", not "NSE:RELIANCE") and `query` keys the
        rows. Warns with FutureWarning, which Python always shows. Other keyword arguments go
        to `get_equity_prices`. BSE symbols, `quarantine` and `as_of` are Yahoo-only and raise
        MigrationError, as do Yahoo snapshot IDs.
        """
        names = [symbols] if isinstance(symbols, str | dict) else list(symbols or [])
        names = [name["symbol"] if isinstance(name, dict) else str(name) for name in names]
        bse = sorted({name for name in names if clean_symbol(name).startswith("BSE:")})
        if bse:
            raise MigrationError(
                f"get_stock_prices now serves NSE bhavcopy prices; {bse} are BSE symbols. "
                "Use get_yahoo_prices for BSE (see Migrating to get_equity_prices in "
                "docs/usage.md)"
            )
        for name, value in (("quarantine", quarantine), ("as_of", as_of)):
            if value is not None:
                raise MigrationError(
                    f"{name}= is a Yahoo option; use get_yahoo_prices, or known_at/snapshot_id "
                    "with get_equity_prices"
                )
        conventions = {"none": "split_adjusted"} | {name: name for name in CONVENTIONS}
        if adjust not in conventions:
            raise ValueError(f"adjust must be one of {tuple(conventions)}, not {adjust!r}")
        warnings.warn(
            "get_stock_prices is deprecated and now returns get_equity_prices(adjust="
            f"{conventions[adjust]!r}): `close` is the raw NSE close, adjusted values are in "
            "`adj_close`, `symbol` is the bare NSE ticker and `query` keys the rows. Call "
            "get_equity_prices, or get_yahoo_prices for the old Yahoo data",
            FutureWarning,
            stacklevel=2,
        )
        return self.get_equity_prices(
            names,
            start,
            end,
            adjust=conventions[adjust],
            cache=cache,
            on_error=on_error,
            snapshot_id=snapshot_id,
            **options,
        )

    def get_yahoo_prices(
        self,
        symbols: Keys,
        start: str | date,
        end: str | date,
        *,
        adjust: str = "none",
        quarantine: str = "drop",
        cache: str = "normal",
        on_error: str = "raise",
        snapshot_id: str | None = None,
        as_of: str | datetime | None = None,
    ) -> pd.DataFrame:
        """Yahoo daily prices for Indian stocks: a shortcut for `get("stock_daily_prices", ...)`.

        Not the canonical NSE series (see `get_equity_prices`); use it for BSE symbols or to
        compare with Yahoo.

        Args:
            symbols: e.g. ["RELIANCE", "TCS", "BSE:INFY"]. Without an exchange, NSE is used.
            start, end: First and last day wanted, both included.
            adjust: "none" gives Yahoo's prices, which already include splits and bonus issues.
                "total_return" also adjusts for dividends.
            quarantine: "drop" leaves out rows matching an approved Yahoo defect; "keep" keeps
                them with `provider_defect` naming the fact. `attrs["defects"]` lists both.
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
            quarantine=quarantine,
            snapshot_id=snapshot_id,
            as_of=as_of,
        )

    def provider_defects(
        self,
        symbols: Keys,
        start: str | date,
        end: str | date,
        *,
        cache: str = "normal",
    ) -> pd.DataFrame:
        """Approved Yahoo defects for these symbols and dates, and whether each still applies.

        One row per defect whose date is stored: `dropped` when the row still matches the
        fingerprint, `not_reproduced` when Yahoo has since changed it (review the fact).
        """
        prices = self.get_yahoo_prices(symbols, start, end, quarantine="drop", cache=cache)
        return prices.attrs["defects"]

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
        bars = self.get_yahoo_prices(cleaned, start, end, cache=cache)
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
        evidence: EquityEvidence | None = None,
        follow_renames: bool = False,
    ) -> CorporateActionLedger:
        """NSE corporate actions and entitlements whose ex-date falls in [start, end].

        The query axis is the ex-date (else record date, else book-closure start); leave out
        start/end for a symbol's whole history. NSE is observed at most once per India day per
        symbol, and only when the window reaches the latest stored observation's day: an old
        window is answered from what's stored. `cache="refresh"` re-observes today to pick up
        corrections deliberately. `known_at` hides what wasn't available yet; `as_of` and
        `snapshot_id` pick the lake's own retained revisions. Never fetches for those.
        Approved reviewed facts apply (see docs/usage.md); `evidence` replaces the packaged
        manifest, for reproducing pins. `follow_renames=True` reads a renamed symbol's actions
        under its ISIN-verified current symbol (`nse_symbol_lineage`); rows keep the requested
        `symbol` and add `ledger_symbol`, as factors do.
        """
        if follow_renames:
            _refuse_pinned_renames(snapshot_id)
            renames = self._follow_renames(
                symbols, on=to_date(end) if end is not None else None, cache=cache, as_of=as_of
            )
            ledger = self.get_corporate_action_ledger(
                sorted(set(renames.values())),
                start,
                end,
                known_at=known_at,
                include_history=include_history,
                cache=cache,
                on_error=on_error,
                snapshot_id=snapshot_id,
                as_of=as_of,
                evidence=evidence,
            )
            parts = {"actions": [], "entitlements": []}
            for requested, current in renames.items():
                for name, frame in (
                    ("actions", ledger.actions),
                    ("entitlements", ledger.entitlements),
                ):
                    parts[name].append(
                        frame[frame["symbol"] == current].assign(
                            symbol=requested, ledger_symbol=current
                        )
                    )
            return CorporateActionLedger(
                pd.concat(parts["actions"], ignore_index=True),
                pd.concat(parts["entitlements"], ignore_index=True),
                ledger.evidence_digest,
            )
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
                        hinted = {
                            label: UnknownKeyError(f"{failure}{self._rename_hint(label)}")
                            if isinstance(failure, UnknownKeyError)
                            else failure
                            for label, failure in error.failures.items()
                        }
                        raise FetchFailedError(CORPORATE_ACTION_OBSERVATIONS, hinted) from error
                    failed = set(error.failures)
        frames, notices, logs = [], [], []
        action_commits = {}
        skipped = sorted(key["symbol"] for key in keys if key_label(key) in failed)
        for key in keys:
            if key_label(key) in failed:
                continue
            stored = self._cache.read_stored(
                group, source, key, snapshot_id=snapshot_id, as_of=as_of
            )
            log = stored[CORPORATE_ACTION_OBSERVATION_LOG]
            if log.empty and cache == "offline":
                if on_error == "raise":
                    raise CacheMissError(
                        f"No corporate-action observation stored for {key_label(key)}"
                    )
                skipped.append(key["symbol"])
                continue
            frames.append(stored[CORPORATE_ACTION_OBSERVATIONS])
            notices.append(stored[CORPORATE_ACTION_NOTICES])
            logs.append(log)
            if as_of is not None:
                action_commits[key["symbol"]] = log.attrs.pop("_dsc_committed_at", None)
        evidence = evidence or self.equity_evidence
        wanted = {key["symbol"] for key in keys}
        facts = [
            fact
            for fact in (*evidence.facts("action"), *evidence.gaps("action"))
            if fact_symbol(fact) in wanted
        ]
        frames = [f for f in frames if not f.empty]
        if not frames and not facts:
            ledger = empty_ledger(evidence.digest)
            ledger.actions.attrs["skipped_symbols"] = skipped
            return ledger
        notice_frames = [f for f in notices if not f.empty]
        log_frames = [f for f in logs if not f.empty]
        ledger = build_ledger(
            pd.concat(frames, ignore_index=True) if frames else pd.DataFrame(),
            pd.concat(notice_frames, ignore_index=True) if notice_frames else pd.DataFrame(),
            pd.concat(log_frames, ignore_index=True) if log_frames else None,
            known_at=known_at,
            include_history=include_history,
            facts=facts,
            evidence_digest=evidence.digest,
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
        if as_of is not None:
            actions.attrs["lake_committed_at_by_symbol"] = action_commits
        actions.attrs["skipped_symbols"] = skipped
        return CorporateActionLedger(actions, rows, ledger.evidence_digest)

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
        price_quality: str = "raw",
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
        Use `price_quality="flag"` to inspect published prices and backtest eligibility,
        or `price_quality="strict"` to refuse unusable OHLC or unverified session files.
        """
        check_price_quality_mode(price_quality)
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
            include_published=price_quality != "raw",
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
        return _nse_price_quality(run["bars"], sessions, price_quality)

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

    # ----- Canonical equity prices -----

    def get_equity_prices(
        self,
        identifiers: str | Iterable[str],
        start: str | date,
        end: str | date,
        *,
        adjust: str = "none",
        price_quality: str = "raw",
        by: str = "symbol",
        series_priority: Iterable[str] = SERIES_PRIORITY,
        anchor: str | date | None = None,
        known_at: str | datetime | None = None,
        replay: str = "observed",
        reviewed_terms: Iterable[ReviewedTerms | PriceAdjustmentTerms] = (),
        on_unresolved: str = "raise",
        on_unverified_coverage: str = "warn",
        cache: str = "normal",
        on_error: str = "raise",
        snapshot_id: str | None = None,
        _split_factors: bool = False,
    ) -> pd.DataFrame:
        """Canonical NSE daily equity prices: one row per (query, date), optionally adjusted.

        Official bhavcopy bars only (BSE symbols raise MigrationError). The series of each row
        follows `series_priority`; `lineage_id` ties ISIN changes approved as one security.
        `source_available_at` is when NSE published the session file under the approved
        publication rule (unknown otherwise); `lake_committed_at` is when this lake stored it.
        With `known_at`, default `replay="observed"` reads only raw archived vintages
        already committed to this lake by the cutoff, without modern identity overlays.
        Missing historical revisions fail by default. For legacy diagnostics only,
        `replay="assume_original"` evaluates source publication rules on the selected
        archive without proving that its bytes predate the cutoff. That mode is not
        point-in-time safe when archive revisions or identity evidence can change.

        `adjust` is "none" or a convention ("split_adjusted", "special_dividend_adjusted",
        "total_return"), anchored at `anchor` (default: each query's last bar). Adjusted rows
        carry `action_coverage` over their request horizon. `unverified` rows raise
        ActionCoverageError; rows resting on NSE's list alone (`exchange_ledger_only`) come
        back with an ActionCoverageWarning. `on_unverified_coverage="raise"` refuses both and
        "flag" only labels. `snapshot_id` takes a pin
        from `snapshot_adjusted_equity_prices` (or, for adjust="none",
        `snapshot_nse_equity_prices`). See docs/usage.md for every column.
        For raw prices use `price_quality="flag"` to inspect published values and backtest
        eligibility, or `price_quality="strict"` to refuse unusable OHLC or unverified files.
        """
        if adjust not in ADJUSTMENTS:
            raise ValueError(f"adjust must be one of {ADJUSTMENTS}, not {adjust!r}")
        check_price_quality_mode(price_quality)
        if price_quality != "raw" and adjust != "none":
            raise ValueError("price_quality='flag' and 'strict' require adjust='none'")
        if on_unresolved not in ("raise", "flag"):
            raise ValueError("on_unresolved must be 'raise' or 'flag'")
        check_coverage_mode(on_unverified_coverage)
        if on_error not in ("raise", "skip"):
            raise ValueError("on_error must be 'raise' or 'skip'")
        if replay not in {"observed", "assume_original"}:
            raise ValueError("replay must be 'observed' or 'assume_original'")
        moment = to_utc(known_at) if known_at is not None else None
        observed = moment is not None and replay == "observed"
        if observed and (adjust != "none" or snapshot_id is not None or cache == "refresh"):
            raise ValueError(
                "Observed equity replay supports raw prices only and cannot refresh or "
                "override the cutoff with a snapshot"
            )
        check_identifiers(identifiers, by)
        priority = tuple(normalize_series(tuple(series_priority)))
        terms = list(reviewed_terms)
        price_pin = ca_pin = ref_pin = pinned_renames = None
        evidence = self.equity_evidence
        if snapshot_id is not None:
            price_pin, ca_pin, ref_pin, evidence, pinned_renames = self._read_equity_pin(
                snapshot_id, adjust=adjust, anchor=anchor, reviewed_terms=terms
            )
        run = self._nse_equity_run(
            identifiers,
            start,
            end,
            by=by,
            series=priority,
            probe_unknown_weekends=False,
            cache="offline" if snapshot_id else cache,
            snapshot_id=price_pin,
            as_of=moment if observed else None,
            evidence=evidence,
            observed=observed,
            include_published=price_quality != "raw",
        )
        sessions = run["sessions"]
        failed = sessions[sessions["file_status"].isin(FAILED_STATUSES)]
        if not failed.empty and on_error == "raise":
            raise _session_failure(failed, run["errors"])
        presence = run["presence"]
        no_isin = presence[presence["instrument_status"] == "isin_not_in_file"]
        if not no_isin.empty and on_unresolved == "raise":
            raise UnknownIdentityError(
                f"{no_isin['date'].nunique()} session file(s) have no ISIN column (NSE files "
                f"before 22-Jun-2011) and no approved alias names {sorted(set(no_isin['query']))}"
                "; pass on_unresolved='flag' to keep those rows labelled unresolved"
            )
        lineages = [] if observed else security_lineages(evidence)
        table = lineage_table(lineages)
        bars = run["bars"]
        if on_unresolved == "raise":
            check_identity(bars, run["by"], table, unresolved_option="on_unresolved='flag'")
        rename_context: dict = {}
        short: set[str] = set()
        incomplete = self._missing_rows(
            run,
            cache="offline" if snapshot_id else cache,
            as_of=moment if observed else None,
            context=rename_context,
            queries=short,
        )
        bars = select_series(bars, priority)
        bars = bridge_lineages(add_identity_columns(bars, table), table)
        used = set(run["used_facts"])
        if observed:
            observed_at = pd.to_datetime(bars["available_at"], utc=True)
            bars = bars.assign(
                source_available_at=pd.to_datetime([None] * len(bars), utc=True),
                source_availability_basis="unknown",
                lake_committed_at=observed_at,
                replay_available_at=observed_at,
                known_at_status="observed",
            )
        else:
            bars, publication_facts = add_source_times(bars, evidence)
            used.update(publication_facts)
            bars = apply_known_at(bars, moment, on_unresolved)
        skipped = sorted(str(d.date()) for d in failed["date"])
        bars = flag_after_skipped(bars, failed["date"])
        ledger_symbols: list[str] = []
        lineage_rows: dict[str, tuple[str, list]] = {}
        if adjust != "none":
            parts = []
            windows = coverage_windows(evidence, table)
            for _, group in bars.groupby("query", sort=False):
                adjusted, symbol, ids = self._adjust_equity_query(
                    group.sort_values("date"),
                    adjust=adjust,
                    anchor=anchor,
                    known_at=known_at,
                    reviewed_terms=terms,
                    on_unresolved=on_unresolved,
                    cache="offline" if snapshot_id else cache,
                    on_error=on_error,
                    ca_pin=ca_pin,
                    ref_pin=ref_pin,
                    evidence=evidence,
                    windows=windows,
                    sessions=sessions,
                    skipped=failed["date"],
                    table=table,
                    renames=pinned_renames,
                    lineage_rows=lineage_rows,
                    rename_context=rename_context,
                    split_factors=_split_factors,
                )
                parts.append(adjusted)
                used |= ids
                if symbol:
                    ledger_symbols.append(symbol)
            bars = (
                pd.concat(parts, ignore_index=True)
                if parts
                else bars.reindex(columns=[*bars.columns, *ADJUSTED_COLUMNS])
            )
            if cache == "offline" and snapshot_id is None:
                incomplete += self._stale_actions(bars, lineage_rows, queries=short)
            for ids in bars["coverage_fact_ids"].dropna():
                used.update(i for i in ids.split(";") if i)
            enforce_coverage(bars, on_unverified_coverage, names="query")
            if on_unverified_coverage != "flag":
                _warn_possible_missed_actions(bars)
        for message in incomplete:
            warn_incomplete(message)
        bars = bars.reset_index(drop=True)
        bars.attrs.update(
            dsc_frame=EQUITY_PRICES,
            incomplete=incomplete,
            incomplete_queries=sorted(short),
            replay=replay if moment is not None else None,
            price_basis="raw" if adjust == "none" else "lake_adjusted",
            adjust=adjust,
            evidence_digest=evidence.digest,
            evidence_facts=evidence.used(used),
            versions=self._equity_versions(),
            skipped_sessions=skipped,
            ledger_symbols=sorted(set(ledger_symbols)),
            symbol_lineage={k: [v[0], v[1]] for k, v in sorted(lineage_rows.items())},
        )
        return _nse_price_quality(bars, sessions, price_quality)

    def _missing_rows(
        self, run: dict, *, cache: str, as_of, context: dict, queries: set | None = None
    ) -> list[str]:
        """A message per query with no rows, or whose other rows are under another symbol.

        Each query with a message is added to `queries`.

        The rename list is read only when a query falls short, and a rename is checked against
        stored session files only, so this adds at most that one list to what is fetched. A
        check that can't be made is said in the message; it never fails the read.
        """
        days = read_days(run["sessions"])
        short = short_queries(run["queries"], run["bars"], days)
        if not short:
            return []
        by_symbol = run["by"] == "symbol"
        changes, current = (
            self._rename_list(cache=cache, as_of=as_of, context=context)
            if by_symbol
            else (pd.DataFrame(), True)
        )
        messages = []
        for query, span in short.items():
            renames, checked = [], current
            if not changes.empty:
                try:
                    renames = other_symbols(
                        changes,
                        query,
                        span,
                        days,
                        lambda hop: self._check_rename(hop, cache="offline", as_of=as_of)[0],
                    )
                except Exception as error:
                    _log_warning_check(query, error)
                    checked = False
            message = missing_rows_message(query, span, days, run["by"], renames, checked=checked)
            if message:
                messages.append(message)
                if queries is not None:
                    queries.add(query)
        return messages

    def _rename_list(self, *, cache: str, as_of, context: dict) -> tuple[pd.DataFrame, bool]:
        """(NSE's rename list for a warning, whether it is the one this read should use).

        The second is False for an older list used because today's couldn't be fetched, and
        when none could be read: a rename it doesn't have can't be ruled out.

        The list the call itself would read is left in `context`, so `_lineage` doesn't read it
        again. An older fallback isn't: it may name a rename here, but not choose factors.
        """
        if NSE_SYMBOL_CHANGES not in self._datasets:
            return pd.DataFrame(), True
        for policy in ("offline",) if cache == "offline" or as_of else ("normal", "offline"):
            try:
                changes = self._latest_observation(NSE_SYMBOL_CHANGES, cache=policy, as_of=as_of)
                wanted = policy == ("normal" if cache != "offline" and not as_of else "offline")
                if wanted:
                    context["changes"] = changes
                return changes, wanted
            except Exception as error:  # NSE down, read-only storage, a damaged file
                _log_warning_check(NSE_SYMBOL_CHANGES, error)
        return pd.DataFrame(), False

    def _stale_actions(
        self, bars: pd.DataFrame, ledger_symbols: dict, queries: set | None = None
    ) -> list[str]:
        """A message per query whose rows or anchor are later than its last action observation.

        Each query with a message is added to `queries`."""
        messages = []
        dataset, source = self._find(CORPORATE_ACTION_OBSERVATIONS)
        group = self._group(dataset, source)
        for query, rows in bars.groupby("query", sort=False):
            published = [s for s in rows.sort_values("date")["symbol"] if s in ledger_symbols]
            if not published:
                continue
            symbol = ledger_symbols[published[-1]][0]
            key = self._make_keys(dataset, f"NSE:{symbol}")[0]
            log = self._cache.read_stored(group, source, key)[CORPORATE_ACTION_OBSERVATION_LOG]
            if log.empty:
                continue
            observed = log["observation_date"].max().date()
            through = max(rows["date"].max(), rows["anchor_date"].max()).date()
            if through > observed:
                messages.append(stale_actions_message(query, symbol, observed, through))
                if queries is not None:
                    queries.add(query)
        return messages

    def _adjust_equity_query(
        self,
        group: pd.DataFrame,
        *,
        adjust,
        anchor,
        known_at,
        reviewed_terms,
        on_unresolved,
        cache,
        on_error,
        ca_pin,
        ref_pin,
        evidence,
        windows,
        sessions,
        skipped,
        table,
        renames=None,
        lineage_rows=None,
        rename_context=None,
        split_factors=False,
    ) -> tuple[pd.DataFrame, str | None, set[str]]:
        """Adjust one query's bars and label each row's coverage. Returns (rows, symbol, facts).

        `renames` is a pin's {published symbol: (ledger symbol, hops)}; `lineage_rows`
        collects what this read used, for pinning; `rename_context` is shared by the call's
        queries so the listing and rename list are read once.
        """
        lineage_rows = {} if lineage_rows is None else lineage_rows
        if group.empty:
            return group.reindex(columns=[*group.columns, *ADJUSTED_COLUMNS]), None, set()
        anchor_day = pd.Timestamp(to_date(anchor)) if anchor is not None else group["date"].max()
        resolved = group[group["identity_status"] == "resolved"]
        lineage = sorted(set(resolved["lineage_id"]))
        if len(lineage) > 1:
            raise AmbiguousIdentityError(
                f"{group['query'].iloc[0]} spans securities {lineage} with no approved lineage "
                "fact linking them; adjust each ISIN separately"
            )
        published = str(
            resolved["symbol"].iloc[-1] if not resolved.empty else group["symbol"].iloc[-1]
        )
        # NSE serves a renamed stock's actions under its current symbol only (LTI's are under
        # LTM). A pin replays the hops it recorded; the lineage_id check below still guards
        # identity, so a wrongly followed hop marks factors `identity_mismatch`.
        if renames is not None:
            symbol, hops = renames.get(published, (published, []))
        else:
            symbol, hops = self._ledger_symbol(
                published, on=group["date"].max().date(), cache=cache, context=rename_context
            )
        lineage_rows[published] = (symbol, hops)
        last = max(group["date"].max(), anchor_day).date()
        factors = self.get_adjustment_factors(
            f"NSE:{symbol}",
            group["date"].min().date(),
            last,
            convention=adjust,
            known_at=known_at,
            replay="assume_original",
            reviewed_terms=reviewed_terms,
            cache=cache,
            on_error=on_error,
            snapshot_id=ca_pin,
            reference_snapshot_id=ref_pin,
            evidence=evidence,
        )
        used = set(factors.attrs.get("evidence_facts", {}))
        if lineage:
            other = factors["lineage_id"].notna() & (factors["lineage_id"] != lineage[0])
            factors.loc[other, ["status", "status_reason"]] = ["unresolved", "identity_mismatch"]
        factors = with_unexplained_jumps(
            factors, resolved, symbol=f"NSE:{symbol}", convention=adjust
        )
        prices = pd.DataFrame(
            {
                "symbol": f"NSE:{symbol}",
                "date": group["date"],
                "open": group["open"],
                "high": group["high"],
                "low": group["low"],
                "close": group["close"],
                "volume": group["volume"].astype("Float64").astype(float),
            }
        )
        prices.attrs["price_basis"] = "raw"
        adjusted = adjust_prices(
            prices,
            factors,
            price_basis="raw",
            convention=adjust,
            anchor=anchor_day,
            on_unresolved=on_unresolved,
        )
        coverage = row_coverage(
            group,
            anchor=anchor_day,
            factors=factors,
            sessions=sessions,
            windows=windows,
            convention=adjust,
            lineage_id=lineage[0] if lineage else None,
            blocked_sessions=skipped,
            actions_read=f"NSE:{symbol}" not in factors.attrs.get("skipped_symbols", []),
        )
        available = factor_availability(group["date"], anchor_day, factors)
        unidentified = group["identity_status"] != "resolved"
        out = group.assign(
            **{c: adjusted[c].to_numpy() for c in ADJUSTED_COLUMNS[:8]},
            **{c: coverage[c] for c in coverage.columns},
            factor_available_at=pd.to_datetime(available, utc=True),
            anchor_date=anchor_day,
            convention=adjust,
        )
        if split_factors:
            # The same factor table without its dividends: the split-adjusted convention,
            # from the same ledger read, for get_equity_returns.
            no_cash = factors.assign(
                convention="split_adjusted",
                in_convention=factors["in_convention"]
                & ~factors["entitlement_type"].eq("cash_dividend"),
            )
            split = adjust_prices(
                prices,
                no_cash,
                price_basis="raw",
                convention="split_adjusted",
                anchor=anchor_day,
                on_unresolved=on_unresolved,
            )
            out["split_price_factor"] = split["price_factor"].to_numpy()
            out["split_continuity_break"] = split["continuity_break"].to_numpy()
            if unidentified.any():
                out.loc[unidentified, "split_price_factor"] = float("nan")
        if unidentified.any():
            out.loc[unidentified, ADJUSTED_COLUMNS[:5]] = float("nan")
            out.loc[unidentified, "continuity_break"] = True
            out.loc[unidentified, ["action_coverage", "coverage_reason"]] = [
                "unverified",
                "identity_unresolved",
            ]
        # Reviewed coverage already says the list is complete, so only other rows are marked.
        gaps = out["date"].isin(unlisted_gaps(resolved, factors))
        reviewed = out["action_coverage"].eq("verified")
        gaps &= ~(reviewed & reviewed.shift(fill_value=True))
        out.loc[gaps, "quality_flags"] = [
            ";".join(filter(None, [flags, POSSIBLE_MISSED_ACTION]))
            for flags in out.loc[gaps, "quality_flags"]
        ]
        return out, symbol, used

    def _equity_versions(self) -> dict[str, str]:
        return {
            "parser": PARSER_VERSION,
            "factors": FACTOR_VERSION,
            "coverage": COVERAGE_VERSION,
            "identity": IDENTITY_VERSION,
            "lineage": LINEAGE_VERSION,
        }

    def get_equity_returns(
        self,
        identifiers: str | Iterable[str],
        start: str | date,
        end: str | date,
        *,
        by: str = "symbol",
        series_priority: Iterable[str] = SERIES_PRIORITY,
        known_at: str | datetime | None = None,
        replay: str = "observed",
        reviewed_terms: Iterable[ReviewedTerms | PriceAdjustmentTerms] = (),
        on_unresolved: str = "raise",
        on_unverified_coverage: str = "warn",
        cache: str = "normal",
        on_error: str = "raise",
    ) -> pd.DataFrame:
        """Daily total returns by cash accounting: one row per (query, date) in [start, end].

        `total_return = price_return + dividend_yield`, the return a holder at the previous
        close earned: the price move on the pre-event share basis (splits, bonuses, rights and
        reviewed demergers taken into account) plus the cash dividends going ex that day, as a
        fraction of the price they were set against. This is CRSP's convention; see
        `datasets/equity_returns.py` for the formulas and how they relate to
        `get_equity_prices(adjust="total_return")`.

        Both conventions come from one read of each stock's actions and one factor table, so
        they can't disagree. A return uses only the factors of events going ex between the
        previous row and its own; later events never change it. Which factors were known at a
        past moment is `known_at`'s job, as in `get_equity_prices` (adjusted reads replay with
        `replay="assume_original"`). The first row of each query has no return (widen `start`
        by a session to get one), and nor does a row on a `continuity_break` (an unresolved
        event or an unlinked ISIN change), nor where the stock's action list couldn't be read
        (`action_list_unavailable`). `action_coverage` and `coverage_reason` describe the
        read's whole span, as in `get_equity_prices`. The other options work as there.
        """
        total = self.get_equity_prices(
            identifiers,
            start,
            end,
            adjust="total_return",
            by=by,
            series_priority=series_priority,
            known_at=known_at,
            replay=replay,
            reviewed_terms=reviewed_terms,
            on_unresolved=on_unresolved,
            on_unverified_coverage=on_unverified_coverage,
            cache=cache,
            on_error=on_error,
            _split_factors=True,
        )
        if "split_price_factor" not in total.columns:  # no adjusted rows at all
            total = total.assign(split_price_factor=float("nan"), split_continuity_break=True)
        split = total.assign(
            price_factor=total["split_price_factor"],
            adj_close=total["close"] * total["split_price_factor"],
            continuity_break=total["split_continuity_break"],
        )
        out = cash_total_returns(total, split, by="query")
        # A return the lake couldn't check for corporate actions could hide a split as a crash.
        unchecked = out["coverage_reason"].fillna("").str.contains("action_list_unavailable")
        out.loc[unchecked, RETURN_COLUMNS] = float("nan")
        keep = [
            c
            for c in [
                "query",
                "symbol",
                "isin",
                "lineage_id",
                "date",
                "close",
                *RETURN_COLUMNS,
                "continuity_break",
                "action_coverage",
                "coverage_reason",
                "quality_flags",
            ]
            if c in out.columns
        ]
        result = out[keep].reset_index(drop=True)
        result.attrs.update(
            {
                k: v
                for k, v in total.attrs.items()
                if k not in ("dsc_frame", "adjust", "price_basis")
            },
            dsc_frame="equity_returns",
        )
        return result

    def snapshot_adjusted_equity_prices(
        self,
        identifiers: str | Iterable[str],
        start: str | date,
        end: str | date,
        *,
        convention: str,
        anchor: str | date | None = None,
        by: str = "symbol",
        series_priority: Iterable[str] = SERIES_PRIORITY,
        reviewed_terms: Iterable[ReviewedTerms | PriceAdjustmentTerms] = (),
    ) -> str:
        """Pin everything an equity price read depends on, so it can be reproduced exactly.

        Never fetches: run `get_equity_prices` first. The pin bundles the NSE session files and
        calendar, the corporate-action observations (unless `convention="none"`), the evidence
        manifest digest with the digest of every fact used, the parser, factor, coverage and
        identity versions, the convention, the anchor and a digest of `reviewed_terms`. Reading
        it with `get_equity_prices(..., snapshot_id=pin)` raises HistoryUnavailableError naming
        whatever no longer matches.
        """
        if convention not in ADJUSTMENTS:
            raise ValueError(f"convention must be one of {ADJUSTMENTS}, not {convention!r}")
        terms = list(reviewed_terms)
        frame = self.get_equity_prices(
            identifiers,
            start,
            end,
            adjust=convention,
            by=by,
            series_priority=series_priority,
            anchor=anchor,
            reviewed_terms=terms,
            on_unresolved="flag",
            on_unverified_coverage="flag",
            cache="offline",
        )
        last = max(to_date(end), to_date(anchor)) if anchor is not None else to_date(end)
        price_pin = self.snapshot_nse_equity_prices(start, last)
        ca_pin = None
        if convention != "none" and frame.attrs["ledger_symbols"]:
            ca_pin = self.snapshot(
                CORPORATE_ACTION_OBSERVATIONS,
                keys=[f"NSE:{s}" for s in frame.attrs["ledger_symbols"]],
            )
        return self._cache.bundle_snapshot(
            ADJUSTED_EQUITY_PRICES,
            {NSE_EQUITY_PRICES: price_pin, CORPORATE_ACTION_OBSERVATIONS: ca_pin},
            start=to_date(start).isoformat(),
            end=last.isoformat(),
            convention=convention,
            anchor=to_date(anchor).isoformat() if anchor is not None else None,
            versions=frame.attrs["versions"],
            evidence_digest=frame.attrs["evidence_digest"],
            evidence_facts=frame.attrs["evidence_facts"],
            terms_digest=terms_digest(terms),
            symbol_lineage=_json_safe(frame.attrs.get("symbol_lineage", {})),
        )

    def _read_equity_pin(self, snapshot_id: str, *, adjust, anchor, reviewed_terms):
        """Check a pin against this request and library; return its parts and evidence."""
        pin = self._cache.snapshot_info(snapshot_id)
        kind = pin.get("kind")
        if kind == NSE_EQUITY_PRICES:
            if adjust != "none":
                raise ValueError(
                    "A snapshot_nse_equity_prices pin holds raw files only; pin adjusted reads "
                    "with snapshot_adjusted_equity_prices"
                )
            return snapshot_id, None, None, self.equity_evidence, None
        if kind != ADJUSTED_EQUITY_PRICES:
            if STOCK_DAILY_PRICES in pin.get("datasets", []):
                raise MigrationError(
                    "This pin holds Yahoo stock_daily_prices; read it with get_yahoo_prices"
                )
            raise ValueError("Use a pin from snapshot_adjusted_equity_prices")

        def mismatch(what: str) -> HistoryUnavailableError:
            return HistoryUnavailableError(f"Pin {snapshot_id} can't be reproduced: {what}")

        for name, version in self._equity_versions().items():
            if pin["versions"].get(name) != version:
                raise mismatch(
                    f"it was made with {name} version {pin['versions'].get(name)}; this "
                    f"library has {version}"
                )
        if adjust != pin["convention"]:
            raise mismatch(f"it was made with adjust={pin['convention']!r}, not {adjust!r}")
        wanted = to_date(anchor).isoformat() if anchor is not None else None
        if wanted != pin["anchor"]:
            raise mismatch(f"its anchor is {pin['anchor']}, not {wanted}")
        if terms_digest(reviewed_terms) != pin["terms_digest"]:
            raise mismatch("reviewed_terms differ from those it was made with")
        evidence = self.equity_evidence
        if pin["evidence_facts"] and evidence.digest != pin["evidence_digest"]:
            try:
                evidence = load_equity_evidence(pin["evidence_digest"])
            except EvidenceError as error:
                raise mismatch(f"evidence manifest {pin['evidence_digest']}: {error}") from error
            for fact_id, digest in pin["evidence_facts"].items():
                fact = evidence.all_facts.get(fact_id)
                if fact is None or fact.digest != digest:
                    raise mismatch(f"evidence fact {fact_id} no longer has digest {digest}")
        prices = pin["components"][NSE_EQUITY_PRICES]
        ref_pin = self._cache.snapshot_info(prices)["components"][NSE_CM_BHAVCOPY]
        renames = {k: (v[0], v[1]) for k, v in (pin.get("symbol_lineage") or {}).items()}
        return (
            prices,
            pin["components"].get(CORPORATE_ACTION_OBSERVATIONS),
            ref_pin,
            evidence,
            renames,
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
        evidence: EquityEvidence | None = None,
        observed: bool = False,
        include_published: bool = False,
    ) -> dict:
        """Plan every day, read or fetch its session file, and match the identifiers.

        A weekday the calendar doesn't show closed is *required*: offline or historical reads
        that lack its file fail. A 404 for it is a failure when the calendar shows it open or
        couldn't be read, and unresolved only when the calendar says unknown (or, before 2011,
        has nothing). Weekends without calendar proof stay unresolved. Before 2011 an approved
        session fact makes a day `closed_reviewed` or `open_reviewed`; approved identity
        aliases give rows of files without ISINs their ISIN before matching.
        """
        queries = normalize_identifiers(identifiers, by)
        selected = normalize_series(series)
        evidence = evidence or self.equity_evidence
        sessions_reviewed = {} if observed else session_facts(evidence)
        aliases = [
            a
            for a in ([] if observed else identity_aliases(evidence))
            if (a.symbol if by == "symbol" else a.isin if by == "isin" else security_id(a.isin))
            in queries
        ]
        used_facts: set[str] = set()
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
            elif day.year < CALENDAR_FIRST_YEAR and day in sessions_reviewed:
                reviewed, fact_id = sessions_reviewed[day]
                status = f"{reviewed}_reviewed"
                used_facts.add(fact_id)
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
            elif status in ("closed", "closed_reviewed"):
                record["file_status"] = CLOSED
            elif day == today and not _session_final(now, status, record["session_close_utc"]):
                record["file_status"] = NOT_YET_AVAILABLE
                record["detail"] = "today's file is final only after 18:30 and close + 3 hours"
            return record

        def read(record: dict) -> tuple[dict, pd.DataFrame | None, Exception | None]:
            day = record["date"].date()
            key = {"session": day.isoformat()}
            if record["file_status"] == CLOSED:
                self._check_observed_closure("CM", dataset, source, key, as_of)
                return record, None, None
            status = record["calendar_status"]
            weekday = day.weekday() < 5
            known_open = status in ("open", "open_reviewed")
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
                if status == "calendar_unavailable":
                    record["detail"] += (
                        "; the exchange calendar isn't usable from storage either, so this may "
                        "be a market holiday"
                    )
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
                if historical and known_open:
                    error = _stored_closure_error(key["session"])
                    record.update(file_status=HISTORY_UNAVAILABLE, detail=str(error))
                    return record, None, error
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
        todo = [
            record
            for record in planned
            if record["file_status"] is None or (observed and record["file_status"] == CLOSED)
        ]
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
            today_aliases = aliases_on(aliases, record["date"].date()) if aliases else []
            rows, found = match_session(frame, queries, by, selected, today_aliases)
            used_facts.update(rows["_alias"].dropna())
            matched.append(rows)
            presence += [dict(p, date=record["date"]) for p in found]
        sessions = pd.DataFrame(planned).reindex(columns=SESSION_COLUMNS)
        sessions["rows_in_file"] = sessions["rows_in_file"].astype("Int64")
        presence_frame = pd.DataFrame(
            presence,
            columns=["query", "date", "instrument_status", "symbols", "series", "isins", "bars"],
        )
        bars = build_bars(
            matched, sessions, presence_frame, by=by, include_published=include_published
        )
        return {
            "queries": queries,
            "by": by,
            "series": selected,
            "sessions": sessions,
            "presence": presence_frame,
            "bars": bars,
            "errors": errors,
            "notes": notes,
            "evidence": evidence,
            "used_facts": used_facts,
        }

    def _cm_calendar(
        self, first: date, last: date, *, mode, pin, as_of, strict=True, segment="CM", known_at=None
    ):
        """Calendar rows of one segment (CM unless told) by date, read year by year in one mode.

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
                        a, b, segments=segment, snapshot_id=calendar_pin
                    )
                elif mode == "as_of":
                    frame = self.get_exchange_calendar(a, b, segments=segment, as_of=as_of)
                else:
                    policy = "offline" if mode == "offline" else "normal"
                    frame = self.get_exchange_calendar(a, b, segments=segment, cache=policy)
            except (FetchFailedError, CacheMissError, HistoryUnavailableError) as error:
                if isinstance(error, HistoryUnavailableError) and strict:
                    raise
                notes.append(f"{year}: {segment} calendar unavailable ({type(error).__name__}).")
                unavailable.add(year)
                continue
            if known_at is not None:
                frame = as_known_at(frame, known_at)
            for record in frame.to_dict("records"):
                rows[record["session_date"].date()] = record
        return rows, notes, unavailable

    # ----- NSE F&O contract specifications -----

    def find_fo_contracts(
        self,
        underlying: str | Iterable[str] | None,
        on: str | date,
        *,
        instrument: str | Iterable[str] | None = None,
        expiry: str | date | None = None,
        option_type: str | None = None,
        strike=None,
        cache: str = "normal",
        snapshot_id: str | None = None,
        as_of: str | datetime | None = None,
    ) -> pd.DataFrame:
        """NSE F&O contracts listed for session `on`, including ones that have since expired.

        Evidence for `on` is its F&O bhavcopy and the contract master generated at the end of
        the previous FO session; both whole-market files are fetched once and shared. Pass
        `underlying=None` for every underlying. Filters: instrument (FUTIDX, FUTSTK, OPTIDX,
        OPTSTK), expiry, option_type (CE/PE/CA/PA or call/put) and exact strike. A failed file
        raises; a day outside the archives is logged as `fo_coverage_unresolved`.
        """
        day = to_date(on)
        run = self._fo_run(
            _fo_symbols(underlying), day, day, cache=cache, snapshot_id=snapshot_id, as_of=as_of
        )
        self._raise_fo_failures(run)
        contracts = _filter_fo(
            contracts_frame(run["observations"]), instrument, expiry, option_type, strike
        )
        contracts.attrs["dsc_frame"] = NSE_FO_CONTRACTS
        return contracts

    def resolve_fo_contract(
        self,
        identifier: str | int,
        on: str | date,
        *,
        cache: str = "normal",
        snapshot_id: str | None = None,
        as_of: str | datetime | None = None,
    ) -> FoContract:
        """One contract from a contract ID, contract key, token or trading symbol on session `on`.

        Tokens and trading symbols are dated aliases: NSE reuses tokens for later contracts, so
        they only mean something together with a date. Raises UnknownIdentityError when nothing
        observed on `on` matches and AmbiguousIdentityError when several contracts do; it never
        picks the latest contract.
        """
        day = to_date(on)
        kind, value = _fo_identifier(identifier)
        run = self._fo_run(
            _fo_key_symbols([(kind, value)]),
            day,
            day,
            cache=cache,
            snapshot_id=snapshot_id,
            as_of=as_of,
        )
        self._raise_fo_failures(run)
        return _resolve_fo(run["observations"], kind, value, day)

    def get_fo_contract_specs(
        self,
        contracts,
        on: str | date,
        *,
        known_at: str | datetime | None = None,
        replay: str = "observed",
        resolve_underlying: bool = True,
        cache: str = "normal",
        snapshot_id: str | None = None,
        as_of: str | datetime | None = None,
    ) -> pd.DataFrame:
        """The terms each contract traded under on session `on`, one row per contract.

        `contracts` takes contract IDs, contract keys, tokens, trading symbols, FoContract
        objects or a frame with a `contract_id` column. Every field the dated evidence doesn't
        prove is null, with its reason in `unresolved_fields`. `known_at` defaults to observed
        replay: all file joins select retained revisions committed by that cutoff. Diagnostic
        `replay="assume_original"` uses source-time assumptions on selected archive bytes;
        it does not prove those bytes existed then. `as_of`/`snapshot_id` select revisions.
        Stock underlyings are resolved from that session's CM bhavcopy unless
        `resolve_underlying=False`. See docs/usage.md for every column.
        """
        day = to_date(on)
        moment = to_moment(known_at)
        if replay not in {"observed", "assume_original"}:
            raise ValueError("replay must be 'observed' or 'assume_original'")
        observed = moment is not None and replay == "observed"
        if observed:
            if snapshot_id is not None:
                raise ValueError("known_at cannot be combined with snapshot_id in observed replay")
            if as_of is None:
                as_of = moment
            elif to_utc(as_of) > moment:
                raise ValueError("as_of cannot be later than known_at")
        identifiers = _fo_identifiers(contracts)
        run = self._fo_run(
            _fo_key_symbols(identifiers),
            day,
            day,
            cache=cache,
            snapshot_id=snapshot_id,
            as_of=as_of,
            observed=observed,
            observed_specs_at=moment if observed else None,
        )
        self._raise_fo_failures(run)
        observations = run["observations"]
        opens = session_open(run["calendar"], day)
        if moment is not None:
            # Identity, tokens and trading symbols may come only from files known by then.
            observations = _known_observations(run["parts"].get(day), day, opens, moment)
        chosen = list(
            dict.fromkeys(
                _resolve_fo(observations, kind, value, day, known_at=moment).contract_id
                for kind, value in identifiers
            )
        )
        rows = observations[observations["contract_id"].isin(chosen)]
        calendar = self._fo_expiry_calendar(run, rows, strict=True)
        if moment is not None and calendar:
            frame = pd.DataFrame(calendar.values())
            calendar = {
                record["session_date"].date(): record
                for record in as_known_at(frame, moment).to_dict("records")
            }
        stocks = sorted(
            set(rows.loc[rows["instrument"].isin(["FUTSTK", "OPTSTK"]), "underlying_symbol"])
        )
        if not resolve_underlying:
            underlyings = {symbol: (None, "not_requested", None) for symbol in stocks}
        elif observed and run["sessions"]["session_file_status"].eq(NOT_YET_AVAILABLE).all():
            underlyings = resolve_stock_underlyings(None, stocks, "not_known_at")
        else:
            underlyings = self._fo_underlyings(stocks, day, run, known_at=moment)
        specs = build_specs(
            rows,
            today=run["reference_day"],
            calendar=calendar,
            known_at=moment,
            session_open=opens,
            underlyings=underlyings,
        )
        self._warn_fo_review_stale(specs)
        specs.attrs["dsc_frame"] = "nse_fo_contract_specs"
        specs.attrs["evidence_version"] = FO_EVIDENCE_VERSION
        specs.attrs["replay"] = replay if moment is not None else None
        return specs

    def fo_contract_coverage(
        self,
        underlying: str | Iterable[str] | None,
        start: str | date,
        end: str | date,
        *,
        instrument: str | Iterable[str] | None = None,
        probe_unknown_weekends: bool = False,
        cache: str = "normal",
        snapshot_id: str | None = None,
        as_of: str | datetime | None = None,
    ) -> FoContractCoverage:
        """What the lake can prove about contracts in [start, end], without raising for failed files.

        Same fetching rules as the single-day calls (one bhavcopy and one prior contract master
        per session; offline never fetches). Returns per-day file outcomes, per-contract first
        and last observed sessions, dated token/trading-symbol aliases, amendments between
        observed sessions with reviewed evidence, and every unresolved field with its reason.
        Observed dates are not listing or last-trading dates.
        """
        first, last = to_date(start), to_date(end)
        run = self._fo_run(
            _fo_symbols(underlying),
            first,
            last,
            cache=cache,
            snapshot_id=snapshot_id,
            as_of=as_of,
            strict=False,
            probe_unknown_weekends=probe_unknown_weekends,
        )
        observations = run["observations"]
        if instrument is not None:
            observations = observations[
                observations["instrument"].isin(_fo_instruments(instrument))
            ]
        calendar = self._fo_expiry_calendar(run, observations)
        specs = build_specs(
            observations,
            today=run["reference_day"],
            calendar=calendar,
            underlyings={
                s: (None, "not_resolved_in_coverage", None)
                for s in set(observations["underlying_symbol"])
            },
        )
        self._warn_fo_review_stale(specs)
        return FoContractCoverage(
            sessions=run["sessions"],
            contracts=_fo_contract_summary(observations, specs),
            aliases=alias_intervals(observations),
            amendments=_fo_amendments(observations, calendar, specs),
            unresolved=_fo_unresolved(specs),
            limitations=run["notes"] + list(FO_LIMITATIONS),
        )

    def snapshot_fo_contracts(self, start: str | date, end: str | date) -> str:
        """Pin every stored F&O file, the FO calendar and CM bhavcopies for [start, end].

        Never fetches: run the queries first. Contract masters from 14 days before `start` are
        included, because a session's terms come from the previous session's master. The pin
        records the reviewed-evidence and roll versions; reading it under another version
        raises (roll calls also need the pin to start at their warm-up, `start` - 45 days).
        Each part keeps its own two-version retention.
        """
        first, last = to_date(start), to_date(end)
        if first > last:
            raise ValueError("start must not be after end")
        sessions = self._stored_keys(NSE_FO_SESSION_CONTRACTS, first, last)
        masters = self._stored_keys(NSE_FO_CONTRACT_MASTER, first - timedelta(days=14), last)
        if not sessions and not masters:
            raise CacheMissError(
                f"No NSE F&O file is stored for {first} to {last}; run the F&O queries first"
            )
        components: dict[str, str | None] = {}
        for name, keys in ((NSE_FO_SESSION_CONTRACTS, sessions), (NSE_FO_CONTRACT_MASTER, masters)):
            dataset, source = self._find(name)
            column = dataset.key_columns[0]
            components[name] = (
                self._cache.snapshot([dataset], source, [{column: k} for k in keys])
                if keys
                else None
            )
        cm_sessions = []
        if NSE_CM_BHAVCOPY in self._datasets:
            cm_sessions = self._stored_keys(NSE_CM_BHAVCOPY, first, last)
            if cm_sessions:
                dataset, source = self._find(NSE_CM_BHAVCOPY)
                components[NSE_CM_BHAVCOPY] = self._cache.snapshot(
                    [dataset], source, [{"session": s} for s in cm_sessions]
                )
        components[EXCHANGE_CALENDAR] = None
        if EXCHANGE_CALENDAR in self._datasets:
            try:
                components[EXCHANGE_CALENDAR] = self.snapshot(EXCHANGE_CALENDAR)
            except CacheMissError:
                pass
        gaps = self._fo_reviewed_gaps("normal", None)
        return self._cache.bundle_snapshot(
            NSE_FO_CONTRACTS,
            components,
            start=first.isoformat(),
            end=last.isoformat(),
            sessions=sessions,
            master_files=masters,
            cm_sessions=cm_sessions,
            evidence_version=FO_EVIDENCE_VERSION,
            roll_version=ROLL_VERSION,
            evidence_digest=self.equity_evidence.digest,
            reviewed_gaps=[
                gaps[key]
                for key in sorted(gaps)
                if first <= date.fromisoformat(key) <= last and key not in sessions
            ],
        )

    def get_fo_prices(
        self,
        underlying: str | Iterable[str] | None,
        start: str | date,
        end: str | date,
        *,
        contracts=None,
        instrument: str | Iterable[str] | None = None,
        expiry: str | date | None = None,
        option_type: str | None = None,
        strike=None,
        price_quality: str = "raw",
        with_specs: bool = False,
        resolve_underlying: bool | None = None,
        probe_unknown_weekends: bool = False,
        cache: str = "normal",
        snapshot_id: str | None = None,
        as_of: str | datetime | None = None,
        known_at: str | datetime | None = None,
    ) -> pd.DataFrame:
        """Official daily NSE futures and options bars for [start, end], one row per contract
        and session, including contracts that have since expired.

        Bars come from each session's F&O bhavcopy, the same whole-market file the contract
        queries use, fetched once and shared. `underlying=None` reads every underlying.
        `contracts` takes contract IDs, contract keys, FoContract objects or a frame with
        `contract_id`; tokens and trading symbols are refused because NSE reuses them. Filters
        work as in `find_fo_contracts`. `with_specs=True` adds each session's terms (lot,
        multiplier, tick, settlement method, last trading date) from that session's prior
        contract master; `resolve_underlying` (default True there) controls the CM lookup of
        stock underlyings. A failed file raises; see docs/usage.md for every column.

        `known_at` is a timezone-aware observed-lake cutoff, not exchange release time.
        It selects a retained revision committed by that cutoff (or an earlier `as_of`),
        then admits only proven completed sessions. An unavailable revision raises
        HistoryUnavailableError. It cannot be combined with spec joins or snapshot IDs.
        It does not assign a historical release time to a newly backfilled file.

        `price_quality="flag"` exposes published prices and backtest eligibility.
        `price_quality="strict"` refuses unusable OHLC or unverified session files.
        Settlement remains a valuation field and is never used in the OHLC check.
        """
        check_price_quality_mode(price_quality)
        moment = to_utc(known_at) if known_at is not None else None
        if moment is not None:
            if with_specs:
                raise ValueError("known_at is not supported with with_specs=True")
            if snapshot_id is not None:
                raise ValueError("known_at cannot be combined with snapshot_id")
            if as_of is None:
                as_of = moment
            elif to_utc(as_of) > moment:
                raise ValueError("as_of cannot be later than known_at")
        if resolve_underlying is not None and not with_specs:
            raise ValueError("resolve_underlying applies only with with_specs=True")
        first, last = to_date(start), to_date(end)
        run, sessions, bars, missing = self._fo_price_run(
            underlying,
            contracts,
            first,
            last,
            cache=cache,
            snapshot_id=snapshot_id,
            as_of=as_of,
            probe_unknown_weekends=probe_unknown_weekends,
            with_specs=with_specs,
            strict=True,
            observed=moment is not None,
            include_published=price_quality != "raw",
        )
        self._raise_fo_failures(run)
        unknown = [given for _, given, required in missing if required]
        if unknown and (sessions["file_status"] == VALID).any():
            raise UnknownIdentityError(
                f"No session file between {first} and {last} lists {len(unknown)} requested "
                f"contract(s): {_few(unknown)}. Contracts listed only in a contract master "
                "don't count, and none is guessed"
            )
        bars = _filter_fo(bars, instrument, expiry, option_type, strike)
        if moment is not None:
            uncertain = bars["session_close_utc"].isna()
            if uncertain.any():
                days = sorted(set(bars.loc[uncertain, "session_date"].dt.strftime("%Y-%m-%d")))
                raise SourceAvailabilityUnknownError(
                    "Cannot prove session completion for NSE F&O sessions "
                    f"{_few(days)} at {moment}: retained calendar hours are unavailable. "
                    "Inspect fo_price_coverage and the retained exchange_calendar; "
                    "missing evidence cannot be returned as an empty price selection"
                )
            known = (
                bars["availability_basis"].eq("lake_commit")
                & bars["available_at"].le(moment)
                & bars["session_close_utc"].le(moment)
            )
            bars = bars.loc[known.fillna(False)]
        if with_specs:
            bars = self._fo_join_specs(
                bars, run, resolve_underlying=resolve_underlying is not False
            )
        bars.attrs.update({"dsc_frame": NSE_FO_PRICES, "price_basis": "raw", "granularity": "1d"})
        if with_specs:
            bars.attrs["evidence_version"] = FO_EVIDENCE_VERSION
        return _nse_price_quality(bars, sessions, price_quality, derivatives=True)

    def fo_price_coverage(
        self,
        underlying: str | Iterable[str] | None,
        start: str | date,
        end: str | date,
        *,
        contracts=None,
        instrument: str | Iterable[str] | None = None,
        expiry: str | date | None = None,
        option_type: str | None = None,
        strike=None,
        probe_unknown_weekends: bool = False,
        cache: str = "normal",
        snapshot_id: str | None = None,
        as_of: str | datetime | None = None,
    ) -> FoPriceCoverage:
        """What the lake can prove about F&O prices in [start, end], without raising for failed
        or expired files.

        Same selection and fetching rules as `get_fo_prices` (one session file per day, no
        contract masters). A requested contract no session file lists is reported as
        `not_observed` rather than raised. `summary` describes the whole-market files;
        `contracts` and `gaps` describe each contract inside its observed span.
        """
        first, last = to_date(start), to_date(end)
        run, sessions, bars, missing = self._fo_price_run(
            underlying,
            contracts,
            first,
            last,
            cache=cache,
            snapshot_id=snapshot_id,
            as_of=as_of,
            probe_unknown_weekends=probe_unknown_weekends,
            with_specs=False,
            strict=False,
        )
        bars = _filter_fo(bars, instrument, expiry, option_type, strike)
        unseen = [(cid, given) for cid, given, _ in missing]
        return build_fo_price_coverage(sessions, bars, unseen, run["notes"])

    # ----- Futures rolls and continuous series -----

    def get_fo_roll_map(
        self,
        underlying: str,
        start: str | date,
        end: str | date,
        *,
        rule: str = "expiry",
        sessions_before: int = 0,
        probe_unknown_weekends: bool = False,
        cache: str = "normal",
        snapshot_id: str | None = None,
        as_of: str | datetime | None = None,
    ) -> pd.DataFrame:
        """Which future of `underlying` to hold on each session in [start, end], and when to
        switch, decided only from earlier sessions (see docs/usage.md for every column).

        `rule="expiry"` rolls once at most `sessions_before` FO sessions provably remain before
        the held contract's last trading date; `rule="open_interest"` rolls on a crossover of
        `open_interest_contracts`, backed by the expiry rule. A warm-up of `ROLL_WARMUP_DAYS`
        before `start` is read so rows don't depend on `start`. Index and stock futures.
        `as_of` is refused (it can't reproduce the roll and evidence versions); pin instead.
        """
        check_roll_options(rule, sessions_before)
        inputs = self._fo_roll_inputs(
            underlying, start, end, cache, snapshot_id, as_of, probe_unknown_weekends
        )
        if inputs is None:
            return empty_frame(
                ROLL_MAP_SCHEMA, self._roll_attrs(NSE_FO_ROLL_MAP, rule, sessions_before)
            )
        frame = build_roll_map(inputs, rule=rule, sessions_before=sessions_before)
        self._warn_roll_provisional(frame)
        return frame

    def get_continuous_futures(
        self,
        underlying: str,
        start: str | date,
        end: str | date,
        *,
        units: int,
        rule: str = "expiry",
        sessions_before: int = 0,
        adjustment: str = "none",
        probe_unknown_weekends: bool = False,
        cache: str = "normal",
        snapshot_id: str | None = None,
        as_of: str | datetime | None = None,
    ) -> pd.DataFrame:
        """The roll map plus settlement PnL at a constant exposure of `units` underlying units
        and a forward-anchored continuous price (`adjustment` none, difference or ratio).

        Index futures only: stock futures need NSE's corporate-action adjustments as reviewed
        evidence first (DSC-43). Outputs are theoretical settlement rebalances, never fills.
        `units` is at most 100,000,000; `as_of` is refused, pin instead.
        """
        check_roll_options(rule, sessions_before)
        check_continuous_options(units, adjustment)
        inputs = self._fo_roll_inputs(
            underlying, start, end, cache, snapshot_id, as_of, probe_unknown_weekends
        )
        if inputs is None:
            attrs = self._roll_attrs(NSE_CONTINUOUS_FUTURES, rule, sessions_before)
            return empty_frame(CONTINUOUS_SCHEMA, {**attrs, "adjustment": adjustment})
        if set(inputs.bars["instrument"]) == {"FUTSTK"}:
            raise ValueError(
                f"Continuous series and PnL cover index futures only; "
                f"{inputs.bars['underlying_symbol'].iloc[0]} is a stock future, whose NSE "
                f"corporate-action adjustments are not reviewed evidence yet "
                f"({STOCK_FUTURES_FOLLOW_UP}). get_fo_roll_map works for it."
            )
        frame = build_continuous_futures(
            inputs, units=units, rule=rule, sessions_before=sessions_before, adjustment=adjustment
        )
        self._warn_roll_provisional(frame)
        fractional = frame[frame["contracts_not_whole"]]
        if not fractional.empty:
            logger.warning(
                "fo_fractional_contracts: %s session(s) hold %s units as a non-whole number of "
                "contracts (e.g. %s on %s); Indian futures trade only whole contracts, so the "
                "position is theoretical there",
                len(fractional),
                units,
                round(float(fractional["contracts_held"].iloc[0]), 6),
                fractional["session_date"].iloc[0].date(),
                extra={
                    "event": "fo_fractional_contracts",
                    "dataset": NSE_CONTINUOUS_FUTURES,
                    "sessions": [str(d.date()) for d in fractional["session_date"]],
                    "contracts_held": [float(c) for c in fractional["contracts_held"]],
                    "units_per_contract": [int(u) for u in fractional["units_per_contract"]],
                },
            )
        return frame

    def _roll_attrs(self, kind: str, rule: str, sessions_before: int) -> dict:
        inputs = RollInputs(
            pd.DataFrame(), {}, pd.DataFrame(), date.min, date.min, FO_EVIDENCE_VERSION
        )
        return frame_attrs(kind, inputs, rule, sessions_before)

    def _warn_roll_provisional(self, frame: pd.DataFrame) -> None:
        provisional = frame[frame["provisional"]]
        if provisional.empty:
            return
        logger.warning(
            "fo_roll_provisional: %s row(s) decide on sessions the lake's calendar doesn't have "
            "yet (after today or an unavailable year); they can change once those days are "
            "stored",
            len(provisional),
            extra={
                "event": "fo_roll_provisional",
                "dataset": frame.attrs.get("dsc_frame"),
                "sessions": [str(d.date()) for d in provisional["session_date"]],
            },
        )

    def _fo_range_may_trade(self, first: date, last: date, cache, snapshot_id, as_of) -> bool:
        """False only when the FO calendar proves every day of [first, last] closed."""
        if snapshot_id is not None:
            pin = self._cache.snapshot_info(snapshot_id)
            mode = "snapshot"
        else:
            pin, mode = None, "as_of" if as_of is not None else cache
        rows, _, _ = self._cm_calendar(
            first, last, mode=mode, pin=pin, as_of=as_of, strict=False, segment="FO"
        )
        days = [first + timedelta(days=n) for n in range((last - first).days + 1)]
        return not all(
            rows.get(day) is not None and rows[day]["trading_status"] == "closed" for day in days
        )

    def _fo_roll_inputs(
        self, underlying, start, end, cache, snapshot_id, as_of, probe_unknown_weekends
    ) -> RollInputs | None:
        """One underlying's futures bars with terms, calendar and amendments, from the warm-up
        start; None when the range has no session at all (e.g. a weekend)."""
        if not isinstance(underlying, str) or not underlying.strip():
            raise ValueError("underlying must be one symbol, e.g. 'NIFTY'")
        if as_of is not None:
            raise ValueError(
                "Roll calls don't take as_of: it reproduces the stored files but not the roll "
                "rules or reviewed evidence of that time, so the result could silently differ. "
                "Pin with snapshot_fo_contracts (it records ROLL_VERSION and the evidence "
                "version) and pass snapshot_id"
            )
        symbol = clean_fo_symbol(underlying.strip().upper().removeprefix("NSE:"))
        first, last = to_date(start), to_date(end)
        if first > last:
            raise ValueError("start must not be after end")
        if first < ROLLS_FROM:
            raise ValueError(
                f"Rolls start at {ROLLS_FROM}: legacy F&O unit conventions before 2015 are "
                "unaudited"
            )
        warm = max(first - timedelta(days=ROLL_WARMUP_DAYS), ROLLS_FROM)
        if not self._fo_range_may_trade(first, last, cache, snapshot_id, as_of):
            return None  # e.g. a weekend: no session, so no warm-up is read either
        if snapshot_id is not None:
            pin = self._cache.snapshot_info(snapshot_id)
            if pin.get("kind") == NSE_FO_CONTRACTS:
                if pin.get("roll_version") != ROLL_VERSION:
                    raise ValueError(
                        f"The pin was made under roll version {pin.get('roll_version')}; this "
                        f"library has {ROLL_VERSION}, so its roll maps can't be reproduced. "
                        "Pin again with snapshot_fo_contracts"
                    )
                if warm < date.fromisoformat(pin["start"]):
                    raise ValueError(
                        f"A roll query from {first} reads a warm-up from {warm}; the pin covers "
                        f"{pin['start']} to {pin['end']}. Pin from {warm}"
                    )
        run = self._fo_run(
            {symbol},
            warm,
            last,
            cache=cache,
            snapshot_id=snapshot_id,
            as_of=as_of,
            strict=True,
            probe_unknown_weekends=probe_unknown_weekends,
            coverage_call="fo_price_coverage",
            instruments=FUTURES,
        )
        self._raise_fo_failures(run)
        sessions = self._fo_price_sessions(run)
        bars = build_fo_bars(_fo_session_rows(run), sessions)
        bars = bars[bars["instrument"].isin(FUTURES)].reset_index(drop=True)
        valid = sessions["file_status"] == VALID
        in_range = sessions["date"] >= pd.Timestamp(first)
        # Known from the warm-up is known: an underlying gone from `start` on still gets its
        # break rows, the same ones an earlier start returns.
        if bars.empty:
            if (valid & in_range).any():
                raise UnknownIdentityError(
                    f"No valid session file between {warm} and {last} lists a future on "
                    f"{symbol}; nothing is guessed"
                )
            return None
        if bars["instrument"].nunique() > 1:
            raise ValueError(f"{symbol} has both index and stock futures; pass one underlying")
        bars = self._fo_join_specs(bars, run, resolve_underlying=False)
        observations = run["observations"]
        observations = observations[observations["instrument"].isin(FUTURES)]
        calendar = self._fo_expiry_calendar(run, observations, strict=True)
        specs = build_specs(
            observations,
            today=run["reference_day"],
            calendar=calendar,
            underlyings={
                s: (None, NOT_REQUESTED, None) for s in set(observations["underlying_symbol"])
            },
        )
        masters = {
            row.date.date(): (row.master_sha256, row.master_available_at)
            for row in run["sessions"].itertuples()
            if isinstance(row.master_sha256, str)
        }
        lineage = {}
        for row in sessions[valid].itertuples():
            committed = row.available_at is not None and not pd.isna(row.available_at)
            lineage[row.date.date()] = {
                "evidence_url": row.evidence_url,
                "evidence_sha256": row.evidence_sha256,
                "revision_id": row.revision_id,
                "available_at": row.available_at if committed else row.fetched_at,
                "availability_basis": "lake_commit" if committed else "lake_receipt",
            }
        unproven = sessions["file_status"].isin(UNRESOLVED_STATUSES) & (
            sessions["calendar_status"] != "closed"
        )
        return RollInputs(
            bars=bars,
            calendar=calendar,
            amendments=_fo_amendments(observations, calendar, specs),
            start=first,
            today=run["reference_day"],
            evidence_version=FO_EVIDENCE_VERSION,
            masters=masters,
            sessions=lineage,
            unresolved_days=frozenset(d.date() for d in sessions.loc[unproven, "date"]),
        )

    def _fo_price_run(
        self,
        underlying,
        contracts,
        first: date,
        last: date,
        *,
        cache,
        snapshot_id,
        as_of,
        probe_unknown_weekends,
        with_specs,
        strict,
        observed=False,
        include_published=False,
    ):
        """(run, sessions table, bars of the requested contracts, requested but unseen).

        Identity is checked against session-file rows only; master-only contracts never count.
        `missing` holds (contract_id, as given, required) for requested contracts no session
        file listed. A bare contract ID that a stored file lists under another underlying
        raises ValueError, as a contract key on another underlying does.
        """
        symbols, wanted = _fo_price_selection(underlying, contracts)
        run = self._fo_run(
            symbols,
            first,
            last,
            cache=cache,
            snapshot_id=snapshot_id,
            as_of=as_of,
            strict=strict,
            probe_unknown_weekends=probe_unknown_weekends,
            masters=with_specs,
            require_evidence_version=with_specs,
            coverage_call="fo_price_coverage",
            observed=observed,
        )
        sessions = self._fo_price_sessions(run)
        bars = build_fo_bars(_fo_session_rows(run), sessions, include_published=include_published)
        missing = []
        if wanted:
            seen = set(bars["contract_id"])
            missing = [
                (cid, e["key"] or e["given"], e["required"])
                for cid, e in wanted.items()
                if cid not in seen
            ]
            bars = bars[bars["contract_id"].isin(set(wanted))]
            unplaced = [cid for cid, _, _ in missing if wanted[cid]["symbol"] is None]
            if underlying is not None and unplaced:
                elsewhere = self._fo_listed_elsewhere(run, sessions, unplaced)
                if elsewhere:
                    cid, symbol = next(iter(elsewhere.items()))
                    raise ValueError(
                        f"Contract {wanted[cid]['given']} is on {symbol}, which is not among "
                        f"underlying {sorted(symbols)}"
                    )
        return run, sessions, bars, missing

    def _fo_listed_elsewhere(self, run: dict, sessions: pd.DataFrame, ids: list[str]) -> dict:
        """contract_id -> underlying for `ids` that a valid stored session file lists.

        Only for the error path: the run kept just the requested underlyings, so the files are
        read again in the run's mode (offline for live reads; they are stored by now).
        """
        wanted, found = set(ids), {}
        mode = run["mode"] if run["mode"] in ("snapshot", "as_of") else "offline"
        for day in sessions.loc[sessions["file_status"] == VALID, "date"]:
            result = self._fo_read(
                NSE_FO_SESSION_CONTRACTS,
                pd.Timestamp(day).date().isoformat(),
                mode=mode,
                pin=run["pin"],
                as_of=run["as_of"],
                required=True,
                expected=True,
                probe=False,
            )
            frame = result["frame"]
            if frame is None:
                continue
            rows = frame[frame["contract_id"].isin(wanted - set(found))]
            found.update(zip(rows["contract_id"], rows["underlying_symbol"], strict=True))
            if len(found) == len(wanted):
                break
        return found

    def _fo_join_specs(self, bars: pd.DataFrame, run: dict, *, resolve_underlying: bool):
        """Bars plus each (contract, session)'s terms, built from the same run.

        A run without sessions (e.g. a weekend) has untyped empty observations that can't be
        merged on dates, so empty bars join the typed empty specs instead. `merge` drops
        `attrs`; the bars' metadata (units, currency, ...) is carried over.
        """
        keys = ["contract_id", "session_date"]
        if bars.empty:
            specs = build_specs(bars.iloc[0:0], today=run["reference_day"])
        else:
            observations = run["observations"].merge(bars[keys], on=keys, how="inner")
            specs = self._fo_specs_by_session(
                run, observations, resolve_underlying=resolve_underlying
            )
            self._warn_fo_review_stale(specs)
        joined = bars.merge(specs[[*keys, *SPEC_JOIN_COLUMNS]], on=keys, how="left")
        joined = joined.loc[:, [*bars.columns, *SPEC_JOIN_COLUMNS]]
        joined.attrs = dict(bars.attrs)
        return joined

    def _fo_specs_by_session(
        self, run: dict, observations: pd.DataFrame, *, resolve_underlying: bool
    ) -> pd.DataFrame:
        """`build_specs` once per session of one run: that session's prior master, calendar
        and (when `resolve_underlying`) CM bhavcopy, each read once. Never calls the public
        single-session spec query in a loop."""
        if observations.empty:
            return build_specs(observations, today=run["reference_day"])
        calendar = self._fo_expiry_calendar(run, observations, strict=True)
        frames = []
        for stamp, rows in observations.groupby("session_date", sort=True):
            day = pd.Timestamp(stamp).date()
            stocks = sorted(
                set(rows.loc[rows["instrument"].isin(["FUTSTK", "OPTSTK"]), "underlying_symbol"])
            )
            if resolve_underlying:
                underlyings = self._fo_underlyings(stocks, day, run)
            else:
                underlyings = {symbol: (None, "not_requested", None) for symbol in stocks}
            frames.append(
                build_specs(
                    rows,
                    today=run["reference_day"],
                    calendar=calendar,
                    session_open=session_open(calendar, day),
                    underlyings=underlyings,
                )
            )
        return pd.concat(frames, ignore_index=True)

    def _fo_expiry_calendar(
        self, run: dict, observations: pd.DataFrame, *, strict: bool = False
    ) -> dict:
        """The run's FO calendar plus the weeks around each past expiry, read in the run's mode.

        With `strict`, an expired pinned or as_of calendar raises instead of leaving the expiry
        checks unresolved, so a reproduced spec can't silently lose its calendar evidence.
        """
        calendar = dict(run["calendar"])
        expiries = {pd.Timestamp(e).date() for e in observations["expiry_date"]}
        past = [e for e in expiries if e <= run["reference_day"]]
        if past:
            extra, _, _ = self._cm_calendar(
                min(past) - timedelta(days=14),
                min(max(_month_end(e) for e in past), run["reference_day"]),
                mode=run["mode"],
                pin=run["pin"],
                as_of=run["as_of"],
                strict=strict,
                segment="FO",
            )
            calendar.update(extra)
        return calendar

    def _warn_fo_review_stale(self, specs: pd.DataFrame) -> None:
        """Say once when terms rely on F&O rules nobody re-reviewed after REVIEWED_THROUGH."""
        if specs.empty or not (specs["session_date"] > pd.Timestamp(FO_REVIEWED_THROUGH)).any():
            return
        self._warn_once(
            ("fo_evidence_review_stale",),
            "fo_evidence_review_stale",
            f"F&O sessions after {FO_REVIEWED_THROUGH} rely on reviewed rules (value per point, "
            "lot revisions, expiry weekdays) that nobody has re-audited; a later circular may "
            "have changed them (docs/catalogue.md#ownership-and-permitted-use)",
            dataset=NSE_FO_CONTRACTS,
            reviewed_through=str(FO_REVIEWED_THROUGH),
        )

    def _stored_keys(self, name: str, first: date, last: date) -> list[str]:
        dataset, source = self._find(name)
        stored = self._cache.summary(dataset, source)
        return sorted(
            key
            for key, current in zip(stored["key"], stored["is_current"], strict=True)
            if bool(current) and first <= date.fromisoformat(key) <= last
        )

    def _fo_run(
        self,
        symbols,
        first: date,
        last: date,
        *,
        cache,
        snapshot_id,
        as_of,
        strict=True,
        probe_unknown_weekends=False,
        masters=True,
        require_evidence_version=True,
        coverage_call="fo_contract_coverage",
        instruments=None,
        observed=False,
        observed_specs_at=None,
    ) -> dict:
        """Plan each day, read its bhavcopy and previous-session master, and merge them.

        A weekday the FO calendar doesn't show closed is required, as for equity bars. The
        master for session S is the one dated P(S), the previous open FO session; it is read
        only when the calendar shows S open (or S's own file is valid) and P(S) is known.

        `masters=False` (price-only reads) asks for no master: its status is `not_requested`,
        never unresolved or failed, and `parts[day]` is `(session, meta, None, None)`.
        `require_evidence_version=False` reads a pin made under another reviewed-evidence
        version, because raw session-file prices don't depend on it. `coverage_call` is the
        report the `fo_coverage_unresolved` warning points to. Each file is narrowed to
        `symbols` (and `instruments`, if given) as soon as it is read, so memory stays flat
        over long ranges.
        """
        if first > last:
            raise ValueError("start must not be after end")
        if cache not in ("normal", "refresh", "offline"):
            raise ValueError("cache must be 'normal', 'refresh' or 'offline'")
        if snapshot_id is not None and as_of is not None:
            raise ValueError("Use snapshot_id or as_of, not both")
        if (snapshot_id is not None or as_of is not None) and cache == "refresh":
            raise ValueError("Historical reads never refresh or fetch")
        session_dataset, session_source = self._find(NSE_FO_SESSION_CONTRACTS)
        self._find(NSE_FO_CONTRACT_MASTER)
        pin, mode = None, cache
        now = self._clock()
        reference_day = now.astimezone(session_dataset.timezone).date()
        if snapshot_id is not None:
            pin = self._cache.snapshot_info(snapshot_id)
            if pin.get("kind") != NSE_FO_CONTRACTS:
                raise ValueError("Use a pin from snapshot_fo_contracts")
            if require_evidence_version and pin.get("evidence_version") != FO_EVIDENCE_VERSION:
                raise ValueError(
                    f"The pin was made under F&O evidence version {pin.get('evidence_version')}; "
                    f"this library has {FO_EVIDENCE_VERSION}, so its terms can't be reproduced"
                )
            if first < date.fromisoformat(pin["start"]) or last > date.fromisoformat(pin["end"]):
                raise ValueError(
                    f"The pin covers {pin['start']} to {pin['end']}; {first} to {last} is outside"
                )
            mode = "snapshot"
            reference_day = pd.Timestamp(pin["created_at"]).tz_convert(INDIA).date()
        elif as_of is not None:
            mode = "as_of"
            moment = pd.Timestamp(as_of)
            if moment.tzinfo is None:
                raise ValueError("as_of must be timezone-aware, e.g. '2024-10-26T00:00+05:30'")
            reference_day = moment.tz_convert(INDIA).date()
        historical = mode in ("snapshot", "as_of")
        today = date.max if historical else reference_day
        calendar, notes, unavailable = self._cm_calendar(
            first - timedelta(days=14) if masters else first,
            min(last, today),
            mode=mode,
            pin=pin,
            as_of=as_of,
            strict=strict,
            segment="FO",
            known_at=observed_specs_at,
        )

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
                "session_file_status": None,
                "master_file_status": None,
                "master_file_date": None,
                "detail": None,
            }
            close = row["close_utc"] if row is not None else pd.NaT
            if day > today:
                record["session_file_status"] = FUTURE
            elif day < FO_SEGMENT_FROM:
                record["session_file_status"] = BEFORE_SEGMENT
            elif status == "closed":
                record["session_file_status"] = CLOSED
            elif observed_specs_at is not None and pd.notna(close) and close > observed_specs_at:
                record["session_file_status"] = NOT_YET_AVAILABLE
            elif day == today and not _session_final(now, status, close):
                record["session_file_status"] = NOT_YET_AVAILABLE
            if day > today:
                record["master_file_status"] = FUTURE
            elif status == "closed":
                record["master_file_status"] = CLOSED
            elif day <= MASTER_ARCHIVE_FROM:
                record["master_file_status"] = BEFORE_ARCHIVE
            elif status != "open":
                record["master_file_status"] = PREVIOUS_SESSION_UNKNOWN
            else:
                previous, reason = previous_open_session(calendar, day)
                if previous is None:
                    record["master_file_status"] = reason
                elif previous < MASTER_ARCHIVE_FROM:
                    record["master_file_status"] = BEFORE_ARCHIVE
                else:
                    record["master_file_date"] = previous.isoformat()
            if not masters:
                record["master_file_status"], record["master_file_date"] = NOT_REQUESTED, None
            return record

        days = [first + timedelta(days=n) for n in range((last - first).days + 1)]
        planned = [plan(day) for day in days]
        open_sessions = {
            r["date"].date().isoformat() for r in planned if r["calendar_status"] == "open"
        }
        closed_sessions = {
            r["date"].date().isoformat()
            for r in planned
            if observed and r["session_file_status"] == CLOSED
        }
        session_jobs = [
            (
                NSE_FO_SESSION_CONTRACTS,
                r["date"].date().isoformat(),
                r["calendar_status"] == "open" or r["date"].weekday() < 5,
                r["calendar_status"] == "open"
                or (r["calendar_status"] == "calendar_unavailable" and r["date"].weekday() < 5),
            )
            for r in planned
            if r["session_file_status"] is None or r["date"].date().isoformat() in closed_sessions
        ]
        master_jobs = [
            (NSE_FO_CONTRACT_MASTER, key, True, True)
            for key in sorted({r["master_file_date"] for r in planned if r["master_file_date"]})
        ]
        jobs = session_jobs + master_jobs

        gaps = {} if observed else self._fo_reviewed_gaps(mode, pin)

        def read(job):
            name, key, required, expected = job
            if name == NSE_FO_SESSION_CONTRACTS and key in closed_sessions:
                self._check_observed_closure(
                    "FO", session_dataset, session_source, {"session": key}, as_of
                )
                return job, None
            result = self._fo_read(
                name,
                key,
                mode=mode,
                pin=pin,
                as_of=as_of,
                required=required,
                expected=expected,
                probe=probe_unknown_weekends,
                gap=gaps.get(key) if name == NSE_FO_SESSION_CONTRACTS else None,
            )
            if (
                historical
                and name == NSE_FO_SESSION_CONTRACTS
                and result["status"] == STORED_EMPTY
                and key in open_sessions
            ):
                error = _stored_closure_error(key)
                result.update(status=HISTORY_UNAVAILABLE, detail=str(error), error=error)
            frame = result["frame"]
            if frame is not None and symbols is not None:
                # Keep only what was asked for: holding every whole-market file until the run
                # ends made memory grow with the range (4.4 GiB for a 40-session roll call).
                frame = _only(frame, symbols)
            if frame is not None and instruments is not None:
                frame = frame[frame["instrument"].isin(instruments)]
            result["frame"] = frame
            return job, result

        workers = max(1, min(self.settings.max_parallel_fetches, len(jobs) or 1))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            results = dict(((job[0], job[1]), result) for job, result in pool.map(read, jobs))
        errors: dict[str, Exception] = {}
        observations = []
        parts: dict[date, tuple] = {}
        for record in planned:
            day = record["date"].date()
            session = results.get((NSE_FO_SESSION_CONTRACTS, day.isoformat()))
            master = (
                results.get((NSE_FO_CONTRACT_MASTER, record["master_file_date"]))
                if record["master_file_date"]
                else None
            )
            for prefix, result in (("session", session), ("master", master)):
                if result is None:
                    continue
                record[f"{prefix}_file_status"] = result["status"]
                for key in ("url", "sha256", "revision_id", "fetched_at", "available_at"):
                    record[f"{prefix}_{key}"] = result["meta"].get(key)
                record[f"{prefix}_rows_in_file"] = result["rows"]
                if result["detail"]:
                    detail = f"{prefix}: {result['detail']}"
                    record["detail"] = (
                        f"{record['detail']}; {detail}" if record["detail"] else detail
                    )
                if result["error"] is not None and result["status"] in FAILED_STATUSES:
                    errors[f"{day} {prefix}"] = result["error"]
            if session is not None:
                record["session_file_format"] = session["meta"].get("file_format")
            session_frame = session["frame"] if session else None
            master_frame = master["frame"] if master else None
            if session_frame is None and record["calendar_status"] != "open":
                master_frame = None
            if symbols is not None:
                session_frame = _only(session_frame, symbols)
                master_frame = _only(master_frame, symbols)
            if session_frame is not None or master_frame is not None:
                parts[day] = (
                    session_frame,
                    session["meta"] if session_frame is not None else None,
                    master_frame,
                    dict(master["meta"], file_date=record["master_file_date"])
                    if master_frame is not None
                    else None,
                )
                observations.append(merge_observations(day, *_parts_in_order(parts[day])))
        sessions = pd.DataFrame(planned).reindex(columns=FO_SESSION_COLUMNS)
        for column in ("session_rows_in_file", "master_rows_in_file"):
            sessions[column] = sessions[column].astype("Int64")
        observations = [o for o in observations if not o.empty]
        frame = (
            pd.concat(observations, ignore_index=True)
            if observations
            else merge_observations(first, None, None)
        )
        unresolved = sessions[
            sessions["session_file_status"].isin(UNRESOLVED_STATUSES)
            | sessions["master_file_status"].isin(UNRESOLVED_STATUSES | FO_UNRESOLVED_STATUSES)
        ]
        if not unresolved.empty:
            logger.warning(
                "fo_coverage_unresolved: %s day(s) lack a session file or prior contract master "
                "without proof that none exists; fields from them stay unresolved. See %s",
                len(unresolved),
                coverage_call,
                extra={
                    "event": "fo_coverage_unresolved",
                    "dataset": NSE_FO_CONTRACTS,
                    "days": [str(d.date()) for d in unresolved["date"]],
                },
            )
        return {
            "sessions": sessions,
            "observations": frame,
            "parts": parts,
            "calendar": calendar,
            "errors": errors,
            "notes": notes,
            "mode": mode,
            "pin": pin,
            "as_of": as_of,
            "reference_day": reference_day,
        }

    def _check_observed_closure(self, segment, dataset, source, key, as_of) -> None:
        """A closed day needs no file, but visible positive volume contradicts closure."""
        if not self._cache.has_history(dataset, source, key):
            return
        retained = self._cache.history(dataset, source, [key])
        commits = pd.to_datetime(
            retained.loc[retained["rows"] > 0, "published_at"], format="ISO8601", utc=True
        )
        for committed in commits[commits <= to_utc(as_of)]:
            # A later empty entry is a closure marker and cannot disprove retained trades.
            try:
                rows = self._cache.historical(dataset, source, [key], None, None, as_of=committed)
            except HistoryUnavailableError:
                continue  # This revision left retention while the file was being checked.
            traded = rows["volume"].gt(0).fillna(False)
            if traded.any():
                raise SessionEvidenceConflictError(
                    segment, key["session"], rows.loc[traded, "evidence_sha256"].iloc[0]
                )

    def _fo_price_sessions(self, run: dict) -> pd.DataFrame:
        """The run's session-file outcomes per day in the equity `SESSION_COLUMNS` shape.

        Master columns are dropped; session hours come from the run's FO calendar rows (null
        without a row or reviewed hours). `FO_SESSION_COLUMNS` itself is left unchanged.
        """
        sessions = run["sessions"].rename(columns=FO_PRICE_SESSION_RENAMES)
        calendar = run["calendar"]

        def hours(day, column):
            row = calendar.get(pd.Timestamp(day).date())
            value = None if row is None else row.get(column)
            return pd.NaT if value is None or pd.isna(value) else pd.Timestamp(value)

        for target, column in (
            ("session_open_utc", "open_utc"),
            ("session_close_utc", "close_utc"),
        ):
            sessions[target] = pd.to_datetime(
                [hours(day, column) for day in sessions["date"]], utc=True
            )
        sessions = sessions.reindex(columns=SESSION_COLUMNS)
        sessions["rows_in_file"] = sessions["rows_in_file"].astype("Int64")
        return sessions.reset_index(drop=True)

    def _fo_reviewed_gaps(self, mode: str, pin: dict | None) -> dict[str, dict]:
        """Session date -> reviewed provider gap, from the pin when reading one.

        A pin applies exactly the gaps it recorded, so a pin made before gaps existed keeps its
        meaning, and a later evidence change can't alter a pinned read.
        """
        if mode == "snapshot":
            return {g["key"]: g for g in (pin or {}).get("reviewed_gaps") or []}
        found = self.equity_evidence.source_file_gaps(NSE_FO_SESSION_CONTRACTS)
        return {key: {"key": key, "fact_id": fact.fact_id} for key, fact in found.items()}

    def _fo_read(
        self, name, key_value, *, mode, pin, as_of, required, expected, probe, gap=None
    ) -> dict:
        """`_fo_read_file`, then a reviewed provider gap for a file that is missing (not bad).

        Every read mode lands here when the file was never stored: a live 404 on an open day,
        offline `not_stored`, `as_of` history and a pin that recorded the gap. A file NSE
        publishes later is still fetched and stored normally, since the gap only relabels a
        missing file.
        """
        result = self._fo_read_file(
            name,
            key_value,
            mode=mode,
            pin=pin,
            as_of=as_of,
            required=required,
            expected=expected,
            probe=probe,
        )
        if gap is None or result["frame"] is not None or result["status"] not in GAP_STATUSES:
            return result
        dataset, source = self._find(name)
        key = {dataset.key_columns[0]: key_value}
        if (
            mode == "snapshot"
            or result["status"] == ARCHIVE_MISSING_OPEN
            or not self._cache.has_history(dataset, source, key)
        ):
            result.update(
                status=PROVIDER_GAP_REVIEWED,
                error=None,
                detail=f"NSE has no file for this open session; reviewed gap {gap['fact_id']}",
            )
        return result

    def _fo_read_file(
        self, name, key_value, *, mode, pin, as_of, required, expected, probe
    ) -> dict:
        """Read or fetch one F&O file item, mapping every outcome to a file status."""
        dataset, source = self._find(name)
        key = {dataset.key_columns[0]: key_value}
        result = {"status": None, "frame": None, "error": None, "detail": None, "rows": None}
        result["meta"] = {}
        try:
            if mode == "snapshot":
                listed = (
                    pin["sessions"] if name == NSE_FO_SESSION_CONTRACTS else pin["master_files"]
                )
                component = pin["components"].get(name)
                if component is None or key_value not in listed:
                    result["status"] = NOT_IN_SNAPSHOT if required else UNKNOWN_NOT_STORED
                    return result
                frame = self._cache.historical(
                    dataset, source, [key], None, None, snapshot_id=component
                )
            elif mode == "as_of":
                frame = self._cache.historical(dataset, source, [key], None, None, as_of=as_of)
            else:
                policy = mode
                if mode != "offline" and not required and not probe:
                    policy = "offline"
                try:
                    frame = self._cache.get(
                        [dataset], source, [key], None, None, cache=policy, on_error="raise"
                    )
                except CacheMissError:
                    if policy == "offline" and mode != "offline":
                        result["status"] = UNKNOWN_NOT_PROBED
                        result["detail"] = "calendar-unknown weekend; probe_unknown_weekends"
                        return result
                    raise
        except FetchFailedError as failure:
            error = next(iter(failure.failures.values()))
            result.update(status=_failure_status(error, expected), detail=str(error), error=error)
            if isinstance(error, ArchiveMissingError) and error.calendar_status == "before_archive":
                result["status"] = BEFORE_ARCHIVE
            return result
        except CacheMissError as error:
            detail = "not stored; cache='offline' never fetches"
            if self._cache.has_history(dataset, source, key):
                # Committed before, yet not readable now: typically the session files written
                # before DSC-33 (dataset version 1). A normal read downloads the file once.
                detail = (
                    "stored under another dataset version or source settings (or deleted), so "
                    "not current; cache='offline' never fetches, a normal read downloads it again"
                )
            result.update(
                status=NOT_STORED if required else UNKNOWN_NOT_STORED, detail=detail, error=error
            )
            return result
        except HistoryUnavailableError as error:
            kept = mode == "snapshot" or self._cache.has_history(dataset, source, key)
            result.update(
                status=HISTORY_UNAVAILABLE if required or kept else UNKNOWN_NOT_STORED,
                detail=str(error),
                error=error,
            )
            return result
        except IncompatibleVersionError as error:
            # A retained revision from before a schema change can't reproduce today's reads.
            result.update(
                status=HISTORY_UNAVAILABLE, detail=str(error), error=HistoryUnavailableError(error)
            )
            return result
        parts = frame.attrs.pop("_dsc_selection", [])
        revision_id, published_at = self._cache.selection_revision(parts[0])
        result["meta"] = {
            "revision_id": revision_id,
            "available_at": pd.Timestamp(published_at) if published_at else None,
        }
        if frame.empty:
            result.update(status=STORED_EMPTY, rows=0, detail="stored empty: calendar said closed")
            return result
        first_row = frame.iloc[0]
        result["meta"].update(
            url=first_row["evidence_url"],
            sha256=first_row["evidence_sha256"],
            fetched_at=first_row["fetched_at"],
            file_format=first_row.get("file_format", "contract_master"),
        )
        result.update(status=VALID, frame=frame, rows=len(frame))
        return result

    def _raise_fo_failures(self, run: dict) -> None:
        sessions = run["sessions"]
        failed = []
        for row in sessions.itertuples():
            for prefix in ("session", "master"):
                status = getattr(row, f"{prefix}_file_status")
                if status in FAILED_STATUSES:
                    failed.append((f"{row.date.date()} {prefix}", status, row.detail))
        if not failed:
            return
        lines = "\n".join(f"  {key}: {status}: {detail}" for key, status, detail in failed)
        statuses = {status for _, status, _ in failed}
        if statuses == {NOT_STORED}:
            raise CacheMissError(f"Not stored, and cache='offline' forbids fetching:\n{lines}")
        if statuses <= {NOT_IN_SNAPSHOT, HISTORY_UNAVAILABLE}:
            raise HistoryUnavailableError(f"Pinned or as_of F&O files unavailable:\n{lines}")
        raise FetchFailedError(
            NSE_FO_CONTRACTS,
            {
                key: run["errors"].get(key) or SourceError(f"{status}: {detail}")
                for key, status, detail in failed
            },
        )

    def _fo_underlyings(self, symbols, day: date, run: dict, *, known_at=None) -> dict:
        """Stock underlying identities from the same session's CM bhavcopy, in the run's mode.

        A CM file the pin lists, or one the lake has history for under `as_of`, must be
        readable: if it has expired the call raises HistoryUnavailableError rather than
        dropping the identity. Under `known_at` the file counts only from its lake commit.
        """
        if not symbols:
            return {}
        if NSE_CM_BHAVCOPY not in self._datasets:
            return resolve_stock_underlyings(None, symbols, "no_cm_bhavcopy_dataset")
        dataset, source = self._find(NSE_CM_BHAVCOPY)
        key = {"session": day.isoformat()}
        mode, pin = run["mode"], run["pin"]
        try:
            if mode == "snapshot":
                component = pin["components"].get(NSE_CM_BHAVCOPY)
                if component is None or day.isoformat() not in pin.get("cm_sessions", []):
                    return resolve_stock_underlyings(None, symbols, "cm_file_not_in_snapshot")
                frame = self._cache.historical(
                    dataset, source, [key], None, None, snapshot_id=component
                )
            elif mode == "as_of":
                try:
                    frame = self._cache.historical(
                        dataset, source, [key], None, None, as_of=run["as_of"]
                    )
                except HistoryUnavailableError:
                    if self._cache.has_history(dataset, source, key):
                        raise
                    return resolve_stock_underlyings(None, symbols, "cm_file_not_stored")
            else:
                policy = "offline" if mode == "offline" else "normal"
                try:
                    frame = self._cache.get(
                        [dataset], source, [key], None, None, cache=policy, on_error="raise"
                    )
                except CacheMissError:
                    return resolve_stock_underlyings(None, symbols, "cm_file_not_stored")
        except FetchFailedError:
            return resolve_stock_underlyings(None, symbols, "cm_file_unavailable")
        selection = frame.attrs.pop("_dsc_selection", [])
        if known_at is not None:
            _, committed = (
                self._cache.selection_revision(selection[0]) if selection else (None, None)
            )
            if committed is None or pd.Timestamp(committed) > known_at:
                return resolve_stock_underlyings(None, symbols, "not_known_at")
        return resolve_stock_underlyings(frame, symbols, "cm_file_unavailable")

    def get_adjustment_factors(
        self,
        symbols: Keys,
        start: str | date | None = None,
        end: str | date | None = None,
        *,
        convention: str = "total_return",
        known_at: str | datetime | None = None,
        replay: str = "observed",
        reviewed_terms: Iterable[ReviewedTerms | PriceAdjustmentTerms] = (),
        extraordinary_threshold: float | None = None,
        verify_identity: bool = False,
        cache: str = "normal",
        on_error: str = "raise",
        snapshot_id: str | None = None,
        as_of: str | datetime | None = None,
        reference_snapshot_id: str | None = None,
        evidence: EquityEvidence | None = None,
        follow_renames: bool = False,
    ) -> pd.DataFrame:
        """Per-event price and volume factors for NSE symbols under one convention.

        `follow_renames=True` reads a renamed symbol's factors under its ISIN-verified current
        symbol; rows keep the requested `symbol` (so they join the caller's prices) and add
        `ledger_symbol`.

        Cash dividends (and reviewed rights) take their raw reference close from the ex-date
        bhavcopy, fetched on demand once per session. `verify_identity=True` also fetches the
        ex-date files for share events, so each factor carries the ISIN NSE reported that day.
        Approved price-adjustment facts from the reviewed evidence apply with `reviewed_terms`;
        the two must agree. Each factor carries its `lineage_id` and `factor_available_at`;
        under `known_at`, default `replay="observed"` selects retained ledger and reference
        revisions at or before the cutoff and uses the reference's actual lake commit time.
        `replay="assume_original"` uses the source-publication model for diagnostics.
        `reference_snapshot_id` reads reference files from a bhavcopy pin and `evidence`
        replaces the packaged manifest; both are for reproducing pins. See
        `adjustment_factors.event_factors` for the columns and statuses.
        """
        if replay not in ("observed", "assume_original"):
            raise ValueError("replay must be 'observed' or 'assume_original'")
        moment = to_utc(known_at) if known_at is not None else None
        observed = moment is not None and replay == "observed"
        if observed:
            if snapshot_id is not None or reference_snapshot_id is not None or cache == "refresh":
                raise ValueError("Observed factor replay cannot use snapshots or refresh")
            as_of = moment if as_of is None else to_utc(as_of)
            if as_of > moment:
                raise ValueError("as_of cannot be later than known_at in observed factor replay")
        if follow_renames:
            _refuse_pinned_renames(snapshot_id)
            renames = self._follow_renames(
                symbols, on=to_date(end) if end is not None else None, cache=cache, as_of=as_of
            )
            factors = self.get_adjustment_factors(
                sorted(set(renames.values())),
                start,
                end,
                convention=convention,
                known_at=known_at,
                replay=replay,
                reviewed_terms=reviewed_terms,
                extraordinary_threshold=extraordinary_threshold,
                verify_identity=verify_identity,
                cache=cache,
                on_error=on_error,
                snapshot_id=snapshot_id,
                as_of=as_of,
                reference_snapshot_id=reference_snapshot_id,
                evidence=evidence,
            )
            parts = [
                factors[factors["symbol"] == current].assign(
                    symbol=requested, ledger_symbol=current
                )
                for requested, current in renames.items()
            ]
            relabelled = pd.concat(parts, ignore_index=True)
            relabelled.attrs = dict(factors.attrs)
            return relabelled
        evidence = evidence or self.equity_evidence
        reviewed = merge_terms(reviewed_terms, evidence.price_terms())
        ledger = self.get_corporate_action_ledger(
            symbols,
            start,
            end,
            known_at=known_at,
            cache=cache,
            on_error=on_error,
            snapshot_id=snapshot_id,
            as_of=as_of,
            evidence=evidence,
        )
        rows = ledger.entitlements
        dataset, source = self._find(NSE_CM_BHAVCOPY)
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
        reference_times, rule_facts = {}, set()
        for session in sessions:
            day = session.isoformat()
            try:
                if observed:
                    frame = self._cache.historical(
                        dataset, source, [{"session": day}], None, None, as_of=as_of
                    )
                    if frame.empty:
                        raise _stored_closure_error(day)
                    parts = frame.attrs.pop("_dsc_selection", [])
                    _, committed = (
                        self._cache.selection_revision(parts[0]) if parts else (None, None)
                    )
                    if committed is None:
                        raise HistoryUnavailableError(
                            f"NSE CM reference bhavcopy {day} has no retained commit time"
                        )
                    reference_times[session] = committed
                    files[day] = frame
                elif reference_snapshot_id is not None:
                    files[day] = self.get(
                        NSE_CM_BHAVCOPY,
                        keys=day,
                        snapshot_id=reference_snapshot_id,
                    )
                else:
                    files[day] = self.get_bhavcopy(
                        session, cache=policy, as_of=None if snapshot_id else as_of
                    )
            except (FetchFailedError, CacheMissError, HistoryUnavailableError) as error:
                if on_error == "raise":
                    if observed and isinstance(error, HistoryUnavailableError):
                        raise HistoryUnavailableError(
                            f"NSE CM reference bhavcopy {day} unavailable at {as_of}: {error}"
                        ) from error
                    raise
                files[day] = error
        isins = dict(zip(ledger.actions["action_id"], ledger.actions["reported_isin"], strict=True))
        reference = reference_prices(rows, files, isins, match_issuer=observed)
        factors = event_factors(
            rows,
            reference,
            convention=convention,
            reviewed_terms=reviewed,
            extraordinary_threshold=extraordinary_threshold,
        )
        lineages = security_lineages(evidence)
        if not observed:
            for session in sessions:
                when, _, fact_id = evidence.publication_time(NSE_CM_BHAVCOPY, session)
                reference_times[session] = when
                if fact_id:
                    rule_facts.add(fact_id)
        factors = add_factor_context(
            factors,
            rows,
            lineage_table=lineage_table(lineages),
            lineages=lineages,
            reference_times=reference_times,
            moment=moment,
            action_commits=ledger.actions.attrs.get("lake_committed_at_by_symbol", {})
            if observed
            else None,
        )
        used = set(rule_facts)
        for ids in factors["fact_ids"]:
            used.update(json.loads(ids or "[]"))
        used.update(f for f in factors["terms_fact_id"].dropna())
        factors.attrs["evidence_digest"] = evidence.digest
        factors.attrs["evidence_facts"] = evidence.used(used)
        factors.attrs["skipped_symbols"] = ledger.actions.attrs.get("skipped_symbols", [])
        if observed:
            factors.attrs["reference_availability_basis"] = "lake_commit"
        return factors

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
        on_unverified_coverage: str = "warn",
        cache: str = "normal",
        follow_renames: bool = False,
    ) -> pd.DataFrame:
        """Prices with adjusted columns next to the raw ones, using NSE ledger factors.

        `follow_renames=True` takes factors from each symbol's ISIN-verified current symbol
        while prices keep the symbol they were requested under.

        Without `prices`, uses Yahoo `stock_daily_prices`, whose basis is provider_adjusted
        (Yahoo's own split/bonus and some rights/demerger factors): share factors are then
        recorded as already applied and only dividends are added. Caller-supplied prices must
        declare `price_basis` ("raw" for exchange prices such as the NSE bhavcopy).
        Adjusted input is rejected. Rows carry `action_coverage` as in `get_equity_prices`;
        `on_unverified_coverage` ("warn", "raise" or "flag") works as it does there.
        """
        check_coverage_mode(on_unverified_coverage)
        if prices is None:
            if price_basis not in (None, "provider_adjusted"):
                raise ValueError("Yahoo prices are provider_adjusted")
            prices = self.get_yahoo_prices(symbols, start, end, cache=cache)
            price_basis = "provider_adjusted"
        elif price_basis is None:
            raise ValueError("Declare price_basis for caller-supplied prices, e.g. 'raw'")
        elif prices.attrs.get("dsc_frame") not in (NSE_EQUITY_PRICES, EQUITY_PRICES):
            # adjust_prices names the fix for these frames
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
            follow_renames=follow_renames,
        )
        adjusted = adjust_prices(
            prices,
            factors,
            price_basis=price_basis,
            convention=convention,
            anchor=anchor,
            on_unresolved=on_unresolved,
        )
        adjusted = self._label_coverage(adjusted, factors, convention)
        enforce_coverage(adjusted, on_unverified_coverage, names="symbol")
        return adjusted

    def _label_coverage(
        self, adjusted: pd.DataFrame, factors: pd.DataFrame, convention: str
    ) -> pd.DataFrame:
        """Add the coverage columns to `adjust_prices` output, one symbol at a time.

        The lineage comes from the prices' ISINs (or the factors'); without one no coverage
        fact can apply. Failed sessions aren't known here, so only factors break coverage.
        """
        evidence = self.equity_evidence
        table = lineage_table(security_lineages(evidence))
        windows = coverage_windows(evidence, table)
        sessions = pd.DataFrame({"date": pd.Series(dtype="datetime64[ns]"), "file_status": []})
        columns = ["action_coverage", "coverage_reason", "coverage_fact_ids"]
        if adjusted.empty:
            return adjusted.assign(**{c: pd.Series(dtype=object) for c in columns})
        parts = []
        for symbol, rows in adjusted.groupby("symbol", sort=False):
            mine = factors[factors["symbol"] == symbol]
            isins = rows["isin"].dropna() if "isin" in rows else pd.Series(dtype=object)
            lineages = sorted(
                {lineage_of(i, table) for i in isins}
                if not isins.empty
                else set(mine["lineage_id"].dropna())
            )
            coverage = row_coverage(
                rows,
                anchor=rows["anchor_date"].iloc[0],
                factors=mine,
                sessions=sessions,
                windows=windows,
                convention=convention,
                lineage_id=lineages[0] if len(lineages) == 1 else None,
            )
            parts.append(rows.assign(**{c: coverage[c] for c in columns}))
        return pd.concat(parts).loc[adjusted.index]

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
        """Delete every version but the current and previous one, for good. Reads of earlier moments
        (`at`, `as_of`, pins) then fail for these keys, so this is only for reclaiming space."""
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

    # ----- Ticker renames -----

    def get_symbol_changes(
        self,
        on: str | date | None = None,
        *,
        cache: str = "normal",
        snapshot_id: str | None = None,
        as_of: str | datetime | None = None,
    ) -> pd.DataFrame:
        """NSE's ticker-rename list as observed on one India day (default today).

        Evidence only: it has no ISINs. Use `nse_symbol_lineage` to follow a rename.
        """
        dataset, _ = self._find(NSE_SYMBOL_CHANGES)
        day = to_date(on) if on is not None else self._clock().astimezone(dataset.timezone).date()
        return self.get(
            NSE_SYMBOL_CHANGES,
            start=day,
            end=day,
            cache=cache,
            snapshot_id=snapshot_id,
            as_of=as_of,
        )

    def _latest_observation(self, name: str, *, cache: str, as_of=None) -> pd.DataFrame:
        """The newest observation of an unkeyed daily dataset: today's (fetched on demand)
        unless `cache="offline"` or `as_of`, which read only what is stored."""
        dataset, source = self._find(name)
        if as_of is None:
            if cache != "offline":
                today = self._clock().astimezone(dataset.timezone).date()
                return self.get(name, start=today, end=today, cache=cache)
            # Only the newest stored day: the whole history grows by one list a day.
            stored = self._cache.summary(dataset, source)
            if stored.empty or pd.isna(stored["stored_to"].iloc[0]):
                raise CacheMissError(f"No {name} observation is stored")
            day = to_date(stored["stored_to"].iloc[0])
            return self.get(name, start=day, end=day, cache="offline")
        stored = self._cache.read_stored([dataset], source, {}, as_of=as_of)[name]
        if stored.empty:
            raise CacheMissError(f"No {name} observation is stored")
        latest = stored["observation_date"].max()
        return stored[stored["observation_date"] == latest]

    def nse_symbol_lineage(
        self,
        symbols: str | Iterable[str],
        *,
        on: str | date | None = None,
        cache: str = "normal",
        as_of: str | datetime | None = None,
    ) -> pd.DataFrame:
        """Each symbol's NSE renames after `on`, and the symbol its actions are served under.

        A hop from NSE's symbol-change list is followed only when the CM bhavcopies within
        `SEARCH_DAYS` either side of its effective date show the same ISIN for the old and new
        symbol (`isin_verified`), or an approved `security_lineage` fact joins the two ISINs
        (`lineage_verified`). Otherwise the chain stops at that hop with its status
        (`isin_changed`, `not_traded_near_rename`, `no_isin` before 22-Jun-2011, `not_stored`).
        A symbol in the latest security-master observation is never followed
        (`currently_listed`), so a reused ticker can't lead to another company. `ledger_symbol`
        is the last symbol reached. `cache="offline"` and `as_of` never fetch.
        """
        if cache not in ("normal", "refresh", "offline"):
            raise ValueError("cache must be 'normal', 'refresh' or 'offline'")
        policy = "normal" if cache == "refresh" else cache
        names = [symbols] if isinstance(symbols, str) else list(symbols)
        tickers = [clean_symbol(str(name)).split(":", 1)[1] for name in names]
        day = to_date(on) if on is not None else None
        return self._lineage(tickers, on=day, cache=policy, as_of=as_of, context={})

    def _lineage(self, tickers, *, on, cache, as_of, context: dict) -> pd.DataFrame:
        """`nse_symbol_lineage` for clean tickers. `context` keeps the listing and the rename
        list for the rest of one call, so a many-symbol read loads each once."""
        if "listed" not in context:
            context["listed"] = self._listed_symbols(cache=cache, as_of=as_of)
        listed = context["listed"]
        rows = []
        for ticker in tickers:
            base = {"requested_symbol": f"NSE:{ticker}", "hop": 0}
            if listed is not None and ticker in listed:
                rows.append(base | {"status": CURRENTLY_LISTED, "ledger_symbol": f"NSE:{ticker}"})
                continue
            if "changes" not in context:
                context["changes"] = self._latest_observation(
                    NSE_SYMBOL_CHANGES, cache=cache, as_of=as_of
                )
            changes = context["changes"]
            if self._horizon is not None:  # a rename announced later wasn't known yet
                effective = pd.to_datetime(changes["effective_date"]).dt.date
                changes = changes[effective <= self._horizon]
            hops = rename_chain(changes, ticker, on=on)
            if not hops:
                rows.append(base | {"status": NOT_RENAMED, "ledger_symbol": f"NSE:{ticker}"})
                continue
            ledger, mine = ticker, []
            for number, hop in enumerate(hops, start=1):
                status, before, after = self._check_rename(hop, cache=cache, as_of=as_of)
                mine.append(
                    base
                    | hop
                    | {"hop": number, "status": status, "isin_before": before, "isin_after": after}
                )
                if status not in FOLLOWED:
                    break
                ledger = hop["new_symbol"]
            rows += [row | {"ledger_symbol": f"NSE:{ledger}"} for row in mine]
        frame = pd.DataFrame(rows).reindex(columns=LINEAGE_COLUMNS)
        frame["effective_date"] = pd.to_datetime(frame["effective_date"])
        return frame

    def _listed_symbols(self, *, cache: str, as_of=None) -> set[str] | None:
        """Tickers in the latest security-master observation, or None when there is none."""
        if SECURITY_MASTER not in self._datasets:
            return None
        try:
            master = self._latest_observation(SECURITY_MASTER, cache=cache, as_of=as_of)
        except (FetchFailedError, CacheMissError, HistoryUnavailableError):
            return None
        return set(master.loc[master["exchange"] == "NSE", "symbol"])

    def _check_rename(self, hop: dict, *, cache: str, as_of) -> tuple[str, str | None, str | None]:
        """(status, ISIN before, ISIN after) for one rename, from the CM files around it."""
        effective = hop["effective_date"]
        if effective < ISIN_FROM:
            return NO_ISIN, None, None
        day = timedelta(days=1)
        before, gap_before = self._isin_near(
            hop["old_symbol"], effective - SEARCH_DAYS, effective - day, latest=True,
            cache=cache, as_of=as_of,
        )  # fmt: skip
        after, gap_after = self._isin_near(
            hop["new_symbol"], effective, effective + SEARCH_DAYS, latest=False,
            cache=cache, as_of=as_of,
        )  # fmt: skip
        if before is None or after is None:
            status = HOP_NOT_STORED if gap_before or gap_after else NOT_TRADED_NEAR_RENAME
            return status, before, after
        if before == after:
            return ISIN_VERIFIED, before, after
        table = lineage_table(security_lineages(self.equity_evidence))
        if table.get(before) is not None and table.get(before) == table.get(after):
            return LINEAGE_VERIFIED, before, after
        return ISIN_CHANGED, before, after

    def _isin_near(
        self, ticker: str, start: date, end: date, *, latest: bool, cache: str, as_of
    ) -> tuple[str | None, bool]:
        """The ISIN of the ticker's last (or first) equity bar in [start, end], and whether a
        session file in the window was missing or failed (so "not traded" isn't proven)."""
        dataset, _ = self._find(NSE_CM_BHAVCOPY)
        today = self._clock().astimezone(dataset.timezone).date()
        end = min(end, today - timedelta(days=1))
        if start > end:
            return None, True
        run = self._nse_equity_run(
            [ticker],
            start,
            end,
            by="symbol",
            series=DEFAULT_EQUITY_SERIES,
            probe_unknown_weekends=False,
            cache=cache,
            snapshot_id=None,
            as_of=as_of,
        )
        gap = bool(run["sessions"]["file_status"].isin(FAILED_STATUSES).any())
        bars = run["bars"]
        bars = bars[bars["isin"].notna()].sort_values("date")
        if bars.empty:
            return None, gap
        return str(bars["isin"].iloc[-1 if latest else 0]), gap

    def _ledger_symbol(
        self, ticker: str, *, on: date, cache: str, context: dict | None = None
    ) -> tuple[str, list[dict]]:
        """The symbol NSE serves `ticker`'s actions under, with the hops that led there.

        Fails safe: when the rename list can't be read (not stored offline, NSE down, no such
        dataset) or is ambiguous, the published symbol is kept and `rename_lookup_unavailable`
        is logged once per call. A stock that wasn't renamed (MINDTREE, HDFC) then reads as
        before; a renamed one still fails with UnknownKeyError, and the lineage_id check still
        marks factors of another security. An unrelated file must never decide whether
        prices come back.
        """
        if NSE_SYMBOL_CHANGES not in self._datasets:
            return ticker, []
        context = {} if context is None else context
        if "unavailable" in context:
            return ticker, []
        policy = "offline" if cache == "offline" else "normal"
        try:
            lineage = self._lineage([ticker], on=on, cache=policy, as_of=None, context=context)
        except (
            CacheMissError,
            FetchFailedError,
            HistoryUnavailableError,
            AmbiguousIdentityError,
        ) as error:
            context["unavailable"] = error
            logger.warning(
                "rename_lookup_unavailable: renames can't be checked (%s: %s); adjusted reads "
                "use each query's published symbol",
                type(error).__name__,
                str(error).splitlines()[0],
                extra={"event": "rename_lookup_unavailable", "dataset": NSE_SYMBOL_CHANGES},
            )
            return ticker, []
        rows = lineage[lineage["hop"] > 0].to_dict("records")
        return lineage["ledger_symbol"].iloc[0].split(":", 1)[1], rows

    def _follow_renames(self, symbols: Keys, *, on, cache: str, as_of=None) -> dict[str, str]:
        """{requested "NSE:X": ledger "NSE:Y"} for `follow_renames=True` calls."""
        names = [symbols] if isinstance(symbols, str | dict) else list(symbols or [])
        requested = [clean_symbol(str(n["symbol"] if isinstance(n, dict) else n)) for n in names]
        lineage = self.nse_symbol_lineage(
            requested, on=on, cache="offline" if cache == "offline" else "normal", as_of=as_of
        )
        found = dict(zip(lineage["requested_symbol"], lineage["ledger_symbol"], strict=True))
        return {name: found[name] for name in requested}

    def _rename_hint(self, label: str) -> str:
        """A hint naming NSE's listed renames for an unknown symbol, from stored data only."""
        if NSE_SYMBOL_CHANGES not in self._datasets:
            return ""
        try:
            changes = self._latest_observation(NSE_SYMBOL_CHANGES, cache="offline")
            hops = rename_chain(changes, clean_symbol(label).split(":", 1)[1])
        except (
            CacheMissError,
            FetchFailedError,
            AmbiguousIdentityError,
            HistoryUnavailableError,
            ValueError,
        ):
            return ""
        if not hops:
            return ""
        path = " -> ".join(
            [hops[0]["old_symbol"]] + [f"{h['new_symbol']} ({h['effective_date']})" for h in hops]
        )
        return (
            f". NSE's symbol-change list shows {path}; pass follow_renames=True to read it under "
            "its ISIN-verified current symbol"
        )

    def _cm_session_row(self, day: date, segment: str = "CM") -> tuple[str, datetime | None]:
        """Trading status and close for one day; ("unknown", None) when it can't be read."""
        if EXCHANGE_CALENDAR not in self._datasets or day.year < CALENDAR_FIRST_YEAR:
            return "unknown", None
        try:
            rows = self.get_exchange_calendar(day, day, segments=segment)
        except (FetchFailedError, CacheMissError):
            return "unknown", None
        if rows.empty:
            return "unknown", None
        close = rows["close_utc"].iloc[0]
        return rows["trading_status"].iloc[0], None if pd.isna(close) else close.to_pydatetime()

    def _fo_session_row(self, day: date) -> tuple[str, datetime | None]:
        return self._cm_session_row(day, "FO")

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
            if partner.append_observations != dataset.append_observations:
                raise ValueError("Fetched-together datasets must agree on append_observations")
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
    frame: pd.DataFrame,
    column: str,
    *,
    key_column: str | None = None,
    date_column: str = "date",
) -> pd.DataFrame:
    """One row per day and one column per key, e.g. closing prices with one column per stock.

    The key is `query` for `get_equity_prices` frames (the symbol published each day can
    change) and `symbol` otherwise.
    """
    if key_column is None:
        key_column = "query" if frame.attrs.get("dsc_frame") == EQUITY_PRICES else "symbol"
    return frame.pivot(index=date_column, columns=key_column, values=column).sort_index()


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _azure_storage(settings: Settings) -> Storage:
    try:
        from dsc_datalake.storage.azure_blob_storage import AzureBlobStorage
    except ImportError as error:
        raise StorageConfigError(
            "Azure settings are present but the Azure SDK isn't installed: "
            "run `uv sync --extra azure` (or `pip install dsc-datalake[azure]`)"
        ) from error
    return AzureBlobStorage.from_settings(
        settings.azure, lock_timeout_seconds=settings.lock_timeout_seconds
    )


def _log_warning_check(subject: str, error: Exception) -> None:
    """A check made only to warn the caller failed; the read itself goes on."""
    logger.warning(
        "warning_check_failed: %s: %s: %s",
        subject,
        type(error).__name__,
        error,
        extra={"event": "warning_check_failed"},
    )


def _warn_possible_missed_actions(bars: pd.DataFrame) -> None:
    """One warning naming the first large overnight moves that no listed event explains."""
    marked = bars[bars["quality_flags"].str.contains(POSSIBLE_MISSED_ACTION, regex=False)]
    if marked.empty:
        return
    found = [f"{q} on {d.date()}" for q, d in zip(marked["query"], marked["date"], strict=True)]
    listed = ", ".join(found[:5]) + (f" and {len(found) - 5} more" if len(found) > 5 else "")
    warnings.warn(
        f"Large overnight price move with no listed corporate action: {listed}. It may be a real "
        "move, or a split or bonus missing from NSE's list, in which case the adjusted prices "
        f"before it are wrong. These rows have quality_flags '{POSSIBLE_MISSED_ACTION}'",
        ActionCoverageWarning,
        stacklevel=3,
    )


def _session_final(now: datetime, status: str, close) -> bool:
    """Today's file can be final: the source's own rule, applied before asking it."""
    if now.astimezone(INDIA).time() < PUBLISHED_AFTER:
        return False
    if pd.notna(close):
        return now >= close + PUBLICATION_LAG
    return status == "closed"


FO_LIMITATIONS = (
    "First/last observed sessions are the requested sessions with evidence, not listing or "
    "last-trading dates; a contract absent from a file is not proof it didn't exist.",
    f"Contract masters are requested from {MASTER_ARCHIVE_FROM} (earliest sampled archive file); "
    "earlier sessions have no tick, settlement or exercise-style evidence.",
    "Legacy session files (before 2024-01-01) publish no market lot or token.",
    "Final settlement dates, physical-delivery schedules and margin terms are not ingested.",
    "Reviewed circulars are a sample (see nse_fo_evidence); an `unexplained` amendment means "
    "not reviewed, not wrong.",
)


def _refuse_pinned_renames(snapshot_id: str | None) -> None:
    if snapshot_id is not None:
        raise ValueError(
            "follow_renames reads the latest stored rename list, which a ledger pin doesn't "
            "record; resolve the symbols with nse_symbol_lineage and pass the ledger symbols "
            "with snapshot_id (adjusted-price pins record their renames themselves)"
        )


def _json_safe(lineage: dict) -> dict:
    """`symbol_lineage` attrs as plain JSON: ISO dates, None for missing values."""

    def clean(value):
        if isinstance(value, pd.Timestamp | date):
            return value.isoformat()[:10]
        return None if not isinstance(value, str) and pd.isna(value) else value

    return {
        symbol: [ledger, [{k: clean(v) for k, v in hop.items()} for hop in hops]]
        for symbol, (ledger, hops) in lineage.items()
    }


GAP_STATUSES = frozenset({ARCHIVE_MISSING_OPEN, NOT_STORED, NOT_IN_SNAPSHOT, HISTORY_UNAVAILABLE})
"""Missing-file outcomes a reviewed provider gap may relabel. Never `invalid_file`,
`incomplete_download` or `fetch_failed`: a bad or unreachable file is not a known gap."""
FO_PRICE_SESSION_RENAMES = {
    "session_file_status": "file_status",
    "session_file_format": "file_format",
    "session_rows_in_file": "rows_in_file",
    "session_url": "evidence_url",
    "session_sha256": "evidence_sha256",
    "session_revision_id": "revision_id",
    "session_fetched_at": "fetched_at",
    "session_available_at": "available_at",
}


def _fo_amendments(observations: pd.DataFrame, calendar: dict, specs: pd.DataFrame):
    """Term and identity changes between consecutive sessions, judged as the coverage report
    judges them; the roll calls link re-dated contracts only through this."""
    return find_amendments(
        observations,
        lambda day: previous_open_session(calendar, day)[0],
        lambda day: _closed_fo_day(calendar, day),
        _expiry_conflicts(specs),
    )


def _expiry_conflicts(specs: pd.DataFrame) -> dict:
    """(contract ID, session) -> the spec layer's expiry conflict, for amendment checks."""
    rows = specs[specs["expiry_conflict"].notna()]
    return {
        (cid, pd.Timestamp(day)): reason
        for cid, day, reason in zip(
            rows["contract_id"], rows["session_date"], rows["expiry_conflict"], strict=True
        )
    }


def _closed_fo_day(calendar: dict, day: date) -> bool | None:
    row = calendar.get(day)
    if row is None or row["trading_status"] not in ("open", "closed"):
        return None
    return row["trading_status"] == "closed"


def _parts_in_order(parts) -> tuple:
    session_frame, session_meta, master_frame, master_meta = parts
    return session_frame, master_frame, session_meta, master_meta


def _known_observations(parts, day: date, opens, moment) -> pd.DataFrame:
    """Observations for `day` from only the files exchange-published by `moment`.

    The prior master counts from the session's open (NSE says to load it before trading); the
    session bhavcopy, published after the session at an unrecorded time, from its lake commit.
    """
    if parts is None:
        return merge_observations(day, None, None)
    session_frame, session_meta, master_frame, master_meta = parts
    if master_frame is not None and (opens is None or opens > moment):
        master_frame, master_meta = None, None
    if session_frame is not None:
        committed = session_meta.get("available_at")
        if committed is None or pd.isna(committed) or pd.Timestamp(committed) > moment:
            session_frame, session_meta = None, None
    return merge_observations(day, session_frame, master_frame, session_meta, master_meta)


def _fo_symbols(underlying) -> set[str] | None:
    if underlying is None:
        return None
    names = [underlying] if isinstance(underlying, str) else list(underlying)
    if not names:
        raise ValueError("Pass at least one underlying, or None for all")
    return {clean_fo_symbol(str(name).strip().upper().removeprefix("NSE:")) for name in names}


def _fo_identifier(identifier) -> tuple[str, object]:
    if isinstance(identifier, FoContract):
        return "contract_id", identifier.contract_id
    if isinstance(identifier, bool):
        raise ValueError("A contract identifier can't be a boolean")
    if isinstance(identifier, numbers.Integral):
        return "token", int(identifier)
    if isinstance(identifier, numbers.Real):
        if not math.isfinite(identifier) or identifier != int(identifier):
            raise ValueError(f"A token must be a whole number, not {identifier!r}")
        return "token", int(identifier)
    text = str(identifier).strip()
    if FO_CONTRACT_ID.fullmatch(text):
        return "contract_id", text
    if text.upper().startswith("NSE:FO:"):
        key = text.upper()
        if not FO_CONTRACT_KEY.fullmatch(key):
            raise ValueError(
                f"Malformed contract key {text!r}; expected e.g. NSE:FO:IDX:NIFTY:FUT:2024-12-26 "
                "or NSE:FO:STK:RELIANCE:OPT:2024-10-31:2960.00:CE"
            )
        return "contract_key", key
    if text.isdigit():
        return "token", int(text)
    if not text:
        raise ValueError("A contract identifier is required")
    return "trading_symbol", text.upper()


def _fo_instruments(instrument) -> set[str]:
    names = [instrument] if isinstance(instrument, str) else list(instrument)
    wanted = {str(name).strip().upper() for name in names}
    unknown = wanted - set(INSTRUMENTS)
    if unknown or not wanted:
        raise ValueError(f"Unknown instrument(s) {sorted(unknown)}; use {list(INSTRUMENTS)}")
    return wanted


def _fo_identifiers(contracts) -> list[tuple[str, object]]:
    if isinstance(contracts, pd.DataFrame):
        if "contract_id" not in contracts:
            raise ValueError("A frame of contracts needs a contract_id column")
        values = list(contracts["contract_id"])
    elif isinstance(contracts, str | int | FoContract):
        values = [contracts]
    else:
        values = list(contracts)
    if not values:
        raise ValueError("Pass at least one contract")
    return [_fo_identifier(value) for value in values]


def _fo_key_symbols(identifiers) -> set[str] | None:
    """Underlying symbols when every identifier is a contract key, so only they are merged."""
    if all(kind == "contract_key" for kind, _ in identifiers):
        return {str(value).split(":")[3] for _, value in identifiers}
    return None


def _resolve_fo(
    observations: pd.DataFrame, kind: str, value, day: date, *, known_at=None
) -> FoContract:
    if observations.empty:
        when = f" known at {known_at}" if known_at is not None else ""
        raise UnknownIdentityError(f"No F&O contract evidence for {day}{when}")
    column = {"contract_id": "contract_id", "contract_key": "contract_key"}.get(kind, kind)
    values = observations[column]
    if kind == "trading_symbol":
        values = values.astype("string").str.upper()
    matched = values == value
    if kind == "token":
        # Either file's token is an alias; a token the two files disagree on is not resolvable.
        matched = matched.fillna(False) | (observations["session_token"] == value).fillna(False)
    rows = observations[matched.fillna(False).astype(bool)]
    if kind == "token" and rows["token_conflict"].astype(bool).any():
        raise AmbiguousIdentityError(
            f"Token {value} on {day}: the session file and contract master disagree on which "
            f"contract it names ({sorted(rows['contract_key'].unique())}); resolve by contract key"
        )
    found = rows["contract_id"].drop_duplicates()
    if found.empty:
        when = f" in evidence known at {known_at}" if known_at is not None else ""
        raise UnknownIdentityError(
            f"No NSE F&O contract with {kind} {value!r} observed for session {day}{when}; an "
            "alias only means something on the dates it was observed"
        )
    if len(found) > 1:
        raise AmbiguousIdentityError(
            f"{kind} {value!r} matches {len(found)} contracts on {day}: "
            f"{sorted(rows['contract_key'].unique())}"
        )
    row = rows.iloc[0]
    evidence = tuple(
        f"{label}:{row[column]}"
        for label, column in (("session_file", "session_url"), ("contract_master", "master_url"))
        if row[column] is not None and pd.notna(row[column])
    )
    strike = row["strike_paise"]
    return FoContract(
        contract_id=row["contract_id"],
        contract_key=row["contract_key"],
        exchange="NSE",
        segment="FO",
        instrument=row["instrument"],
        product_type=PRODUCT_TYPES[row["instrument"]],
        underlying_kind=INSTRUMENTS[row["instrument"]][0],
        underlying_symbol=row["underlying_symbol"],
        expiry_date=pd.Timestamp(row["expiry_date"]).date(),
        strike=strike_decimal(strike),
        option_type=None if pd.isna(row["option_type"]) else row["option_type"],
        option_side=None if pd.isna(row["option_type"]) else _side_of(row["option_type"]),
        session_date=day,
        token=None if pd.isna(row["token"]) else int(row["token"]),
        trading_symbol=None if pd.isna(row["trading_symbol"]) else row["trading_symbol"],
        evidence=evidence,
    )


def _side_of(code: str) -> str:
    return "call" if code.startswith("C") else "put"


def _fo_session_rows(run: dict) -> pd.DataFrame | None:
    """Every session-file row the run read (never master-only contracts), in day order."""
    frames = [
        parts[0]
        for _, parts in sorted(run["parts"].items())
        if parts[0] is not None and not parts[0].empty
    ]
    return pd.concat(frames, ignore_index=True) if frames else None


def _filter_fo(frame: pd.DataFrame, instrument, expiry, option_type, strike) -> pd.DataFrame:
    """Contracts or bars matching the optional instrument, expiry, side and exact strike."""
    if instrument is not None:
        frame = frame[frame["instrument"].isin(_fo_instruments(instrument))]
    if expiry is not None:
        frame = frame[frame["expiry_date"] == pd.Timestamp(to_date(expiry))]
    if option_type is not None:
        side = str(option_type).strip().upper()
        if side in ("CALL", "PUT"):
            frame = frame[frame["option_side"] == side.lower()]
        elif side in OPTION_TYPES:
            frame = frame[frame["option_type"] == side]
        else:
            raise ValueError(
                f"option_type must be one of {list(OPTION_TYPES)}, 'call' or 'put', "
                f"not {option_type!r}"
            )
    if strike is not None:
        frame = frame[frame["strike_paise"] == strike_paise(strike)]
    return frame.reset_index(drop=True)


def _fo_price_selection(underlying, contracts) -> tuple[set[str] | None, dict[str, dict]]:
    """(underlying symbols to read, contract_id -> {given, symbol, required}) for a range query.

    Tokens and trading symbols are dated aliases (NSE reuses them), so over a range they could
    name several contracts; they are refused. A contract whose underlying is known (a key, an
    FoContract, a frame's `underlying_symbol`) outside `underlying` raises before any read; a
    bare contract ID is checked against the files. Frame rows with `in_session_file` False (a
    `find_fo_contracts` master-only contract) are optional: returned if a session file lists
    them, never an unknown-contract error, because a later session in the range may.
    """
    symbols = _fo_symbols(underlying)
    if contracts is None:
        return symbols, {}
    if isinstance(contracts, pd.DataFrame):
        if "contract_id" not in contracts:
            raise ValueError("A frame of contracts needs a contract_id column")
        listed = (
            contracts["in_session_file"].fillna(False).astype(bool)
            if "in_session_file" in contracts
            else pd.Series(True, index=contracts.index)
        )

        def column(name):
            return contracts[name] if name in contracts else pd.Series(None, index=contracts.index)

        items = list(
            zip(
                contracts["contract_id"],
                column("underlying_symbol"),
                listed,
                column("contract_key"),
                strict=True,
            )
        )
    else:
        values = [contracts] if isinstance(contracts, str | int | FoContract) else list(contracts)
        items = [
            (v, v.underlying_symbol, True, v.contract_key)
            if isinstance(v, FoContract)
            else (v, None, True, None)
            for v in values
        ]
    if not items:
        raise ValueError("Pass at least one contract")
    wanted: dict[str, dict] = {}
    for value, symbol, required, key in items:
        kind, ident = _fo_identifier(value)
        if kind in ("token", "trading_symbol"):
            raise ValueError(
                f"{ident!r} is a {kind.replace('_', ' ')}, a dated alias NSE reuses; resolve it "
                "for one session with resolve_fo_contract(identifier, on) and pass the "
                "contract_id or contract_key"
            )
        cid = fo_contract_id(ident) if kind == "contract_key" else ident
        if kind == "contract_key":
            symbol, key = str(ident).split(":")[3], ident
        symbol = None if symbol is None or pd.isna(symbol) else str(symbol)
        key = None if key is None or pd.isna(key) else str(key)
        if symbol is not None and symbols is not None and symbol not in symbols:
            raise ValueError(
                f"Contract {ident} is on {symbol}, which is not among underlying {sorted(symbols)}"
            )
        entry = wanted.setdefault(
            cid, {"given": ident, "symbol": symbol, "key": key, "required": False}
        )
        entry["required"] = entry["required"] or bool(required)
        entry["symbol"] = entry["symbol"] or symbol
        entry["key"] = entry["key"] or key
    if symbols is None and all(e["symbol"] for e in wanted.values()):
        symbols = {e["symbol"] for e in wanted.values()}
    return symbols, wanted


def _few(items: list, shown: int = 5) -> str:
    """At most `shown` items, then how many more, so an error never lists thousands."""
    head = ", ".join(str(i) for i in items[:shown])
    return head + (f" and {len(items) - shown} more" if len(items) > shown else "")


def _only(frame: pd.DataFrame | None, symbols: set[str]) -> pd.DataFrame | None:
    if frame is None:
        return None
    return frame[frame["underlying_symbol"].isin(symbols)]


def _month_end(day: date) -> date:
    return date(day.year + day.month // 12, day.month % 12 + 1, 1) - timedelta(days=1)


def _fo_contract_summary(observations: pd.DataFrame, specs: pd.DataFrame) -> pd.DataFrame:
    """One row per contract: what was observed, and when, in the range read."""
    columns = [
        "contract_id",
        "contract_key",
        "instrument",
        "product_type",
        "underlying_symbol",
        "expiry_date",
        "strike",
        "strike_paise",
        "option_type",
        "first_observed_session",
        "last_observed_session",
        "sessions_observed",
        "sessions_in_contract_master",
        "sessions_in_session_file",
        "contract_start_date",
        "tokens",
        "trading_symbols",
        "units_per_contract_seen",
        "expiry_calendar_status",
        "last_trading_date",
        "last_trading_status",
    ]
    if observations.empty:
        return pd.DataFrame(columns=columns)

    def joined(values) -> str:
        return ";".join(sorted({str(v) for v in values if v is not None and pd.notna(v)}))

    grouped = observations.groupby("contract_id", sort=False)
    summary = grouped.agg(
        contract_key=("contract_key", "first"),
        instrument=("instrument", "first"),
        underlying_symbol=("underlying_symbol", "first"),
        expiry_date=("expiry_date", "first"),
        strike_paise=("strike_paise", "first"),
        option_type=("option_type", "first"),
        first_observed_session=("session_date", "min"),
        last_observed_session=("session_date", "max"),
        sessions_observed=("session_date", "nunique"),
        sessions_in_contract_master=("in_contract_master", "sum"),
        sessions_in_session_file=("in_session_file", "sum"),
        contract_start_date=("start_date", "min"),
        tokens=("token", joined),
        trading_symbols=("trading_symbol", joined),
    ).reset_index()
    last = specs.sort_values("session_date").groupby("contract_id").tail(1).set_index("contract_id")
    lots = specs.groupby("contract_id")["units_per_contract"].agg(joined)
    summary["units_per_contract_seen"] = summary["contract_id"].map(lots)
    for column in ("expiry_calendar_status", "last_trading_date", "last_trading_status"):
        summary[column] = summary["contract_id"].map(last[column])
    summary["product_type"] = summary["instrument"].map(PRODUCT_TYPES)
    summary["strike"] = [strike_decimal(p) for p in summary["strike_paise"]]
    summary["strike_paise"] = summary["strike_paise"].astype("Int64")
    summary["last_trading_date"] = pd.to_datetime(summary["last_trading_date"])
    return summary.loc[:, columns].sort_values("contract_key", ignore_index=True)


def _fo_unresolved(specs: pd.DataFrame) -> pd.DataFrame:
    """Every unresolved field per contract, with its reason and the sessions it applies to."""
    columns = [
        "contract_id",
        "contract_key",
        "field",
        "reason",
        "sessions",
        "first_session",
        "last_session",
    ]
    if specs.empty:
        return pd.DataFrame(columns=columns)
    rows = specs[["contract_id", "contract_key", "session_date", "unresolved_fields"]].copy()
    rows["item"] = rows.pop("unresolved_fields").str.split(";")
    rows = rows.explode("item")
    rows = rows[rows["item"].notna() & rows["item"].ne("")]
    if rows.empty:
        return pd.DataFrame(columns=columns)
    parts = rows["item"].str.split(":", n=1, expand=True)
    rows["field"], rows["reason"] = parts[0], parts[1]
    result = rows.groupby(["contract_id", "contract_key", "field", "reason"], as_index=False).agg(
        sessions=("session_date", "nunique"),
        first_session=("session_date", "min"),
        last_session=("session_date", "max"),
    )
    return result.loc[:, columns].sort_values(["contract_key", "field"], ignore_index=True)


def _nse_price_quality(
    bars: pd.DataFrame, sessions: pd.DataFrame, mode: str, *, derivatives: bool = False
) -> pd.DataFrame:
    if mode == "raw":
        return bars
    gaps = sessions.loc[sessions["file_status"].isin(FAILED_STATUSES | UNRESOLVED_STATUSES)]
    statuses = dict(zip(gaps["date"].dt.strftime("%Y-%m-%d"), gaps["file_status"], strict=True))
    return assess_price_quality(bars, mode, statuses, derivatives=derivatives)


def _stored_closure_error(day: str) -> HistoryUnavailableError:
    return HistoryUnavailableError(
        f"Session {day} requires a bhavcopy, but the retained item was stored empty "
        "when the calendar showed the day closed"
    )


def _failure_status(error: Exception, known_open: bool) -> str:
    if isinstance(error, SessionNotFinalError):
        return NOT_YET_AVAILABLE
    if isinstance(error, ArchiveMissingError):
        return ARCHIVE_MISSING_OPEN if known_open else ARCHIVE_MISSING_UNKNOWN
    if isinstance(error, IncompleteDownloadError):
        return INCOMPLETE_DOWNLOAD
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
