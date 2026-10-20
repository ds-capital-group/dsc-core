"""Reconcile a small real sample of NSE F&O daily prices against NSE's own files.

Talks to NSE; run it by hand:

    uv run python examples/nse_fo_prices_reconciliation.py docs/evidence/dsc-33-fo-prices-sample.json [lake-folder]

1. Same session, two formats: NSE published both the legacy `fo...bhav.csv.zip` and the UDiFF
   `BhavCopy_NSE_FO_...` file from 1-Jan-2024 to 5-Jul-2024. Both files of two sessions are
   parsed directly with `parse_session_file` (not a lake query) and every contract's prices,
   settlement, volume, turnover and open interest are compared. This is what fixes the units in
   `FO_UNITS`: the same publisher, different products and bytes, so agreement is consistency.
2. Availability: a few sessions in June of every year from 2015, through `fo_price_coverage`,
   listing every file that is missing or unresolved.
3. Cases through `get_fo_prices`: an index future traded into its expiry session (with terms),
   a call/put pair on their expiry session, a 2015 legacy expiry session, the April 2024 NIFTY
   lot change and the October 2024 RELIANCE bonus adjustment.
4. Reproducibility: a restarted lake reads the same bars offline, and a pin reads them back.

Every difference is listed, not hidden. This is a sample, not a completeness check.
"""

from __future__ import annotations

import json
import logging
import sys
import tempfile
from datetime import UTC, date, datetime

import pandas as pd

from dsc_datalake import DataLake
from dsc_datalake.datasets.nse_fo_prices import FO_UNITS
from dsc_datalake.sources.nse_fo_contracts import parse_session_file
from dsc_datalake.sources.nse_fo_evidence import FO_EVIDENCE_VERSION
from dsc_datalake.sources.nse_http import NseHttp

http = NseHttp(seconds_between_calls=1.5)
LEGACY = "https://nsearchives.nseindia.com/content/historical/DERIVATIVES/{y}/{m}/fo{d:%d}{m}{y}bhav.csv.zip"
UDIFF = (
    "https://nsearchives.nseindia.com/content/fo/BhavCopy_NSE_FO_0_0_0_{d:%Y%m%d}_F_0000.csv.zip"
)
COMPARED = ["open", "high", "low", "close", "settlement_price", "volume", "open_interest"]
COMPARED += ["change_in_oi"]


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


def both_formats(day: date) -> dict:
    """Parse the legacy and UDiFF files of one session and compare them contract by contract."""
    month = day.strftime("%b").upper()
    urls = {
        "legacy": LEGACY.format(y=day.year, m=month, d=day),
        "udiff": UDIFF.format(d=day),
    }
    frames = {}
    for file_format, url in urls.items():
        raw = http.get(url, accept="application/zip", what=f"{file_format} {day}")
        frames[file_format] = parse_session_file(raw, day=day, file_format=file_format, url=url)[0]
    joined = frames["legacy"].merge(
        frames["udiff"], on="contract_id", how="outer", suffixes=("_l", "_u"), indicator=True
    )
    both = joined[joined["_merge"] == "both"]
    equal = {c: float((both[f"{c}_l"] == both[f"{c}_u"]).mean()) for c in COMPARED}
    traded = both[both["volume_u"] > 0]
    ratio = traded["turnover_u"] / traded["turnover_l"]
    lot = both["lot_size_u"].astype(float)
    divisible = ((both["open_interest_u"] % lot) == 0).mean()
    expiring = both[both["expiry_date_u"] == pd.Timestamp(day)]
    options = expiring[expiring["instrument_u"].isin(["OPTIDX", "OPTSTK"])]
    return {
        "session": day.isoformat(),
        "urls": urls,
        "sha256": {f: frames[f]["evidence_sha256"].iloc[0] for f in frames},
        "rows": {f: len(frames[f]) for f in frames},
        "contracts_in_both": len(both),
        "only_legacy": int((joined["_merge"] == "left_only").sum()),
        "only_udiff": int((joined["_merge"] == "right_only").sum()),
        "share_equal": equal,
        "turnover_udiff_over_legacy_median": float(ratio.median()),
        "turnover_ratio_within_0_1pct_of_100000": float(((ratio / 1e5 - 1).abs() < 1e-3).mean()),
        "open_interest_multiple_of_session_lot": float(divisible),
        "untraded_share": float((both["volume_u"] == 0).mean()),
        "untraded_close_equals_prev_close": float(
            (
                both.loc[both["volume_u"] == 0, "close_u"]
                == both.loc[both["volume_u"] == 0, "prev_close_u"]
            ).mean()
        ),
        "expiring_options": len(options),
        "expiring_option_settlement_equals_underlying": float(
            (options["settlement_price_u"] == options["underlying_price_u"]).mean()
        )
        if len(options)
        else None,
    }


