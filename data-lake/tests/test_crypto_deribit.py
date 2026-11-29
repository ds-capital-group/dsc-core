"""Offline examples for the Deribit option-source contract."""

from decimal import Decimal

import pytest

from dsc_datalake.sources import crypto_deribit as deribit

SYMBOL = "XRP_USDC-27NOV26-0d75-P"
BAR = deribit.BAR_MS
START = 1_796_000 * BAR


def trade(trade_id, sequence, timestamp, price, **fields):
    return {
        "trade_id": trade_id,
        "trade_seq": sequence,
        "instrument_name": SYMBOL,
        "timestamp": timestamp,
        "price": price,
        "amount": "0.10",
        "contracts": 50,
        **fields,
    }


def page(*trades, more=False):
    return {"jsonrpc": "2.0", "result": {"trades": list(trades), "has_more": more}}


def test_sparse_exact_bars_and_ties():
    calls = []
    first = trade("a", 1, START + 1, "0.11")

    def get(origin, route, params):
        assert origin == "https://history.deribit.com"
        assert route == "/api/v2/public/get_last_trades_by_instrument_and_time"
        calls.append(params)
        return page(
            trade("b", 2, START + 1, 0.15),
            first,
            first,
            trade("c", 3, START + 2, "0.10"),
            trade("d", 4, START + 3, "1.99", block_trade_id="4"),
            trade("e", 5, START + 4, "2.99", block_delayed=START + 15),
            trade("f", 6, START + 2 * BAR, "0.17"),
        )

    bars = deribit.candles(get, "option", SYMBOL, START, START + 3 * BAR)
    assert calls == [
        {
            "instrument_name": SYMBOL,
            "start_timestamp": START,
            "end_timestamp": START + 3 * BAR - 1,
            "count": 1000,
            "sorting": "asc",
        }
    ]
    assert bars == [
        {
            "timestamp": START,
            "open": Decimal("0.11"),
            "high": Decimal("0.15"),
            "low": Decimal("0.10"),
            "close": Decimal("0.10"),
            "volume": Decimal("0.30"),
            "trade_count": 3,
        },
        {
            "timestamp": START + 2 * BAR,
            "open": Decimal("0.17"),
            "high": Decimal("0.17"),
            "low": Decimal("0.17"),
            "close": Decimal("0.17"),
            "volume": Decimal("0.10"),
            "trade_count": 1,
        },
    ]


def test_split_truncated_windows_without_timestamp_overlap():
    calls = []

    def get(_origin, _route, params):
        left, last = params["start_timestamp"], params["end_timestamp"]
        calls.append((left, last))
        if (left, last) == (START, START + 2 * BAR - 1):
            return page(trade("discard-partial", 1, START, "0.99"), more=True)
        return page(trade(str(left), left, left, "0.16"))

    bars = deribit.candles(get, "option", SYMBOL, START, START + 2 * BAR)
    assert calls == [
        (START, START + 2 * BAR - 1),
        (START, START + BAR - 1),
        (START + BAR, START + 2 * BAR - 1),
    ]
    assert [bar["timestamp"] for bar in bars] == [START, START + BAR]
    assert [bar["close"] for bar in bars] == [Decimal("0.16")] * 2


def test_single_millisecond_saturation_raises():
    def get(*_):
        return page(more=True)

    with pytest.raises(ValueError, match="single millisecond"):
        deribit.candles(get, "option", SYMBOL, START, START + BAR)


def test_fetch_budget_exhaustion_raises(monkeypatch):
    monkeypatch.setattr(deribit, "_REQUEST_LIMIT", 1)
    with pytest.raises(ValueError, match="fetch budget"):
        deribit.candles(lambda *_: page(more=True), "option", SYMBOL, START, START + BAR)


@pytest.mark.parametrize(
    ("response", "error"),
    [
        ({"jsonrpc": "2.0", "error": {"code": 10098}}, "10098"),
        ({"jsonrpc": "2.0", "result": {"trades": []}}, "Malformed"),
        (page(trade("x", 0, START + BAR, "0.01")), "Invalid identity or timestamp"),
        (page(trade("x", 0, START, "NaN")), "price"),
        (page(trade("x", 0, START, "0.01", amount="-1")), "amount"),
        (
            page(trade("x", 0, START, 1, instrument_name="OTHER")),
            "Unexpected instrument",
        ),
        (
            page(trade("x", 0, START, 1), trade("x", 0, START, 2)),
            "Conflicting Deribit trade ID",
        ),
        (
            page(trade("x", 0, START, 1), trade("y", 0, START, 2)),
            "Conflicting Deribit trade sequence",
        ),
    ],
)
def test_rejects_incomplete_or_malformed_data(response, error):
    with pytest.raises(ValueError, match=error):
        deribit.candles(lambda *_: response, "option", SYMBOL, START, START + BAR)


def test_empty_venue_response_is_not_filled():
    assert deribit.candles(lambda *_: page(), "option", SYMBOL, START, START + BAR) == []


def test_validation_precedes_transport():
    with pytest.raises(ValueError, match="native option"):
        deribit.candles(None, "option", "BTC-PERPETUAL", START, START + BAR)
    with pytest.raises(ValueError, match="bounds"):
        deribit.candles(None, "option", SYMBOL, START + 1, START + BAR)
