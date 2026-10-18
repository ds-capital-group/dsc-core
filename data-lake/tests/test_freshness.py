"""Tests for freshness: unfinished days are never stored, and recent days are re-checked.

The tests use DAILY_VALUES, whose days are complete at 18:30 India time and settle after 2 days.
"""

from dataclasses import replace
from datetime import date

import pandas as pd
import pytest
from fake_source import ALL_TEST_DATASETS, FakeSource, days, expected_values


@pytest.fixture
def source():
    return FakeSource()


@pytest.fixture
def lake(make_lake, source):
    lake = make_lake()
    for dataset in ALL_TEST_DATASETS:
        lake.add_dataset(replace(dataset, revalidate_cached=True), source)
    return lake


def get_apples(lake, start="2025-01-01", end="2025-01-10"):
    return lake.get("daily_values", keys="apple", start=start, end=end)


def test_requests_stop_at_the_last_complete_day(lake, source, clock):
    clock.set_india_time(2025, 1, 10, hour=14)  # before 18:30, so 10 January isn't complete yet
    frame = get_apples(lake)
    assert source.fetched_ranges() == [days("2025-01-01", "2025-01-09")]
    assert frame["date"].max() == pd.Timestamp("2025-01-09")


def test_today_is_fetched_only_once_it_is_complete(lake, source, clock):
    clock.set_india_time(2025, 1, 10, hour=9)
    assert get_apples(lake, "2025-01-10", "2025-01-10").empty
    assert source.calls == []
    clock.set_india_time(2025, 1, 10, hour=19)
    assert len(get_apples(lake, "2025-01-10", "2025-01-10")) == 1


def test_recent_days_are_fetched_again_after_the_next_day_completes(lake, source, clock):
    get_apples(lake)  # Friday 10 January, 8 pm
    clock.set_india_time(2025, 1, 10, hour=23)
    get_apples(lake)
    clock.set_india_time(2025, 1, 11, hour=10)
    get_apples(lake)
    assert len(source.calls) == 1  # no new day has completed since the first fetch

    clock.set_india_time(2025, 1, 11, hour=19)
    get_apples(lake)
    # Fetched on the 10th, the 9th and 10th were still provisional, so only they are re-checked.
    assert source.fetched_ranges()[1] == days("2025-01-09", "2025-01-10")


def test_days_become_final_after_settle_days(lake, source, clock):
    get_apples(lake)
    for day in [11, 12, 13, 14]:
        clock.set_india_time(2025, 1, day, hour=19)
        get_apples(lake)
    assert source.fetched_ranges() == [
        days("2025-01-01", "2025-01-10"),
        days("2025-01-09", "2025-01-10"),
        days("2025-01-10", "2025-01-10"),
    ]


def test_corrections_to_recent_days_are_picked_up(lake, source, clock):
    get_apples(lake)
    source.multiplier = 1.5  # the source corrects its numbers
    clock.set_india_time(2025, 1, 11, hour=19)
    frame = get_apples(lake)
    assert frame["value"].tolist()[:8] == expected_values(frame.head(8))
    assert frame["value"].tolist()[8:] == expected_values(frame.tail(2), multiplier=1.5)


def test_weekend_sessions_are_stored_like_any_other_day(lake, source, clock):
    budget_day = date(2025, 2, 1)  # a Saturday, when NSE opened for the Union Budget
    source.only_days = {date(2025, 1, 31), budget_day, date(2025, 2, 3)}
    clock.set_india_time(2025, 2, 10)
    frame = get_apples(lake, "2025-01-30", "2025-02-04")
    assert frame["date"].dt.date.tolist() == [date(2025, 1, 31), budget_day, date(2025, 2, 3)]
    weekend = get_apples(lake, "2025-02-01", "2025-02-02")
    assert weekend["date"].dt.date.tolist() == [budget_day]
    assert len(source.calls) == 1


def test_snapshots_are_fetched_again_once_too_old(lake, source, clock):
    lake.get("fruit_prices")
    clock.advance(hours=11)
    lake.get("fruit_prices")
    assert len(source.calls) == 1
    clock.advance(hours=2)  # now older than the 12 hours FRUIT_PRICES allows
    source.multiplier = 3.0
    frame = lake.get("fruit_prices")
    assert len(source.calls) == 2
    assert frame["price"].tolist() == [3.0, 6.0]
