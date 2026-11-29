"""Bybit V5 public USDT spot and perpetual feeds."""

from decimal import Decimal, InvalidOperation

HOST = "https://api.bybit.com"
INTERVAL_MS = 900_000
CATEGORY = {"spot": "spot", "perpetual": "linear"}


def _query(symbol, start, end):
    if not isinstance(symbol, str) or not (
        len(symbol) > 4
        and symbol.endswith("USDT")
        and symbol.isascii()
        and symbol.isalnum()
        and symbol.isupper()
    ):
        raise ValueError("expected an uppercase USDT market symbol")
    if type(start) is not int or type(end) is not int or not 0 <= start < end:
        raise ValueError("expected an increasing UTC millisecond window")


def _get(get, route, params):
    body = get(HOST, route, params)
    if not isinstance(body, dict) or type(body.get("retCode")) is not int:
        raise ValueError("invalid Bybit response envelope")
    if body["retCode"]:
        raise ValueError(f"Bybit retCode={body['retCode']}: {body.get('retMsg', '')}")
    result = body.get("result")
    if (
        not isinstance(result, dict)
        or result.get("category") != params["category"]
        or not isinstance(result.get("list"), list)
    ):
        raise ValueError("invalid Bybit result")
    return result


def _time(value):
    if not isinstance(value, str) or not value.isascii() or not value.isdecimal():
        raise ValueError("invalid Bybit timestamp")
    return int(value)


def _decimal(value):
    if not isinstance(value, str):
        raise ValueError("invalid Bybit decimal type")
    try:
        number = Decimal(value)
    except InvalidOperation as exc:
        raise ValueError("invalid Bybit decimal") from exc
    if not number.is_finite():
        raise ValueError("nonfinite Bybit decimal")
    return number


def candles(get, product: str, symbol: str, start: int, end: int) -> list[dict]:
    """Fetch ordered trade candles; caller supplies aligned, closed UTC bounds."""
    _query(symbol, start, end)
    if product not in CATEGORY or start % INTERVAL_MS or end % INTERVAL_MS:
        raise ValueError("expected spot/perpetual and aligned candle bounds")
    out = []
    window = 1000 * INTERVAL_MS
    for left in range(start, end, window):
        right = min(left + window, end)
        result = _get(
            get,
            "/v5/market/kline",
            {
                "category": CATEGORY[product],
                "symbol": symbol,
                "interval": "15",
                "start": left,
                "end": right - 1,
                "limit": 1000,
            },
        )
        if result.get("symbol") != symbol or len(result["list"]) > 1000:
            raise ValueError("invalid Bybit candle symbol or page size")
        page = []
        previous = right
        for row in result["list"]:
            if not isinstance(row, list) or len(row) != 7:
                raise ValueError("invalid Bybit candle row")
            timestamp = _time(row[0])
            if timestamp % INTERVAL_MS or not left <= timestamp < previous:
                raise ValueError(
                    "Bybit candle out of range, unaligned, duplicate, or not descending"
                )
            previous = timestamp
            o, h, lo, close, volume, turnover = map(_decimal, row[1:])
            if not 0 < lo <= min(o, close) <= max(o, close) <= h or min(volume, turnover) < 0:
                raise ValueError("inconsistent Bybit candle")
            page.append(
                dict(
                    timestamp=timestamp,
                    open=o,
                    high=h,
                    low=lo,
                    close=close,
                    volume=volume,
                    trade_count=None,
                    quote_volume=turnover,
                )
            )
        out.extend(reversed(page))
    return out


def funding(get, symbol: str, start: int, end: int) -> list[dict]:
    """Fetch realized funding events using an exclusive moving upper bound."""
    _query(symbol, start, end)
    out = []
    right = end
    while right > start:
        page = _get(
            get,
            "/v5/market/funding/history",
            {
                "category": "linear",
                "symbol": symbol,
                "startTime": start,
                "endTime": right - 1,
                "limit": 200,
            },
        )["list"]
        if len(page) > 200:
            raise ValueError("invalid Bybit funding page size")
        times = set()
        for row in page:
            if not isinstance(row, dict) or row.get("symbol") != symbol:
                raise ValueError("invalid Bybit funding symbol or row")
            timestamp = _time(row.get("fundingRateTimestamp"))
            if timestamp in times or not start <= timestamp < right:
                raise ValueError("duplicate or out-of-range Bybit funding event")
            times.add(timestamp)
            out.append(dict(timestamp=timestamp, rate=_decimal(row.get("fundingRate"))))
        if len(page) < 200:
            break
        right = min(times)
    return sorted(out, key=lambda row: row["timestamp"])
