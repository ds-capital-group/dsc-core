"""Read-only Binance market data parsing; transport/entitlements are caller-owned."""

from decimal import Decimal, InvalidOperation
from re import fullmatch

INTERVAL_MS = 900_000
MARKETS = {
    "spot": ("https://data-api.binance.vision", "/api/v3", 1000),
    "perpetual": ("https://fapi.binance.com", "/fapi/v1", 499),
    "option": ("https://eapi.binance.com", "/eapi/v1", 1500),
}
SUPPORTED_BASES = {"BTC", "ETH", "SOL", "BNB", "XRP"}


def _market(product, symbol):
    if product not in MARKETS:
        raise ValueError(f"unsupported Binance product: {product!r}")
    if not isinstance(symbol, str):
        raise ValueError("invalid Binance symbol")
    if product == "option":
        match = fullmatch(r"([A-Z]+)-[0-9]{6}-[0-9]+(?:\.[0-9]+)?-[CP]", symbol)
        valid = bool(match and match[1] in SUPPORTED_BASES)
    else:
        valid = symbol.endswith("USDT") and symbol[:-4] in SUPPORTED_BASES
    if not valid:
        raise ValueError(f"unsupported Binance {product} symbol: {symbol!r}")
    return MARKETS[product]


def _integer(value):
    if type(value) is int and value >= 0:
        return value
    raise ValueError("Binance integer field is not a nonnegative JSON integer")


def _decimal(value):
    if not isinstance(value, (str, Decimal)):
        raise ValueError("Binance price/quantity must be exact")
    try:
        parsed = Decimal(value)
    except InvalidOperation as exc:
        raise ValueError("invalid Binance decimal") from exc
    if not parsed.is_finite():
        raise ValueError("non-finite Binance decimal")
    return parsed


def _list(value):
    if not isinstance(value, list):
        raise ValueError("expected a Binance list response, not an error object")
    return value


def _field(row, key):
    if not isinstance(row, dict) or key not in row:
        raise ValueError(f"missing Binance field {key!r}")
    return row[key]


def _bounds(start, end):
    if _integer(start) >= _integer(end):
        raise ValueError("Binance range must have start < end")


def instrument(get, product: str, symbol: str) -> dict:
    """Return current venue metadata; not evidence of historical listing status."""
    host, prefix, _ = _market(product, symbol)
    params = {"symbol": symbol} if product == "spot" else {}
    body = get(host, f"{prefix}/exchangeInfo", params)
    kind = "optionSymbols" if product == "option" else "symbols"
    matches = [row for row in _list(_field(body, kind)) if _field(row, "symbol") == symbol]
    if len(matches) != 1:
        raise ValueError(f"Binance instrument not currently catalogued: {symbol}")
    row = matches[0]
    if product == "option":
        if (
            _field(row, "status") != "TRADING"
            or _field(row, "underlying") != f"{symbol.split('-')[0]}USDT"
            or _field(row, "quoteAsset") != "USDT"
        ):
            raise ValueError(f"Binance option is not an active USDT contract: {symbol}")
        _integer(_field(row, "expiryDate"))
    elif product == "perpetual":
        if (
            _field(row, "contractType") != "PERPETUAL"
            or _field(row, "quoteAsset") != "USDT"
            or _field(row, "marginAsset") != "USDT"
        ):
            raise ValueError(f"Binance contract is not a USDT linear perp: {symbol}")
    return row


