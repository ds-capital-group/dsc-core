"""Exchange session evidence for daily research: which days a segment traded, and when.

Each row is one segment on one India date. `trading_status` is "open", "closed" or "unknown";
unknown means no reviewed evidence, never "probably closed". Timestamps are exact so callers
can tell whether a daily bar could exist yet. The calendar says nothing about whether one
instrument traded or was suspended on an open day.
"""

from __future__ import annotations

from datetime import UTC, datetime, time, timedelta

import pandas as pd
import pyarrow as pa

from dsc_datalake.checks import Problem
from dsc_datalake.dataset import CacheMode, Dataset

EXCHANGE_CALENDAR = "exchange_calendar"
INDIA_TIMEZONE = "Asia/Kolkata"
STATUSES = ("open", "closed", "unknown")
SESSION_TYPES = {
    "open": {"regular", "special", "muhurat"},
    "closed": {"trading_holiday", "weekend"},
    "unknown": {"unknown"},
}
HOURS_COLUMNS = ["open_local", "close_local", "open_utc", "close_utc"]
DEFAULT_PUBLICATION_LAG = timedelta(hours=3)
"""Assumed gap between a session's close and its daily bar being available: 15:30 to the
18:30 India cutoff the daily price dataset uses. An assumption, not a provider guarantee."""

COMPLETENESS_COLUMNS = [
    "symbol",
    "date",
    "segment",
    "trading_status",
    "session_type",
    "close_utc",
    "expected_available_at",
    "has_bar",
    "fetched_at",
    "status",
]


def check_exchange_calendar(frame: pd.DataFrame) -> list[Problem]:
    """Reject contradictory session evidence: hours on closed days, bad times, missing lineage."""
    if frame.empty:
        return []
    bad = ~frame["trading_status"].isin(STATUSES)
    for status, types in SESSION_TYPES.items():
        bad |= (frame["trading_status"] == status) & ~frame["session_type"].isin(types)
    has_hours = frame[HOURS_COLUMNS].notna()
    bad |= has_hours.any(axis=1) & ~has_hours.all(axis=1)
    bad |= (frame["trading_status"] != "open") & has_hours.any(axis=1)
    timed = has_hours.all(axis=1)
    if timed.any():
        rows = frame[timed]
        local_open = pd.to_datetime(rows["open_local"])
        bad.loc[timed] |= (
            (local_open.dt.tz_convert(INDIA_TIMEZONE).dt.normalize().dt.tz_localize(None))
            != pd.to_datetime(rows["session_date"])
        ).to_numpy()
        bad.loc[timed] |= (rows["open_utc"] >= rows["close_utc"]).to_numpy()
        bad.loc[timed] |= (rows["open_local"] != rows["open_utc"]).to_numpy()
        bad.loc[timed] |= (rows["close_local"] != rows["close_utc"]).to_numpy()
    for column in ("exchange", "segment", "status_basis", "status_evidence", "status_evidence_url"):
        bad |= frame[column].astype("string").str.strip().eq("").fillna(True)
    sha = frame["status_evidence_sha256"].astype("string")
    bad |= sha.notna() & ~sha.str.fullmatch(r"[0-9a-f]{64}").fillna(False)
    bad |= frame["available_at"].notna() & (
        frame["status_available_at"].isna() | (frame["available_at"] < frame["status_available_at"])
    )
    return [Problem("contradictory session evidence", True, frame[bad])] if bad.any() else []


exchange_calendar = Dataset(
    name=EXCHANGE_CALENDAR,
    description=(
        "NSE equity (CM) and equity-derivative (FO) session status and hours per India date, "
        "with settlement holidays, publication times and evidence lineage."
    ),
    columns=pa.schema(
        [
            ("exchange", pa.string()),
            ("segment", pa.string()),
            ("session_date", pa.date32()),
            ("timezone", pa.string()),
            ("trading_status", pa.string()),
            ("session_type", pa.string()),
            ("holiday_name", pa.string()),
            ("open_local", pa.timestamp("us", tz=INDIA_TIMEZONE)),
            ("close_local", pa.timestamp("us", tz=INDIA_TIMEZONE)),
            ("open_utc", pa.timestamp("us", tz="UTC")),
            ("close_utc", pa.timestamp("us", tz="UTC")),
            ("breaks", pa.string()),
            ("hours_basis", pa.string()),
            ("hours_note", pa.string()),
            ("hours_evidence", pa.string()),
            ("settlement_holiday", pa.bool_()),
            ("settlement_holiday_name", pa.string()),
            ("status_basis", pa.string()),
            ("status_evidence", pa.string()),
            ("status_evidence_url", pa.string()),
            ("status_evidence_sha256", pa.string()),
            ("status_available_at", pa.timestamp("us", tz="UTC")),
            ("hours_available_at", pa.timestamp("us", tz="UTC")),
            ("available_at", pa.timestamp("us", tz="UTC")),
            ("exceptions_reviewed", pa.bool_()),
        ]
    ),
    key_columns=[],
    unique_columns=["exchange", "segment", "session_date"],
    cache_mode=CacheMode.DATE_RANGE,
    date_column="session_date",
    market_timezone=INDIA_TIMEZONE,
    # Published schedule evidence for a date may be recorded from the start of that India date.
    # It does not mean the session is over; use close_utc for that.
    day_complete_at=time(0),
    checks=[check_exchange_calendar],
)


