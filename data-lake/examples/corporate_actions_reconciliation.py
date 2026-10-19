"""Reconcile a small real sample of NSE corporate actions against official files and Yahoo.

Talks to NSE and Yahoo Finance; run it by hand:

    uv run python examples/corporate_actions_reconciliation.py docs/evidence/dsc-30-corporate-actions-sample.json [lake-folder]

For each symbol it builds the ledger from NSE's official records, fetches the NSE bhavcopy for
each ex-date and checks three things:

1. Share events: NSE's own ex-date close / previous close is near the share factor.
2. Yahoo's split-adjusted closes, converted back with the ledger's later share ratios, equal
   NSE's raw previous closes (an independent check of every later share factor).
3. Yahoo's dividends and split ratios, converted to the raw basis, match the ledger.

It writes the results, the source files' URLs and SHA-256 hashes, and what stays unknown.
"""

from __future__ import annotations

import base64
import json
import logging
import math
import sys
import tempfile
from datetime import UTC, datetime

import pandas as pd

from dsc_datalake import DataLake, FetchFailedError, compare_provider_actions

SYMBOLS = ["RELIANCE", "HDFCBANK", "TATASTEEL", "ITC", "ETERNAL", "TATAMOTORS"]
START = "2017-01-01"


def file_hashes(lake: DataLake, dataset: str, key: str) -> list[dict]:
    """URLs, sizes and SHA-256 of the original files archived in the newest receipt."""
    receipts = lake.receipts(dataset, keys=key)
    if not receipts:
        return []
    receipt = receipts[-1]
    if dataset == "nse_cm_bhavcopy":
        payload = next(p for p in receipt["payloads"] if p["file"] == "original.bin")
        return [{"url": receipt["source_uri"], "sha256": payload["sha256"]}]
    raw = lake.storage.read_bytes(f"{receipt['payload_folder']}/original.bin")
    files = json.loads(raw)["files"]
    return [
        {
            "url": f["url"],
            "sha256": f["sha256"],
            "bytes": len(base64.b64decode(f["body_base64"])),
        }
        for f in files.values()
    ]


