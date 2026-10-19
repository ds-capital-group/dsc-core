"""Tests for the read-through cache: hits, misses, gaps, failures, and the cache and on_error options."""

import logging
from datetime import date

import pandas as pd
import pytest
from fake_source import ALL_TEST_DATASETS, FakeSource, days, expected_values

from dsc_datalake import CacheMissError, FetchFailedError, TemporarySourceError


@pytest.fixture
def source():
    return FakeSource()


@pytest.fixture
def lake(make_lake, source):
    lake = make_lake()
    for dataset in ALL_TEST_DATASETS:
        lake.add_dataset(dataset, source)
    return lake


def events(caplog) -> list[str]:
    """The cache events logged so far, e.g. ["cache_miss", "cache_saved"].

    The once-per-process governance warning depends on test order, so it is left out here and
    tested in test_registry.py.
    """
    return [
        record.event
        for record in caplog.records
        if getattr(record, "event", "governance_unverified") != "governance_unverified"
    ]


def get_apples(lake, start="2025-01-01", end="2025-01-05", **options):
    return lake.get("daily_values", keys="apple", start=start, end=end, **options)


def test_first_call_logs_a_miss_then_fetches_and_saves(lake, source, caplog):
    with caplog.at_level(logging.INFO, logger="dsc_datalake"):
        frame = get_apples(lake)
    assert events(caplog) == ["cache_miss", "cache_saved"]
    assert source.fetched_ranges() == [days("2025-01-01", "2025-01-05")]
    assert len(frame) == 5
    assert frame["value"].tolist() == expected_values(frame)


def test_the_same_call_again_is_a_hit_with_no_fetch(lake, source, caplog):
    first = get_apples(lake)
    with caplog.at_level(logging.DEBUG, logger="dsc_datalake"):
        second = get_apples(lake)
    assert events(caplog) == ["cache_hit"]
    assert len(source.calls) == 1
    pd.testing.assert_frame_equal(first, second)


def test_a_new_lake_on_the_same_folder_uses_the_stored_data(make_lake, source):
    first_lake = make_lake()
    first_lake.add_dataset(ALL_TEST_DATASETS[0], source)
    get_apples(first_lake)
    second_lake = make_lake()
    second_lake.add_dataset(ALL_TEST_DATASETS[0], source)
    assert len(get_apples(second_lake)) == 5
    assert len(source.calls) == 1


def test_only_the_missing_days_are_fetched(lake, source):
    get_apples(lake, "2025-01-01", "2025-01-05")
    frame = get_apples(lake, "2025-01-03", "2025-01-08")
    assert source.fetched_ranges()[1] == days("2025-01-06", "2025-01-08")
    assert frame["date"].dt.day.tolist() == [3, 4, 5, 6, 7, 8]


def test_a_gap_in_the_middle_is_fetched_on_its_own(lake, source):
    get_apples(lake, "2025-01-01", "2025-01-03")
    get_apples(lake, "2025-01-08", "2025-01-10")
    frame = get_apples(lake, "2025-01-01", "2025-01-10")
    assert source.fetched_ranges()[2] == days("2025-01-04", "2025-01-07")
    assert frame["date"].dt.day.tolist() == list(range(1, 11))


def test_continuous_datasets_also_refetch_a_few_stored_days(lake, source):
    # The clock says 10 January 2025, so every December day is final.
    lake.get("continuous_values", keys="apple", start="2024-12-01", end="2024-12-20")
    lake.get("continuous_values", keys="apple", start="2024-12-01", end="2024-12-31")
    # history_check_rows=3: Dec 18-20 are fetched again to compare, along with the new Dec 21-31.
    assert source.fetched_ranges()[1] == days("2024-12-18", "2024-12-31")


def test_continuous_datasets_fill_the_gap_up_to_the_stored_days(lake, source):
    lake.get("continuous_values", keys="apple", start="2024-12-01", end="2024-12-10")
    lake.get("continuous_values", keys="apple", start="2024-12-20", end="2024-12-25")
    assert source.fetched_ranges()[1] == days("2024-12-08", "2024-12-25")
    summary = lake.summary("continuous_values")
    assert summary.loc[0, "stored_from"] == date(2024, 12, 1)
    assert summary.loc[0, "stored_to"] == date(2024, 12, 25)


def test_days_without_data_are_stored_as_empty(lake, source):
    source.first_day = date(2025, 1, 1)  # like a stock that was listed on 1 January
    first = get_apples(lake, "2024-12-01", "2024-12-31")
    second = get_apples(lake, "2024-12-01", "2024-12-31")
    assert first.empty and second.empty
    assert len(source.calls) == 1