def as_known_at(calendar: pd.DataFrame, known_at: str | datetime) -> pd.DataFrame:
    """Hide evidence not yet published at `known_at`.

    Rows whose status publication time is unknown or later become "unknown". Open rows whose
    hours were published later keep their status but lose their hours. This is conservative:
    it never reconstructs what an earlier, since-replaced announcement said.
    """
    moment = pd.Timestamp(known_at)
    if moment.tzinfo is None:
        raise ValueError("known_at must be timezone-aware")
    moment = moment.tz_convert(UTC)
    frame = calendar.copy()
    status_unknown = frame["status_available_at"].isna() | (frame["status_available_at"] > moment)
    hours_unknown = (
        ~status_unknown
        & frame["open_utc"].notna()
        & (frame["hours_available_at"].isna() | (frame["hours_available_at"] > moment))
    )
    frame.loc[status_unknown, ["trading_status", "session_type"]] = "unknown"
    frame.loc[status_unknown, "status_basis"] = "not_known_at"
    for column in HOURS_COLUMNS:
        frame.loc[status_unknown | hours_unknown, column] = pd.NaT
    frame.loc[status_unknown | hours_unknown, ["breaks", "hours_note"]] = None
    frame.loc[status_unknown | hours_unknown, "hours_basis"] = "not_known_at"
    return frame


def daily_completeness(
    calendar: pd.DataFrame,
    bars: pd.DataFrame,
    symbols: list[str],
    now: datetime,
    *,
    segment: str = "CM",
    publication_lag: timedelta = DEFAULT_PUBLICATION_LAG,
) -> pd.DataFrame:
    """Classify every symbol and calendar date, separating calendar facts from instrument facts.

    Statuses: "present" and "reported_no_trade" (a bar with zero volume) come from the price
    source. "closed", "calendar_unknown", "session_not_closed" and "awaiting_publication" come
    from the calendar and the clock. "missing" means the session was open and its expected
    publication time has passed, but no bar is stored: a missing report or an instrument-level
    suspension/no-trade, which the calendar alone cannot tell apart. "bar_on_closed_session"
    and "fetched_before_close" flag bars that disagree with the calendar.
    """
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    now_utc = pd.Timestamp(now).tz_convert(UTC)
    sessions = calendar.loc[
        calendar["segment"] == segment,
        ["session_date", "segment", "trading_status", "session_type", "close_utc"],
    ].copy()
    sessions["date"] = pd.to_datetime(sessions.pop("session_date"))
    sessions["expected_available_at"] = sessions["close_utc"] + publication_lag
    bars = bars.loc[:, ["symbol", "date", "volume", "fetched_at"]].copy()
    bars["date"] = pd.to_datetime(bars["date"])
    grid = pd.MultiIndex.from_product([symbols, sessions["date"]], names=["symbol", "date"])
    frame = (
        grid.to_frame(index=False)
        .merge(sessions, on="date", how="left")
        .merge(bars, on=["symbol", "date"], how="left", indicator=True)
    )
    frame["has_bar"] = frame.pop("_merge") == "both"
    frame["status"] = [_completeness_status(row, now_utc) for row in frame.itertuples()]
    return frame.loc[:, COMPLETENESS_COLUMNS].sort_values(["symbol", "date"], ignore_index=True)


def _completeness_status(row, now: pd.Timestamp) -> str:
    if row.trading_status == "unknown":
        return "calendar_unknown"
    if row.trading_status == "closed":
        return "bar_on_closed_session" if row.has_bar else "closed"
    if pd.isna(row.close_utc):
        return (
            ("present" if row.volume else "reported_no_trade") if row.has_bar else "hours_unknown"
        )
    if row.has_bar:
        if row.fetched_at < row.close_utc:
            return "fetched_before_close"
        return "present" if row.volume else "reported_no_trade"
    if now < row.close_utc:
        return "session_not_closed"
    if now < row.expected_available_at:
        return "awaiting_publication"
    return "missing"
