"""Reconcile canonical RELIANCE equity prices around every NSE-served corporate action.

Talks to NSE for any session that isn't stored yet; run it by hand:

    uv run python examples/equity_prices_reconciliation.py docs/evidence/dsc-44-reliance-equity-prices.json [lake-folder] [--offline]

For each event window it reads `DataLake.get_equity_prices` raw and under every convention
(flagging rather than raising, so every row is reported) and checks, row by row:

1. raw closes are the bhavcopy closes, untouched by adjustment;
2. `adj_close / close` equals the product of the applied factors after the row's date;
3. each cash-dividend factor equals `1 - cash / prev_close` read from the ex-date file, and
   each bonus or split factor equals the reported share ratio;
4. events the convention needs but the lake can't resolve (rights, demergers) appear as a
   `continuity_break`, never as a silently unadjusted series;
5. no row is `verified` unless approved coverage exists, and pre-2011 rows need approved
   aliases.

It records the evidence manifest digest and the state of every RELIANCE record in it, and
derives the accepted window (rows whose coverage is `verified`). Every difference is listed.
"""

from __future__ import annotations

import json
import logging
import math
import sys
import tempfile
from datetime import UTC, datetime

import pandas as pd

from dsc_datalake import (
    COVERAGE_VERSION,
    FACTOR_VERSION,
    IDENTITY_VERSION,
    PARSER_VERSION,
    DataLake,
)

SYMBOL = "RELIANCE"
WINDOWS = [
    ("2017-09-06", "2017-09-08", "bonus 1:1"),
    ("2019-08-01", "2019-08-05", "dividend"),
    ("2020-05-12", "2020-05-14", "rights 1:15 (partly paid)"),
    ("2020-07-01", "2020-07-03", "dividend"),
    ("2021-06-10", "2021-06-14", "dividend"),
    ("2022-08-17", "2022-08-19", "dividend"),
    ("2023-07-19", "2023-07-21", "JFSL demerger"),
    ("2023-08-18", "2023-08-22", "dividend"),
    ("2024-08-16", "2024-08-20", "dividend"),
    ("2024-10-25", "2024-10-29", "bonus 1:1"),
    ("2025-08-13", "2025-08-18", "dividend"),
]
CONVENTIONS = ("split_adjusted", "special_dividend_adjusted", "total_return")
TOLERANCE = 1e-9


def read(lake, start, end, adjust, cache):
    return lake.get_equity_prices(
        SYMBOL,
        start,
        end,
        adjust=adjust,
        cache=cache,
        on_unresolved="flag",
        on_unverified_coverage="flag",
    )


def check_window(lake, start, end, label, cache) -> tuple[dict, list[dict]]:
    raw = read(lake, start, end, "none", cache)
    window = {
        "label": label,
        "from": start,
        "to": end,
        "sessions": [str(d.date()) for d in raw["date"]],
        "raw": raw[["date", "series", "isin", "close", "prev_close", "evidence_sha256"]]
        .assign(date=lambda f: f["date"].dt.date.astype(str))
        .to_dict("records"),
        "conventions": {},
    }
    differences = []
    for convention in CONVENTIONS:
        adjusted = read(lake, start, end, convention, cache)
        factors = lake.get_adjustment_factors(
            f"NSE:{SYMBOL}", start, end, convention=convention, cache=cache
        )
        applied = factors[(factors["status"] == "applied") & factors["in_convention"]]
        if not adjusted["close"].equals(raw["close"]):
            differences.append({"window": label, "convention": convention, "check": "raw_close"})
        for row in adjusted.itertuples():
            later = applied[pd.to_datetime(applied["ex_date"]) > row.date]
            expected = math.prod(later["price_factor"]) if not later.empty else 1.0
            if not math.isclose(row.adj_close / row.close, expected, rel_tol=TOLERANCE):
                differences.append(
                    {
                        "window": label,
                        "convention": convention,
                        "date": str(row.date.date()),
                        "check": "cumulative_factor",
                        "library": row.adj_close / row.close,
                        "expected": expected,
                    }
                )
        for event in applied.itertuples():
            ex = raw[raw["date"] == pd.Timestamp(event.ex_date)]
            if event.entitlement_type == "cash_dividend" and not ex.empty:
                expected = 1 - event.cash_amount / float(ex["prev_close"].iloc[0])
            elif event.share_ratio:
                expected = 1 / event.share_ratio
            else:
                continue
            if not math.isclose(event.price_factor, expected, rel_tol=TOLERANCE):
                differences.append(
                    {
                        "window": label,
                        "convention": convention,
                        "ex_date": str(pd.Timestamp(event.ex_date).date()),
                        "check": "event_factor",
                        "library": event.price_factor,
                        "expected": expected,
                    }
                )
        unresolved = factors[(factors["status"] == "unresolved") & factors["in_convention"]]
        window["conventions"][convention] = {
            "adj_close": adjusted["adj_close"].round(6).tolist(),
            "continuity_break": adjusted["continuity_break"].tolist(),
            "action_coverage": adjusted["action_coverage"].tolist(),
            "coverage_reason": adjusted["coverage_reason"].tolist(),
            "applied": [
                {
                    "ex_date": str(pd.Timestamp(e.ex_date).date()),
                    "type": e.entitlement_type,
                    "price_factor": e.price_factor,
                }
                for e in applied.itertuples()
            ],
            "unresolved": [
                {
                    "ex_date": str(pd.Timestamp(e.ex_date).date()),
                    "type": e.entitlement_type,
                    "reason": e.status_reason,
                }
                for e in unresolved.itertuples()
            ],
        }
        for e in unresolved.itertuples():
            ex_rows = adjusted[adjusted["date"] >= pd.Timestamp(e.ex_date)]
            if adjusted["date"].min() < pd.Timestamp(e.ex_date) and not (
                ex_rows["continuity_break"].iloc[0] if not ex_rows.empty else True
            ):
                differences.append(
                    {"window": label, "convention": convention, "check": "missing_break"}
                )
        if (adjusted["action_coverage"] == "verified").any():
            differences.append({"window": label, "convention": convention, "check": "verified"})
    return window, differences


