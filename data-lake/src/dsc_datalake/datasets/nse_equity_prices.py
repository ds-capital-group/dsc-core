"""Canonical daily NSE equity bars, built on read from the shared CM bhavcopy session files.

Nothing here is stored. `DataLake.get_nse_equity_prices` reads one `nse_cm_bhavcopy` item per
session (fetching only missing sessions), and this module filters each whole-market file down
to the requested instruments, labels identity and quality, and reports coverage.

**Series and classification.** The default series are `EQ` (rolling equity), `BE` and `BZ`
(trade-for-trade equity). Series alone is not enough: ETFs trade in `EQ` too. A row also
needs an ISIN whose security-type digits (characters 8-9) are `01`, equity shares, with an
`INE` (company) or `IN9` (partly paid or differential-voting share) prefix. `INF` fund units,
`04` preference shares, `07`/`08` debt, `13` warrants, `20` rights entitlements, REIT/InvIT
units and government securities are excluded. In audited files every `EQ`/`BE`/`BZ` row had
either an `INE..01`/`IN9..01` ISIN or an `INF` ETF ISIN, but this is classification from the
ISIN layout, not a verified instrument master. Files before 22-Jun-2011 carry no ISIN, so
their rows can only be classified by series (`classification="unverified_no_isin"`).

**Identity.** `by="symbol"` matches the ticker exactly as each file published it; a rename
is not followed, and a reused ticker is not assumed to be the same security. `by="isin"` and
`by="instrument_id"` match the ISIN each file reported, so they follow a rename with an
unchanged ISIN but never join different ISINs. In `identity="strict"` mode a symbol whose
rows carry several ISINs raises `AmbiguousIdentityError`, and rows without a valid ISIN raise
`UnknownIdentityError`; `identity="unresolved"` returns them, labelled in `identity_status`.

**Prices** are NSE's published values, unadjusted. A zero or blank in a price field is NSE's
"no value" marker, not a price, so it is returned as NaN and named in `quality_flags`.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date
from functools import lru_cache

import numpy as np
import pandas as pd
import pyarrow as pa

from dsc_datalake.datasets.adjustment_factors import IncompatibleAdjustmentError
from dsc_datalake.datasets.security_master import (
    AmbiguousIdentityError,
    UnknownIdentityError,
    clean_isin,
    listing_id,
    security_id,
)

NSE_EQUITY_PRICES = "nse_equity_prices"
"""Marker in `frame.attrs["dsc_frame"]`; this is a query result, not a stored dataset."""

DEFAULT_EQUITY_SERIES = ("EQ", "BE", "BZ")
MATCH_BY = ("symbol", "isin", "instrument_id")
IDENTITY_MODES = ("strict", "unresolved")
ISIN_COLUMN_FROM = date(2011, 6, 22)
"""First legacy bhavcopy with an ISIN column (21-Jun-2011 is the last without one)."""
CALENDAR_FIRST_YEAR = 2011
"""NSE publishes no holiday master before 2011, so earlier days are calendar-unknown."""
LARGE_MOVE = 0.4
"""A close this far (40%) from NSE's previous close is flagged, never rejected."""

PRICE_FIELDS = ["open", "high", "low", "close", "last", "prev_close"]
UNITS = {
    "open": "INR per share",
    "high": "INR per share",
    "low": "INR per share",
    "close": "INR per share",
    "last": "INR per share",
    "prev_close": "INR per share",
    "volume": "shares",
    "turnover": "INR",
    "trades": "trades (count)",
}
"""Verified on legacy files 2005-2024 and UDiFF files 2024-2026: turnover / (volume x mid
price) is about 1, so turnover is rupees, not lakhs, in both formats."""

SYMBOL = re.compile(r"^[A-Z0-9&-]+$")
INSTRUMENT_ID = re.compile(r"^sec_[0-9a-f]{32}$")

# ----- Per-day file statuses (the `file_status` column of the coverage sessions table) -----

