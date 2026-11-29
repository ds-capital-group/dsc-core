"""Synthetic exchange responses exercised through DataLake, including offline replay."""

from datetime import UTC, date, datetime

import pandas as pd
import pytest

from dsc_datalake.cache import FetchFailedError
from dsc_datalake.datasets.crypto import BAR_MS, CRYPTO_15M_CANDLES, crypto_id
from dsc_datalake.sources.crypto import _make_lake, _PublicGet
from dsc_datalake.sources.crypto_binance import candles
from dsc_datalake.sources.source import SourceError

DAY = date(2025, 1, 2)
CLOCK = lambda: datetime(2025, 1, 4, tzinfo=UTC)  # noqa: E731
KEY = crypto_id("binance", "spot", "BTCUSDT")


def _spot(host, path, params):
    assert host == "https://data-api.binance.vision"
    assert path == "/api/v3/klines"
    assert params["timeZone"] == "0"
    return [
        [
            time,
            "100.000000001",
            "101",
            "99",
            "100",
            "0.125",
            time + BAR_MS - 1,
            "12.50",
            3,
            "0",
            "0",
            "0",
        ]
        for time in range(params["startTime"], params["endTime"] + 1, BAR_MS)
    ]


def test_full_grid_receipt_and_offline(tmp_path):
    lake = _make_lake(tmp_path, None, DAY, DAY, _spot, clock=CLOCK, fixture=True)
    assert set(lake.list_datasets()["source"]) == {"crypto_fixture"}
    frame = lake.get(CRYPTO_15M_CANDLES, [KEY], DAY, DAY)
    assert len(frame) == 96
    assert frame["effective_at"].is_unique
    assert frame["price_unit"].unique().tolist() == ["USDT"]
    assert frame["quote_volume"].iloc[0] * 2 == 25
    assert frame["fetched_at"].notna().all()
    offline = lake.get(CRYPTO_15M_CANDLES, [KEY], DAY, DAY, cache="offline")
    pd.testing.assert_frame_equal(frame, offline)


def test_incomplete_refresh_does_not_overwrite(tmp_path):
    incomplete = False

    def get(*args):
        rows = _spot(*args)
        return rows[:-1] if incomplete else rows

    lake = _make_lake(tmp_path, None, DAY, DAY, get, clock=CLOCK, fixture=True)
    first = lake.get(CRYPTO_15M_CANDLES, [KEY], DAY, DAY)
    incomplete = True
    with pytest.raises(FetchFailedError, match="Incomplete 15m grid"):
        lake.get(CRYPTO_15M_CANDLES, [KEY], DAY, DAY, cache="refresh")
    pd.testing.assert_frame_equal(
        first, lake.get(CRYPTO_15M_CANDLES, [KEY], DAY, DAY, cache="offline")
    )


def test_outside_approval_does_not_call_provider(tmp_path):
    def fail(*args):
        pytest.fail("Unexpected provider call")

    lake = _make_lake(tmp_path, None, DAY, DAY, fail, clock=CLOCK, fixture=True)
    with pytest.raises(FetchFailedError, match="outside the explicit capture window"):
        lake.get(CRYPTO_15M_CANDLES, [KEY], date(2025, 1, 1), DAY)


def test_options_quote_units_and_identity():
    assert crypto_id("deribit", "option", "XRP_USDC-27NOV26-0d75-P").endswith("0d75-P")
    with pytest.raises(ValueError, match="Unsupported"):
        crypto_id("bybit", "option", "BTC-261225-88888-P")
    with pytest.raises(ValueError, match="native option"):
        crypto_id("deribit", "option", "../BTC")


def test_transport_requires_explicit_approval_and_rejects_disallowed_routes():
    get = _PublicGet()
    with pytest.raises(SourceError, match="approved_capture=True"):
        candles(get, "spot", "BTCUSDT", 0, BAR_MS)
    with pytest.raises(SourceError, match="unapproved endpoint"):
        _PublicGet(approved_capture=True)("https://api.binance.com", "/api/v3/order", {})


def test_real_binance_spot_adapter_routes_through_transport(monkeypatch):
    from io import BytesIO

    class Response(BytesIO):
        pass

    def open_(request, timeout):
        assert timeout > 0
        assert request.get_method() == "GET"
        assert request.full_url.startswith("https://data-api.binance.vision/api/v3/klines?")
        return Response(b"[]")

    get = _PublicGet(approved_capture=True)
    monkeypatch.setattr(get._opener, "open", open_)
    assert candles(get, "spot", "BTCUSDT", 0, BAR_MS) == []


def test_local_revision_can_write_and_replay_long_path(tmp_path):
    root = tmp_path / ("nested-" * 16)
    lake = _make_lake(root, None, DAY, DAY, _spot, clock=CLOCK, fixture=True)
    frame = lake.get(CRYPTO_15M_CANDLES, [KEY], DAY, DAY)
    assert len(frame) == 96
    pd.testing.assert_frame_equal(
        frame, lake.get(CRYPTO_15M_CANDLES, [KEY], DAY, DAY, cache="offline")
    )
