"""Dry-run and fake-only executable tests. Do not call Azure or Kalshi."""

from pathlib import Path
from runpy import run_path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "examples" / "kalshi_backfill.py"
BASIC = ["--market", "SYN-MARKET", "--start", "2024-01-01", "--end", "2024-01-08"]
APPROVAL = [
    "--approved-account",
    "fixtureaccount",
    "--approved-container",
    "fake-lake",
    "--approved-prefix",
    "_restricted_kalshi",
    "--approval-reference",
    "TEST-ONLY",
    "--approved-by",
    "Synthetic Fixture",
    "--approved-on",
    "2024-01-01",
]


@pytest.fixture
def cli(monkeypatch):
    main = run_path(str(SCRIPT))["main"]

    def unexpected(*_):
        pytest.fail("No network or Azure constructor may be reached here")

    monkeypatch.setitem(main.__globals__, "_open_lake", unexpected)
    return main


def test_default_dry_run_uses_no_network_or_storage(cli, capsys):
    assert cli(BASIC) == 0
    assert capsys.readouterr().out.splitlines() == [
        "kalshi:market:SYN-MARKET 2024-01-01..2024-01-07",
        "kalshi:market:SYN-MARKET 2024-01-08..2024-01-08",
        "Dry run only: 2 cache windows planned; no API or storage accessed",
    ]


def test_missing_approval_stops_before_open(cli):
    with pytest.raises(SystemExit) as e:
        cli(BASIC + ["--execute"])
    assert e.value.code == 2


def test_large_selection_stops_before_open(cli):
    with pytest.raises(SystemExit) as e:
        cli(BASIC + [part for n in range(10) for part in ("--market", f"SYN{n}")])
    assert e.value.code == 2


def test_execution_uses_normal_cache_and_reports_no_credentials(cli, monkeypatch, capsys):
    calls = []

    class FakeLake:
        def get_kalshi_candles(self, market_id, start, end, *, cache):
            assert cache == "normal"
            calls.append((market_id, start, end))
            if len(calls) == 2:
                raise OSError("TEST_SENTINEL_SECRET")
            return [1, 2]

        def get_kalshi_market_observations(self, market_id, start, end, *, cache):
            assert cache == "offline"
            return [1]

    monkeypatch.setitem(cli.__globals__, "_open_lake", lambda _: FakeLake())
    assert cli(BASIC + APPROVAL + ["--execute"]) == 1
    assert len(calls) == 2
    out = capsys.readouterr()
    assert "1 observed days, 2 stored candle rows" in out.out
    assert "Stopped at" in out.err and "TEST_SENTINEL_SECRET" not in out.err