VALID = "valid"
CLOSED = "closed"
FUTURE = "future"
NOT_YET_AVAILABLE = "not_yet_available"
STORED_EMPTY = "stored_no_session"
ARCHIVE_MISSING_OPEN = "archive_missing_open"
ARCHIVE_MISSING_UNKNOWN = "archive_missing_calendar_unknown"
UNKNOWN_NOT_PROBED = "calendar_unknown_not_probed"
UNKNOWN_NOT_STORED = "calendar_unknown_not_stored"
FETCH_FAILED = "fetch_failed"
INVALID_FILE = "invalid_file"
INCOMPLETE_DOWNLOAD = "incomplete_download"
"""NSE answered with a cut-off or damaged zip/gzip after every retry; a later run may get the
whole file, so it is reported apart from `invalid_file` (a complete file that fails a check)."""
NOT_STORED = "not_stored"
NOT_IN_SNAPSHOT = "not_in_snapshot"
HISTORY_UNAVAILABLE = "history_unavailable"

FAILED_STATUSES = frozenset(
    {ARCHIVE_MISSING_OPEN, FETCH_FAILED, INVALID_FILE, INCOMPLETE_DOWNLOAD, NOT_STORED}
    | {NOT_IN_SNAPSHOT, HISTORY_UNAVAILABLE}
)
"""A session the calendar shows open (or a file that failed) with no usable file: an error."""
PROVIDER_GAP_REVIEWED = "provider_gap_reviewed"
"""An open session whose provider file is missing, named by an approved `source_file_gap`
fact (30-Mar-2021, F&O bhavcopy). Unresolved, not failed: nothing is filled, nothing raises."""
UNRESOLVED_STATUSES = frozenset(
    {ARCHIVE_MISSING_UNKNOWN, UNKNOWN_NOT_PROBED, UNKNOWN_NOT_STORED, STORED_EMPTY}
    | {PROVIDER_GAP_REVIEWED}
)
"""No file and no current proof of closure: neither an error nor coverage. Reported, never
filled. `stored_no_session` is an empty item stored when the calendar then said closed, read
on a day the calendar now doesn't show closed."""

SESSION_COLUMNS = [
    "date",
    "calendar_status",
    "session_type",
    "session_open_utc",
    "session_close_utc",
    "file_status",
    "file_format",
    "rows_in_file",
    "evidence_url",
    "evidence_sha256",
    "revision_id",
    "fetched_at",
    "available_at",
    "detail",
]

_TS = pa.timestamp("us", tz="UTC")
BAR_SCHEMA = pa.schema(
    [
        ("query", pa.string()),
        ("date", pa.date32()),
        ("exchange", pa.string()),
        ("segment", pa.string()),
        ("symbol", pa.string()),
        ("series", pa.string()),
        ("isin", pa.string()),
        ("instrument_id", pa.string()),
        ("listing_id", pa.string()),
        ("identity_basis", pa.string()),
        ("identity_fact_id", pa.string()),
        ("identity_status", pa.string()),
        ("classification", pa.string()),
        ("open", pa.float64()),
        ("high", pa.float64()),
        ("low", pa.float64()),
        ("close", pa.float64()),
        ("last", pa.float64()),
        ("prev_close", pa.float64()),
        ("volume", pa.int64()),
        ("turnover", pa.float64()),
        ("trades", pa.int64()),
        ("currency", pa.string()),
        ("granularity", pa.string()),
        ("price_basis", pa.string()),
        ("bar_status", pa.string()),
        ("quality_flags", pa.string()),
        ("calendar_status", pa.string()),
        ("session_type", pa.string()),
        ("session_open_utc", _TS),
        ("session_close_utc", _TS),
        ("file_format", pa.string()),
        ("evidence_url", pa.string()),
        ("evidence_sha256", pa.string()),
        ("revision_id", pa.string()),
        ("fetched_at", _TS),
        ("available_at", _TS),
        ("availability_basis", pa.string()),
    ]
)
BAR_COLUMNS = BAR_SCHEMA.names
UNIQUE = ["query", "date", "symbol", "series"]

