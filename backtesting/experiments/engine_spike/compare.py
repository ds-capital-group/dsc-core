"""Fail on unexpected results; preserve known capability failures as evidence."""

import argparse
import json
from pathlib import Path

from .common import fingerprint, save_json, validate
from .fixtures import cases

EXPECTED_FAILURES = {
    "backtrader": {"split_unhandled", "dividend_unhandled", "cash_reservation"},
    "vectorbt": {
        "split_unhandled",
        "dividend_unhandled",
        "cash_reservation",
        "partial",
        "partial_fees",
    },
    "LEAN": set(),
}


def verify(reports):
    inputs = cases()
    for engine, expected_failures in EXPECTED_FAILURES.items():
        report = reports[engine]
        assert set(report["results"]) == set(inputs), f"{engine}: incomplete fixture set"
        failures = set()
        for name, case in inputs.items():
            item = report["results"][name]
            assert item["input_sha256"] == fingerprint(case), f"{engine}/{name}: stale input"
            assert item["result_sha256"] == fingerprint(item["observed"]), "altered ledger"
            assert item["repeat_identical"], f"{engine}/{name}: nondeterministic"
            errors = validate(case, item["observed"])
            assert bool(errors) != item["oracle_passed"], f"{engine}/{name}: inaccurate status"
            if errors:
                failures.add(name)
        assert failures == expected_failures, f"{engine}: unexpected failure set {failures}"


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--backtrader", type=Path, required=True)
    p.add_argument("--vectorbt", type=Path, required=True)
    p.add_argument("--lean", type=Path, required=True)
    p.add_argument("--evidence", type=Path)
    args = p.parse_args()
    reports = {
        "backtrader": json.loads(args.backtrader.read_text()),
        "vectorbt": json.loads(args.vectorbt.read_text()),
        "LEAN": json.loads(args.lean.read_text()),
    }
    verify(reports)
    if args.evidence:
        # Small, synthetic ledgers and measured metadata only; no engine/data binaries or credentials.
        for engine, report in reports.items():
            save_json(args.evidence / f"{engine.lower()}.json", report)
        save_json(args.evidence / "fixtures.json", cases())
    for engine, report in reports.items():
        count = sum(item["oracle_passed"] for item in report["results"].values())
        print(f"{engine}: {count}/{len(cases())} economic oracles; all repeated outputs identical")
    print("Comparison gate PASS (documented capability failures retained).")


if __name__ == "__main__":
    main()
