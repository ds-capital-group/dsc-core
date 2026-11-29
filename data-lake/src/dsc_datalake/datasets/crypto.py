"""Opt-in crypto bars and funding; native contracts, UTC clock and exact decimals."""

import re
from datetime import UTC, date, datetime, time, timedelta

import pyarrow as pa

from dsc_datalake.dataset import CacheMode, Dataset

CRYPTO_15M_CANDLES = "crypto_15m_candles"
CRYPTO_PERPETUAL_FUNDING = "crypto_perpetual_funding"
ASSETS = ("BTC", "ETH", "SOL", "BNB", "XRP")
PRODUCTS = {
    "binance": ("spot", "perpetual", "option"),
    "bybit": ("spot", "perpetual"),
    "deribit": ("option",),
}
BAR_MS = 900_000
DAY_MS = 86_400_000
DAY_LAG = timedelta(minutes=5)
OHLC = ("open", "high", "low", "close")
_OPTION = {
    "binance": re.compile(r"([A-Z]+)-(\d{6})-(\d+(?:\.\d+)?)-[CP]", re.ASCII),
    "deribit": re.compile(
        r"([A-Z]+)(?:_USDC)?-(\d{1,2}[A-Z]{3}\d{2})-(\d+(?:[d.]\d+)?)-[CP]", re.ASCII
    ),
}
DECIMAL = pa.decimal128(38, 18)


def crypto_id(exchange: str, product: str, symbol: str) -> str:
    """Preserve the provider's native symbol; do not join contracts across venues."""
    if product not in PRODUCTS.get(exchange, ()):
        raise ValueError("Unsupported crypto exchange/product")
    if product == "option":
        match = _OPTION[exchange].fullmatch(symbol)
        if match is None or match[1] not in ASSETS:
            raise ValueError("Expected a native option symbol on a supported underlying")
    elif symbol not in {f"{asset}USDT" for asset in ASSETS}:
        raise ValueError("Expected a supported USDT spot or perpetual symbol")
    return f"crypto:{exchange}:{product}:{symbol}"


def _key(key: dict[str, str]) -> dict[str, str]:
    parts = key["instrument_id"].split(":")
    if len(parts) != 4 or parts[0] != "crypto":
        raise ValueError("Use crypto_id(exchange, product, symbol) for crypto keys")
    return {"instrument_id": crypto_id(*parts[1:])}


class _CryptoDataset(Dataset):
    def last_complete_day(self, now: datetime) -> date:
        return (now.astimezone(UTC) - DAY_LAG).date() - timedelta(days=1)

    def latest_ready_moment(self, now: datetime) -> datetime:
        day = self.last_complete_day(now) + timedelta(days=1)
        return datetime.combine(day, time.min, UTC) + DAY_LAG


_FIELDS = [
    pa.field("instrument_id", pa.string(), nullable=False),
    pa.field("date", pa.date32(), nullable=False),
    pa.field("effective_at", pa.timestamp("us", tz="UTC"), nullable=False),
]
CANDLE_SCHEMA = pa.schema(
    [
        *_FIELDS,
        *(pa.field(name, DECIMAL, nullable=False) for name in (*OHLC, "volume")),
        pa.field("quote_volume", DECIMAL),
        pa.field("price_unit", pa.string(), nullable=False),
        pa.field("volume_unit", pa.string(), nullable=False),
        pa.field("trade_count", pa.int64()),
    ]
)
FUNDING_SCHEMA = pa.schema([*_FIELDS, pa.field("rate", DECIMAL, nullable=False)])


def _dataset(name: str, schema: pa.Schema, description: str) -> Dataset:
    return _CryptoDataset(
        name=name,
        description=description,
        cache_mode=CacheMode.DATE_RANGE,
        key_columns=["instrument_id"],
        unique_columns=["instrument_id", "date", "effective_at"],
        date_column="date",
        columns=schema,
        market_timezone="UTC",
        day_complete_at=time(0, 5),
        clean_key=_key,
    )


crypto_15m_candles = _dataset(
    CRYPTO_15M_CANDLES, CANDLE_SCHEMA, "Native spot/perpetual OHLCV and sparse option trade bars"
)
crypto_perpetual_funding = _dataset(
    CRYPTO_PERPETUAL_FUNDING, FUNDING_SCHEMA, "Native linear USDT perpetual funding events"
)