INSTRUMENT_COLUMNS = ["query", "date", "file_status", "instrument_status", "symbols", "series"]
INSTRUMENT_COLUMNS += ["isins", "bars"]
SUMMARY_COLUMNS = [
    "query",
    "by",
    "series_selected",
    "requested_days",
    "closed_days",
    "expected_sessions",
    "valid_files",
    "present_sessions",
    "traded_sessions",
    "no_trade_sessions",
    "absent_sessions",
    "other_series_only_sessions",
    "excluded_not_equity_sessions",
    "isin_not_in_file_sessions",
    "unresolved_sessions",
    "failed_sessions",
    "not_yet_available_days",
    "market_files_complete",
    "present_in_every_valid_file",
    "first_observed_date",
    "last_observed_date",
    "symbols_observed",
    "series_observed",
    "isins_observed",
    "identity_status",
]

LIMITATIONS = (
    "first_observed_date/last_observed_date are the first and last requested sessions with a "
    "bar; they are not listing or delisting dates.",
    "An absent instrument in a valid whole-market file means NSE published no row for it that "
    "session (no trade, suspension, not yet listed or delisted); the file cannot say which.",
    "Equity classification uses series plus the ISIN security-type digits; it is not a "
    "verified instrument master, and files before 22-Jun-2011 have no ISIN at all.",
    "available_at is when this lake committed the file (lake_commit), not NSE's publication "
    "time, which is not recorded; it is never earlier than the receipt time.",
    "Identity checks only see the requested range: a symbol reused outside it is not detected.",
)


@dataclass(frozen=True)
class NseEquityCoverage:
    """What a daily NSE equity query found, per query, per day and per query and day.

    `summary`: one row per requested identifier. `sessions`: one row per calendar date with
    the calendar status and what happened to that day's file. `instruments`: one row per
    identifier and date saying whether the instrument was in that day's valid file.
    `limitations`: what the report can't tell you.
    """

    summary: pd.DataFrame
    sessions: pd.DataFrame
    instruments: pd.DataFrame
    limitations: tuple[str, ...]


def normalize_identifiers(identifiers: str | Iterable[str], by: str) -> list[str]:
    """Validate and standardize identifiers for `by`, without duplicates. Raises ValueError."""
    if by not in MATCH_BY:
        raise ValueError(f"by must be one of {MATCH_BY}, not {by!r}")
    names = [identifiers] if isinstance(identifiers, str) else list(identifiers or [])
    cleaned = []
    for name in names:
        value = str(name).strip().upper()
        if by == "symbol":
            if ":" in value:
                venue, value = value.split(":", 1)
                if venue != "NSE":
                    raise ValueError(f"NSE equity prices take NSE symbols only, not {name!r}")
            if not SYMBOL.fullmatch(value):
                raise ValueError(
                    f"{name!r} is not an NSE symbol as published in the bhavcopy "
                    "(capital letters, digits, & and -; no Yahoo .NS/.BO suffix)"
                )
        elif by == "isin":
            value = clean_isin(value)
        else:
            value = str(name).strip().lower()
            if not INSTRUMENT_ID.fullmatch(value):
                raise ValueError(f"{name!r} is not a lake instrument_id (sec_<32 hex>)")
        if value not in cleaned:
            cleaned.append(value)
    if not cleaned:
        raise ValueError("Pass at least one identifier")
    return cleaned


def normalize_series(series: str | Iterable[str]) -> tuple[str, ...]:
    values = [series] if isinstance(series, str) else list(series or [])
    cleaned = tuple(dict.fromkeys(str(s).strip().upper() for s in values))
    if not cleaned or any(not re.fullmatch(r"[A-Z0-9]{1,3}", s) for s in cleaned):
        raise ValueError(f"series must be NSE series codes such as 'EQ', not {series!r}")
    return cleaned


def isin_class(isin) -> str:
    """'equity_share', 'not_equity_share', 'isin_not_reported' or 'isin_invalid'."""
    if isin is None or (isinstance(isin, float) and np.isnan(isin)) or pd.isna(isin):
        return "isin_not_reported"
    try:
        value = clean_isin(isin)
    except ValueError:
        return "isin_invalid"
    if value[:3] in ("INE", "IN9") and value[7:9] == "01":
        return "equity_share"
    return "not_equity_share"


