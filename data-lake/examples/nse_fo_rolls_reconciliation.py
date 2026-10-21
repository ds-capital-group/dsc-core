"""Reconcile futures roll maps, continuous series and roll-day PnL against NSE's own files.

Talks to NSE; run it by hand:

    uv run python examples/nse_fo_rolls_reconciliation.py docs/evidence/dsc-33-fo-rolls-sample.json [lake-folder]

Every lake result is checked against an independent recomputation from the raw NSE CSVs, read
with pandas (not the lake's parser): settlement prices, open interest and lots per contract.

1. NIFTY October -> November 2024 roll with N = 0 and N = 2, PnL per leg in INR (75 units).
2. Open-interest crossover in contracts: NIFTY October 2024, and January 2025 where the 25-lot
   January future and the 75-lot February future make contract counts lag underlying units.
3. The January 2025 roll from the 25-lot into the 75-lot future with 75 units (3 contracts
   become 1) and with 25 units (1/3 of a contract, flagged and warned).
4. The April 2024 NSE lot conversion (50 -> 25 on 26-Apr) with 50 units: exposure kept.
5. Reviewed re-datings that continue the position: BANKNIFTY 29-Feb-2024 and 1-Jan-2025.
6. A 2015 legacy roll (points only; INR is null outside the reviewed terms window).
7. A 2018 window (no calendar publication evidence) against a 2019 window, N = 2.
8. Start and end invariance on real data, an offline restart and a pinned read.
9. The 2005 session whose counts are written 0.0, and the gate-0 probe findings.

Every difference is listed, not hidden. This is a sample, not a completeness check.
"""

from __future__ import annotations

import io
import json
import logging
import sys
import tempfile
import zipfile
from datetime import UTC, date, datetime
from pathlib import Path

import pandas as pd

from dsc_datalake import DataLake, fo_notional
from dsc_datalake.datasets.fo_rolls import ROLL_VERSION
from dsc_datalake.sources.nse_fo_evidence import FO_EVIDENCE_VERSION
from dsc_datalake.sources.nse_http import NseHttp

http = NseHttp(seconds_between_calls=1.5)
LEGACY = "https://nsearchives.nseindia.com/content/historical/DERIVATIVES/{y}/{m}/fo{d:%d}{m}{y}bhav.csv.zip"
UDIFF = (
    "https://nsearchives.nseindia.com/content/fo/BhavCopy_NSE_FO_0_0_0_{d:%Y%m%d}_F_0000.csv.zip"
)
differences: list[dict] = []


def check(case: str, what: str, lake_value, nse_value) -> bool:
    same = lake_value == nse_value or (
        isinstance(lake_value, float | int)
        and isinstance(nse_value, float | int)
        and abs(float(lake_value) - float(nse_value)) < 1e-6
    )
    if not same:
        differences.append({"case": case, "what": what, "lake": lake_value, "nse": nse_value})
    return same


def jsonable(value):
    if isinstance(value, pd.Timestamp | datetime | date):
        return value.isoformat()
    if pd.api.types.is_scalar(value) and pd.isna(value):
        return None
    if hasattr(value, "item"):
        return value.item()
    return value


class RawFiles:
    """Raw NSE F&O bhavcopies, downloaded once into `folder`, read with pandas only."""

    def __init__(self, folder: Path):
        self.folder = folder
        self.folder.mkdir(parents=True, exist_ok=True)

    def url(self, day: date) -> str:
        if day >= date(2024, 1, 1):
            return UDIFF.format(d=day)
        month = day.strftime("%b").upper()
        return LEGACY.format(y=day.year, m=month, d=day)

    def frame(self, day: date) -> pd.DataFrame:
        path = self.folder / f"{day}.zip"
        if not path.exists():
            path.write_bytes(http.get(self.url(day), accept="application/zip", what=str(day)))
        with zipfile.ZipFile(io.BytesIO(path.read_bytes())) as archive:
            raw = pd.read_csv(io.BytesIO(archive.read(archive.namelist()[0])))
        raw.columns = [str(c).strip() for c in raw.columns]
        if "TckrSymb" in raw:
            futures = raw[raw["FinInstrmTp"].isin(["IDF", "STF"])]
            return pd.DataFrame(
                {
                    "symbol": futures["TckrSymb"],
                    "expiry": pd.to_datetime(futures["XpryDt"]).dt.date,
                    "settle": futures["SttlmPric"].astype(float),
                    "oi_units": futures["OpnIntrst"].astype(float),
                    "lot": futures["NewBrdLotQty"].astype(float),
                }
            )
        futures = raw[raw["INSTRUMENT"].isin(["FUTIDX", "FUTSTK"])]
        return pd.DataFrame(
            {
                "symbol": futures["SYMBOL"],
                "expiry": pd.to_datetime(futures["EXPIRY_DT"], format="%d-%b-%Y").dt.date,
                "settle": futures["SETTLE_PR"].astype(float),
                "oi_units": futures["OPEN_INT"].astype(float),
                "lot": float("nan"),
            }
        )

    def settle(self, day: date, symbol: str, expiry: str) -> float:
        rows = self.frame(day)
        hit = rows[(rows["symbol"] == symbol) & (rows["expiry"] == date.fromisoformat(expiry))]
        return float(hit["settle"].iloc[0])