def main(output: str, folder: str | None, offline: bool) -> int:
    logging.basicConfig(level=logging.ERROR)
    cache = "offline" if offline else "normal"
    lake = DataLake(root=folder or tempfile.mkdtemp(prefix="dsc44-"))
    evidence = lake.equity_evidence
    windows, differences, failures = [], [], []
    for start, end, label in WINDOWS:
        try:
            window, found = check_window(lake, start, end, label, cache)
        except Exception as error:  # report, don't hide, and keep going
            failures.append({"window": label, "from": start, "to": end, "error": repr(error)})
            continue
        windows.append(window)
        differences += found
    verified = [
        (w["from"], c)
        for w in windows
        for c, r in w["conventions"].items()
        if "verified" in r["action_coverage"]
    ]
    report = {
        "generated_at": datetime.now(UTC).isoformat(),
        "symbol": f"NSE:{SYMBOL}",
        "evidence_kind": "official NSE CM bhavcopy sessions and NSE corporate-action records, "
        "read through get_equity_prices; checks are arithmetic and source consistency",
        "versions": {
            "parser": PARSER_VERSION,
            "factors": FACTOR_VERSION,
            "coverage": COVERAGE_VERSION,
            "identity": IDENTITY_VERSION,
        },
        "evidence_manifest": {
            "digest": evidence.digest,
            "records": {
                f.fact_id: {"kind": f.kind, "state": f.state, "effect": f.effect}
                for f in evidence.all_facts.values()
            },
        },
        "accepted_window": None if not verified else verified,
        "accepted_window_reason": "No approved action_coverage, action_census or identity_alias "
        "record exists, so no row is verified; every adjusted row is exchange_ledger_only or "
        "unverified."
        if not verified
        else "Rows marked verified by approved coverage.",
        "windows": windows,
        "differences": differences,
        "failures": failures,
        "limitations": [
            "Event windows only (three sessions around each NSE-served action); not a check "
            "of every trading day.",
            "The 2020 rights issue and 2023 JFSL demerger have no approved price terms, so "
            "they are continuity breaks by design.",
            "Pre-2005 dividends, the 1997 bonus and the 2006 demerger are absent from the NSE "
            "feed; they are archived as leads or known gaps, not applied.",
            "Bhavcopy publication times are unknown until a publication rule is approved, so "
            "known_at reads raise for these rows.",
        ],
    }
    with open(output, "w", encoding="utf-8") as handle:
        json.dump(report, handle, indent=2, default=str)
        handle.write("\n")
    print(f"{len(windows)} windows, {len(differences)} differences, {len(failures)} failures")
    return 1 if differences or failures else 0


if __name__ == "__main__":
    arguments = [a for a in sys.argv[1:] if a != "--offline"]
    sys.exit(
        main(arguments[0], arguments[1] if len(arguments) > 1 else None, "--offline" in sys.argv)
    )