@lru_cache(maxsize=65536)
def _class(isin: str) -> str:
    return isin_class(isin)


@lru_cache(maxsize=65536)
def _security(isin: str) -> str | None:
    return security_id(isin) if _class(isin) != "isin_invalid" else None


RESOLVED_BASES = ("bhavcopy_isin", "approved_alias")
"""Identity bases that prove one security: the file's ISIN, or an approved dated alias."""

_IDENTITY = {
    "equity_share": ("bhavcopy_isin", "equity_share_isin"),
    "isin_not_reported": ("isin_not_reported", "unverified_no_isin"),
    "isin_invalid": ("isin_invalid", "unverified_invalid_isin"),
}


def match_session(
    file: pd.DataFrame,
    queries: list[str],
    by: str,
    series: tuple[str, ...],
    aliases: Iterable = (),
) -> tuple[pd.DataFrame, list[dict]]:
    """The rows of one valid session file for `queries`, and one presence record per query.

    Rows are the file's own columns plus `query`, `_class`, `instrument_id` and `_alias`.
    Presence is `present`, `absent`, `other_series_only`, `excluded_not_equity` or
    `isin_not_in_file`. In a file without ISINs, approved `aliases` in force that day give
    their `(symbol, series)` rows an ISIN before matching (`_alias` names the fact).
    """
    no_isins = file["isin"].isna().all()
    aliases = list(aliases)
    aliased: set[str] = set()
    if no_isins and aliases:
        lookup = {(a.symbol, a.series): a for a in aliases}
        hits = [lookup.get(pair) for pair in zip(file["symbol"], file["series"], strict=True)]
        file = file.assign(
            isin=[a.isin if a else None for a in hits],
            _alias=[a.fact_id if a else None for a in hits],
        )
        aliased = {a.isin for a in aliases} | {_security(a.isin) for a in aliases}
    else:
        file = file.assign(_alias=None)
    if by == "instrument_id":
        isins = file["isin"].dropna().unique()
        key = file["isin"].map({isin: _security(isin) for isin in isins})
    else:
        key = file[by]
    wanted = key.isin(queries)
    found = file[wanted]
    isins = found["isin"].dropna().unique()
    rows = found.assign(
        query=key[wanted],
        _class=found["isin"].map({i: _class(i) for i in isins}).fillna("isin_not_reported"),
        instrument_id=found["isin"].map({i: _security(i) for i in isins}),
    )
    presence, keep = [], []
    for query in queries:
        mine = rows[rows["query"] == query]
        count = 0
        if by != "symbol" and no_isins and query not in aliased:
            status = "isin_not_in_file"
        elif mine.empty:
            status = "absent"
        else:
            in_series = mine[mine["series"].isin(series)]
            equity = in_series[in_series["_class"] != "not_equity_share"]
            if in_series.empty:
                status = "other_series_only"
            elif equity.empty:
                status = "excluded_not_equity"
            else:
                status, count = "present", len(equity)
                keep.append(equity)
        presence.append(
            {
                "query": query,
                "instrument_status": status,
                "symbols": ";".join(sorted(set(mine["symbol"]))),
                "series": ";".join(sorted(set(mine["series"]))),
                "isins": ";".join(sorted(set(mine["isin"].dropna()))),
                "bars": count,
            }
        )
    matched = pd.concat(keep, ignore_index=True) if keep else rows.head(0)
    return matched, presence


