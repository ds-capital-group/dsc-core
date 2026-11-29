"""Offline tests for the bounded Binance Spot pilot."""

import importlib.util
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from dsc_datalake.storage.local_storage import LocalStorage

spec = importlib.util.spec_from_file_location(
    "crypto_pilot", Path(__file__).resolve().parents[1] / "scripts" / "binance_spot_pilot.py"
)
assert spec and spec.loader
pilot = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pilot)


def candle(t, price="1.0"):
    return [t, price, "3.0", "0.5", "1.0", "2.0", t + pilot.BAR - 1, "3", 2, "0", "0", "0"]


def test_parse_validates_bounds_duplicates_and_decimal_types():
    lo = pilot.ms(pilot.START)
    end = lo + 2 * pilot.BAR
    assert sorted(pilot.parse("BTCUSDT", [candle(lo)], lo, end)) == [lo]
    with pytest.raises(pilot.Stop, match="duplicate"):
        pilot.parse("BTCUSDT", [candle(lo), candle(lo)], lo, end)
    with pytest.raises(pilot.Stop, match="out-of-window"):
        pilot.parse("BTCUSDT", [candle(end)], lo, end)
    with pytest.raises(pilot.Stop, match="bounded strings"):
        pilot.parse("BTCUSDT", [candle(lo, 1.0)], lo, end)
    with pytest.raises(pilot.Stop, match="storage precision"):
        pilot.parse("BTCUSDT", [candle(lo, "1.00000000000000001")], lo, end)


def test_paginated_replay_and_partial_preserves_manifest(tmp_path, monkeypatch):
    start = datetime(2026, 10, 29, tzinfo=UTC)
    cutoff = start + timedelta(minutes=15 * 1001)
    monkeypatch.setattr(pilot, "START", start)
    monkeypatch.setattr(pilot, "END", cutoff)
    monkeypatch.setattr(pilot, "SYMBOLS", ("BTCUSDT",))
    calls = []
    state = {"missing": False, "correction": False}

    def fetch(path, **params):
        assert path == "/api/v3/klines"
        assert params["timeZone"] == "0" and params["limit"] == 1000
        lo, hi = params["startTime"], params["endTime"] + 1
        calls.append((lo, hi))
        bars = [candle(t, "2" if state["correction"] else "1.0") for t in range(lo, hi, pilot.BAR)]
        return bars[1:] if state["missing"] else bars, "mock-hash"

    monkeypatch.setattr(pilot, "get", fetch)
    storage = LocalStorage(tmp_path)
    key = f"pilot/{start.date()}_{cutoff.date()}"
    manifest_path = f"{key}/manifest.json"
    assert pilot.execute(storage) == 0
    assert calls == [
        (pilot.ms(start), pilot.ms(cutoff) - pilot.BAR),
        (pilot.ms(cutoff) - pilot.BAR, pilot.ms(cutoff)),
    ]
    first = storage.read_json(manifest_path)
    assert first["series"]["BTCUSDT"]["rows"] == 1001
    assert pilot.execute(storage) == 0
    good = storage.read_json(manifest_path)
    assert first["series"]["BTCUSDT"]["files"] == good["series"]["BTCUSDT"]["files"]
    state["missing"] = True
    assert pilot.execute(storage) == 2
    assert storage.read_json(manifest_path) == good
    state.update(missing=False, correction=True)
    assert pilot.execute(storage) == 2
    assert storage.read_json(manifest_path) == good
    assert len(storage.list_files(f"{key}/runs")) == 4
