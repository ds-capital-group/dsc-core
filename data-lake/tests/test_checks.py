"""Tests for data checks: column types, errors that reject data, and warnings."""

from datetime import date

import pandas as pd
import pyarrow as pa
import pytest

from dsc_datalake.checks import (
    DataCheckError,
    check_high_is_not_below_low,
    check_prices_are_positive,
    find_problems,
    fix_column_types,
    warn_about_big_jumps,
    warn_about_open_or_close_outside_high_low,
    warn_about_zero_volume,
)
from dsc_datalake.dataset import CacheMode, Dataset

DATASET = Dataset(
    name="daily_values",
    columns=pa.schema([("item", pa.string()), ("date", pa.date32()), ("count", pa.int64())]),
    key_columns=["item"],
    unique_columns=["item", "date"],
    cache_mode=CacheMode.DATE_RANGE,
    date_column="date",
)


def values_frame(**changes) -> pd.DataFrame:
    columns = {"item": ["a", "a"], "date": ["2025-01-01", "2025-01-02"], "count": [1, 2]}
    columns.update(changes)
    return pd.DataFrame(columns)


def test_fix_column_types_converts_to_the_dataset_types():
    fixed = fix_column_types(values_frame(count=[1.0, 2.0]), DATASET)
    assert fixed["count"].dtype == "int64"
    assert fixed["date"].tolist() == [pd.Timestamp("2025-01-01"), pd.Timestamp("2025-01-02")]


@pytest.mark.parametrize(
    "frame",
    [
        values_frame().drop(columns=["count"]),  # a column is missing
        values_frame(extra=[1, 2]),  # an unexpected column
        values_frame(count=[1.5, 2.0]),  # 1.5 can't be stored as a whole number
        values_frame(date=["2025-01-01 10:00", "2025-01-02"]),  # a time of day
        values_frame(date=pd.to_datetime(["2025-01-01", "2025-01-02"]).tz_localize("UTC")),
    ],
)
def test_fix_column_types_refuses_data_that_does_not_fit(frame):
    with pytest.raises(DataCheckError):
        fix_column_types(frame, DATASET)


def test_duplicate_rows_missing_values_and_wrong_keys_are_errors():
    frame = fix_column_types(
        pd.DataFrame(
            {
                "item": ["a", "a", "b", None],
                "date": [date(2025, 1, 1), date(2025, 1, 1), date(2025, 1, 2), date(2025, 1, 3)],
                "count": [1, 1, 2, 3],
            }
        ),
        DATASET,
    )
    messages = [problem.message for problem in find_problems(frame, DATASET, {"item": "a"})]
    assert any("more than once" in message for message in messages)
    assert any("no value" in message for message in messages)
    assert any("different item" in message for message in messages)


def prices(**changes) -> pd.DataFrame:
    columns = {
        "symbol": ["NSE:TCS"] * 3,
        "date": pd.to_datetime(["2025-01-01", "2025-01-02", "2025-01-03"]),
        "open": [100.0, 101.0, 102.0],
        "high": [105.0, 106.0, 107.0],
        "low": [95.0, 96.0, 97.0],
        "close": [101.0, 102.0, 103.0],
        "volume": [1000, 1000, 1000],
    }
    columns.update(changes)
    return pd.DataFrame(columns)


def test_good_prices_have_no_problems():
    for check in [
        check_prices_are_positive,
        check_high_is_not_below_low,
        warn_about_zero_volume,
        warn_about_open_or_close_outside_high_low,
        warn_about_big_jumps,
    ]:
        assert check(prices()) == []


def test_price_errors():
    assert check_prices_are_positive(prices(low=[95.0, 0.0, 97.0]))[0].is_error
    assert check_high_is_not_below_low(prices(high=[105.0, 90.0, 107.0]))[0].is_error


def test_price_warnings_keep_the_data():
    assert not warn_about_zero_volume(prices(volume=[1000, 0, 1000]))[0].is_error
    outside = warn_about_open_or_close_outside_high_low(prices(open=[100.0, 110.0, 102.0]))
    assert len(outside[0].bad_rows) == 1
    jump = warn_about_big_jumps(prices(close=[101.0, 102.0, 160.0]))
    assert jump[0].bad_rows["date"].tolist() == [pd.Timestamp("2025-01-03")]
