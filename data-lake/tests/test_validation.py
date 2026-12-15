"""Each check in `validation.py` passes good sessions and catches the fault it is there for."""

import importlib.util
from datetime import date
from pathlib import Path

import pandas as pd
import pytest
from corporate_action_fixtures import FakeHttp
from nse_equity_fixtures import ACME, BETA, GAMMA, CalendarFiles, bar, equity_lake, serve_session

from dsc_datalake.validation import (
    EQUITY,
    FO,
    as_ranges,
    check_contract_master,
    check_equity_session,
    check_fo_session,
    failures,
    open_interest_breaks,
    session_states,
    signed_off_range,
    unusual_row_counts,
    validate_sessions,
)

DAY, NEXT = date(2025, 2, 20), date(2025, 2, 21)


def shares(day=DAY, closes=(100.0, 50.0, 10.0), prevs=(99.0, 50.0, 10.0), volume=1000):
    closes = pd.Series(closes)
    return pd.DataFrame(
        {
            "trade_date": pd.Timestamp(day),
            "symbol": ["ACME", "BETA", "GAMMA"],
            "series": "EQ",
            "isin": [ACME, BETA, GAMMA],
            "open": closes,
            "high": closes * 1.01,
            "low": closes * 0.99,
            "close": closes,
            "prev_close": prevs,
            "volume": volume,
            "turnover": closes * volume,
        }
    )


def contracts(day=DAY, interest=500, change=0, settle=100.0):
    return pd.DataFrame(
        {
            "trade_date": pd.Timestamp(day),
            "contract_id": ["acme-fut", "acme-call"],
            "underlying_symbol": "ACME",
            "option_type": ["XX", "CE"],
            "expiry_date": pd.Timestamp("2025-02-27"),
            "actual_expiry_date": pd.NaT,
            "open": 100.0,
            "high": 101.0,
            "low": 99.0,
            "close": 100.0,
            "volume": 10,
            "settlement_price": settle,
            "open_interest": interest,
            "change_in_oi": change,
        }
    )


def equity_problems(rows, before=None):
    return failures({"dataset": EQUITY, **check_equity_session(DAY, rows, before)})


def fo_problems(rows, before=None, equity=None):
    return failures({"dataset": FO, **check_fo_session(DAY, rows, before, equity)})


def test_good_sessions_pass():
    before = shares(closes=(99.0, 50.0, 10.0), volume=900)
    assert equity_problems(shares(), before) == []
    assert fo_problems(contracts(interest=600, change=100), contracts(), shares()) == []


@pytest.mark.parametrize(
    "column, value, expected",
    [
        ("trade_date", pd.Timestamp(NEXT), "wrong_day"),
        ("symbol", "ACME", "duplicates"),
        ("close", -1.0, "bad_prices"),
        ("high", 1.0, "outside_high_low"),
        ("turnover", 1.0, "average_price_outside_range"),
        ("isin", "INE000000000", "bad_isin"),
    ],
)
def test_a_wrong_column_in_a_share_file_is_caught(column, value, expected):
    assert any(p.startswith(expected) for p in equity_problems(shares().assign(**{column: value})))


def test_a_missing_session_or_a_stale_file_is_caught():
    two_days_ago = shares(closes=(90.0, 45.0, 9.0), volume=900)
    assert any(p.startswith("prev_close_differs") for p in equity_problems(shares(), two_days_ago))
    assert any(
        p.startswith("same_as_previous_session") for p in equity_problems(shares(), shares())
    )


def test_derivative_faults_are_caught():
    measured = check_fo_session(DAY, contracts(interest=700), contracts(), None)
    broken = {"dataset": FO, "day": DAY, **measured}
    assert open_interest_breaks([broken]) == [str(DAY)]
    assert failures(broken) == []  # prices are judged on their own
    expired = contracts().assign(expiry_date=pd.Timestamp("2025-02-13"))
    assert any("after_expiry" in p for p in fo_problems(expired))
    # A price file scaled by 100, or joined to the wrong stock.
    far = fo_problems(contracts(settle=10_000.0), equity=shares())
    assert any("far_from_share_price" in p for p in far)


def test_contract_master_faults_are_caught():
    good = pd.DataFrame(
        {"token": [1, 2], "lot_size": 25, "tick_paise": 5, "expiry_date": pd.Timestamp(NEXT)}
    )
    assert failures(check_contract_master(good)) == []
    assert failures(check_contract_master(good.assign(lot_size=0))) == ["bad_terms: 2 rows"]
    assert failures(check_contract_master(good.assign(token=1))) == ["duplicates: 1 rows"]


def test_an_empty_file_is_right_only_on_a_closed_day():
    empty = {"dataset": EQUITY, **check_equity_session(DAY, shares().iloc[:0], None)}
    assert failures(empty) == ["the file has no rows"]
    assert failures(empty, closed=True) == []
    full = {"dataset": EQUITY, **check_equity_session(DAY, shares(), None)}
    assert failures(full, closed=True) == ["rows on a day the calendar says was closed"]