def build_bars(
    matched: list[pd.DataFrame],
    sessions: pd.DataFrame,
    presence: pd.DataFrame,
    *,
    by: str,
    include_published: bool = False,
) -> pd.DataFrame:
    """Turn matched file rows into the canonical bar frame (see `BAR_COLUMNS`).

    `sessions` is the coverage sessions table, `presence` the instruments table; both are used
    for session boundaries, lineage and continuity flags. Raw values are never adjusted.
    """
    frames = [frame for frame in matched if not frame.empty]
    if not frames:
        return _typed(pd.DataFrame(columns=BAR_COLUMNS), include_published)
    rows = pd.concat(frames, ignore_index=True)
    if include_published:
        rows = rows.assign(**rows[PRICE_FIELDS].add_prefix("published_"))
    rows["date"] = pd.to_datetime(rows["trade_date"])
    info = sessions.set_index("date")
    for column in ("calendar_status", "session_type", "session_open_utc", "session_close_utc"):
        rows[column] = rows["date"].map(info[column])
    rows["revision_id"] = rows["date"].map(info["revision_id"])
    rows["available_at"] = rows["date"].map(info["available_at"])
    rows["availability_basis"] = np.where(
        rows["revision_id"].notna(), "lake_commit", "lake_receipt"
    )
    rows["available_at"] = rows["available_at"].where(
        rows["available_at"].notna(), rows["fetched_at"]
    )
    rows["exchange"] = "NSE"
    rows["segment"] = "CM"
    rows["currency"] = "INR"
    rows["granularity"] = "1d"
    rows["price_basis"] = "raw"
    rows["identity_basis"] = rows["_class"].map(lambda k: _IDENTITY[k][0])
    rows["classification"] = rows["_class"].map(lambda k: _IDENTITY[k][1])
    if "_alias" not in rows:
        rows["_alias"] = None
    by_alias = rows["_alias"].notna() & (rows["identity_basis"] == "bhavcopy_isin")
    rows.loc[by_alias, "identity_basis"] = "approved_alias"
    rows["identity_fact_id"] = rows["_alias"].where(by_alias, None)
    resolved = rows["identity_basis"].isin(RESOLVED_BASES)
    rows["instrument_id"] = rows["instrument_id"].where(resolved, None)
    rows["listing_id"] = [
        listing_id(i, "NSE") if isinstance(i, str) else None for i in rows["instrument_id"]
    ]
    rows["identity_status"] = np.where(resolved, "resolved", rows["identity_basis"])
    if by == "symbol":
        isin_count = rows[resolved].groupby("query")["isin"].nunique()
        several = rows["query"].map(isin_count).fillna(0) > 1
        rows.loc[resolved & several, "identity_status"] = "multiple_isins_for_symbol"

    flags: list[list[str]] = [[] for _ in range(len(rows))]
    for column in [*PRICE_FIELDS, "turnover"]:
        values = rows[column].astype(float)
        infinite = np.isinf(values)
        for index in np.flatnonzero(infinite.to_numpy()):
            flags[index].append(f"non_finite:{column}")
        if column != "turnover":
            for index in np.flatnonzero((values == 0).to_numpy()):
                flags[index].append(f"zero_sentinel:{column}")
        for index in np.flatnonzero(values.isna().to_numpy()):
            flags[index].append(f"not_published:{column}")
        rows[column] = values.where(~infinite & (values != 0 if column != "turnover" else True))
    ohlc = rows[["open", "high", "low", "close"]]
    volume = rows["volume"].astype("Float64")
    rows["bar_status"] = np.select(
        [
            volume.isna().to_numpy(bool),
            (volume == 0).fillna(False).to_numpy(bool),
            ohlc.isna().any(axis=1).to_numpy(bool),
        ],
        ["volume_not_published", "no_trades_reported", "prices_missing"],
        "traded",
    )
    allowance = 1e-6 * rows["high"].abs()
    outside = (rows[["open", "close"]].max(axis=1) > rows["high"] + allowance) | (
        rows[["open", "close"]].min(axis=1) < rows["low"] - allowance
    )
    move = (rows["close"] / rows["prev_close"] - 1).abs()
    for index in np.flatnonzero(outside.fillna(False).to_numpy(bool)):
        flags[index].append("outside_high_low")
    for index in np.flatnonzero((move > LARGE_MOVE).fillna(False).to_numpy(bool)):
        flags[index].append("large_move")
    rows["_flags"] = flags
    rows = rows.sort_values(UNIQUE, ignore_index=True)
    _continuity_flags(rows, sessions, presence)
    rows["quality_flags"] = [";".join(f) for f in rows["_flags"]]
    return _typed(rows, include_published)


