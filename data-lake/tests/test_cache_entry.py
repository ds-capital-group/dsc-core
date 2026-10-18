"""Tests for cache entries: saving to JSON, recording fetched days, and telling final from provisional days."""

from dataclasses import replace
from datetime import date, datetime
from zoneinfo import ZoneInfo

import pyarrow as pa

from dsc_datalake.cache_entry import CacheEntry, StoredRange, add_stored_range
from dsc_datalake.dataset import CacheMode, Dataset
from dsc_datalake.date_ranges import DateRange

INDIA = ZoneInfo("Asia/Kolkata")

DATASET = Dataset(
    name="daily_values",
    columns=pa.schema([("item", pa.string()), ("date", pa.date32()), ("value", pa.float64())]),
    key_columns=["item"],
    unique_columns=["item", "date"],
    cache_mode=CacheMode.DATE_RANGE,
    date_column="date",
    settle_days=2,
)


def india(year, month, day, hour=20) -> datetime:
    return datetime(year, month, day, hour, tzinfo=INDIA)


def stored(start: str, end: str, fetched_at: datetime) -> StoredRange:
    return StoredRange(date.fromisoformat(start), date.fromisoformat(end), fetched_at)


def make_entry(stored_ranges) -> CacheEntry:
    return CacheEntry(
        dataset="daily_values",
        dataset_version=1,
        source="fake",
        source_settings={"mode": "x"},
        key={"item": "apple"},
        files=["data-1.parquet"],
        row_count=10,
        updated_at=india(2025, 1, 10),
        stored_ranges=stored_ranges,
    )


def test_entry_round_trips_through_json():
    entry = make_entry([stored("2025-01-01", "2025-01-10", india(2025, 1, 10))])
    assert CacheEntry.from_json(entry.to_json()) == entry


def test_days_fetched_too_soon_are_provisional():
    piece = stored("2025-01-01", "2025-01-10", india(2025, 1, 10))
    # Fetched on Jan 10 with settle_days=2: days up to Jan 8 are final, Jan 9-10 may still change.
    assert piece.settled_days(DATASET) == DateRange(date(2025, 1, 1), date(2025, 1, 8))
    assert piece.provisional_days(DATASET) == DateRange(date(2025, 1, 9), date(2025, 1, 10))


def test_provisional_days_go_stale_only_after_the_next_day_completes():
    entry = make_entry([stored("2025-01-01", "2025-01-10", india(2025, 1, 10, hour=20))])
    # Next morning: no new day has completed since the fetch, so nothing is stale.
    assert entry.stale_days(DATASET, india(2025, 1, 11, hour=10)) == []
    # Next evening, after 18:30: Jan 11 is complete, so the provisional days should be re-fetched.
    assert entry.stale_days(DATASET, india(2025, 1, 11, hour=19)) == [
        DateRange(date(2025, 1, 9), date(2025, 1, 10))
    ]


def test_adding_a_range_replaces_the_old_record_of_those_days():
    existing = [stored("2025-01-01", "2025-01-10", india(2025, 1, 10))]
    new = stored("2025-01-09", "2025-01-12", india(2025, 1, 12))
    result = add_stored_range(existing, new, DATASET)
    assert [(piece.start, piece.end) for piece in result] == [
        (date(2025, 1, 1), date(2025, 1, 8)),
        (date(2025, 1, 9), date(2025, 1, 12)),
    ]
    assert result[1].fetched_at == india(2025, 1, 12)


def test_neighbouring_final_ranges_are_joined():
    existing = [stored("2025-01-01", "2025-01-10", india(2025, 2, 1))]
    new = stored("2025-01-11", "2025-01-20", india(2025, 2, 1))
    result = add_stored_range(existing, new, DATASET)
    assert len(result) == 1
    assert result[0].days == DateRange(date(2025, 1, 1), date(2025, 1, 20))


def test_snapshot_staleness():
    entry = make_entry([])
    entry.snapshot_fetched_at = india(2025, 1, 10, hour=8)
    assert not entry.is_snapshot_stale(
        replace(DATASET, revalidate_cached=True), india(2025, 1, 10, hour=20)
    )
    assert entry.is_snapshot_stale(
        replace(DATASET, revalidate_cached=True), india(2025, 1, 11, hour=9)
    )