def _candle(row, option):
    fields = ("openTime", "open", "high", "low", "close", "volume")
    if option and isinstance(row, dict):
        if row.get("interval", "15m") != "15m":
            raise ValueError("unexpected Binance option interval")
        values = [_field(row, field) for field in fields]
        close_ms = _field(row, "closeTime")
        trade_count = _field(row, "tradeCount")
        quote = row.get("quoteAssetVolume")
    elif isinstance(row, (list, tuple)) and len(row) == 12:
        values, close_ms, trade_count = row[:6], row[6], row[8]
        quote = row[7]
    else:
        raise ValueError("malformed Binance candle")
    timestamp = _integer(values[0])
    if timestamp % INTERVAL_MS or _integer(close_ms) != timestamp + INTERVAL_MS - 1:
        raise ValueError("Binance candle is not an aligned 15m UTC millisecond interval")
    return {
        "timestamp": timestamp,
        **{name: _decimal(value) for name, value in zip(fields[1:], values[1:], strict=True)},
        "trade_count": _integer(trade_count),
        "quote_volume": _decimal(quote) if quote is not None else None,
    }


def candles(get, product: str, symbol: str, start: int, end: int) -> list[dict]:
    """Return trade candles in [start,end). Caller must set a closed-bar cutoff.

    Windows are capped at the number of possible starts; short/empty responses
    are not proof of complete coverage. Caller reconciles the dense spot/perp
    grid and reports coverage gaps. Options are sparse; no historical
    expired-chain coverage is implied. Discover active options with instrument().
    """
    host, prefix, cap = _market(product, symbol)
    _bounds(start, end)
    cursor = ((start + INTERVAL_MS - 1) // INTERVAL_MS) * INTERVAL_MS
    result = {}
    while cursor < end:
        stop = min(end, cursor + cap * INTERVAL_MS)
        slots = (stop - cursor + INTERVAL_MS - 1) // INTERVAL_MS
        params = {
            "symbol": symbol,
            "interval": "15m",
            "startTime": cursor,
            "endTime": stop - 1,
            "limit": slots,
        }
        if product == "spot":
            params["timeZone"] = "0"
        rows = _list(get(host, f"{prefix}/klines", params))
        if len(rows) > slots:
            raise ValueError("Binance candle response exceeded its window capacity")
        seen = set()
        for raw in rows:
            row = _candle(raw, option=product == "option")
            timestamp = row["timestamp"]
            if not cursor <= timestamp < stop or timestamp in seen:
                raise ValueError(
                    "Binance candle response contains out-of-window or duplicate opens"
                )
            seen.add(timestamp)
            if timestamp + INTERVAL_MS > end:
                continue
            if product == "option" and row["trade_count"] == 0:
                if row["volume"] != 0:
                    raise ValueError("Binance option has positive volume but zero trades")
                continue
            o, h, lo, c, v = (row[name] for name in ("open", "high", "low", "close", "volume"))
            if not (0 <= lo <= min(o, c) <= max(o, c) <= h and v >= 0):
                raise ValueError("invalid Binance OHLCV")
            result[timestamp] = row
        cursor = stop
    return [result[timestamp] for timestamp in sorted(result)]


def funding(get, symbol: str, start: int, end: int) -> list[dict]:
    """Return settled funding only; event timestamps are not rounded to a bar."""
    host, prefix, _ = _market("perpetual", symbol)
    _bounds(start, end)
    cursor, result = start, []
    while cursor < end:
        params = {"symbol": symbol, "startTime": cursor, "endTime": end - 1, "limit": 200}
        rows = _list(get(host, f"{prefix}/fundingRate", params))
        if len(rows) > 200:
            raise ValueError("Binance funding response exceeded its limit")
        for row in rows:
            timestamp = _integer(_field(row, "fundingTime"))
            if (
                _field(row, "symbol") != symbol
                or not cursor <= timestamp < end
                or row.get("rateType", "Regular") != "Regular"
            ):
                raise ValueError("unexpected Binance crypto funding event")
            event = {"timestamp": timestamp, "rate": _decimal(_field(row, "fundingRate"))}
            if "markPrice" in row:
                event["mark_price"] = _decimal(row["markPrice"])
            if "rateType" in row:
                event["rate_type"] = row["rateType"]
            result.append(event)
            cursor = timestamp + 1
        if len(rows) < 200:
            break
    return result