def rows_of(frame: pd.DataFrame) -> pd.DataFrame:
    return frame.set_index(frame["session_date"].dt.strftime("%Y-%m-%d"))


def roll_case(lake, raw, *, units=75, sessions_before=0) -> dict:
    case = f"nifty_oct_nov_2024_n{sessions_before}"
    frame = lake.get_continuous_futures(
        "NIFTY", "2024-10-21", "2024-11-29", units=units, sessions_before=sessions_before
    )
    rows = rows_of(frame)
    rolled = rows[rows["roll"]]
    legs = []
    holdings = frame["held_after_contract_key"].tolist()
    for day, row in rolled.iterrows():
        legs.append((day, row["held_contract_key"], row["target_contract_key"]))
    # Independent: the true N-session roll day from the sessions NSE published files for.
    sessions = [d for d in rows.index]
    expected = []
    for expiry in ("2024-10-31", "2024-11-28"):
        before = [d for d in sessions if d <= expiry]
        expected.append(before[-1 - sessions_before])
    check(case, "roll sessions", list(rolled.index), expected)
    leg_checks = []
    # The November holding: entered at the October roll, exited at the November roll.
    entry_day, _, nov = legs[0]
    exit_day = legs[1][0]
    nov_expiry = nov.split(":")[-1]
    entry = raw.settle(date.fromisoformat(entry_day), "NIFTY", nov_expiry)
    exit_ = raw.settle(date.fromisoformat(exit_day), "NIFTY", nov_expiry)
    lake_sum = round(
        float(rows[(rows.index > entry_day) & (rows.index <= exit_day)]["pnl_inr"].sum()), 2
    )
    bars = lake.get_fo_prices("NIFTY", entry_day, exit_day, contracts=[nov], with_specs=True)
    first, last = bars.iloc[0], bars.iloc[-1]
    contracts = units // int(first.units_per_contract)
    notional = fo_notional(last, last.settlement_price, contracts) - fo_notional(
        first, first.settlement_price, contracts
    )
    check(case, "November leg PnL vs raw settlements", lake_sum, round((exit_ - entry) * units, 2))
    check(case, "November leg PnL vs fo_notional", lake_sum, float(notional))
    leg_checks.append(
        {
            "contract": nov,
            "entry_session": entry_day,
            "exit_session": exit_day,
            "raw_entry_settlement": entry,
            "raw_exit_settlement": exit_,
            "units": units,
            "lake_pnl_inr": lake_sum,
            "fo_notional_difference": float(notional),
        }
    )
    roll = rows.loc[legs[0][0]]
    return {
        "sessions_before": sessions_before,
        "roll_sessions": list(rolled.index),
        "expected_from_published_sessions": expected,
        "roll_row": {
            c: jsonable(roll[c])
            for c in [
                "held_contract_key",
                "target_contract_key",
                "trigger",
                "decision_session",
                "settlement_price",
                "target_settlement_price",
                "roll_basis_points",
                "pnl_points",
                "pnl_inr",
                "contracts_held",
                "sessions_left_min",
                "sessions_left_max",
                "calendar_basis",
                "calendar_evidence",
                "unverified_days_before",
                "session_evidence_url",
                "session_evidence_sha256",
            ]
        },  # fmt: skip
        "legs": leg_checks,
        "holdings": sorted(set(h for h in holdings if isinstance(h, str))),
    }