def _continuity_flags(rows: pd.DataFrame, sessions: pd.DataFrame, presence: pd.DataFrame):
    """Compare each bar with the previous session's bar of the same query.

    `prev_close_differs`: NSE's previous close isn't the previous bar's close (a missing
    session, a NSE-adjusted reference price or a data problem). `after_absence`: the instrument
    was missing from a valid file in between. `after_unverified_session`: a day in between had
    no usable file and no proof of closure, so continuity can't be checked.
    """

    def days(values) -> np.ndarray:
        return np.sort(pd.to_datetime(pd.Series(list(values), dtype=object)).to_numpy())

    def any_between(sorted_days: np.ndarray, after: np.ndarray, before: np.ndarray):
        return np.searchsorted(sorted_days, before, "left") > np.searchsorted(
            sorted_days, after, "right"
        )

    statuses = sessions.set_index("date")["file_status"]
    unverified = days(statuses[statuses.isin(FAILED_STATUSES | UNRESOLVED_STATUSES)].index)
    absent = presence[presence["instrument_status"] != "present"]
    absent_days = {q: days(g["date"]) for q, g in absent.groupby("query")}
    # NSE's previous close belongs to the security, which can move between EQ and BE/BZ, so
    # the comparison is per query across series: the previous date's row in the same series,
    # else that date's only row.
    for query, group in rows.groupby("query", sort=False):
        sessions_of = [frame for _, frame in group.groupby("date", sort=True)]
        if len(sessions_of) < 2:
            continue
        dates = days(frame["date"].iloc[0] for frame in sessions_of)
        gaps = any_between(absent_days.get(query, days([])), dates[:-1], dates[1:])
        unchecked = any_between(unverified, dates[:-1], dates[1:])
        for position, today in enumerate(sessions_of[1:]):
            before = sessions_of[position]
            for index, row in today.iterrows():
                same = before[before["series"] == row["series"]]
                reference = same if len(same) == 1 else before if len(before) == 1 else None
                if reference is not None:
                    close = reference["close"].iloc[0]
                    if abs(close - row["prev_close"]) > 0.005:  # NaN compares False
                        rows.at[index, "_flags"].append("prev_close_differs")
                if gaps[position]:
                    rows.at[index, "_flags"].append("after_absence")
                if unchecked[position]:
                    rows.at[index, "_flags"].append("after_unverified_session")


def _typed(frame: pd.DataFrame, include_published: bool) -> pd.DataFrame:
    schema = BAR_SCHEMA
    if include_published:
        schema = pa.schema([*schema, *[(f"published_{c}", pa.float64()) for c in PRICE_FIELDS]])
    frame = frame.reindex(columns=schema.names)
    frame["date"] = pd.to_datetime(frame["date"]).dt.date
    for column in ("volume", "trades"):
        frame[column] = frame[column].astype("Float64").astype("Int64")
    table = pa.Table.from_pandas(frame, schema=schema, preserve_index=False, safe=True)
    result = table.to_pandas(types_mapper={pa.int64(): pd.Int64Dtype()}.get)
    result["date"] = pd.to_datetime(result["date"])
    result.attrs = {
        "dsc_frame": NSE_EQUITY_PRICES,
        "price_basis": "raw",
        "granularity": "1d",
        "currency": "INR",
        "units": dict(UNITS),
    }
    return result


def check_identity(
    bars: pd.DataFrame,
    by: str,
    lineage_table: Mapping[str, str] | None = None,
    *,
    unresolved_option: str = "identity='unresolved'",
) -> None:
    """Strict mode: refuse rows without a proven ISIN and symbols that span several ISINs.

    ISINs that `lineage_table` (from approved lineage facts) puts in one lineage are one
    security. `unresolved_option` is the caller's argument for keeping such rows labelled."""
    unverified = bars[~bars["identity_basis"].isin(RESOLVED_BASES)]
    if not unverified.empty:
        days = unverified["date"].dt.date
        raise UnknownIdentityError(
            f"{len(unverified)} bars for {sorted(set(unverified['query']))} have no valid "
            f"reported ISIN ({days.min()} to {days.max()}; NSE files before "
            f"{ISIN_COLUMN_FROM} carry none and no approved alias covers them). Pass "
            f"{unresolved_option} to get them labelled."
        )
    if by != "symbol":
        return
    table = lineage_table or {}
    for query, group in bars.groupby("query"):
        spans = group.groupby("isin")["date"].agg(["min", "max"]).sort_values("min")
        if len({table.get(i, i) for i in spans.index}) > 1:
            detail = "; ".join(
                f"{isin} {row['min'].date()} to {row['max'].date()}"
                for isin, row in spans.iterrows()
            )
            raise AmbiguousIdentityError(
                f"NSE symbol {query} carried several ISINs in this range ({detail}). A changed "
                "ISIN is a different security without relationship evidence. Query by='isin' "
                f"to follow one security, or {unresolved_option} for the literal symbol rows."
            )