def reconcile(lake: DataLake, symbol: str) -> dict:
    result: dict = {"symbol": f"NSE:{symbol}"}
    try:
        ledger = lake.get_corporate_action_ledger(symbol)
    except FetchFailedError as error:
        result["outcome"] = "no_coverage"
        result["error"] = str(next(iter(error.failures.values())))
        return result
    actions, rights = ledger.actions, ledger.entitlements
    result["files"] = file_hashes(lake, "corporate_action_observations", f"NSE:{symbol}")
    result["actions"] = len(actions)
    if actions.empty:
        result["outcome"] = "empty_current_listing"
        return result
    result["ex_date_range"] = [
        str(actions["ex_date"].min().date()),
        str(actions["ex_date"].max().date()),
    ]
    result["entitlements_by_type_and_status"] = (
        rights.groupby(["entitlement_type", "status"])
        .size()
        .rename("n")
        .reset_index()
        .to_dict("records")
    )
    result["timestamp_confidence"] = actions["timestamp_confidence"].value_counts().to_dict()
    result["unresolved"] = [
        {
            "ex_date": str(pd.Timestamp(r.ex_date).date()),
            "type": r.entitlement_type,
            "terms": r.terms,
            "reason": r.status_reason,
        }
        for r in rights[rights["status"] == "unresolved"].itertuples()
    ]

    factors = lake.get_adjustment_factors(
        symbol, START, None, convention="total_return", verify_identity=True, on_error="skip"
    )
    result["factor_status"] = (
        factors.groupby(["entitlement_type", "status"])
        .size()
        .rename("n")
        .reset_index()
        .to_dict("records")
    )
    result["reference_files"] = []
    for day in sorted({pd.Timestamp(d).date().isoformat() for d in factors["ex_date"].dropna()}):
        if pd.Timestamp(day).date() > datetime.now(UTC).date():
            continue
        result["reference_files"] += file_hashes(lake, "nse_cm_bhavcopy", day)
    references = factors.dropna(subset=["reference_close"]).drop_duplicates("ex_date")

    shares = factors[
        factors["entitlement_type"].isin(["split", "bonus", "consolidation"])
        & (factors["status"] == "applied")
    ]
    checks = []
    for row in shares.itertuples():
        reference = references[references["ex_date"] == row.ex_date]
        bhav = lake.get_bhavcopy(row.ex_date.date())
        line = bhav[(bhav["symbol"] == symbol) & (bhav["series"] == "EQ")]
        if reference.empty or line.empty:
            checks.append({"ex_date": str(row.ex_date.date()), "check": "no_reference"})
            continue
        observed = float(line["close"].iloc[0]) / float(line["prev_close"].iloc[0])
        checks.append(
            {
                "ex_date": str(row.ex_date.date()),
                "type": row.entitlement_type,
                "price_factor": row.price_factor,
                "nse_close_over_prev_close": round(observed, 6),
                "market_move_after_factor": round(observed / row.price_factor - 1, 6),
                "bhavcopy_isin": line["isin"].iloc[0],
            }
        )
    result["share_event_checks"] = checks

    try:
        yahoo_prices = lake.get_stock_prices(symbol, "2005-01-01", datetime.now(UTC).date())
        yahoo_actions = lake.get(
            "stock_corporate_actions", keys=symbol, start="2005-01-01", end=datetime.now(UTC).date()
        )
    except FetchFailedError as error:
        result["yahoo_comparison"] = f"unavailable: {next(iter(error.failures.values()))}"
        result["outcome"] = "reconciled_without_yahoo"
        return result
    later = {r.ex_date: r.share_ratio for r in shares.itertuples()}
    basis = []
    for row in references.itertuples():
        before = yahoo_prices[yahoo_prices["date"] < row.ex_date].tail(1)
        if before.empty:
            continue
        ratio = math.prod(r for ex, r in later.items() if ex > before["date"].iloc[0])
        raw = float(before["close"].iloc[0]) * ratio
        basis.append(
            {
                "session": str(before["date"].iloc[0].date()),
                "nse_raw_prev_close": row.reference_close,
                "yahoo_close_times_later_share_ratios": round(raw, 4),
                "relative_difference": round(
                    abs(raw - row.reference_close) / row.reference_close, 6
                ),
            }
        )
    result["yahoo_basis_vs_nse_raw"] = basis
    comparison = compare_provider_actions(
        rights[rights["ex_date"] >= pd.Timestamp(START)],
        yahoo_actions[yahoo_actions["date"] >= pd.Timestamp(START)],
    )
    result["yahoo_action_comparison"] = comparison["status"].value_counts().to_dict()
    result["yahoo_action_differences"] = [
        {k: (str(v.date()) if isinstance(v, pd.Timestamp) else v) for k, v in r.items()}
        for r in comparison[comparison["status"] != "match"].to_dict("records")
    ]
    if symbol == "RELIANCE":
        # The 2024 bonus record-date notice was disseminated at 20:04 India time on 16-Oct-2024.
        bonus = "2024-10-28"
        before = lake.get_corporate_action_ledger(
            symbol, bonus, bonus, known_at="2024-10-16T20:00+05:30"
        )
        after = lake.get_corporate_action_ledger(
            symbol, bonus, bonus, known_at="2024-10-16T20:10+05:30"
        )
        found = after.actions.iloc[0] if not after.actions.empty else None
        result["after_close_availability"] = {
            "ex_date": bonus,
            "visible_at_2024-10-16T20:00+05:30": len(before.actions),
            "visible_at_2024-10-16T20:10+05:30": len(after.actions),
            "available_at": None if found is None else str(found["available_at"]),
            "next_session": None
            if found is None
            else str(lake.next_session(found["available_at"]).session_date),
        }
    result["outcome"] = "reconciled"
    return result


def main(path: str | None, root: str | None) -> None:
    logging.basicConfig(level=logging.WARNING)
    with tempfile.TemporaryDirectory() as folder:
        lake = DataLake(root=root or folder)  # a kept root reuses fetched files on a rerun
        results = [reconcile(lake, symbol) for symbol in SYMBOLS]
    document = {
        "issue": "DSC-30",
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "status": "Limited sample reconciliation; not a completeness or rights claim",
        "factor_window_from": START,
        "symbols": results,
    }
    text = json.dumps(document, indent=2, default=str)
    if path:
        with open(path, "w") as handle:
            handle.write(text + "\n")
    print(text)


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else None, sys.argv[2] if len(sys.argv) > 2 else None)
