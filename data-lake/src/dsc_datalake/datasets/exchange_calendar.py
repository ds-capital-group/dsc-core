"""Exchange session evidence for daily research: which days a segment traded, and when.

Each row is one segment on one India date. `trading_status` is "open", "closed" or "unknown";
unknown means no reviewed evidence, never "probably closed". Timestamps are exact so callers
can tell whether a daily bar could exist yet. The calendar says nothing about whether one
instrument traded or was suspended on an open day.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta

import pandas as pd
import pyarrow as pa

from dsc_datalake.checks import Problem
from dsc_datalake.dataset import CacheMode, Dataset
from dsc_datalake.date_ranges import to_date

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
    hours were published later keep their status. Hide the withheld values and their evidence.
    Clearing status has no independent publication timestamp, so it is always withheld here.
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
    frame.loc[
        status_unknown,
        ["holiday_name", "status_evidence", "status_evidence_url", "status_evidence_sha256"],
    ] = None
    frame.loc[status_unknown, "status_available_at"] = pd.NaT
    for column in HOURS_COLUMNS:
        frame.loc[status_unknown | hours_unknown, column] = pd.NaT
    frame.loc[status_unknown | hours_unknown, ["breaks", "hours_note", "hours_evidence"]] = None
    frame.loc[status_unknown | hours_unknown, "hours_basis"] = "not_known_at"
    frame.loc[status_unknown | hours_unknown, ["hours_available_at", "available_at"]] = pd.NaT
    frame["settlement_holiday"] = pd.Series(pd.NA, index=frame.index, dtype="boolean")
    frame["settlement_holiday_name"] = None
    return frame


class SessionUnknownError(LookupError):
    """The calendar has no reviewed evidence for a day the answer depends on."""


@dataclass(frozen=True)
class ExpiryAdjustment:
    underlying: str
    scheduled: date
    effective: date
    adjusted: bool
    basis: str
    """"scheduled_session", "previous_regular_session_rule" or "circular"."""
    evidence: str
    available_at: pd.Timestamp | None
    """When everything the answer relies on had been published; None if not verified."""


def adjust_expiry(
    calendar: pd.DataFrame,
    underlying: str,
    scheduled: str | date,
    *,
    notices=(),
    known_at: str | datetime | None = None,
    max_lookback_days: int = 10,
) -> ExpiryAdjustment:
    """The FO session on which a contract scheduled for `scheduled` actually expires.

    A circular in `notices` for this underlying (or "*") wins. Otherwise the expiry moves back
    to the most recent *regular* open session: NSE has used a Saturday special session once
    (22-Jan-2024) and refused one (20-May-2024), so special and Muhurat sessions are never
    chosen by rule. Any unknown day on the way raises SessionUnknownError rather than guessing.
    `scheduled` itself comes from contract specifications, which this calendar does not hold.
    """
    day = to_date(scheduled)
    name = underlying.strip().upper()
    if known_at is not None:
        calendar = as_known_at(calendar, known_at)
        moment = pd.Timestamp(known_at).tz_convert(UTC)
        notices = [n for n in notices if _published(n.circular.published) <= moment]
    rows = calendar.loc[calendar["segment"] == "FO"].set_index("session_date")

    def session(when: date):
        stamp = pd.Timestamp(when)
        if stamp not in rows.index or rows.at[stamp, "trading_status"] == "unknown":
            raise SessionUnknownError(f"No reviewed FO session evidence for {when}")
        return rows.loc[stamp]

    notice = next((n for n in notices if n.scheduled == day and n.underlying in (name, "*")), None)
    if notice is not None:
        target = session(notice.effective)
        if target["trading_status"] != "open":
            raise SessionUnknownError(f"Circular expiry day {notice.effective} is not open")
        times = [_published(notice.circular.published), target["status_available_at"]]
        return ExpiryAdjustment(
            name,
            day,
            notice.effective,
            notice.effective != day,
            "circular",
            notice.circular.ref,
            None if any(pd.isna(t) for t in times) else max(times),
        )
    consulted = []
    for offset in range(max_lookback_days + 1):
        when = day - timedelta(days=offset)
        row = session(when)
        consulted.append(row)
        if row["trading_status"] == "open" and row["session_type"] == "regular":
            times = [r["status_available_at"] for r in consulted]
            refs = dict.fromkeys(r["status_evidence"] for r in consulted)
            return ExpiryAdjustment(
                name,
                day,
                when,
                when != day,
                "scheduled_session" if when == day else "previous_regular_session_rule",
                "; ".join(refs),
                None if any(pd.isna(t) for t in times) else max(times),
            )
    raise SessionUnknownError(f"No regular FO session within {max_lookback_days} days of {day}")


@dataclass(frozen=True)
class NextSession:
    available_at: pd.Timestamp
    segment: str
    session_date: date
    session_type: str
    open_utc: pd.Timestamp | None
    """None when the session's hours were not known (at `known_at`, or unreviewed)."""
    close_utc: pd.Timestamp | None
    evidence: str


def next_session(
    calendar: pd.DataFrame,
    available_at: str | datetime,
    *,
    segment: str = "CM",
    known_at: str | datetime | None = None,
) -> NextSession:
    """The first session that opens strictly after information became available.

    Use it to time event-driven trades: results published Friday 19:00 can first be acted on
    in the next session, never at Friday's close. A release during a session also maps to the
    next session, which is conservative for daily strategies. Special and Muhurat sessions
    count because they trade. Pass `known_at=available_at` to use only the calendar that was
    published by then. A gap or an unknown day before an open session raises
    SessionUnknownError rather than skipping it.
    """
    moment = pd.Timestamp(available_at)
    if moment.tzinfo is None:
        raise ValueError("available_at must be timezone-aware")
    moment = moment.tz_convert(UTC)
    if known_at is not None:
        calendar = as_known_at(calendar, known_at)
    event_day = moment.tz_convert(INDIA_TIMEZONE).date()
    rows = calendar.loc[calendar["segment"] == segment].set_index("session_date").sort_index()
    rows = rows.loc[rows.index >= pd.Timestamp(event_day)]
    expected = pd.Timestamp(event_day)
    for when, row in rows.iterrows():
        if when != expected:
            raise SessionUnknownError(f"No calendar row for {expected.date()} ({segment})")
        expected += pd.Timedelta(days=1)
        if row["trading_status"] == "unknown":
            raise SessionUnknownError(f"{segment} session on {when.date()} is unknown")
        if row["trading_status"] == "closed":
            continue
        has_hours = pd.notna(row["open_utc"])
        if has_hours and row["open_utc"] <= moment:
            continue  # Already open or over when the information arrived.
        if not has_hours and when.date() == event_day:
            raise SessionUnknownError(f"{segment} hours on {when.date()} are unknown")
        return NextSession(
            moment,
            segment,
            when.date(),
            row["session_type"],
            row["open_utc"] if has_hours else None,
            row["close_utc"] if has_hours else None,
            row["status_evidence"],
        )
    raise SessionUnknownError(f"No {segment} session after {moment} in the calendar supplied")


def _published(day: date) -> pd.Timestamp:
    """Circular dates are treated as known from the start of the next India day."""
    return pd.Timestamp(day + timedelta(days=1), tz=INDIA_TIMEZONE).tz_convert(UTC)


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
