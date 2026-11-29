"""Deribit option candles calculated from the historical non-block trade tape."""

import re
from decimal import Decimal, InvalidOperation, localcontext
from typing import Any

ORIGIN = "https://history.deribit.com"
TRADES_PATH = "/api/v2/public/get_last_trades_by_instrument_and_time"
BAR_MS = 15 * 60 * 1000
_DAY_MS = 24 * 60 * 60 * 1000
_PAGE_LIMIT = 1000
_REQUEST_LIMIT = 512
_OPTION_NAME = re.compile(
    r"[A-Z0-9]+(?:_[A-Z0-9]+)?-[0-9]{1,2}[A-Z]{3}[0-9]{2}-[0-9]+(?:d[0-9]+)?-[CP]",
    re.ASCII,
)


def _number(value: Any, field: str) -> Decimal:
    if type(value) not in (int, float, str, Decimal):
        raise ValueError(f"Invalid Deribit trade {field}")
    try:
        number = Decimal(str(value))
    except InvalidOperation as error:
        raise ValueError(f"Invalid Deribit trade {field}") from error
    if (
        not number.is_finite()
        or number <= 0
        or len(number.as_tuple().digits) > 28
        or not -24 <= number.adjusted() <= 24
    ):
        raise ValueError(f"Invalid Deribit trade {field}")
    return number


def _trades(get, symbol: str, start: int, end: int):
    pending = [(left, min(left + _DAY_MS, end)) for left in range(start, end, _DAY_MS)]
    pending.reverse()
    requests = 0
    seen = {}
    sequences = {}
    while pending:
        if requests == _REQUEST_LIMIT:
            raise ValueError("Deribit trade history exceeded the per-request fetch budget")
        left, right = pending.pop()
        requests += 1
        page = get(
            ORIGIN,
            TRADES_PATH,
            {
                "instrument_name": symbol,
                "start_timestamp": left,
                "end_timestamp": right - 1,
                "count": _PAGE_LIMIT,
                "sorting": "asc",
            },
        )
        if not isinstance(page, dict) or page.get("jsonrpc") != "2.0":
            raise ValueError("Malformed Deribit JSON-RPC response")
        if "error" in page:
            rpc_error = page["error"]
            code = rpc_error.get("code") if isinstance(rpc_error, dict) else None
            raise ValueError(
                f"Deribit trade history error (code {code if type(code) is int else 'unknown'})"
            )
        result = page.get("result")
        if not isinstance(result, dict):
            raise ValueError("Malformed Deribit trade result")
        trades = result.get("trades")
        more = result.get("has_more")
        if not isinstance(trades, list) or type(more) is not bool or len(trades) > _PAGE_LIMIT:
            raise ValueError("Malformed Deribit trades page")
        if more:
            if right - left == 1:
                raise ValueError("Deribit trades still truncated within a single millisecond")
            middle = (left + right) // 2
            pending.extend(((middle, right), (left, middle)))
            continue
        for row in trades:
            if not isinstance(row, dict) or row.get("instrument_name") != symbol:
                raise ValueError("Unexpected instrument in Deribit trade history")
            timestamp, sequence, trade_id = (
                row.get(k) for k in ("timestamp", "trade_seq", "trade_id")
            )
            if (
                type(timestamp) is not int
                or not left <= timestamp < right
                or type(sequence) is not int
                or sequence < 0
                or not isinstance(trade_id, str)
                or not trade_id
            ):
                raise ValueError("Invalid identity or timestamp in Deribit trade history")
            price = _number(row.get("price"), "price")
            amount = _number(row.get("amount"), "amount")
            # Block fills can be reported long after their execution. Do not backdate them.
            block = "block_delayed" in row or row.get("block_trade_id") is not None
            trade = (timestamp, sequence, price, amount, block)
            if trade_id in seen:
                if seen[trade_id] != trade:
                    raise ValueError("Conflicting Deribit trade ID")
                continue
            if sequence in sequences:
                raise ValueError("Conflicting Deribit trade sequence")
            sequences[sequence] = trade_id
            seen[trade_id] = trade
    # The provider sorts by trade ID, not by time, and executions may share a millisecond.
    return sorted(
        (ts, seq, price, amount) for ts, seq, price, amount, block in seen.values() if not block
    )


def candles(get, product: str, symbol: str, start: int, end: int) -> list[dict]:
    """Return sparse non-block trade OHLCV, using base-asset amounts and native prices."""
    if product != "option" or not isinstance(symbol, str) or not _OPTION_NAME.fullmatch(symbol):
        raise ValueError("Deribit requires a native option instrument")
    if (
        type(start) is not int
        or type(end) is not int
        or start < 0
        or not 0 < end - start <= 31 * _DAY_MS
        or start % BAR_MS
        or end % BAR_MS
    ):
        raise ValueError("Deribit candle bounds must align to 15 minutes and span at most 31 days")
    bars = {}
    with localcontext() as ctx:
        ctx.prec = 80
        for timestamp, _, price, amount in _trades(get, symbol, start, end):
            bucket = timestamp - timestamp % BAR_MS
            bar = bars.get(bucket)
            if bar is None:
                bars[bucket] = {
                    "timestamp": bucket,
                    "open": price,
                    "high": price,
                    "low": price,
                    "close": price,
                    "volume": amount,
                    "trade_count": 1,
                }
            else:
                bar["high"] = max(bar["high"], price)
                bar["low"] = min(bar["low"], price)
                bar["close"] = price
                bar["volume"] += amount
                bar["trade_count"] += 1
    return list(bars.values())