def build_coverage(
    queries: list[str],
    sessions: pd.DataFrame,
    presence: pd.DataFrame,
    bars: pd.DataFrame,
    *,
    by: str,
    series: tuple[str, ...],
    limitations: Iterable[str] = (),
) -> NseEquityCoverage:
    """Summarize market-file and per-instrument completeness. Nothing is inferred or filled."""
    days = sessions.set_index("date")["file_status"]
    grid = pd.DataFrame(
        [(q, d) for q in queries for d in sessions["date"]], columns=["query", "date"]
    )
    instruments = grid.merge(presence, on=["query", "date"], how="left")
    instruments["file_status"] = instruments["date"].map(days)
    instruments["instrument_status"] = instruments["instrument_status"].fillna("not_applicable")
    for column in ("symbols", "series", "isins"):
        instruments[column] = instruments[column].fillna("")
    instruments["bars"] = instruments["bars"].fillna(0).astype(int)
    instruments = instruments.loc[:, INSTRUMENT_COLUMNS]

    counts = days.value_counts()
    failed = int(days.isin(FAILED_STATUSES).sum())
    unresolved = int(days.isin(UNRESOLVED_STATUSES).sum())
    expected = int((~days.isin({CLOSED, FUTURE, NOT_YET_AVAILABLE})).sum())
    pending = int(days.isin({FUTURE, NOT_YET_AVAILABLE}).sum())
    # A day that can't be final yet is not covered, even though it is neither failed nor
    # unresolved; a range reaching past now is never complete.
    complete = failed == 0 and unresolved == 0 and pending == 0
    summary = []
    for query in queries:
        mine = instruments[instruments["query"] == query]
        state = mine["instrument_status"].value_counts()
        own = bars[bars["query"] == query]
        traded = own[own["bar_status"] == "traded"]
        statuses = set(own["identity_status"])
        if own.empty:
            identity = "not_observed"
        elif len(statuses) == 1:
            identity = statuses.pop()
        else:
            identity = "mixed:" + ";".join(sorted(statuses))
        summary.append(
            {
                "query": query,
                "by": by,
                "series_selected": ";".join(series),
                "requested_days": len(days),
                "closed_days": int(counts.get(CLOSED, 0)),
                "expected_sessions": expected,
                "valid_files": int(counts.get(VALID, 0)),
                "present_sessions": int(state.get("present", 0)),
                "traded_sessions": int(traded["date"].nunique()),
                "no_trade_sessions": int(
                    own.loc[own["bar_status"] == "no_trades_reported", "date"].nunique()
                ),
                "absent_sessions": int(state.get("absent", 0)),
                "other_series_only_sessions": int(state.get("other_series_only", 0)),
                "excluded_not_equity_sessions": int(state.get("excluded_not_equity", 0)),
                "isin_not_in_file_sessions": int(state.get("isin_not_in_file", 0)),
                "unresolved_sessions": unresolved,
                "failed_sessions": failed,
                "not_yet_available_days": pending,
                "market_files_complete": complete,
                "present_in_every_valid_file": bool(counts.get(VALID, 0))
                and int(state.get("present", 0)) == int(counts.get(VALID, 0)),
                "first_observed_date": own["date"].min() if not own.empty else pd.NaT,
                "last_observed_date": own["date"].max() if not own.empty else pd.NaT,
                "symbols_observed": ";".join(sorted(set(own["symbol"]))),
                "series_observed": ";".join(sorted(set(own["series"]))),
                "isins_observed": ";".join(sorted(set(own["isin"].dropna()))),
                "identity_status": identity,
            }
        )
    return NseEquityCoverage(
        summary=pd.DataFrame(summary, columns=SUMMARY_COLUMNS),
        sessions=sessions.loc[:, SESSION_COLUMNS].reset_index(drop=True),
        instruments=instruments.sort_values(["query", "date"], ignore_index=True),
        limitations=tuple(LIMITATIONS) + tuple(limitations),
    )