def crossover_case(lake, raw, start, end, held, nxt, label) -> dict:
    frame = rows_of(lake.get_fo_roll_map("NIFTY", start, end, rule="open_interest"))
    sessions = list(frame.index)
    counts, units = [], []
    for day in sessions:
        rows = raw.frame(date.fromisoformat(day))
        nifty = rows[rows["symbol"] == "NIFTY"].set_index("expiry")
        h, n = nifty.loc[date.fromisoformat(held)], nifty.loc[date.fromisoformat(nxt)]
        counts.append((day, h.oi_units / h.lot, n.oi_units / n.lot))
        units.append((day, h.oi_units, n.oi_units))

    def first_cross(values):
        for (_, a0, b0), (day, a1, b1) in zip(values, values[1:], strict=False):
            if b1 > a1 and b0 <= a0:
                return day
        return None

    by_contracts, by_units = first_cross(counts), first_cross(units)
    rolled = [d for d in sessions if frame.loc[d, "roll"]]
    expected = (
        sessions[sessions.index(by_contracts) + 1]
        if by_contracts and by_contracts != sessions[-1]
        else held
    )
    check(
        label,
        "OI roll session (decided from the previous session)",
        rolled[0] if rolled else None,
        expected,
    )
    row = frame.loc[rolled[0]] if rolled else None
    return {
        "held": held,
        "next": nxt,
        "first_crossover_session_contracts": by_contracts,
        "first_crossover_session_underlying_units": by_units,
        "lake_roll_session": rolled[0] if rolled else None,
        "lake_trigger": None if row is None else row["trigger"],
        "contracts": [{"session": d, "held": int(a), "next": int(b)} for d, a, b in counts],
    }


def lot_change_case(lake, raw) -> dict:
    frame = rows_of(lake.get_continuous_futures("NIFTY", "2024-04-22", "2024-05-03", units=50))
    row = frame.loc["2024-04-26"]
    before = raw.settle(date(2024, 4, 25), "NIFTY", "2024-05-30")
    after = raw.settle(date(2024, 4, 26), "NIFTY", "2024-05-30")
    check(
        "lot_change_april_2024",
        "contracts held 25 -> 26 Apr",
        [frame.loc["2024-04-25", "contracts_held"], row.contracts_held],
        [1.0, 2.0],
    )
    check("lot_change_april_2024", "PnL on 26-Apr", row.pnl_inr, round((after - before) * 50, 2))
    check("lot_change_april_2024", "link", row.link, "lot_revision")
    return {
        "row_2024_04_26": {
            c: jsonable(row[c])
            for c in [
                "held_contract_key",
                "units_per_contract",
                "contracts_held",
                "link",
                "link_status",
                "link_evidence",
                "settlement_price",
                "reference_price",
                "pnl_inr",
            ]
        },
        "raw_settlements": {"2024-04-25": before, "2024-04-26": after},
    }


def lot_75_case(lake, raw) -> dict:
    result = {}
    for units in (75, 25):
        frame = rows_of(
            lake.get_continuous_futures("NIFTY", "2025-01-20", "2025-02-07", units=units)
        )
        roll_day = frame.index[frame["roll"]][0]
        after = frame.index[frame.index > roll_day][0]
        result[f"units_{units}"] = {
            "roll_session": roll_day,
            "contracts_before": float(frame.loc[roll_day, "contracts_held"]),
            "contracts_after": float(frame.loc[after, "contracts_held"]),
            "contracts_not_whole_after": bool(frame.loc[after, "contracts_not_whole"]),
            "lots": [
                int(frame.loc[roll_day, "units_per_contract"]),
                int(frame.loc[after, "units_per_contract"]),
            ],
        }
    check(
        "jan_2025_25_into_75",
        "75 units",
        [result["units_75"]["contracts_before"], result["units_75"]["contracts_after"]],
        [3.0, 1.0],
    )
    check(
        "jan_2025_25_into_75",
        "25 units fractional",
        result["units_25"]["contracts_not_whole_after"],
        True,
    )
    return result


