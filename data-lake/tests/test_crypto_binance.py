from decimal import Decimal
from unittest import TestCase

from dsc_datalake.sources.crypto_binance import INTERVAL_MS, candles, funding, instrument

T = 1_800_000_000_000
D = INTERVAL_MS


def candle(t, count=1, volume="1.25"):
    return [t, "3.10", "3.30", "3.00", "3.25", volume, t + D - 1, "4.0", count, "0", "0", "0"]


class BinanceAdapterTest(TestCase):
    def test_spot_utc_bounds_and_exact_numbers(self):
        calls = []

        def get(host, path, params):
            calls.append((host, path, params))
            return [candle(params["startTime"])]

        rows = candles(get, "spot", "BTCUSDT", T, T + 1001 * D)
        self.assertEqual([row["timestamp"] for row in rows], [T, T + 1000 * D])
        self.assertEqual(rows[0]["open"], Decimal("3.10"))
        self.assertEqual(
            calls[0],
            (
                "https://data-api.binance.vision",
                "/api/v3/klines",
                {
                    "symbol": "BTCUSDT",
                    "interval": "15m",
                    "startTime": T,
                    "endTime": T + 1000 * D - 1,
                    "limit": 1000,
                    "timeZone": "0",
                },
            ),
        )
        self.assertEqual(calls[1][2]["limit"], 1)

    def test_perpetual_bounded_windows_continue_after_empty(self):
        calls = []

        def get(host, path, params):
            calls.append((host, path, params))
            return [] if len(calls) == 1 else [candle(params["startTime"])]

        rows = candles(get, "perpetual", "ETHUSDT", T, T + 500 * D)
        self.assertEqual(len(rows), 1)
        self.assertEqual(calls[0][:2], ("https://fapi.binance.com", "/fapi/v1/klines"))
        self.assertEqual([c[2]["limit"] for c in calls], [499, 1])
        self.assertNotIn("timeZone", calls[0][2])

    def test_option_supports_array_and_object_skips_zero_trade_and_incomplete(self):
        def get(host, path, params):
            self.assertEqual((host, path), ("https://eapi.binance.com", "/eapi/v1/klines"))
            return [
                candle(T, 0, "0"),
                {
                    "openTime": T + D,
                    "closeTime": T + 2 * D - 1,
                    "interval": "15m",
                    "open": "1.0",
                    "high": "1.5",
                    "low": "0.75",
                    "close": "1.1",
                    "volume": "2",
                    "tradeCount": 2,
                },
                candle(T + 2 * D),
            ]

        rows = candles(get, "option", "BNB-270101-200-C", T, T + 2 * D + 1)
        self.assertEqual([r["timestamp"] for r in rows], [T + D])
        self.assertEqual(rows[0]["volume"], Decimal("2"))
        self.assertEqual(rows[0]["trade_count"], 2)

    def test_error_schema_duplicates_wrong_units_and_overcapacity(self):
        for body in (
            {"code": -1121, "msg": "Invalid symbol"},
            [candle(T), candle(T)],
            [candle(T * 1000)],
            [candle(T - D)],
            [candle(T), candle(T + D), candle(T + 2 * D)],
        ):
            with self.subTest(body=body), self.assertRaises(ValueError):
                candles(lambda *_, body=body: body, "spot", "XRPUSDT", T, T + 2 * D)

    def test_funding_advances_exact_timestamp_and_preserves_sign_and_mark(self):
        events = [
            {
                "symbol": "SOLUSDT",
                "fundingTime": T + i * 4000 + 7,
                "fundingRate": "-0.000001",
                "markPrice": "123.45",
                "rateType": "Regular",
            }
            for i in range(201)
        ]
        calls = []

        def get(host, path, params):
            calls.append(params)
            self.assertEqual((host, path), ("https://fapi.binance.com", "/fapi/v1/fundingRate"))
            return events[:200] if len(calls) == 1 else events[200:]

        rows = funding(get, "SOLUSDT", T, T + D)
        self.assertEqual(len(rows), 201)
        self.assertEqual(calls[1]["startTime"], events[199]["fundingTime"] + 1)
        self.assertEqual(calls[0]["endTime"], T + D - 1)
        self.assertEqual(
            rows[0],
            {
                "timestamp": T + 7,
                "rate": Decimal("-0.000001"),
                "mark_price": Decimal("123.45"),
                "rate_type": "Regular",
            },
        )

    def test_disallows_unlisted_option_and_wrong_funding_rate_type(self):
        with self.assertRaises(ValueError):
            instrument(lambda *_: {"optionSymbols": []}, "option", "BTC-270101-90000-P")
        with self.assertRaises(ValueError):
            funding(
                lambda *_: [
                    {
                        "symbol": "ETHUSDT",
                        "fundingTime": T,
                        "fundingRate": "0.1",
                        "rateType": "Special",
                    }
                ],
                "ETHUSDT",
                T,
                T + D,
            )