def raw_prices_for_adjustment(
    bars: pd.DataFrame,
    *,
    ledger_symbol: str | None = None,
    lineage_table: Mapping[str, str] | None = None,
) -> pd.DataFrame:
    """Shape canonical NSE bars for `adjust_prices` / `DataLake.get_adjusted_prices`.

    Returns `symbol, date, open, high, low, close, volume, series, isin` with
    `attrs["price_basis"] = "raw"`. `symbol` is `NSE:<ledger_symbol>`: the symbol the
    corporate-action ledger uses, which is NSE's current symbol, because NSE serves a renamed
    stock's actions under its new name. It defaults to the bars' only published symbol; bars
    that span a rename must name it. The input needs exactly one query and one row per date
    (pick one series). Prices are copied unchanged. Bars of several ISINs are accepted only
    when `lineage_table` (from approved lineage facts) puts them in one lineage.
    """
    if bars.attrs.get("dsc_frame") != NSE_EQUITY_PRICES or "query" not in bars:
        raise ValueError("Pass a frame returned by DataLake.get_nse_equity_prices")
    if bars.attrs.get("price_basis") != "raw":
        raise IncompatibleAdjustmentError("These bars are not declared raw")
    if bars["query"].nunique() > 1:
        raise ValueError("Adjust one instrument at a time; filter bars to one query")
    # A reused ticker or changed ISIN is a different security: its factors and price basis
    # don't carry over, so one adjusted series across them would be wrong.
    unresolved = bars[bars["identity_status"] != "resolved"]
    if not unresolved.empty:
        raise UnknownIdentityError(
            f"{len(unresolved)} bars are not one proven security "
            f"({sorted(set(unresolved['identity_status']))}); adjust only bars whose reported "
            "ISIN identifies a single security, e.g. query by='isin'"
        )
    lineages = {lineage_table.get(i, i) for i in bars["isin"]} if lineage_table else set()
    if bars["instrument_id"].nunique() > 1 and len(lineages) != 1:
        raise AmbiguousIdentityError(
            f"These bars cover several securities {sorted(set(bars['isin']))}; adjust each "
            "ISIN separately"
        )
    if bars["date"].duplicated().any():
        raise ValueError(
            "Several rows share a date (more than one series or symbol); select one series"
        )
    if ledger_symbol is None:
        symbols = sorted(set(bars["symbol"]))
        if len(symbols) > 1:
            raise ValueError(
                f"These bars span several published symbols {symbols}; pass ledger_symbol= "
                "(the current NSE symbol, under which NSE lists the corporate actions)"
            )
        ledger_symbol = symbols[0] if symbols else None
    if ledger_symbol is not None:
        ledger_symbol = f"NSE:{normalize_identifiers(ledger_symbol, 'symbol')[0]}"
    frame = pd.DataFrame(
        {
            # No bars (e.g. a holiday window) give an empty frame, not a made-up symbol.
            "symbol": pd.Series(ledger_symbol, index=bars.index, dtype=object),
            "date": bars["date"],
            "open": bars["open"],
            "high": bars["high"],
            "low": bars["low"],
            "close": bars["close"],
            "volume": bars["volume"].astype("Float64").astype(float),
            "series": bars["series"],
            "isin": bars["isin"],
        }
    ).reset_index(drop=True)
    frame.attrs["price_basis"] = "raw"
    return frame


def describe_failures(sessions: pd.DataFrame) -> Mapping[str, str]:
    failed = sessions[sessions["file_status"].isin(FAILED_STATUSES)]
    return {f"{row.date.date()}": f"{row.file_status}: {row.detail}" for row in failed.itertuples()}
