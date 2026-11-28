import importlib.util
import json
from pathlib import Path

import pytest

SPEC = importlib.util.spec_from_file_location(
    "pilot", Path(__file__).resolve().parents[1] / "scripts/dsc45_pilot_preflight.py"
)
assert SPEC and SPEC.loader
PILOT = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(PILOT)


def row(*stocks, indices=("NIFTY",)):
    return {"stocks": dict.fromkeys(stocks, 0), "indices": list(indices)}


def test_fixed_window_and_excludes_indices_without_merging_aliases():
    result = PILOT.preflight(
        {
            "2016-10-25": row("BEFORE"),
            "2016-10-26": row("OLD"),
            "2026-10-26": row("NEW"),
            "2026-10-27": row("AFTER"),
        }
    )
    assert result["observed_sessions"] == 2
    assert result["raw_stock_symbol_observation_counts"] == {"OLD": 1, "NEW": 1}
    assert result["index_symbols_excluded"] == {"NIFTY": 2}
    assert result["verified_distinct_eligible_stock_ids"] is None
    assert result["verified_shortfall"] is None
    assert result["status"] == "preflight_only"


def test_overlay_and_expected():
    result = PILOT.preflight(
        {"2026-10-23": row("ABC")},
        overlay={"2026-10-26": row("ABC", "XYZ")},
        expected=["2026-10-22", "2026-10-26"],
    )
    assert result["observed_sessions"] == 2
    assert result["observed_raw_stock_symbol_session_pairs"] == 3
    assert result["explicit_expected_session_comparison"] == {
        "expected_count": 2,
        "missing": ["2026-10-22"],
        "unexpected_observed": ["2026-10-23"],
    }


@pytest.mark.parametrize(
    ("inventory", "overlay", "expected"),
    [
        ({"2026-02-30": row("ABC")}, None, None),
        ({"2026-10-26": {"stocks": {"ABC": True}, "indices": []}}, None, None),
        ({"2026-10-26": {"stocks": [], "indices": []}}, None, None),
        ({"2026-10-26": row("NIFTY")}, None, None),
        ({"2026-10-26": row("ABC", indices=())}, {}, None),
        ({"2026-10-26": row("ABC")}, {"2026-10-26": row("XYZ")}, None),
        ({"2026-10-26": row("ABC")}, None, ["2026-10-26", "2026-10-26"]),
    ],
)
def test_malformed_inputs_fail_closed(inventory, overlay, expected):
    with pytest.raises(ValueError):
        PILOT.preflight(inventory, overlay=overlay, expected=expected)


def test_reject_duplicate_json_keys_and_hash_inputs(tmp_path, capsys):
    inventory = tmp_path / "inventory.json"
    inventory.write_text('{"2026-10-26": 1, "2026-10-26": 2}')
    with pytest.raises(ValueError, match="duplicate JSON key"):
        PILOT.read_json(inventory)

    inventory.write_text(json.dumps({"2026-10-26": row("ABC")}))
    PILOT.main([str(inventory)])
    report = json.loads(capsys.readouterr().out)
    assert len(report["input_sha256"]["inventory"]) == 64
    assert report["input_sha256"]["expected_sessions"] is None


def test_overlay_accepts_reordered_indices_and_keeps_raw_file_hashes(tmp_path, capsys):
    inventory, overlay = tmp_path / "inventory.json", tmp_path / "overlay.json"
    inventory.write_text(json.dumps({"2026-10-26": row("ABC", indices=("NIFTY", "BANKNIFTY"))}))
    overlay.write_text(json.dumps({"2026-10-26": row("ABC", indices=("BANKNIFTY", "NIFTY"))}))
    PILOT.main([str(inventory), "--overlay", str(overlay)])
    report = json.loads(capsys.readouterr().out)
    assert report["observed_sessions"] == 1
    assert report["index_symbols_excluded"] == {"BANKNIFTY": 1, "NIFTY": 1}
    assert report["input_sha256"]["inventory"] != report["input_sha256"]["overlay"]


@pytest.mark.parametrize(
    "changed",
    [
        {"stocks": {"ABC": 1}, "indices": ["NIFTY"]},
        {"stocks": {"ABC": 0}, "indices": ["NIFTY", "BANKNIFTY"]},
    ],
)
def test_overlay_rejects_changed_turnover_or_index_membership(tmp_path, capsys, changed):
    inventory, overlay = tmp_path / "inventory.json", tmp_path / "overlay.json"
    inventory.write_text(json.dumps({"2026-10-26": row("ABC")}))
    overlay.write_text(json.dumps({"2026-10-26": changed}))
    with pytest.raises(SystemExit) as exc:
        PILOT.main([str(inventory), "--overlay", str(overlay)])
    assert exc.value.code == 2
    output = capsys.readouterr()
    assert "overlay conflicts with retained inventory" in output.err
    assert output.out == ""
