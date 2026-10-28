"""Reconcile a small real sample of canonical NSE equity bars against other published records.

Talks to NSE and Yahoo Finance; run it by hand:

    uv run python examples/nse_equity_prices_reconciliation.py docs/evidence/dsc-31-nse-equity-prices-sample.json [lake-folder]

It queries the sampled sessions through `DataLake.get_nse_equity_prices` (which downloads the
official CM bhavcopy once per session) and compares the bars with:

1. NSE's separately published security-wise report `sec_bhavdata_full_DDMMYYYY.csv` (same
   publisher, different product and bytes; turnover there is in lakhs).
2. Yahoo Finance daily bars, with Yahoo's split adjustment undone using Yahoo's own split
   history (a different provider; its corporate-action handling is its own).
3. For 5-Jul-2024 only: the UDiFF file NSE also published for the last legacy session, a
   format-consistency check (same publisher, not independent).

It also records the rename, delisting and corporate-action cases, the coverage report and the
exact URLs and SHA-256 hashes, and lists every difference instead of hiding it.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import logging
import math
import sys
import tempfile
from datetime import UTC, date, datetime, timedelta

import pandas as pd

from dsc_datalake import DataLake, raw_prices_for_adjustment
from dsc_datalake.sources.nse_bhavcopy import UDIFF_FROM, parse_bhavcopy
from dsc_datalake.sources.nse_http import NseHttp

LIQUID = ["RELIANCE", "TCS", "INFY", "HDFCBANK"]
TRANSITION = ("2024-07-03", "2024-07-09")  # legacy up to 5-Jul, UDiFF from 8-Jul
BONUS = ("RELIANCE", "2024-10-24", "2024-10-29", "2024-10-28")  # Bonus 1:1, ex 28-Oct-2024
RENAME = ("INE758T01015", "ZOMATO", "ETERNAL", "2025-04-07", "2025-04-10")  # effective 9-Apr-2025
DELISTED = ("HDFC", "INE001A01036", "2023-07-10", "2023-07-14")  # merged into HDFCBANK
SYMBOL_CHANGES = "https://nsearchives.nseindia.com/content/equities/symbolchange.csv"
PRICE_TOLERANCE = 0.0005  # 0.05%, for Yahoo after undoing its split factors

http = NseHttp(seconds_between_calls=1.5)


def report_url(day: date) -> str:
    return f"https://nsearchives.nseindia.com/products/content/sec_bhavdata_full_{day:%d%m%Y}.csv"


def security_report(day: date) -> tuple[pd.DataFrame, dict]:
    raw = http.get(report_url(day), accept="text/csv", what=f"sec_bhavdata_full {day}")
    rows = [
        {k.strip(): (v or "").strip() for k, v in r.items()}
        for r in csv.DictReader(io.StringIO(raw.decode("utf-8-sig")))
    ]
    frame = pd.DataFrame(rows)
    lineage = {"url": report_url(day), "sha256": hashlib.sha256(raw).hexdigest()}
    return frame, lineage


def compare_report(bars: pd.DataFrame, report: pd.DataFrame) -> list[dict]:
    """Field-by-field differences between bars and NSE's security-wise report."""
    fields = {
        "open": "OPEN_PRICE",
        "high": "HIGH_PRICE",
        "low": "LOW_PRICE",
        "close": "CLOSE_PRICE",
        "last": "LAST_PRICE",
        "prev_close": "PREV_CLOSE",
        "volume": "TTL_TRD_QNTY",
        "trades": "NO_OF_TRADES",
    }
    differences = []
    for row in bars.itertuples():
        match = report[(report["SYMBOL"] == row.symbol) & (report["SERIES"] == row.series)]
        if len(match) != 1:
            differences.append({"symbol": row.symbol, "field": "row", "detail": "not in report"})
            continue
        other = match.iloc[0]
        for field, column in fields.items():
            ours, theirs = getattr(row, field), other[column]
            theirs = float(theirs) if theirs not in ("", "-") else math.nan
            if pd.isna(ours) and (math.isnan(theirs) or theirs == 0):
                continue
            if pd.isna(ours) or abs(float(ours) - theirs) > 1e-6:
                differences.append(
                    {"symbol": row.symbol, "field": field, "bars": ours, "report": theirs}
                )
        lakhs = float(other["TURNOVER_LACS"]) * 1e5
        if abs(row.turnover - lakhs) > 0.005e5 + 1e-6:  # the report rounds to 0.01 lakh
            differences.append(
                {"symbol": row.symbol, "field": "turnover", "bars": row.turnover, "report": lakhs}
            )
    return differences


