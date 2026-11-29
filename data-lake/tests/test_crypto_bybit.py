import unittest
from decimal import Decimal

from dsc_datalake.sources.crypto_bybit import HOST, candles, funding
from dsc_datalake.sources.crypto_bybit import INTERVAL_MS as M


def envelope(category, rows, **kwargs):
    return {"retCode": 0, "result": {"category": category, "list": rows, **kwargs}}


def bar(t):
    return [str(t), "1", "2", "0.9", "1.4", "0.0000001", "0.01"]


def event(t):
    return {"symbol": "BTCUSDT", "fundingRateTimestamp": str(t), "fundingRate": "-0.000125"}


class BybitTests(unittest.TestCase):
    def test_fixed_windows_continue_past_empty_and_short_pages(self):
        calls = []

        def get(host, path, params):
            self.assertEqual((host, path), (HOST, "/v5/market/kline"))
            self.assertEqual(
                (params["category"], params["interval"], params["limit"]), ("spot", "15", 1000)
            )
            calls.append((params["start"], params["end"]))
            return envelope(
                "spot",
                {0: [bar(999 * M), bar(0)], 2000 * M: [bar(2000 * M)]}.get(params["start"], []),
                symbol="BTCUSDT",
            )

        result = candles(get, "spot", "BTCUSDT", 0, 2001 * M)
        self.assertEqual(
            calls, [(0, 1000 * M - 1), (1000 * M, 2000 * M - 1), (2000 * M, 2001 * M - 1)]
        )
        self.assertEqual([x["timestamp"] for x in result], [0, 999 * M, 2000 * M])
        self.assertEqual(result[0]["volume"], Decimal("0.0000001"))
        self.assertIsNone(result[0]["trade_count"])

    def test_perp_route_and_bad_body(self):
        def get(host, path, params):
            self.assertEqual(params["category"], "linear")
            return envelope("linear", [bar(0)], symbol="BTCUSDT")

        self.assertEqual(candles(get, "perpetual", "BTCUSDT", 0, M)[0]["close"], Decimal("1.4"))
        cases = [
            envelope("spot", [bar(0)], symbol="BTCUSDT"),
            envelope("linear", [bar(0)], symbol="ETHUSDT"),
            envelope("linear", [bar(2 * M)], symbol="BTCUSDT"),
            envelope("linear", [bar(0), bar(0)], symbol="BTCUSDT"),
            envelope("linear", [bar(0), bar(M)], symbol="BTCUSDT"),
            envelope("linear", [bar(1)], symbol="BTCUSDT"),
            {"retCode": 10006, "retMsg": "Too many visits"},
        ]
        for body in cases:
            with self.subTest(body=body), self.assertRaises(ValueError):
                candles(lambda *args, body=body: body, "perpetual", "BTCUSDT", 0, 2 * M)

    def test_funding_uses_event_cursor_not_cadence(self):
        times = [100 + 1000 * i + (i % 2) for i in range(201)]
        ends = []

        def get(host, path, params):
            self.assertEqual((host, path), (HOST, "/v5/market/funding/history"))
            self.assertEqual(
                (params["category"], params["startTime"], params["limit"]),
                ("linear", times[0], 200),
            )
            ends.append(params["endTime"])
            return envelope(
                "linear", [event(t) for t in reversed(times[1:] if len(ends) == 1 else times[:1])]
            )

        result = funding(get, "BTCUSDT", times[0], times[-1] + 1)
        self.assertEqual(ends, [times[-1], times[1] - 1])
        self.assertEqual([x["timestamp"] for x in result], times)
        self.assertEqual(result[0]["rate"], Decimal("-0.000125"))

    def test_funding_rejects_duplicates_and_end_boundary(self):
        for rows in ([event(100), event(100)], [event(200)]):
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                funding(lambda *args, rows=rows: envelope("linear", rows), "BTCUSDT", 100, 200)

    def test_wrong_product_or_bounds(self):
        for product, symbol, start in [
            ("futures", "BTCUSDT", 0),
            ("spot", "BTCUSD", 0),
            ("spot", "BTCUSDT", 1),
        ]:
            with (
                self.subTest(product=product, symbol=symbol, start=start),
                self.assertRaises(ValueError),
            ):
                candles(None, product, symbol, start, M)