BAR_FIELDS = [
    "session_date",
    "contract_key",
    "open",
    "high",
    "low",
    "close",
    "settlement_price",
    "underlying_settlement_price",
    "contracts_traded",
    "turnover_inr",
    "open_interest_raw",
    "oi_raw_unit",
    "open_interest_contracts",
    "session_lot",
    "bar_status",
    "quality_flags",
    "expiry_session",
    "file_format",
    "evidence_url",
    "evidence_sha256",
]
SPEC_FIELDS = ["units_per_contract", "lot_status", "lot_evidence", "settlement_method"]
SPEC_FIELDS += ["last_trading_date", "spec_status"]


def bars_case(lake: DataLake, *args, with_specs=False, **options) -> list[dict]:
    bars = lake.get_fo_prices(*args, with_specs=with_specs, **options)
    return records(bars, BAR_FIELDS + (SPEC_FIELDS if with_specs else []))


def availability(lake: DataLake, years) -> list[dict]:
    """A few June sessions per year: file outcomes and any gap, never raising."""
    out = []
    for year in years:
        coverage = lake.fo_price_coverage("NIFTY", f"{year}-06-10", f"{year}-06-12")
        sessions = coverage.sessions
        days = sessions["date"].dt.strftime("%Y-%m-%d")
        weekday = sessions["date"].dt.weekday < 5
        out.append(
            {
                "range": [f"{year}-06-10", f"{year}-06-12"],
                "file_status": dict(zip(days, sessions["file_status"], strict=True)),
                "file_format": sorted(set(sessions["file_format"].dropna())),
                "failed_days": coverage.summary["failed_days"],
                # Weekends before the reviewed calendar window are unknown and not probed.
                "unresolved_weekdays": sorted(
                    days[weekday & (sessions["file_status"] != "valid")]
                    .loc[sessions["file_status"] != "closed"]
                    .tolist()
                ),
                "market_files_complete": coverage.summary["market_files_complete"],
                "nifty_contracts": int((coverage.contracts["contract_status"] == "observed").sum()),
                "contract_gaps": len(coverage.gaps),
            }
        )
    return out


def zero_option_settlements(lake: DataLake, sessions) -> list[dict]:
    """Options before expiry with a zero settlement: traded or not, and at what premiums."""
    out = []
    for session in sessions:
        bars = lake.get_fo_prices(None, session, session, instrument=["OPTIDX", "OPTSTK"])
        zero = bars[bars["quality_flags"].str.contains("zero_settlement")]
        traded = zero[zero["bar_status"] == "traded"]
        out.append(
            {
                "session": session,
                "options": len(bars),
                "zero_settlement_before_expiry": len(zero),
                "of_which_traded": len(traded),
                "traded_close_max": jsonable(traded["close"].max()) if len(traded) else None,
                "examples": records(
                    traded.head(3),
                    ["contract_key", "close", "underlying_price", "settlement_price"],
                ),
            }
        )
    return out