def test_a_failed_fetch_stores_nothing_and_raises(lake, source, caplog):
    source.failures = [TemporarySourceError("the network is down")]
    with caplog.at_level(logging.INFO, logger="dsc_datalake"):
        with pytest.raises(FetchFailedError, match="apple"):
            get_apples(lake)
    assert "fetch_failed" in events(caplog)
    assert lake.summary("daily_values").empty
    assert len(get_apples(lake)) == 5  # the next call simply tries again
    assert len(source.calls) == 2


def test_offline_never_fetches(lake, source):
    with pytest.raises(CacheMissError):
        get_apples(lake, cache="offline")
    assert source.calls == []
    get_apples(lake)
    assert len(get_apples(lake, cache="offline")) == 5
    assert len(source.calls) == 1


def test_refresh_fetches_again_even_when_stored(lake, source):
    get_apples(lake)
    source.multiplier = 2.0
    frame = get_apples(lake, cache="refresh")
    assert len(source.calls) == 2
    assert frame["value"].tolist() == expected_values(frame, multiplier=2.0)


def test_lake_refresh_fetches_everything_stored_for_a_key(lake, source):
    get_apples(lake, "2025-01-01", "2025-01-05")
    lake.refresh("daily_values", keys="apple")
    assert source.fetched_ranges()[1] == days("2025-01-01", "2025-01-05")


def test_on_error_skip_returns_the_keys_that_worked(lake, source, caplog):
    source.unknown_keys = {"nosuchthing"}
    with pytest.raises(FetchFailedError) as raised:
        lake.get(
            "daily_values", keys=["apple", "nosuchthing"], start="2025-01-01", end="2025-01-05"
        )
    assert list(raised.value.failures) == ["nosuchthing"]

    with caplog.at_level(logging.WARNING, logger="dsc_datalake"):
        frame = lake.get(
            "daily_values",
            keys=["apple", "nosuchthing"],
            start="2025-01-01",
            end="2025-01-05",
            on_error="skip",
        )
    assert set(frame["item"]) == {"apple"}
    assert "skipped" in events(caplog)


def test_several_keys_come_back_in_one_sorted_table(lake):
    frame = lake.get(
        "daily_values", keys=["pear", "apple", "pear"], start="2025-01-01", end="2025-01-02"
    )
    assert frame["item"].tolist() == ["apple", "apple", "pear", "pear"]


def test_bad_data_is_rejected_and_kept_for_inspection(lake, source, lake_folder):
    source.duplicate_rows = True
    with pytest.raises(FetchFailedError, match="more than once"):
        get_apples(lake)
    assert lake.summary("daily_values").empty
    assert len(list((lake_folder / "_rejected").rglob("*.parquet"))) == 1


def test_snapshot_datasets_are_stored_whole(lake, source):
    first = lake.get("fruit_prices")
    second = lake.get("fruit_prices")
    assert len(source.calls) == 1
    assert first["fruit"].tolist() == ["apple", "pear"]
    pd.testing.assert_frame_equal(first, second)
    with pytest.raises(ValueError):
        lake.get("fruit_prices", start="2025-01-01", end="2025-01-02")


def test_summary_and_delete(lake, source):
    get_apples(lake)
    lake.get("daily_values", keys="pear", start="2025-01-01", end="2025-01-03")
    summary = lake.summary("daily_values")
    assert summary["key"].tolist() == ["apple", "pear"]
    assert summary["rows"].tolist() == [5, 3]
    assert summary["is_current"].all()

    lake.delete("daily_values", keys="apple")
    assert lake.summary("daily_values")["key"].tolist() == ["pear"]
    get_apples(lake)
    assert len(source.calls) == 3  # apple had to be fetched again


def test_helpful_errors_for_wrong_use(lake):
    with pytest.raises(KeyError, match="Known datasets"):
        lake.get("no_such_dataset", keys="apple", start="2025-01-01", end="2025-01-02")
    with pytest.raises(ValueError, match="start and an end"):
        lake.get("daily_values", keys="apple")
    with pytest.raises(ValueError, match="needs keys"):
        lake.get("daily_values", start="2025-01-01", end="2025-01-02")
    with pytest.raises(ValueError, match="cache must be"):
        get_apples(lake, cache="sometimes")
    with pytest.raises(TypeError, match="extra options"):
        get_apples(lake, adjust="total_return")
