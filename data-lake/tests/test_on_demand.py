"""JIT behavior across clock changes, restart, range gaps and failed fills."""

from concurrent.futures import ThreadPoolExecutor

import pandas as pd
import pytest
from fake_source import DAILY_VALUES, FRUIT_PRICES, FakeSource, days

from dsc_datalake import FetchFailedError, TemporarySourceError


def get(lake, start="2025-01-01", end="2025-01-10", keys="apple", **options):
    return lake.get("daily_values", keys=keys, start=start, end=end, **options)


def setup(make_lake, source):
    lake = make_lake()
    lake.add_dataset(DAILY_VALUES, source)
    lake.add_dataset(FRUIT_PRICES, source)
    return lake


def test_covered_recent_data_survives_age_and_restart(make_lake, clock):
    source = FakeSource()
    lake = setup(make_lake, source)
    before = get(lake)
    clock.advance(days=30)
    source.multiplier = 2
    restarted = setup(make_lake, source)
    pd.testing.assert_frame_equal(before, get(restarted))
    assert len(source.calls) == 1
    changed = get(restarted, cache="refresh")
    assert len(source.calls) == 2
    assert (changed.value == before.value * 2).all()


def test_snapshot_survives_age_and_restart_until_explicit_refresh(make_lake, clock):
    source = FakeSource()
    lake = setup(make_lake, source)
    before = lake.get("fruit_prices")
    clock.advance(days=30)
    source.multiplier = 3
    lake = setup(make_lake, source)
    pd.testing.assert_frame_equal(before, lake.get("fruit_prices"))
    assert len(source.calls) == 1
    lake.refresh("fruit_prices")
    assert lake.get("fruit_prices").price.tolist() == [3, 6]
    assert len(source.calls) == 2


def test_partial_coverage_fills_only_requested_gaps_per_key(make_lake):
    source = FakeSource()
    lake = setup(make_lake, source)
    get(lake, "2025-01-03", "2025-01-04")
    get(lake, "2025-01-07", "2025-01-08")
    source.calls.clear()
    result = get(lake)
    assert source.fetched_ranges() == [
        days("2025-01-01", "2025-01-02"),
        days("2025-01-05", "2025-01-06"),
        days("2025-01-09", "2025-01-10"),
    ]
    assert len(result) == 10
    get(lake, keys=["apple", "pear"])
    assert len(source.calls) == 4
    assert source.calls[-1].key == {"item": "pear"}


def test_failed_missing_range_does_not_become_coverage(make_lake):
    source = FakeSource()
    lake = setup(make_lake, source)
    stored = get(lake, end="2025-01-05")
    source.failures = [TemporarySourceError("unavailable")]
    with pytest.raises(FetchFailedError):
        get(lake)
    pd.testing.assert_frame_equal(stored, get(lake, end="2025-01-05"))
    assert len(get(lake)) == 10
    assert source.fetched_ranges()[1:] == [days("2025-01-06", "2025-01-10")] * 2


def test_concurrent_snapshot_misses_share_persisted_result(make_lake):
    source = FakeSource()
    source.delay_seconds = 0.1
    lakes = [setup(make_lake, source) for _ in range(2)]
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda lake: lake.get("fruit_prices"), lakes))
    assert len(source.calls) == 1
    pd.testing.assert_frame_equal(*results)
