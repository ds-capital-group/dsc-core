"""Kalshi event-market contracts and native one-minute bars, separate from equities."""

import re
from datetime import UTC, date, datetime, time, timedelta
from typing import Literal

import pyarrow as pa

from dsc_datalake.dataset import CacheMode, Dataset

KALSHI_MINUTE_CANDLES = "kalshi_minute_candles"
KALSHI_MARKET_OBSERVATIONS = "kalshi_market_observations"
KALSHI_DAY_LAG = timedelta(minutes=5)
KalshiKind = Literal["market", "event", "series"]
_TICKER = re.compile(r"[A-Z0-9][A-Z0-9._-]{0,199}", re.ASCII)

UTC_TS = pa.timestamp("us", tz="UTC")
DOLLARS = pa.decimal128(5, 4)
CONTRACTS = pa.decimal128(24, 2)
OHLC = ("open", "high", "low", "close")
CANDLE_SCHEMA = pa.schema(
    [
        pa.field("market_id", pa.string(), nullable=False),
        pa.field("date", pa.date32(), nullable=False),
        pa.field("end_at", UTC_TS, nullable=False),
        *(
            pa.field(f"{kind}_{field}_usd", DOLLARS)
            for kind in ("price", "yes_bid", "yes_ask")
            for field in OHLC
        ),
        *(pa.field(f"price_{field}_usd", DOLLARS) for field in ("mean", "previous", "min", "max")),
        pa.field("volume_contracts", CONTRACTS),
        pa.field("open_interest_contracts", CONTRACTS),
    ]
)
OBSERVATION_SCHEMA = pa.schema(
    [
        pa.field("market_id", pa.string(), nullable=False),
        pa.field("date", pa.date32(), nullable=False),
        pa.field("market_ticker", pa.string(), nullable=False),
        pa.field("event_id", pa.string(), nullable=False),
        pa.field("series_id", pa.string(), nullable=False),
        pa.field("observed_at", UTC_TS, nullable=False),
        pa.field("open_at", UTC_TS),
        pa.field("close_at", UTC_TS),
        pa.field("settled_at", UTC_TS),
        pa.field("status", pa.string()),
        pa.field("result", pa.string()),
        pa.field("settlement_value_usd", DOLLARS),
        pa.field("route", pa.string(), nullable=False),
        pa.field("market_settled_cutoff_at", UTC_TS, nullable=False),
        pa.field("cutoff_observed_at", UTC_TS, nullable=False),
        pa.field("provider_bar_count", pa.int64(), nullable=False),
        pa.field("window_status", pa.string(), nullable=False),
    ]
)


def kalshi_id(kind: KalshiKind, ticker: str) -> str:
    """Identify one native Kalshi market, event or series, without parsing ticker structure."""
    if kind not in ("market", "event", "series"):
        raise ValueError("Kalshi ID kind must be market, event or series")
    if not isinstance(ticker, str) or not _TICKER.fullmatch(ticker):
        raise ValueError("Kalshi ticker must be an uppercase native ticker")
    return f"kalshi:{kind}:{ticker}"


def _market_key(key: dict[str, str]) -> dict[str, str]:
    value = key["market_id"]
    native = value.removeprefix("kalshi:market:")
    return {"market_id": kalshi_id("market", native)}


class _KalshiDataset(Dataset):
    def last_complete_day(self, now: datetime) -> date:
        # UTC calendar day opens/closes at midnight, plus a conservative read lag.
        return (now.astimezone(UTC) - KALSHI_DAY_LAG).date() - timedelta(days=1)

    def latest_ready_moment(self, now: datetime) -> datetime:
        day = self.last_complete_day(now) + timedelta(days=1)
        return datetime.combine(day, time.min, UTC) + KALSHI_DAY_LAG


def _dataset(name, schema, unique, description):
    return _KalshiDataset(
        name=name,
        description=description,
        cache_mode=CacheMode.DATE_RANGE,
        key_columns=["market_id"],
        unique_columns=unique,
        date_column="date",
        columns=schema,
        market_timezone="UTC",
        day_complete_at=time(0, 5),
        fetched_with=[KALSHI_MINUTE_CANDLES, KALSHI_MARKET_OBSERVATIONS],
        clean_key=_market_key,
    )


kalshi_minute_candles = _dataset(
    KALSHI_MINUTE_CANDLES,
    CANDLE_SCHEMA,
    ["market_id", "date", "end_at"],
    "Native Kalshi one-minute candles: separate trade prices, YES bid and YES ask",
)
kalshi_market_observations = _dataset(
    KALSHI_MARKET_OBSERVATIONS,
    OBSERVATION_SCHEMA,
    ["market_id", "date"],
    "Kalshi provider market terms and route/coverage observations, not historical effective dating",
)