def main(output: str, root: str | None) -> None:
    logging.basicConfig(level=logging.WARNING)
    folder = root or tempfile.mkdtemp(prefix="dsc33-")
    lake = DataLake(root=folder)
    started = datetime.now(UTC)

    formats = [both_formats(date(2024, 2, 28)), both_formats(date(2024, 2, 29))]
    nifty_oct = "NSE:FO:IDX:NIFTY:FUT:2024-10-31"
    oct_options = lake.find_fo_contracts("NIFTY", "2024-10-31", expiry="2024-10-31")
    pair = oct_options[oct_options["strike_paise"] == 2_450_000]
    cases = {
        "index_future_into_expiry_2024_10": bars_case(
            lake, "NIFTY", "2024-10-25", "2024-10-31", contracts=[nifty_oct], with_specs=True
        ),
        "call_put_pair_on_expiry_2024_10_31": bars_case(
            lake, "NIFTY", "2024-10-30", "2024-10-31", contracts=pair
        ),
        "legacy_expiry_session_2015_06_25": bars_case(
            lake, "NIFTY", "2015-06-25", "2015-06-25", expiry="2015-06-25", strike=8000
        ),
        "nifty_lot_change_april_2024": bars_case(
            lake,
            "NIFTY",
            "2024-04-25",
            "2024-04-26",
            contracts=["NSE:FO:IDX:NIFTY:FUT:2024-05-30"],
            with_specs=True,
        ),
        "reliance_bonus_future_october_2024": bars_case(
            lake,
            "RELIANCE",
            "2024-10-25",
            "2024-10-28",
            contracts=["NSE:FO:STK:RELIANCE:FUT:2024-11-28"],
            with_specs=True,
        ),
    }
    bonus = lake.fo_price_coverage("RELIANCE", "2024-10-25", "2024-10-28", instrument="OPTSTK")
    observed = bonus.contracts[bonus.contracts["contract_status"] == "observed"]
    cases["reliance_bonus_option_contracts"] = {
        "last_observed_2024_10_25": int((observed["last_observed"] == "2024-10-25").sum()),
        "first_observed_2024_10_28": int((observed["first_observed"] == "2024-10-28").sum()),
        "note": "Adjusted strikes are new contracts (new contract_id); no series is stitched.",
    }

    restarted = DataLake(root=folder)
    before = lake.get_fo_prices("NIFTY", "2024-10-25", "2024-10-31", contracts=[nifty_oct])
    offline = restarted.get_fo_prices(
        "NIFTY", "2024-10-25", "2024-10-31", contracts=[nifty_oct], cache="offline"
    )
    pin = lake.snapshot_fo_contracts("2024-10-25", "2024-10-31")
    pinned = restarted.get_fo_prices(
        "NIFTY", "2024-10-25", "2024-10-31", contracts=[nifty_oct], snapshot_id=pin
    )
    reproduction = {
        "restart_offline_equal": bool(before.equals(offline)),
        "pinned_equal": bool(before.equals(pinned)),
        "pin": pin,
    }

    years = list(range(2015, datetime.now(UTC).year + 1))
    audit = availability(lake, years)
    cases["zero_option_settlements_before_expiry"] = zero_option_settlements(
        lake, ["2015-06-10", "2019-06-10", "2024-06-11", "2026-06-11"]
    )
    document = {
        "issue": "DSC-33",
        "generated_at": started.isoformat(),
        "evidence_kind": "real NSE F&O bhavcopies downloaded at generated_at",
        "evidence_version": FO_EVIDENCE_VERSION,
        "fo_units": FO_UNITS,
        "independence": {
            "legacy_vs_udiff": "same publisher and session, different products and bytes",
        },
        "same_session_two_formats": formats,
        "cases": cases,
        "reproduction": reproduction,
        "availability_june_sample": audit,
        "probe_findings": [
            "Untraded contracts are listed: zero OPEN/HIGH/LOW and the previous close carried "
            "forward in CLOSE (and often LastPric).",
            "Expiring options: settlement field = the underlying's settlement price in 2024 "
            "files, 0 in the 2015 legacy file, never the option premium.",
            "Before expiry, options of every sampled year carry settlement 0 when deep out of "
            "the money, untraded or traded at 0.05-2.00: NSE's theoretical value, kept as 0.",
            "Open interest is in underlying units in both formats; a few long-dated NIFTY "
            "options kept open interest in the old lot of 25 after the lot became 50.",
            "Option turnover is notional ((strike + premium) x quantity) in both formats.",
            "fo29DEC2023bhav.csv.zip exists; only the UDiFF URL for 29-Dec-2023 is 404.",
        ],
        "differences": [],
        "unaudited": [
            "Every session other than those listed; no completeness audit of 2015 to today.",
            "Legacy files before 2015, and the 2010-2014 unit conventions.",
            "Final settlement prices other than the expiry-session settlement field; NSE "
            "Clearing's final settlement files are not ingested.",
            "Rights to redistribute or use NSE bhavcopy data commercially.",
        ],
    }
    for check in formats:
        for field, share in check["share_equal"].items():
            if share != 1.0:
                document["differences"].append({"format_mismatch": check["session"], field: share})
    for row in audit:
        if row["failed_days"] or row["unresolved_weekdays"]:
            document["differences"].append({"availability": row["range"], **row["file_status"]})
    if not (reproduction["restart_offline_equal"] and reproduction["pinned_equal"]):
        document["differences"].append({"reproduction": reproduction})
    with open(output, "w") as handle:
        json.dump(document, handle, indent=2, default=jsonable)
        handle.write("\n")
    print(f"wrote {output}: {len(document['differences'])} difference(s)")


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else None)