def yahoo_check(bars: pd.DataFrame, symbol: str) -> dict:
    """Undo Yahoo's split adjustment with Yahoo's split history; compare close and volume."""
    import yfinance as yf

    ticker = yf.Ticker(f"{symbol}.NS")
    first, last = bars["date"].min(), bars["date"].max()
    history = ticker.history(
        start=first.date(), end=(last + timedelta(days=1)).date(), auto_adjust=False
    )
    splits = ticker.splits
    history.index = history.index.tz_localize(None).normalize()
    splits.index = splits.index.tz_localize(None).normalize()
    rows, worst = [], 0.0
    for row in bars.itertuples():
        if row.date not in history.index:
            rows.append({"date": str(row.date.date()), "yahoo": "missing"})
            continue
        factor = float(splits[splits.index > row.date].prod()) if len(splits) else 1.0
        close = float(history.loc[row.date, "Close"]) * factor
        volume = float(history.loc[row.date, "Volume"]) / factor
        gap = abs(close / row.close - 1)
        worst = max(worst, gap)
        rows.append(
            {
                "date": str(row.date.date()),
                "nse_close": row.close,
                "yahoo_close_unadjusted": round(close, 4),
                "relative_gap": round(gap, 6),
                "nse_volume": int(row.volume),
                "yahoo_volume_unadjusted": round(volume),
            }
        )
    return {
        "symbol": symbol,
        "split_factor_basis": "Yahoo splits after each date (bonus issues appear as splits)",
        "max_close_relative_gap": round(worst, 6),
        "within_tolerance": worst <= PRICE_TOLERANCE,
        "rows": rows,
    }


FORMAT_AUDIT = [
    "2005-01-03",
    "2008-06-02",
    "2010-06-01",
    "2011-06-21",  # last legacy file without ISIN/TOTALTRADES
    "2011-06-22",  # first legacy file with them
    "2012-06-01",
    "2015-01-01",
    "2018-03-01",
    "2020-03-02",
    "2024-07-05",
    "2024-07-08",
    "2026-10-16",
]


def format_audit(lake: DataLake) -> list[dict]:
    """Per stored file: columns present, units, zero/blank values and impossible rows."""
    results = []
    for day in FORMAT_AUDIT:
        frame = lake.get_bhavcopy(day)
        priced = frame[(frame["volume"] > 0) & (frame["low"] > 0) & (frame["series"] == "EQ")]
        ratio = priced["turnover"] / priced["volume"] / ((priced["high"] + priced["low"]) / 2)
        positive = (frame[["open", "high", "low", "close"]] > 0).all(axis=1)
        outside = frame[
            positive
            & (
                (frame[["open", "close"]].max(axis=1) > frame["high"] * (1 + 1e-6))
                | (frame[["open", "close"]].min(axis=1) < frame["low"] * (1 - 1e-6))
            )
        ]
        results.append(
            {
                "session": day,
                "file_format": frame["file_format"].iloc[0],
                "url": frame["evidence_url"].iloc[0],
                "sha256": frame["evidence_sha256"].iloc[0],
                "rows": len(frame),
                "isin_reported_rows": int(frame["isin"].notna().sum()),
                "trades_reported_rows": int(frame["trades"].notna().sum()),
                "zero_volume_rows": int((frame["volume"] == 0).sum()),
                "zero_values": {
                    c: int((frame[c] == 0).sum())
                    for c in ["open", "high", "low", "close", "last", "prev_close"]
                },
                "blank_values": {
                    c: int(frame[c].isna().sum())
                    for c in ["open", "high", "low", "close", "last", "prev_close"]
                },
                "high_below_low_rows": int((frame["high"] < frame["low"]).sum()),
                "open_or_close_outside_high_low": [
                    {"symbol": r.symbol, "series": r.series} for r in outside.itertuples()
                ],
                "eq_turnover_over_volume_times_mid_p5_p50_p95": [
                    round(float(ratio.quantile(q)), 4) for q in (0.05, 0.5, 0.95)
                ],
            }
        )
    return results


def session_lineage(coverage) -> list[dict]:
    sessions = coverage.sessions
    return [
        {
            "date": str(row.date.date()),
            "calendar_status": row.calendar_status,
            "file_status": row.file_status,
            "file_format": None if pd.isna(row.file_format) else row.file_format,
            "url": None if pd.isna(row.evidence_url) else row.evidence_url,
            "sha256": None if pd.isna(row.evidence_sha256) else row.evidence_sha256,
            "rows_in_file": None if pd.isna(row.rows_in_file) else int(row.rows_in_file),
        }
        for row in sessions.itertuples()
    ]


def jsonable(value):
    if isinstance(value, pd.Timestamp | datetime | date):
        return None if pd.isna(value) else str(value.date() if hasattr(value, "date") else value)
    if isinstance(value, float) and math.isnan(value):
        return None
    if hasattr(value, "item"):
        return value.item()
    return value


