"""Source vintages for strict point-in-time replay, independent of cache revisions."""

from __future__ import annotations

import hashlib
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

Basis = Literal["exact", "verified_date_upper_bound", "unknown"]
Clock = Literal["public", "observed"]


def utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("timestamps require a timezone")
    return value.astimezone(UTC)


def date_upper_bound(day: date, zone: str) -> datetime:
    """A verified publication date is safe only after the local date has elapsed."""
    return utc(datetime.combine(day + timedelta(days=1), time.min, ZoneInfo(zone)))


@dataclass(frozen=True, slots=True)
class Vintage:
    series: str
    key: str
    revision: int
    value: str | None
    evidence_sha256: str
    published_at: datetime | None
    basis: Basis
    first_seen_at: datetime
    ready_at: datetime
    recorded_at: datetime
    effective_at: datetime | None = None
    effective_date: date | None = None
    withdrawn: bool = False

    def __post_init__(self) -> None:
        if not self.series or not self.key or self.revision < 1:
            raise ValueError("nonempty series/key and positive source revision required")
        if self.basis not in {"exact", "verified_date_upper_bound", "unknown"}:
            raise ValueError("invalid publication evidence basis")
        if (self.basis == "unknown") != (self.published_at is None):
            raise ValueError("publication clock and evidence basis disagree")
        if len(self.evidence_sha256) != 64 or any(
            c not in "0123456789abcdef" for c in self.evidence_sha256
        ):
            raise ValueError("valid lowercase SHA-256 required")
        if self.withdrawn != (self.value is None):
            raise ValueError("only a withdrawal may have a null value")
        if not utc(self.first_seen_at) <= utc(self.ready_at) <= utc(self.recorded_at):
            raise ValueError("first seen, ready and recorded clocks must be ordered")
        for name in ("published_at", "effective_at"):
            value = getattr(self, name)
            if value is not None:
                utc(value)
        if self.basis == "exact" and utc(self.published_at) > utc(self.first_seen_at):
            raise ValueError("exact publication cannot follow public receipt")

    def eligible_at(self, clock: Clock) -> datetime | None:
        if clock == "public":
            return self.published_at
        if clock == "observed":
            # No operational replay before the version was durably queryable.
            return max(self.recorded_at, self.published_at or self.recorded_at)
        raise ValueError("unsupported replay clock")


def evidence_digest(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def select_vintages(
    vintages: Iterable[Vintage],
    *,
    decision_at: datetime,
    dataset_as_of: datetime,
    clock: Clock,
    require_effective: bool = False,
) -> dict[tuple[str, str], Vintage]:
    """Select exact source editions at T from a pinned record-time view.

    Revision is source precedence, not ingestion order. If the latest *eligible*
    edition withdraws or supersedes an event with new future timing, an older
    version cannot come back into effect. Unknown effective instants fail closed
    in this mode. Track policy step events as separate keys.
    """
    cutoff, pin = utc(decision_at), utc(dataset_as_of)
    if clock not in {"public", "observed"}:
        raise ValueError("unsupported replay clock")
    seen = {}
    selected = {}
    for row in vintages:
        if row.recorded_at > pin:
            continue
        identity = (row.series, row.key, row.revision)
        prior = seen.get(identity)
        if prior is not None and prior != row:
            raise ValueError(f"conflicting immutable revision: {identity}")
        seen[identity] = row
        available = row.eligible_at(clock)
        if available is None or available > cutoff:
            continue
        key = (row.series, row.key)
        if key not in selected or selected[key].revision < row.revision:
            selected[key] = row
    return {
        key: row
        for key, row in selected.items()
        if not row.withdrawn
        and (not require_effective or (row.effective_at is not None and row.effective_at <= cutoff))
    }
