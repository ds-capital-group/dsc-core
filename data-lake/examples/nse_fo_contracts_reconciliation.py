"""Reconcile a small real sample of NSE F&O contract terms against NSE's own files and circulars.

Talks to NSE; run it by hand:

    uv run python examples/nse_fo_contracts_reconciliation.py docs/evidence/dsc-32-fo-contracts-sample.json [lake-folder]

Everything is read through the public DataLake calls, which download each official file once:

1. Whole-file consistency: for each sampled session, every contract's market lot and token in
   the session bhavcopy against the contract master generated at the end of the previous
   session (two NSE products, same publisher; agreement is consistency, not independence).
2. Dated events: the BANKNIFTY expiry re-dating (Feb/Mar 2024), the NIFTY lot change (Apr
   2024), the RELIANCE 1:1 bonus (Oct 2024), a token reuse, the Tuesday-expiry era (2025) and
   a holiday-moved future expiry published in 2026, each against the reviewed circulars.
3. Every reviewed circular is downloaded again and its SHA-256 compared with the hash recorded
   in `nse_fo_evidence`.
4. The current-view `fo_mktlots.csv` against today's contract master, to record that it only
   describes current contracts and is never used for history.

Every difference is listed, not hidden. This is a sample, not a completeness check.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import logging
import sys
import tempfile
from datetime import UTC, date, datetime

import pandas as pd

from dsc_datalake import DataLake
from dsc_datalake.sources.nse_fo_contracts import MASTER_ARCHIVE_FROM, SESSION_UDIFF_FROM
from dsc_datalake.sources.nse_fo_evidence import FO_EVIDENCE_VERSION, REVIEWED_CIRCULARS
from dsc_datalake.sources.nse_http import NseHttp

MKTLOTS = "https://nsearchives.nseindia.com/content/fo/fo_mktlots.csv"
http = NseHttp(seconds_between_calls=1.5)


def jsonable(value):
    if isinstance(value, pd.Timestamp | datetime | date):
        return value.isoformat()
    if pd.api.types.is_scalar(value) and pd.isna(value):
        return None
    if hasattr(value, "item"):
        return value.item()
    return str(value) if not isinstance(value, str | int | float | bool) else value


def records(frame: pd.DataFrame, columns) -> list[dict]:
    return [{c: jsonable(row[c]) for c in columns} for _, row in frame.iterrows()]


def session_files(lake: DataLake, session: str) -> dict:
    """Whole-file lot/token agreement between a session file and its prior master."""
    coverage = lake.fo_contract_coverage(None, session, session)
    day = coverage.sessions.iloc[0]
    rows = lake.get("nse_fo_session_contracts", keys=session)
    master = lake.get("nse_fo_contract_master", keys=day["master_file_date"])
    joined = rows.merge(
        master, on="contract_id", how="outer", suffixes=("_s", "_m"), indicator=True
    )
    both = joined[joined["_merge"] == "both"]
    lot_diff = both[both["lot_size_s"].notna() & (both["lot_size_s"] != both["lot_size_m"])]
    token_diff = both[both["token_s"].notna() & (both["token_s"] != both["token_m"])]
    return {
        "session": session,
        "session_url": day["session_url"],
        "session_sha256": day["session_sha256"],
        "session_rows": int(day["session_rows_in_file"]),
        "master_file_date": day["master_file_date"],
        "master_url": day["master_url"],
        "master_sha256": day["master_sha256"],
        "master_rows": int(day["master_rows_in_file"]),
        "contracts_in_both": len(both),
        "only_in_session_file": int((joined["_merge"] == "left_only").sum()),
        "only_in_master": int((joined["_merge"] == "right_only").sum()),
        "lot_differences": records(lot_diff, ["contract_key_s", "lot_size_s", "lot_size_m"])[:20],
        "token_differences": len(token_diff),
        "session_lot_published": bool(rows["lot_size"].notna().all()),
    }


def specs_case(lake, contracts, session, columns) -> list[dict]:
    specs = lake.get_fo_contract_specs(contracts, session)
    return records(specs, columns)


SPEC_FIELDS = [
    "session_date",
    "contract_key",
    "token",
    "trading_symbol",
    "units_per_contract",
    "lot_status",
    "lot_evidence",
    "tick_size",
    "settlement_method",
    "exercise_style",
    "underlying_id",
    "underlying_status",
    "expiry_date",
    "expiry_calendar_status",
    "expiry_rule_status",
    "expiry_rule_evidence",
    "last_trading_date",
    "last_trading_time_local",
    "spec_status",
    "unresolved_fields",
    "master_url",
    "master_sha256",
    "session_url",
    "session_sha256",
]
AMENDMENT_FIELDS = [
    "token",
    "relation",
    "field",
    "before",
    "after",
    "last_session_before",
    "first_session_after",
    "boundary",
    "status",
    "evidence",
    "evidence_sha256",
]


def amendments(lake, underlying, start, end, instrument=None) -> dict:
    coverage = lake.fo_contract_coverage(underlying, start, end, instrument=instrument)
    found = coverage.amendments
    summary = (
        found.groupby(["relation", "field", "status", "evidence"], dropna=False)
        .size()
        .reset_index(name="rows")
    )
    return {
        "range": [start, end],
        "underlying": underlying,
        "summary": records(summary, list(summary.columns)),
        "examples": records(found.head(6), AMENDMENT_FIELDS),
    }


def circulars() -> list[dict]:
    checked = []
    for circular in REVIEWED_CIRCULARS:
        raw = http.get(circular.url, accept="*/*", what=circular.ref)
        sha = hashlib.sha256(raw).hexdigest()
        checked.append(
            {
                "ref": circular.ref,
                "date": circular.published.isoformat(),
                "url": circular.url,
                "recorded_sha256": circular.sha256,
                "downloaded_sha256": sha,
                "matches": sha == circular.sha256,
            }
        )
    return checked


def current_view(lake: DataLake, file_date: str) -> dict:
    raw = http.get(MKTLOTS, accept="text/csv", what="fo_mktlots")
    rows = list(csv.reader(io.StringIO(raw.decode("utf-8-sig"))))
    header = [h.strip() for h in rows[0]]
    lots = {r[1].strip(): r[2].strip() for r in rows[1:] if len(r) > 2}
    master = lake.get("nse_fo_contract_master", keys=file_date)
    futures = master[master["instrument"] == "FUTIDX"].sort_values("expiry_date")
    near = futures.groupby("underlying_symbol").head(1).set_index("underlying_symbol")
    compared = {
        symbol: {"fo_mktlots_near_month": lots.get(symbol), "master_near_month": int(row.lot_size)}
        for symbol, row in near.iterrows()
    }
    return {
        "url": MKTLOTS,
        "sha256": hashlib.sha256(raw).hexdigest(),
        "columns": header[:4] + ["..."],
        "note": "Current view only: one column per live expiry month, no dated history and no "
        "expired contracts. Never used by the lake.",
        "master_file_date": file_date,
        "near_month_index_lots": compared,
    }


def main(output: str, root: str | None) -> None:
    logging.basicConfig(level=logging.WARNING)
    lake = DataLake(root=root or tempfile.mkdtemp(prefix="dsc32-"))
    started = datetime.now(UTC)
    pilot = lake.find_fo_contracts(["NIFTY", "BANKNIFTY"], "2024-10-25", instrument="FUTIDX")
    stocks = lake.find_fo_contracts("RELIANCE", "2024-10-25", instrument="FUTSTK")
    reliance_options = lake.find_fo_contracts("RELIANCE", "2024-10-25", expiry="2024-10-31")
    reliance_options = reliance_options.dropna(subset=["strike_paise"])
    sides = reliance_options.groupby("strike_paise")["option_type"].nunique()
    paired = sides[sides == 2].index.min()  # lowest strike listed as both a call and a put
    sample_options = reliance_options[reliance_options["strike_paise"] == paired]
    cases = {
        "pilot_index_futures_2024_10_25": specs_case(lake, pilot, "2024-10-25", SPEC_FIELDS),
        "stock_future_and_options_2024_10_25": specs_case(
            lake, pd.concat([stocks.head(1), sample_options]), "2024-10-25", SPEC_FIELDS
        ),
        "banknifty_expiry_redating": amendments(
            lake, "BANKNIFTY", "2024-02-29", "2024-03-01", "FUTIDX"
        ),
        "nifty_lot_change_april_2024": amendments(lake, "NIFTY", "2024-04-25", "2024-04-26"),
        "reliance_bonus_october_2024": amendments(lake, "RELIANCE", "2024-10-25", "2024-10-28"),
        "token_reuse_35089": {
            "2024-06-14": str(lake.resolve_fo_contract(35089, "2024-06-14").contract_key),
            "2024-10-25": str(lake.resolve_fo_contract(35089, "2024-10-25").contract_key),
        },
        "tuesday_expiry_2025_09_01": specs_case(
            lake,
            lake.find_fo_contracts(["NIFTY", "BANKNIFTY"], "2025-09-01", instrument="FUTIDX"),
            "2025-09-01",
            SPEC_FIELDS,
        ),
        "published_future_schedule_2026_10_16": specs_case(
            lake,
            lake.find_fo_contracts("NIFTY", "2026-10-16", instrument="FUTIDX"),
            "2026-10-16",
            SPEC_FIELDS,
        ),
        "legacy_only_2015_06_25": specs_case(
            lake,
            lake.find_fo_contracts("NIFTY", "2015-06-25", instrument="FUTIDX"),
            "2015-06-25",
            SPEC_FIELDS,
        ),
    }
    consistency = [
        session_files(lake, s)
        for s in [
            "2024-02-29",
            "2024-03-01",
            "2024-04-26",
            "2024-10-25",
            "2024-10-28",
            "2025-09-01",
        ]
    ]
    document = {
        "issue": "DSC-32",
        "generated_at": started.isoformat(),
        "evidence_kind": "real NSE files and circulars downloaded at generated_at",
        "evidence_version": FO_EVIDENCE_VERSION,
        "independence": {
            "session_file_vs_contract_master": "same publisher, different products and bytes",
            "circulars": "same publisher; manually reviewed, hash-checked",
            "fo_mktlots": "same publisher, current view only",
        },
        "archives": {
            "contract_master": f"NSE_FO_contract_DDMMYYYY.csv.gz; requested from "
            f"{MASTER_ARCHIVE_FROM} (5-Feb-2024 present; 2-Feb-2024, 1-Feb-2024, 15-Jan-2024, "
            "3-Jan-2024, 2-Jan-2024, 1-Dec-2023, 1-Jun-2023, 1-Jun-2022, 1-Jul-2019 sampled 404; "
            "weekends 404)",
            "session_udiff": f"BhavCopy_NSE_FO_0_0_0_YYYYMMDD_F_0000.csv.zip from "
            f"{SESSION_UDIFF_FROM} (29-Dec-2023, 1-Dec-2023, 1-Nov-2023, 1-Sep-2023, "
            "3-Jul-2023, 1-Jun-2023 and older samples 404)",
            "session_legacy": "foDDMONYYYYbhav.csv.zip; present for 28-Jan-2010, 25-Jun-2015, "
            "29-Feb-2024, 1-Mar-2024, 5-Jul-2024; 8-Jul-2024 404",
        },
        "cases": cases,
        "whole_file_consistency": consistency,
        "circulars": circulars(),
        "current_view": current_view(lake, "2026-10-16"),
        "differences": [],
        "unaudited": [
            "Every session other than those listed; no completeness audit of 2024-02-05 to today.",
            "Contract masters before 2024-02-05 (none found) and the exact first archive date.",
            "Legacy F&O files before 2010 and their instrument codes.",
            "Stock lot revisions (per-stock annexures), most stock corporate-action adjustments, "
            "weekly option cycles, FINNIFTY/MIDCPNIFTY/NIFTYNXT50 expiry-day rules.",
            "Expiry-day cutoffs under the closing auction from 3-Aug-2026, final settlement dates "
            "and physical-delivery schedules (NSE Clearing).",
        ],
    }
    for name, case in cases.items():
        rows = case if isinstance(case, list) else []
        for row in rows:
            if row.get("expiry_rule_status") == "differs_from_reviewed_rule":
                document["differences"].append({"case": name, "contract": row["contract_key"]})
            if row.get("lot_status", "").startswith("conflict"):
                document["differences"].append({"case": name, "lot": row})
    for check in consistency:
        if check["lot_differences"] or check["token_differences"]:
            document["differences"].append({"whole_file": check["session"]})
    for circular in document["circulars"]:
        if not circular["matches"]:
            document["differences"].append({"circular_hash": circular["ref"]})
    with open(output, "w") as handle:
        json.dump(document, handle, indent=2, default=jsonable)
        handle.write("\n")
    print(f"wrote {output}: {len(document['differences'])} difference(s)")


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else None)