def summary_records(coverage) -> list[dict]:
    return [{k: jsonable(v) for k, v in row.items()} for row in coverage.summary.to_dict("records")]


def main(output: str, root: str | None = None) -> None:
    logging.basicConfig(level=logging.WARNING)
    lake = DataLake(root=root or tempfile.mkdtemp(prefix="dsc31-"))
    sample: dict = {
        "generated_at": datetime.now(UTC).isoformat(),
        "evidence_kind": "real NSE and Yahoo records downloaded at generated_at",
        "independence": {
            "sec_bhavdata_full": "NSE, separately published report: same publisher, different bytes",
            "yahoo": "different provider; split-adjusted, undone with Yahoo's own split history",
            "udiff_2024_07_05": "same publisher and session, other format: consistency only",
        },
        "cases": {},
        "differences": [],
        "failures": [],
    }

    # 1. Liquid equities across the legacy/UDiFF transition.
    start, end = TRANSITION
    bars = lake.get_nse_equity_prices(LIQUID, start, end)
    coverage = lake.nse_equity_coverage(LIQUID, start, end, cache="offline")
    case = {
        "queries": LIQUID,
        "range": [start, end],
        "sessions": session_lineage(coverage),
        "summary": summary_records(coverage),
        "bars": len(bars),
        "report_checks": [],
        "yahoo_checks": [],
    }
    for day in sorted(set(bars["date"])):
        report, lineage = security_report(day.date())
        differences = compare_report(bars[bars["date"] == day], report)
        case["report_checks"].append(
            {"date": str(day.date()), **lineage, "rows_compared": int((bars["date"] == day).sum())}
            | {"differences": differences}
        )
        sample["differences"] += [
            {"case": "transition", "date": str(day.date()), **d} for d in differences
        ]
    for symbol in LIQUID:
        try:
            case["yahoo_checks"].append(yahoo_check(bars[bars["query"] == symbol], symbol))
        except Exception as error:  # live provider; record and continue
            sample["failures"].append({"case": "yahoo", "symbol": symbol, "error": repr(error)})
    # The one session NSE published in both formats.
    both = date(2024, 7, 5)
    stamp = both.strftime("%Y%m%d")
    udiff_url = (
        f"https://nsearchives.nseindia.com/content/cm/BhavCopy_NSE_CM_0_0_0_{stamp}_F_0000.csv.zip"
    )
    udiff = parse_bhavcopy(
        http.get(udiff_url, accept="application/zip", what="UDiFF 2024-07-05"),
        day=both,
        file_format="udiff",
        url=udiff_url,
    )
    legacy = lake.get_bhavcopy(both).drop(columns=["fetched_at"])
    joined = legacy.merge(udiff, on=["symbol", "series"], suffixes=("_legacy", "_udiff"))
    format_diffs = []
    for field in [
        "open",
        "high",
        "low",
        "close",
        "last",
        "prev_close",
        "volume",
        "turnover",
        "trades",
        "isin",
    ]:
        a, b = joined[f"{field}_legacy"], joined[f"{field}_udiff"]
        differ = ~((a == b) | (a.isna() & b.isna()))
        for row in joined[differ].itertuples():
            format_diffs.append(
                {
                    "symbol": row.symbol,
                    "series": row.series,
                    "field": field,
                    "legacy": jsonable(getattr(row, f"{field}_legacy")),
                    "udiff": jsonable(getattr(row, f"{field}_udiff")),
                }
            )
    case["format_consistency_2024_07_05"] = {
        "legacy_rows": len(legacy),
        "udiff_rows": len(udiff),
        "matched_rows": len(joined),
        "udiff_url": udiff_url,
        "udiff_sha256": udiff["evidence_sha256"].iloc[0],
        "differences": format_diffs,
        "udiff_from_used_by_lake": UDIFF_FROM.isoformat(),
    }
    sample["cases"]["liquid_equities_transition"] = case

    # 2. A corporate-action date: raw prices stay raw; factors come from the ledger.
    symbol, first, last, ex = BONUS
    bars = lake.get_nse_equity_prices(symbol, first, last)
    around = bars.set_index("date")
    case = {
        "symbol": symbol,
        "ex_date": ex,
        "raw_close_before": jsonable(
            around.loc[: pd.Timestamp(ex) - timedelta(days=1), "close"].iloc[-1]
        ),
        "raw_prev_close_on_ex_date": jsonable(around.loc[ex, "prev_close"]),
        "raw_close_on_ex_date": jsonable(around.loc[ex, "close"]),
        "quality_flags_on_ex_date": around.loc[ex, "quality_flags"],
        "sessions": session_lineage(lake.nse_equity_coverage(symbol, first, last, cache="offline")),
    }
    try:
        adjusted = lake.get_adjusted_prices(
            symbol,
            first,
            last,
            prices=raw_prices_for_adjustment(bars),
            price_basis="raw",
            convention="split_adjusted",
            on_unverified_coverage="flag",
        )
        case["split_adjusted_close"] = {
            str(r.date.date()): round(r.adj_close, 4) for r in adjusted.itertuples()
        }
    except Exception as error:
        sample["failures"].append({"case": "bonus_adjustment", "error": repr(error)})
    report, lineage = security_report(date.fromisoformat(ex))
    case["report_check"] = {
        **lineage,
        "differences": compare_report(bars[bars["date"] == ex], report),
    }
    try:
        case["yahoo_check"] = yahoo_check(bars, symbol)
    except Exception as error:
        sample["failures"].append({"case": "bonus_yahoo", "error": repr(error)})
    sample["cases"]["corporate_action_date"] = case

    # 3. A rename with an unchanged ISIN.
    isin, old, new, first, last = RENAME
    changes = http.get(SYMBOL_CHANGES, accept="text/csv", what="symbol changes")
    evidence = [
        line for line in changes.decode("utf-8", "replace").splitlines() if f",{old},{new}," in line
    ]
    by_isin = lake.get_nse_equity_prices(isin, first, last, by="isin")
    by_old = lake.get_nse_equity_prices(old, first, last)
    by_new = lake.get_nse_equity_prices(new, first, last)
    sample["cases"]["rename"] = {
        "isin": isin,
        "symbol_change_record": evidence,
        "symbol_change_file": {
            "url": SYMBOL_CHANGES,
            "sha256": hashlib.sha256(changes).hexdigest(),
        },
        "by_isin": [
            {"date": str(r.date.date()), "symbol": r.symbol, "close": r.close}
            for r in by_isin.itertuples()
        ],
        "by_old_symbol_dates": [str(d.date()) for d in by_old["date"]],
        "by_new_symbol_dates": [str(d.date()) for d in by_new["date"]],
        "sessions": session_lineage(
            lake.nse_equity_coverage(isin, first, last, by="isin", cache="offline")
        ),
    }

    # 4. A delisted (merged) security: present, then absent from valid files.
    symbol, isin, first, last = DELISTED
    coverage = lake.nse_equity_coverage([symbol, "HDFCBANK"], first, last)
    sample["cases"]["delisted_absent"] = {
        "symbol": symbol,
        "isin": isin,
        "summary": summary_records(coverage),
        "instrument_days": [
            {
                "query": r.query,
                "date": str(r.date.date()),
                "file_status": r.file_status,
                "instrument_status": r.instrument_status,
                "isins": r.isins,
            }
            for r in coverage.instruments.itertuples()
        ],
        "sessions": session_lineage(coverage),
        "note": "last_observed_date is the last sampled session with a bar, not a delisting date.",
    }

    # 5. Reproducibility: pin, then read back offline from the pin.
    pin = lake.snapshot_nse_equity_prices(*TRANSITION)
    again = lake.get_nse_equity_prices(LIQUID, *TRANSITION, snapshot_id=pin)
    current = lake.get_nse_equity_prices(LIQUID, *TRANSITION, cache="offline")
    sample["cases"]["pinned_read"] = {
        "pin_components": lake.snapshot_info(pin)["components"],
        "pinned_equals_current": bool(again.equals(current)),
    }

    # 6. File-format audit across years: which columns exist, units, sentinels.
    sample["format_audit"] = format_audit(lake)

    queried = sorted(
        {
            s["date"]
            for case in sample["cases"].values()
            for s in case.get("sessions", [])
            if s["file_status"] == "valid"
        }
    )
    sample["sampled_query_sessions"] = queried
    sample["limitations"] = [
        f"A small sample: {len(queried)} query sessions between {queried[0]} and {queried[-1]} "
        f"for 6 securities, plus {len(FORMAT_AUDIT)} audited files 2005-2026; not a "
        "completeness audit of 2015-present.",
        "sec_bhavdata_full is published by NSE too; it is a different product, not an "
        "independent provider. Yahoo is independent but adjusts for splits/bonuses itself.",
        "NSE publication times are not recorded; available_at is the lake's commit time.",
        "Absence from a valid file does not distinguish no trade, suspension or delisting.",
    ]
    with open(output, "w") as handle:
        json.dump(sample, handle, indent=1, default=jsonable)
        handle.write("\n")
    print(
        f"wrote {output}: {len(sample['differences'])} differences, {len(sample['failures'])} failures"
    )


if __name__ == "__main__":
    main(*sys.argv[1:])
