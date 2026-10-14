"""Tests for Dataset: its rules, keys, complete days and type conversions."""

from datetime import date, datetime, time
from zoneinfo import ZoneInfo

import pandas as pd
import pyarrow as pa
import pytest

from dsc_datalake.dataset import FETCHED_AT, CacheMode, Dataset, key_label

INDIA = ZoneInfo("Asia/Kolkata")

COLUMNS = pa.schema([("item", pa.string()), ("date", pa.date32()), ("value", pa.float64())])


def make_dataset(**changes) -> Dataset:
    settings = dict(
        name="daily_values",
        columns=COLUMNS,
        key_columns=["item"],
        unique_columns=["item", "date"],
        cache_mode=CacheMode.DATE_RANGE,
        date_column="date",
    )
    settings.update(changes)
    return Dataset(**settings)


def test_a_valid_dataset_can_be_made():
    dataset = make_dataset()
    assert dataset.stored_schema.names == ["item", "date", "value", FETCHED_AT]


@pytest.mark.parametrize(
    "changes",
    [
        {"name": "Daily Values"},  # names become folder names, so no spaces or capitals
        {"key_columns": ["missing"]},
        {"unique_columns": ["item"], "key_columns": ["item", "date"]},
        {"date_column": None},
        {"date_column": "value"},  # not a date32 column
        {"cache_mode": CacheMode.SNAPSHOT},  # snapshots can't have a date column
        {"history_check_columns": ["value"]},  # needs keep_one_continuous_range
        {"columns": COLUMNS.append(pa.field(FETCHED_AT, pa.timestamp("us", tz="UTC")))},
        {"market_timezone": "Not/AZone"},
    ],
)
def test_invalid_datasets_are_refused(changes):
    # An unknown time zone raises ZoneInfoNotFoundError, which is a KeyError.
    with pytest.raises((ValueError, KeyError)):
        make_dataset(**changes)


def test_make_key_accepts_plain_values_and_dicts():
    dataset = make_dataset(clean_key=lambda key: {"item": key["item"].upper()})
    assert dataset.make_key(" apple ") == {"item": "APPLE"}
    assert dataset.make_key({"item": "pear"}) == {"item": "PEAR"}
    with pytest.raises(ValueError):
        dataset.make_key("   ")
    with pytest.raises(ValueError):
        dataset.make_key({"other": "x"})


def test_key_label():
    assert key_label({"symbol": "NSE:TCS"}) == "NSE:TCS"
    assert key_label({}) == "all"


def test_a_day_is_complete_only_after_day_complete_at():
    dataset = make_dataset(day_complete_at=time(18, 30))
    before = datetime(2025, 1, 10, 18, 29, tzinfo=INDIA)
    after = datetime(2025, 1, 10, 18, 30, tzinfo=INDIA)
    assert dataset.last_complete_day(before) == date(2025, 1, 9)
    assert dataset.last_complete_day(after) == date(2025, 1, 10)
    assert dataset.latest_ready_moment(before) == datetime(2025, 1, 9, 18, 30, tzinfo=INDIA)


def test_complete_day_uses_the_market_time_zone():
    dataset = make_dataset()
    # 13:30 UTC is 19:00 in India, so the Indian day is already complete.
    now = datetime(2025, 1, 10, 13, 30, tzinfo=ZoneInfo("UTC"))
    assert dataset.last_complete_day(now) == date(2025, 1, 10)


def test_tables_and_frames_round_trip_with_dates_as_timestamps():
    dataset = make_dataset()
    frame = pd.DataFrame(
        {
            "item": ["a", "a"],
            "date": [date(2025, 1, 1), date(2025, 1, 2)],
            "value": [1.0, 2.0],
            FETCHED_AT: pd.Timestamp("2025-01-03", tz="UTC"),
        }
    )
    table = dataset.to_table(frame)
    assert table.schema == dataset.stored_schema
    back = dataset.to_frame(table)
    assert pd.api.types.is_datetime64_dtype(back["date"])
    assert back["date"].tolist() == [pd.Timestamp("2025-01-01"), pd.Timestamp("2025-01-02")]


def test_empty_frame_has_the_stored_columns():
    assert make_dataset().empty_frame().columns.tolist() == ["item", "date", "value", FETCHED_AT]
