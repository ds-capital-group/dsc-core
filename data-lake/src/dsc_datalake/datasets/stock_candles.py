"""Provider candles, cached separately for every symbol and granularity."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pyarrow as pa

from dsc_datalake.checks import (
    Problem,
    check_high_is_not_below_low,
    check_prices_are_positive,
    warn_about_open_or_close_outside_high_low,
    warn_about_zero_volume,
)
from dsc_datalake.dataset import CacheMode, Dataset
from dsc_datalake.datasets.indian_stocks import clean_symbol

STOCK_PRICE_CANDLES = "stock_price_candles"
KITE_INTERVALS = {
    "1m": "minute",
    "3m": "3minute",
    "5m": "5minute",
    "10m": "10minute",
    "15m": "15minute",
    "30m": "30minute",
    "60m": "60minute",
    "1d": "day",
}


def clean_granularity(value: str) -> str:
    """Use compact interval names; accept Kite's names and 1h as aliases."""
    value = str(value).strip().lower()
    value = {**{v: k for k, v in KITE_INTERVALS.items()}, "1h": "60m"}.get(value, value)
    if value not in KITE_INTERVALS:
        raise ValueError(f"granularity must be one of {tuple(KITE_INTERVALS)}, not {value!r}")
    return value


def clean_candle_key(key: dict[str, str]) -> dict[str, str]:
    return {
        "symbol": clean_symbol(key["symbol"]),
        "granularity": clean_granularity(key["granularity"]),
    }


def check_candles(frame: pd.DataFrame) -> list[Problem]:
    """Reject bad numeric values and session dates inconsistent with candle timestamps."""
    if frame.empty:
        return []
    local = frame["timestamp"].dt.tz_convert("Asia/Kolkata")
    bad = (
        local.dt.tz_localize(None).dt.normalize().ne(frame["date"])
        | ~np.isfinite(frame[["open", "high", "low", "close", "volume"]]).all(axis=1)
        | frame["volume"].isna()
        | (frame["volume"] < 0)
        | frame["instrument_token"].isna()
        | (frame["instrument_token"] <= 0)
    )
    if bad.any():
        return [
            Problem("invalid candle values or inconsistent India session date", True, frame[bad])
        ]
    return []


stock_price_candles = Dataset(
    name=STOCK_PRICE_CANDLES,
    description="Kite historical equity candles by symbol and interval, for completed days only.",
    columns=pa.schema(
        [
            ("symbol", pa.string()),
            ("granularity", pa.string()),
            ("date", pa.date32()),
            ("timestamp", pa.timestamp("us", tz="UTC")),
            ("instrument_token", pa.int64()),
            ("open", pa.float64()),
            ("high", pa.float64()),
            ("low", pa.float64()),
            ("close", pa.float64()),
            ("volume", pa.int64()),
        ]
    ),
    key_columns=["symbol", "granularity"],
    unique_columns=["symbol", "granularity", "date", "timestamp"],
    cache_mode=CacheMode.DATE_RANGE,
    date_column="date",
    clean_key=clean_candle_key,
    checks=[
        check_prices_are_positive,
        check_high_is_not_below_low,
        check_candles,
        warn_about_zero_volume,
        warn_about_open_or_close_outside_high_low,
    ],
)
