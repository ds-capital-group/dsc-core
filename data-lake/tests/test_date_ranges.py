"""Tests for date ranges: joining them and finding the missing days."""

from datetime import date, datetime

import pandas as pd
import pytest

from dsc_datalake.date_ranges import (
    DateRange,
    find_missing_ranges,
    merge_ranges,
    overlap,
    span,
    to_date,
)


def days(start: str, end: str) -> DateRange:
    return DateRange(date.fromisoformat(start), date.fromisoformat(end))


def test_a_range_cannot_end_before_it_starts():
    with pytest.raises(ValueError):
        days("2025-01-05", "2025-01-01")


def test_to_date_accepts_strings_dates_datetimes_and_timestamps():
    expected = date(2025, 1, 31)
    assert to_date("2025-01-31") == expected
    assert to_date(expected) == expected
    assert to_date(datetime(2025, 1, 31, 15, 30)) == expected
    assert to_date(pd.Timestamp("2025-01-31")) == expected


def test_merge_joins_overlapping_and_touching_ranges():
    merged = merge_ranges(
        [
            days("2025-01-10", "2025-01-12"),
            days("2025-01-01", "2025-01-05"),
            days("2025-01-06", "2025-01-08"),
        ]
    )
    assert merged == [days("2025-01-01", "2025-01-08"), days("2025-01-10", "2025-01-12")]


def test_merge_keeps_a_range_that_sits_inside_another():
    merged = merge_ranges([days("2025-01-01", "2025-01-31"), days("2025-01-10", "2025-01-12")])
    assert merged == [days("2025-01-01", "2025-01-31")]


def test_nothing_stored_means_everything_is_missing():
    wanted = days("2025-01-01", "2025-01-10")
    assert find_missing_ranges(wanted, []) == [wanted]


def test_everything_stored_means_nothing_is_missing():
    assert (
        find_missing_ranges(days("2025-01-03", "2025-01-05"), [days("2025-01-01", "2025-01-10")])
        == []
    )


def test_missing_days_on_both_sides_and_in_the_middle():
    stored = [days("2025-01-03", "2025-01-04"), days("2025-01-07", "2025-01-08")]
    missing = find_missing_ranges(days("2025-01-01", "2025-01-10"), stored)
    assert missing == [
        days("2025-01-01", "2025-01-02"),
        days("2025-01-05", "2025-01-06"),
        days("2025-01-09", "2025-01-10"),
    ]


def test_stored_ranges_outside_the_wanted_range_are_ignored():
    stored = [days("2024-12-01", "2024-12-05"), days("2025-02-01", "2025-02-05")]
    wanted = days("2025-01-01", "2025-01-10")
    assert find_missing_ranges(wanted, stored) == [wanted]


def test_overlap_and_span():
    first, second = days("2025-01-01", "2025-01-10"), days("2025-01-05", "2025-01-20")
    assert overlap(first, second) == days("2025-01-05", "2025-01-10")
    assert overlap(first, days("2025-02-01", "2025-02-02")) is None
    assert span([second, first]) == days("2025-01-01", "2025-01-20")
    assert span([]) is None