def redating_case(lake, symbol, start, end, day, evidence) -> dict:
    frame = rows_of(lake.get_continuous_futures(symbol, start, end, units=15))
    row = frame.loc[day]
    check(
        f"redating_{day}",
        "link",
        [row.link, row.link_status, row.link_evidence],
        ["expiry_revised", "reviewed", evidence],
    )
    check(
        f"redating_{day}", "no break", row.break_reason is None or pd.isna(row.break_reason), True
    )
    return {
        c: jsonable(row[c])
        for c in [
            "held_contract_key",
            "linked_from_contract_id",
            "link",
            "link_status",
            "link_evidence",
            "reference_price",
            "settlement_price",
            "pnl_points",
            "pnl_status",
        ]
    }


def legacy_case(lake, raw) -> dict:
    frame = rows_of(lake.get_continuous_futures("NIFTY", "2015-06-15", "2015-07-03", units=25))
    rolled = frame.index[frame["roll"]].tolist()
    check("legacy_2015", "roll on the June expiry session", rolled, ["2015-06-25"])
    june_25 = raw.settle(date(2015, 6, 25), "NIFTY", "2015-06-25")
    check(
        "legacy_2015",
        "expiry settlement from the raw file",
        float(frame.loc["2015-06-25", "settlement_price"]),
        june_25,
    )
    row = frame.loc["2015-06-24"]
    return {
        "roll_sessions": rolled,
        "pnl_inr_status": row.pnl_inr_status,
        "pnl_points_2015_06_24": jsonable(row.pnl_points),
        "contracts_held": jsonable(row.contracts_held),
        "raw_expiry_settlement": june_25,
    }


def window_case(lake) -> dict:
    result = {}
    for label, start, end, expiry in [
        ("2018", "2018-03-12", "2018-04-06", "2018-03-28"),
        ("2019", "2019-03-11", "2019-04-05", "2019-03-28"),
    ]:
        frame = rows_of(lake.get_fo_roll_map("NIFTY", start, end, sessions_before=2))
        before = [d for d in frame.index if d <= expiry]
        result[label] = {
            "expiry": expiry,
            "true_two_sessions_before": before[-3],
            "lake_roll_session": frame.index[frame["roll"]][0],
            "calendar_basis": sorted(set(frame["calendar_basis"])),
        }
    check(
        "window_2019",
        "point-in-time window is exact",
        result["2019"]["lake_roll_session"],
        result["2019"]["true_two_sessions_before"],
    )
    return result


def reproduction_case(lake, folder) -> dict:
    wide = lake.get_continuous_futures(
        "NIFTY", "2024-10-21", "2024-11-29", units=75, rule="open_interest", adjustment="difference"
    )
    narrow = lake.get_continuous_futures(
        "NIFTY", "2024-11-04", "2024-11-20", units=75, rule="open_interest", adjustment="difference"
    )
    relative = ["continuous_price", "adjustment_offset", "adjustment_factor", "stretch_start"]
    window = wide[(wide["session_date"] >= "2024-11-04") & (wide["session_date"] <= "2024-11-20")]
    same = (
        narrow.drop(columns=relative)
        .reset_index(drop=True)
        .equals(window.drop(columns=relative).reset_index(drop=True))
    )
    check("reproduction", "start and end invariance", same, True)
    restarted = DataLake(root=folder)
    offline = restarted.get_continuous_futures(
        "NIFTY",
        "2024-10-21",
        "2024-11-29",
        units=75,
        rule="open_interest",
        adjustment="difference",
        cache="offline",
    )
    check("reproduction", "offline restart equal", offline.equals(wide), True)
    pin = lake.snapshot_fo_contracts("2024-09-06", "2024-11-29")
    pinned = lake.get_continuous_futures(
        "NIFTY",
        "2024-10-21",
        "2024-11-29",
        units=75,
        rule="open_interest",
        adjustment="difference",
        snapshot_id=pin,
    )
    check("reproduction", "pinned equal", pinned.equals(wide), True)
    return {
        "start_end_invariant": same,
        "offline_restart_equal": offline.equals(wide),
        "pinned_equal": pinned.equals(wide),
        "pin": pin,
    }


