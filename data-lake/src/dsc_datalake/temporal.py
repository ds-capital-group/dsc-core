"""The equity temporal model: which timestamp answers which question.

Every derived equity row keeps these apart; none ever stands in for another.

- `effective_at`: when the market event or session happened (ex-date, session date).
- `source_available_at`: when the information became public, with
  `source_availability_basis` saying how that is known. Null means unknown.
- `lake_committed_at`: when this lake stored the input. `as_of`, snapshots and observed
  `known_at` replay use it to select archived vintages.
- `reviewed_at` / `approved_at`: evidence governance. They never move public knowledge.
- `factor_available_at`: the latest availability of the action, reference and terms a
  factor needs. Observed factor replay uses the selected reference bhavcopy's lake commit.

The publication helpers here filter by `source_available_at` / `factor_available_at` for
ledgers, factors and explicit `replay="assume_original"` diagnostics. Canonical raw-price,
F&O-spec and factor observed replay first select revisions committed by the cutoff. Source-publication
estimates never prove which archive bytes existed then; evidence versions govern interpretation.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pandas as pd

INDIA = ZoneInfo("Asia/Kolkata")

UNKNOWN = "unknown"
DATE_ONLY_NEXT_DAY = "document_date_next_india_day"
"""A document dated D (no time of day) counts as public from 00:00 India time on D + 1."""


class SourceAvailabilityUnknownError(LookupError):
    """`known_at` was asked about an input whose public availability time is not known."""


class SessionEvidenceConflictError(LookupError):
    """A selected calendar closure contradicts a retained positive-volume session file."""

    def __init__(self, segment: str, session: str, archive_sha256: str):
        self.segment = segment
        self.session = session
        self.archive_sha256 = archive_sha256
        super().__init__(
            f"NSE {segment} session {session}: the selected calendar says closed, but the "
            f"retained bhavcopy reports positive volume (SHA-256 {archive_sha256})"
        )


def to_utc(moment: str | datetime | pd.Timestamp) -> pd.Timestamp:
    value = pd.Timestamp(moment)
    if value.tzinfo is None:
        raise ValueError("known_at must be timezone-aware")
    return value.tz_convert(UTC)


def next_india_day(day: date) -> pd.Timestamp:
    """00:00 India time on the day after `day`, in UTC."""
    return pd.Timestamp(datetime.combine(day + timedelta(days=1), time(0), INDIA)).tz_convert(UTC)


def latest(values: Iterable) -> pd.Timestamp | None:
    """The latest of several availability times, or None when any of them is unknown."""
    result = None
    for value in values:
        if value is None or pd.isna(value):
            return None
        value = pd.Timestamp(value)
        result = value if result is None or value > result else result
    return result


def known_by(available_at, moment: pd.Timestamp | None, observed_public_at=None) -> str:
    """'known', 'not_known_at' or 'source_availability_unknown' for one input under known_at.

    `observed_public_at` is when this lake saw the input on the provider's public site. That
    proves it was public by then (an upper bound), never that it wasn't public earlier.
    """
    if moment is None:
        return "known"
    if observed_public_at is not None and pd.notna(observed_public_at):
        if pd.Timestamp(observed_public_at) <= moment:
            return "known"
    if available_at is None or pd.isna(available_at):
        return "source_availability_unknown"
    return "known" if pd.Timestamp(available_at) <= moment else "not_known_at"
