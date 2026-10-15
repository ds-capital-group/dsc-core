"""Independent ledger regressions and negative controls for the evaluation evidence."""

import copy
import json
from pathlib import Path

import pytest

from experiments.engine_spike.common import validate
from experiments.engine_spike.compare import verify

EVIDENCE = Path(__file__).parents[1] / "experiments/engine_spike/evidence"


def reports():
    return {
        engine: json.loads((EVIDENCE / f"{engine.lower()}.json").read_text())
        for engine in ["backtrader", "vectorbt", "LEAN"]
    }


def inputs():
    return json.loads((EVIDENCE / "fixtures.json").read_text())


def test_complete_comparison():
    verify(reports())


@pytest.mark.parametrize("engine", ["backtrader", "vectorbt", "LEAN"])
@pytest.mark.parametrize(
    "case", ["buy_hold", "round_trip", "rebalance", "fees", "opening_gap", "missing_session"]
)
def test_common_economic_oracles(engine, case):
    assert validate(inputs()[case], reports()[engine]["results"][case]["observed"]) == []


def test_intermediate_cash_error_cannot_hide_behind_correct_terminal_nav():
    case = inputs()["round_trip"]
    result = copy.deepcopy(reports()["LEAN"]["results"]["round_trip"]["observed"])
    result["valuations"][1]["cash"] += 1
    result["valuations"][1]["equity"] += 1  # Balance-sheet identity alone still holds.
    assert any("cash/fills" in e for e in validate(case, result))


def test_same_session_fill_is_detected():
    case = inputs()["round_trip"]
    result = copy.deepcopy(reports()["LEAN"]["results"]["round_trip"]["observed"])
    result["fills"][0]["session"] = case["instructions"][0]["decision_session"]
    assert any("without a prior decision" in e for e in validate(case, result))


def test_split_quantity_error_is_detected_even_if_native_nav_is_self_consistent():
    case = inputs()["split_unhandled"]
    wrong = reports()["backtrader"]["results"]["split_unhandled"]["observed"]
    assert any("A" in e for e in validate(case, wrong))


def test_dividend_omission_is_detected():
    case = inputs()["dividend_unhandled"]
    wrong = reports()["backtrader"]["results"]["dividend_unhandled"]["observed"]
    assert any("cash" in e for e in validate(case, wrong))


def test_incomplete_or_nondeterministic_evidence_cannot_pass():
    incomplete = reports()
    del incomplete["LEAN"]["results"]["fees"]
    with pytest.raises(AssertionError, match="incomplete"):
        verify(incomplete)
    unstable = reports()
    unstable["LEAN"]["results"]["fees"]["repeat_identical"] = False
    with pytest.raises(AssertionError, match="nondeterministic"):
        verify(unstable)


def test_buy_hold_retains_shares_while_nav_moves():
    rows = reports()["LEAN"]["results"]["buy_hold"]["observed"]["valuations"]
    assert [r["positions"]["A"] for r in rows] == [0, 5, 5, 5, 5]
    assert rows[1]["equity"] == 1050
    assert rows[-1]["equity"] == 1150


def test_each_fill_requires_its_own_prior_order_decision():
    case = inputs()["round_trip"]
    result = copy.deepcopy(reports()["LEAN"]["results"]["round_trip"]["observed"])
    # A prior buy exists, but cannot authorize a same-session sale.
    result["fills"][1]["session"] = case["instructions"][1]["decision_session"]
    assert any("prior decision for its order" in e for e in validate(case, result))


def test_incorrect_execution_price_is_detected():
    case = inputs()["round_trip"]
    result = copy.deepcopy(reports()["LEAN"]["results"]["round_trip"]["observed"])
    result["fills"][0]["price"] += 1
    assert any("next-open price" in e for e in validate(case, result))


def test_synthetic_fee_must_apply_to_each_actual_fill():
    case = inputs()["partial_fees"]
    result = copy.deepcopy(reports()["LEAN"]["results"]["partial_fees"]["observed"])
    result["fills"][0]["fee"] *= 2
    assert any("per-fill synthetic fee" in e for e in validate(case, result))


def test_embedded_python_failure_is_retained_not_classified_as_success():
    failure = json.loads((EVIDENCE / "embedded-python-failure.json").read_text())
    assert failure["returncode"] != 0
    assert failure["mode"] == "python"
    assert any("Py.GILState.Finalize" in line for line in failure["log_tail"])
    # A correct calculation does not make the process failure acceptable.
    assert validate(inputs()["buy_hold"], failure["observed"]) == []
