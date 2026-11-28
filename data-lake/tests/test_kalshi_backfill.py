"""Dry-run and fake-only executable tests. Do not call Azure or Kalshi."""

from pathlib import Path
from runpy import run_path

import pandas as pd
import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "examples" / "kalshi_backfill.py"
BASIC = ["--market", "SYN-MARKET", "--start", "2024-01-01", "--end", "2024-01-08"]


@pytest.fixture
def cli(monkeypatch):
    main = run_path(str(SCRIPT))["main"]

    def unexpected(*_):
        pytest.fail("No network or Azure constructor may be reached here")

    monkeypatch.setitem(main.__globals__, "kalshi_lake", unexpected)
    return main


def test_default_dry_run_uses_no_network_or_storage(cli, capsys):
    assert cli(BASIC) == 0
    assert capsys.readouterr().out.splitlines() == [
        "kalshi:market:SYN-MARKET 2024-01-01..2024-01-07",
        "kalshi:market:SYN-MARKET 2024-01-08..2024-01-08",
        "Dry run only: 2 cache windows planned; no API or storage accessed",
    ]


def test_execute_propagates_missing_configuration_without_leaking_sdk_errors(
    cli, monkeypatch, capsys
):
    def unconfigured():
        raise ValueError("TEST_SENTINEL_SECRET")

    monkeypatch.setitem(cli.__globals__, "kalshi_lake", unconfigured)
    assert cli(BASIC + ["--execute"]) == 1
    err = capsys.readouterr().err
    assert "storage configuration" in err and "TEST_SENTINEL_SECRET" not in err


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
            return pd.DataFrame(
                {
                    "window_status": ["provider_rows", "provider_empty"],
                }
            )

    monkeypatch.setitem(cli.__globals__, "kalshi_lake", lambda: FakeLake())
    assert cli(BASIC + ["--execute"]) == 1
    assert len(calls) == 2
    out = capsys.readouterr()
    assert "days with candle rows: 1, provider-empty days: 1, stored candle rows: 2" in out.out
    assert "Stopped at" in out.err and "TEST_SENTINEL_SECRET" not in out.err


def test_help_has_no_backend_specific_arguments(cli, capsys):
    with pytest.raises(SystemExit) as error:
        cli(["--help"])
    assert error.value.code == 0
    help_text = capsys.readouterr().out.lower()
    assert "--execute" in help_text
    assert "azure" not in help_text and "--approval-reference" not in help_text


def test_provider_empty_window_counts_as_accepted_but_not_complete(cli, monkeypatch, capsys):
    class EmptyLake:
        def get_kalshi_candles(self, *args, **kwargs):
            return []

        def get_kalshi_market_observations(self, *args, **kwargs):
            return pd.DataFrame({"window_status": ["provider_empty"]})

    monkeypatch.setitem(cli.__globals__, "kalshi_lake", lambda: EmptyLake())
    assert cli(BASIC[:5] + ["2024-01-01", "--execute"]) == 0
    out = capsys.readouterr().out
    assert "days with candle rows: 0, provider-empty days: 1, stored candle rows: 0" in out
    assert "this is not provider minute completeness or reconciliation" in out