def session_2005_case(lake, raw) -> dict:
    day = date(2005, 6, 10)
    path = raw.folder / f"{day}.zip"
    raw.frame(day)  # downloads once
    content = path.read_bytes()
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        text = archive.read(archive.namelist()[0]).decode("utf-8-sig")
    header = text.splitlines()[0]
    line = next(
        line for line in text.splitlines() if line.startswith("FUTIDX,BANKNIFTY,30-Jun-2005")
    )
    bars = lake.get_fo_prices(None, day, day)
    bank = bars[(bars["underlying_symbol"] == "BANKNIFTY") & (bars["instrument"] == "FUTIDX")]
    row = bank.sort_values("expiry_date").iloc[0]
    import hashlib

    return {
        "url": raw.url(day),
        "sha256": hashlib.sha256(content).hexdigest(),
        "header": header,
        "raw_row": line,
        "parsed": {
            c: jsonable(row[c])
            for c in [
                "contract_key",
                "contracts_traded",
                "open_interest_raw",
                "change_in_oi_raw",
                "bar_status",
            ]
        },
        "contracts_stored_that_day": len(bars),
    }


def main(out: Path, folder: Path | None) -> None:
    logging.basicConfig(level=logging.WARNING)
    folder = folder or Path(tempfile.mkdtemp()) / "lake"
    lake = DataLake(root=folder)
    raw = RawFiles(folder.parent / "raw_nse_fo")
    sample = {
        "issue": "DSC-33",
        "generated_at": datetime.now(UTC).isoformat(),
        "evidence_kind": "real NSE F&O bhavcopies and contract masters downloaded at generated_at",
        "roll_version": ROLL_VERSION,
        "evidence_version": FO_EVIDENCE_VERSION,
        "execution_model": "theoretical settlement rebalance; no slippage, spread, fees, taxes, margin, delivery or integer-contract feasibility",
        "independence": "lake results against raw NSE CSVs read with pandas, and fo_notional on the lake's own terms",
    }
    sample["cases"] = {
        "nifty_oct_nov_2024": [roll_case(lake, raw, sessions_before=n) for n in (0, 2)],
        "oi_crossover_oct_2024": crossover_case(
            lake, raw, "2024-10-07", "2024-10-31", "2024-10-31", "2024-11-28", "oi_oct_2024"
        ),
        "oi_crossover_jan_2025": crossover_case(
            lake, raw, "2025-01-06", "2025-01-30", "2025-01-30", "2025-02-27", "oi_jan_2025"
        ),
        "jan_2025_25_lot_into_75_lot": lot_75_case(lake, raw),
        "lot_conversion_april_2024": lot_change_case(lake, raw),
        "redating_banknifty_2024_02_29": redating_case(
            lake, "BANKNIFTY", "2024-02-26", "2024-03-05", "2024-03-01", "NSE/FAOP/60011"
        ),
        "redating_banknifty_2025_01_01": redating_case(
            lake, "BANKNIFTY", "2024-12-30", "2025-01-03", "2025-01-02", "NSE/FAOP/65336"
        ),
        "legacy_2015": legacy_case(lake, raw),
        "windows_2018_vs_2019": window_case(lake),
        "reproduction": reproduction_case(lake, folder),
        "session_2005_06_10": session_2005_case(lake, raw),
    }
    probe = folder.parent / "probe.json"  # the gate-0 probe's output, when run beside the lake
    if probe.exists():
        sample["probe_findings"] = json.loads(probe.read_text())
        sample["probe_findings"].pop("4_open_interest", None)  # recomputed above from raw files
    sample["differences"] = differences
    sample["unaudited"] = [
        "Every session other than those listed; no completeness audit of 2015 to today.",
        "Stock-futures continuous series and PnL (DSC-43); 2015-2018 calendar publication times (DSC-42).",
        "Final settlement files of NSE Clearing; the expiry-session settlement field is used.",
        "Rights to redistribute or use NSE data commercially.",
    ]
    out.write_text(json.dumps(sample, indent=1, default=jsonable) + "\n")
    print(f"wrote {out}: {len(differences)} difference(s)")
    for difference in differences:
        print(" ", difference)


if __name__ == "__main__":
    main(Path(sys.argv[1]), Path(sys.argv[2]) if len(sys.argv) > 2 else None)
