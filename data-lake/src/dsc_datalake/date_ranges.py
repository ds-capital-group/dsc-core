"""Date ranges: a first day and a last day, both included.

The cache uses date ranges to remember which days it has stored and to work out
which days are still missing.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, timedelta

ONE_DAY = timedelta(days=1)


@dataclass(frozen=True, order=True)
class DateRange:
    """All days from `start` to `end`, including both of them."""

    start: date
    end: date

    def __post_init__(self) -> None:
        if self.start > self.end:
            raise ValueError(f"A date range can't end before it starts: {self.start} to {self.end}")

    def __str__(self) -> str:
        return f"{self.start} to {self.end}"

    def contains(self, day: date) -> bool:
        """Return True if `day` is inside this range."""
        return self.start <= day <= self.end


def to_date(value: str | date | datetime) -> date:
    """Turn '2024-01-31', a date, a datetime or a pandas Timestamp into a plain date."""
    # A datetime (and a pandas Timestamp) is also a date, so check for it first.
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        return date.fromisoformat(value.strip())
    raise TypeError(f"Expected a date like '2024-01-31', got {value!r}")


def merge_ranges(ranges: Iterable[DateRange]) -> list[DateRange]:
    """Sort the ranges and join any that overlap or sit right next to each other.

    Example: Jan 1-5 and Jan 6-9 become Jan 1-9.
    """
    merged: list[DateRange] = []
    for current in sorted(ranges):
        if merged and current.start <= merged[-1].end + ONE_DAY:
            last = merged[-1]
            merged[-1] = DateRange(last.start, max(last.end, current.end))
        else:
            merged.append(current)
    return merged


def find_missing_ranges(wanted: DateRange, stored: Iterable[DateRange]) -> list[DateRange]:
    """Return the parts of `wanted` that none of the `stored` ranges cover.

    Example: wanting Jan 1-10 with Jan 3-5 stored leaves Jan 1-2 and Jan 6-10 missing.
    """
    missing: list[DateRange] = []
    first_uncovered_day = wanted.start
    for piece in merge_ranges(stored):
        if piece.end < first_uncovered_day:
            continue
        if piece.start > wanted.end:
            break
        if piece.start > first_uncovered_day:
            missing.append(DateRange(first_uncovered_day, piece.start - ONE_DAY))
        first_uncovered_day = piece.end + ONE_DAY
        if first_uncovered_day > wanted.end:
            return missing
    missing.append(DateRange(first_uncovered_day, wanted.end))
    return missing


def overlap(first: DateRange, second: DateRange) -> DateRange | None:
    """Return the days that are in both ranges, or None if they don't overlap."""
    start = max(first.start, second.start)
    end = min(first.end, second.end)
    return DateRange(start, end) if start <= end else None


def span(ranges: Iterable[DateRange]) -> DateRange | None:
    """Return the smallest single range that contains all the given ranges (None if there are none)."""
    ranges = list(ranges)
    if not ranges:
        return None
    return DateRange(min(r.start for r in ranges), max(r.end for r in ranges))
