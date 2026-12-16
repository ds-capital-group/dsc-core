"""scripts/backfill_nse_fo.py: planning, the size estimate, the universe, renames and a whole run.

The whole-run tests use the real calendar, F&O and CM sources over synthetic files, offline (see
nse_fo_fixtures), on a local lake; the rename and corporate-action steps use a stand-in lake.
"""

import importlib.util
import json
import logging
import sys
from datetime import date
from pathlib import Path

import pandas as pd
import pytest
from corporate_action_fixtures import FakeHttp
from evidence_fixtures import evidence, fact
from nse_equity_fixtures import ACME, bar
from nse_fo_fixtures import fo_lake, future, serve_cm, serve_fo_session, serve_master

from dsc_datalake import FetchFailedError, UnknownKeyError

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "backfill_nse_fo.py"


def _load_script():
    spec = importlib.util.spec_from_file_location("backfill_nse_fo", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses look their module up while being built
    spec.loader.exec_module(module)
    return module


backfill = _load_script()

WEEK = ["2024-10-21", "2024-10-22", "2024-10-23", "2024-10-24", "2024-10-25"]
NIFTY = future("NIFTY", "2024-10-31", token=35382, lot=25, start="2024-07-26")
RELIANCE = future("RELIANCE", "2024-10-31", token=40241, lot=250, settle="P", stock=True)


@pytest.fixture
def http():
    return FakeHttp()


@pytest.fixture
def lake(make_lake, clock, http):
    for day in WEEK:  # a master's key is its own date: the file NSE makes after that session
        serve_fo_session(http, day, [NIFTY, RELIANCE])
        serve_master(http, day, [NIFTY, RELIANCE])
        serve_cm(http, day, [bar("RELIANCE", 2700.0, isin=ACME)])
    return fo_lake(make_lake, clock, http)


def options(tmp_path, *extra):
    argv = ["--start", WEEK[0], "--end", WEEK[-1], "--indices", "NIFTY,BANKNIFTY"]
    return backfill.parse_args([*argv, "--no-actions", "--out", str(tmp_path / "out"), *extra])


def run(lake, args):
    return backfill.run(lake, args, today=date(2025, 1, 10))


def fo_downloads(http) -> list[str]:
    return [url for url in http.calls if "BhavCopy_NSE_FO_" in url]


def read_json(path: Path):
    return json.loads(path.read_text())


# ----- A whole run -----


def test_a_run_stores_every_file_and_writes_the_universe(lake, http, tmp_path, capsys):
    assert run(lake, options(tmp_path)) == 0
    targets = backfill.make_targets()
    for target in targets:
        backfill.take_inventory(lake.storage, target)
        assert sorted(target.stored) == WEEK, target.label
        assert all(size > 0 for size in target.stored.values())
    universe = read_json(tmp_path / "out" / "fo_universe.json")
    assert universe["complete"] and universe["sessions_read"] == 5
    assert universe["indices"] == ["NIFTY"]  # BANKNIFTY isn't listed in these files
    assert universe["current_stocks_by_turnover"] == ["RELIANCE"]
    assert universe["stocks"]["RELIANCE"] == {
        "first_session": WEEK[0],
        "sessions": 5,
        "turnover_inr": 2500,  # UDiFF turnover is in rupees: 500 a session
        "last_session": WEEK[-1],
    }
    assert not (tmp_path / "out" / "fo_backfill_failures.json").exists()
    printed = capsys.readouterr().out
    assert "=== Final ===" in printed
    assert "Check: F&O bars" in printed and "read back offline: 5 rows" in printed


def test_a_data_file_left_by_a_stopped_run_is_fetched_again(lake, http, tmp_path):
    run(lake, options(tmp_path))
    target = backfill.make_targets()[0]
    backfill.take_inventory(lake.storage, target)
    folder = f"{backfill.REVISIONS}/{target.revisions_group}/{target.source}/{WEEK[0]}"
    lake.storage.delete_file(f"{folder}/_head.json")  # as if stopped before the commit
    backfill.take_inventory(lake.storage, target)
    assert sorted(target.stored) == WEEK[1:]


def test_a_rerun_downloads_nothing_and_rebuilds_the_universe_from_its_own_file(
    lake, http, tmp_path
):
    run(lake, options(tmp_path))
    downloads = len(http.calls)
    sessions = read_json(tmp_path / "out" / "fo_sessions_seen.json")
    assert sorted(sessions) == WEEK
    assert sessions[WEEK[0]] == {"indices": ["NIFTY"], "stocks": {"RELIANCE": 500}}

    assert run(lake, options(tmp_path)) == 0
    assert len(http.calls) == downloads
    assert read_json(tmp_path / "out" / "fo_universe.json")["stocks_ever_in_fo"] == 1


def test_a_lost_sessions_file_is_rebuilt_from_storage_offline(lake, http, tmp_path):
    run(lake, options(tmp_path))
    (tmp_path / "out" / "fo_sessions_seen.json").unlink()
    downloads = len(http.calls)
    assert run(lake, options(tmp_path)) == 0
    assert len(http.calls) == downloads
    assert sorted(read_json(tmp_path / "out" / "fo_sessions_seen.json")) == WEEK


def test_a_failed_file_is_reported_and_fetched_again_by_the_next_run(lake, http, tmp_path):
    good = serve_fo_session(http, "2024-10-23", [NIFTY, RELIANCE])
    saved = http.payloads[good]
    http.payloads[good] = b"<html>busy</html>"
    assert run(lake, options(tmp_path)) == 1
    failures = read_json(tmp_path / "out" / "fo_backfill_failures.json")
    assert list(failures) == ["nse_fo_session_contracts"]
    assert list(failures["nse_fo_session_contracts"]) == ["2024-10-23"]
    assert "InvalidArchiveError" in failures["nse_fo_session_contracts"]["2024-10-23"]
    universe = read_json(tmp_path / "out" / "fo_universe.json")
    assert (universe["sessions_read"], universe["complete"]) == (4, False)

    http.payloads[good] = saved
    before = len(fo_downloads(http))
    assert run(lake, options(tmp_path)) == 0
    assert len(fo_downloads(http)) == before + 1  # only the failed day
    assert not (tmp_path / "out" / "fo_backfill_failures.json").exists()
    assert read_json(tmp_path / "out" / "fo_universe.json")["complete"]


def reviewed_gap(day: str):
    """An approved fact that NSE has no F&O bhavcopy for `day`, like 30-Mar-2021."""
    payload = {
        "provider": "nse",
        "dataset": "nse_fo_session_contracts",
        "key": day,
        "segment": "FO",
        "probed": [{"url": "https://nsearchives.nseindia.com/x.zip", "status": 404}],
    }
    return evidence(fact(f"fo_gap_{day}", "source_file_gap", payload, state="known_gap"))


def test_a_reviewed_provider_gap_is_reported_but_is_not_a_failure(lake, http, tmp_path, capsys):
    http.payloads[serve_fo_session(http, "2024-10-23", [])] = None  # NSE has no file
    lake._equity_evidence = reviewed_gap("2024-10-23")
    assert run(lake, options(tmp_path)) == 0
    assert not (tmp_path / "out" / "fo_backfill_failures.json").exists()
    assert "1 reviewed provider gap(s), not failures: 2024-10-23" in capsys.readouterr().out


def test_a_bad_file_on_a_reviewed_gap_day_is_still_a_failure(lake, http, tmp_path):
    http.payloads[serve_fo_session(http, "2024-10-23", [])] = b"<html>busy</html>"
    lake._equity_evidence = reviewed_gap("2024-10-23")
    assert run(lake, options(tmp_path)) == 1
    failures = read_json(tmp_path / "out" / "fo_backfill_failures.json")
    assert list(failures["nse_fo_session_contracts"]) == ["2024-10-23"]


def test_estimate_only_samples_one_file_per_year_and_stops(lake, http, tmp_path, capsys):
    assert run(lake, options(tmp_path, "--estimate-only")) == 0
    assert len(fo_downloads(http)) == 1  # the newest session of the only year
    printed = capsys.readouterr().out
    assert "Sampling 1 F&O bhavcopy file(s): 2024-10-25" in printed
    assert "=== Estimate at start of run ===" in printed and "=== Final ===" not in printed
    assert read_json(tmp_path / "out" / "fo_universe.json")["sessions_read"] == 1


def test_no_cm_and_no_masters_fetch_only_the_fo_files(lake, http, tmp_path):
    assert run(lake, options(tmp_path, "--no-cm", "--no-masters")) == 0
    assert len(fo_downloads(http)) == 5
    assert not [url for url in http.calls if "NSE_FO_contract_" in url]
    assert not [url for url in http.calls if "BhavCopy_NSE_CM_" in url]


def test_bad_arguments_are_refused():
    with pytest.raises(SystemExit):
        backfill.parse_args(["--start", "2024-10-25", "--end", "2024-10-21"])
    with pytest.raises(SystemExit):
        backfill.parse_args(["--years", "0"])


# ----- Planning and the estimate -----


def test_the_range_ends_yesterday_and_handles_29_february():
    assert backfill.years_before(date(2024, 2, 29), 1) == date(2023, 2, 28)
    assert backfill.years_before(date(2026, 10, 29), 10) == date(2016, 10, 29)


def test_masters_are_planned_only_from_the_first_archived_file():
    fo, masters, _ = backfill.make_targets()
    days = [date(2024, 2, 2), date(2024, 2, 5), date(2024, 2, 6)]
    fo.plan(days)
    masters.plan(days)
    assert fo.planned == ["2024-02-06", "2024-02-05", "2024-02-02"]
    assert masters.planned == ["2024-02-06", "2024-02-05"]


def test_samples_take_the_newest_unstored_day_of_each_unmeasured_year():
    target = backfill.make_targets(masters=False, cm=False)[0]
    target.planned = ["2024-03-01", "2024-02-01", "2023-12-01", "2023-11-01", "2022-05-02"]
    target.stored = {"2023-12-01": 10}
    assert backfill.samples(target) == ["2024-03-01", "2022-05-02"]


def test_unmeasured_years_are_projected_from_the_nearest_measured_year():
    target = backfill.make_targets(masters=False, cm=False)[0]
    target.planned = ["2024-03-01", "2024-02-01", "2020-06-01", "2016-01-04"]
    target.stored = {"2024-02-01": 800, "2016-01-04": 100}
    assert backfill.projected_bytes(target) == (900.0, 0)
    target.stored = {}
    assert backfill.projected_bytes(target) == (0.0, 4)


# ----- Renames and corporate actions -----


class LineageLake:
    """Answers `nse_symbol_lineage` like the lake does, and records each call."""

    def __init__(self, hops, fail_on=()):
        self.hops = hops  # symbol -> [(new symbol, status), ...] or a hop-0 status
        self.fail_on = set(fail_on)
        self.calls = []

    def nse_symbol_lineage(self, symbols, *, on):
        self.calls.append((on, sorted(symbols)))
        if on in self.fail_on:
            raise FetchFailedError("nse_symbol_changes", {"": RuntimeError("NSE is down")})
        rows = []
        for symbol in symbols:
            chain = self.hops.get(symbol, "currently_listed")
            if isinstance(chain, str):
                rows.append((f"NSE:{symbol}", 0, chain, f"NSE:{symbol}"))
                continue
            ledger, statuses = symbol, []
            for new, status in chain:
                statuses.append(status)
                if status != "isin_verified":
                    break
                ledger = new
            for hop, status in enumerate(statuses, 1):
                rows.append((f"NSE:{symbol}", hop, status, f"NSE:{ledger}"))
        return pd.DataFrame(rows, columns=["requested_symbol", "hop", "status", "ledger_symbol"])


def test_each_stock_is_looked_up_as_of_its_last_fo_session():
    stocks = {
        "RELIANCE": {"last_session": "2026-10-28"},
        "LTI": {"last_session": "2022-12-02"},
        "TATAMOTORS": {"last_session": "2025-10-13"},
    }
    lake = LineageLake(
        {
            "LTI": [("LTIM", "isin_verified"), ("LTM", "isin_verified")],
            "TATAMOTORS": [("TMPV", "isin_changed")],
        }
    )
    found = backfill.ledger_symbols(lake, stocks)
    assert found == {
        "RELIANCE": {"ledger_symbol": "RELIANCE", "rename_status": "currently_listed"},
        "LTI": {"ledger_symbol": "LTM", "rename_status": "isin_verified"},
        "TATAMOTORS": {"ledger_symbol": "TATAMOTORS", "rename_status": "isin_changed"},
    }
    assert lake.calls == [
        ("2022-12-02", ["LTI"]),
        ("2025-10-13", ["TATAMOTORS"]),
        ("2026-10-28", ["RELIANCE"]),
    ]


def test_a_failed_rename_lookup_keeps_the_published_symbol(caplog):
    lake = LineageLake({}, fail_on={"2022-12-02"})
    stocks = {"LTI": {"last_session": "2022-12-02"}, "INFY": {"last_session": "2026-10-28"}}
    found = backfill.ledger_symbols(lake, stocks)
    assert found["LTI"] == {"ledger_symbol": "LTI", "rename_status": "lookup_failed"}
    assert found["INFY"]["rename_status"] == "currently_listed"
    assert "rename lookup failed for LTI" in caplog.text


class ActionsLake:
    def __init__(self, unknown=()):
        self.unknown = set(unknown)
        self.calls = []

    def get_corporate_action_ledger(self, symbol, start, end):
        self.calls.append((symbol, start, end))
        if symbol in self.unknown:
            error = UnknownKeyError(f"{symbol} is not in today's NSE equity list")
            raise FetchFailedError("corporate_action_observations", {f"NSE:{symbol}": error})
        return type("Ledger", (), {"actions": pd.DataFrame({"action_id": ["a", "b"]})})()


def test_actions_are_fetched_once_per_ledger_symbol_and_failures_name_the_rename_status(capsys):
    ledgers = {
        "LTI": {"ledger_symbol": "LTM", "rename_status": "isin_verified"},
        "LTIM": {"ledger_symbol": "LTM", "rename_status": "isin_verified"},
        "TATAMOTORS": {"ledger_symbol": "TATAMOTORS", "rename_status": "isin_changed"},
    }
    lake = ActionsLake(unknown={"TATAMOTORS"})
    start, end = date(2016, 10, 30), date(2026, 10, 29)
    failed = backfill.fetch_actions(lake, ledgers, start, end)
    assert lake.calls == [("LTM", start, end), ("TATAMOTORS", start, end)]
    assert list(failed) == ["TATAMOTORS"]
    assert failed["TATAMOTORS"].startswith("[isin_changed] UnknownKeyError: TATAMOTORS is not")
    assert "Corporate actions: 2/2 (TATAMOTORS: failed)" in capsys.readouterr().out


# ----- DSC-50: data warnings summarised at the end -----


def test_data_warnings_are_summarised_by_dataset_warning_and_day(
    make_lake, clock, http, tmp_path, capsys
):
    for day in WEEK:
        serve_fo_session(http, day, [NIFTY, RELIANCE])
        serve_master(http, day, [NIFTY, RELIANCE])
        odd = day == WEEK[2]  # a close above the day's high is kept, with a warning
        serve_cm(
            http,
            day,
            [
                bar(
                    "RELIANCE",
                    2700.0,
                    isin=ACME,
                    **({"high": 2650.0, "low": 2600.0} if odd else {}),
                )
            ],
        )
    lake = fo_lake(make_lake, clock, http)
    quiet = backfill.QuietEvents()
    library = logging.getLogger("dsc_datalake")
    library.addFilter(quiet)
    try:
        assert run(lake, options(tmp_path)) == 0
    finally:
        library.removeFilter(quiet)
    assert quiet.counts["data_warning"] == 1
    backfill.write_warning_summary(tmp_path / "out", quiet.warnings)
    summary = read_json(tmp_path / "out" / "fo_warning_summary.json")
    assert summary["messages"] == 1 and summary["rows"] == 1
    assert summary["by_day"] == {WEEK[2]: 1}
    assert summary["by_warning"] == [
        {
            "dataset": "nse_cm_bhavcopy",
            "warning": "open or close outside the day's high-low range",
            "messages": 1,
            "rows": 1,
            "days": 1,
        }
    ]
    printed = capsys.readouterr().out
    assert "Data warnings: 1 message(s), 1 row(s)" in printed
    assert f"Worst days: {WEEK[2]} (1)" in printed


def test_a_run_without_data_warnings_says_so(tmp_path, capsys):
    backfill.write_warning_summary(tmp_path / "out", backfill.QuietEvents().warnings)
    assert read_json(tmp_path / "out" / "fo_warning_summary.json")["messages"] == 0
    assert "Data warnings: none" in capsys.readouterr().out