def test_large_moves_are_listed_for_comparison_with_corporate_actions():
    split = check_equity_session(DAY, shares(prevs=(200.0, 50.0, 10.0)), None)
    assert split["jumps"] == {"ACME": 0.5}


def test_a_truncated_session_stands_out_from_its_neighbours():
    counts = pd.Series([2000] * 10 + [900] + [2000] * 10)
    assert unusual_row_counts(counts).to_dict() == {10: 900}


def test_stored_sessions_are_measured_and_an_unreadable_one_doesnt_stop_the_rest(make_lake, clock):
    http = FakeHttp()
    lake = equity_lake(make_lake, clock, http, CalendarFiles())
    clock.set_india_time(2025, 2, 25)
    for day, close, prev in [("2025-02-20", 100, 99), ("2025-02-21", 101, 100)]:
        serve_session(http, day, [bar("ACME", close, prev=prev, isin=ACME)])
        lake.get_bhavcopy(day)
    good, missing = validate_sessions(lake, EQUITY, [NEXT, date(2025, 2, 24)], before=DAY)
    assert good["prev_close_differs"] == 0 and failures(good) == []
    assert "isn't stored" in failures(missing)[0]


def test_missing_days_are_shown_as_runs():
    sessions = ["2025-02-17", "2025-02-18", "2025-02-20", "2025-02-21", "2025-02-24"]
    missing = ["2025-02-17", "2025-02-18", "2025-02-20", "2025-02-24"]
    assert as_ranges(missing, sessions) == ["2025-02-17 to 2025-02-20 (3)", "2025-02-24"]


def test_session_states_and_the_signed_off_range():
    calendar = pd.DataFrame(
        {
            "session_date": pd.to_datetime(
                ["2025-02-17", "2025-02-18", "2025-02-19", "2025-02-20", "2025-02-21", "2025-02-22"]
            ),
            "trading_status": ["open", "open", "closed", "open", "open", "unknown"],
        }
    )
    good = {"dataset": EQUITY, **check_equity_session(DAY, shares(), None)}
    empty = {**good, "rows": 0}
    measured = [
        {**good, "day": "2025-02-17"},
        {**empty, "day": "2025-02-19"},
        {**good, "day": "2025-02-21"},
    ]
    states = session_states(measured, calendar, known_gaps=["2025-02-20"])
    assert states.to_dict() == {
        "2025-02-17": "passed",
        "2025-02-18": "missing",
        "2025-02-20": "known_gap",
        "2025-02-21": "passed",
    }
    assert signed_off_range(states) == ("2025-02-20", "2025-02-21")
    assert signed_off_range(states.replace({"missing": "passed"})) == ("2025-02-17", "2025-02-21")
    assert signed_off_range(states.mask(states.index == "2025-02-21", "failed")) is None


def _render():
    script = Path(__file__).resolve().parents[1] / "scripts" / "write_validated.py"
    spec = importlib.util.spec_from_file_location("write_validated", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.render


def test_validated_md_signs_off_the_unbroken_run_and_lists_the_rest(make_lake, clock, tmp_path):
    http = FakeHttp()
    lake = equity_lake(make_lake, clock, http, CalendarFiles())
    clock.set_india_time(2025, 2, 25)
    lake.get_exchange_calendar("2025-02-17", "2025-02-24", segments="CM")
    days = lake.get_exchange_calendar("2025-02-17", "2025-02-24", segments="CM")
    opened = [
        str(d.date()) for d, s in days[["session_date", "trading_status"]].values if s == "open"
    ]
    good = {"dataset": EQUITY, **check_equity_session(DAY, shares(), None)}
    measured = [{**good, "day": day} for day in opened[1:]]  # the first open day is missing
    adjusted = tmp_path / "adjusted.json"
    adjusted.write_text(
        '{"stocks": 2, "start": "2016-11-01", "end": "2025-02-24", "clean": ["ACME"],'
        ' "problems": {"BETA": "1 continuity breaks"}}'
    )
    text = _render()(lake, measured, today="2025-02-25", adjusted=adjusted)
    assert f"| {opened[1]} to {opened[-1]} |" in text
    assert f"missing before the signed-off range: 2025-01-01 to {opened[0]} (" in text
    assert "Open interest only" not in text and "NaT" not in text
    assert "| BETA | 1 continuity breaks |" in text
    assert "## Backup" in text and "Not measured in this run." in text
    signed = _render()(
        lake, measured, today="2025-02-25", signoff={"by": "Claude", "measured_on": "2025-02-25",
        "review": "separate agent", "code": "abc1234", "sessions": len(measured)},
    )  # fmt: skip
    assert "| Signed off by | Claude |" in signed and "commit `abc1234`" in signed
