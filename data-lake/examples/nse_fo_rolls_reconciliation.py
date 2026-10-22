"""Reconcile futures roll maps, continuous series and roll-day PnL against NSE's own files.

Talks to NSE; run it by hand:

    uv run python examples/nse_fo_rolls_reconciliation.py docs/evidence/dsc-33-fo-rolls-sample.json [lake-folder]

**Independence.** Every expected value comes from the raw NSE files, read with pandas and
nothing from the lake: which days were sessions (NSE published a bhavcopy; a 404 means none),
each future's expiry, settlement, open interest, lot and token. The lake's answer is then
compared with it. Only the reproduction checks (invariance, restart, pin) compare the lake with
itself, and say so.

1. NIFTY October -> November 2024 rolls with N = 0 and N = 2, and the November leg's PnL in INR.
2. Open-interest crossovers in contracts: NIFTY October 2024 and January 2025.
3. The January 2025 roll from a 25-lot into a 75-lot future with 75 and with 25 units.
4. The April 2024 NSE lot conversion (50 -> 25) with 50 units.
5. Re-dated contracts that continue the position: BANKNIFTY 29-Feb-2024 and 1-Jan-2025.
6. A 2015 legacy roll (points only; INR is null outside the reviewed terms window).
7. A 2018 window (no calendar publication evidence) against a 2019 window, N = 2.
8. Reproduction: start and end invariance, an offline restart and a pinned read.
9. The 2005 session whose counts are written 0.0, and the gate-0 probe (lake reads).

Every difference is listed, not hidden. This is a sample, not a completeness check.
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import sys
import tempfile
import zipfile
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pandas as pd

from dsc_datalake import DataLake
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
    if lake_value != nse_value:
        differences.append({"case": case, "what": what, "lake": lake_value, "nse": nse_value})
        return False
    return True


def jsonable(value):
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, pd.Timestamp | datetime | date):
        return value.isoformat()
    if pd.api.types.is_scalar(value) and pd.isna(value):
        return None
    if hasattr(value, "item"):
        return value.item()
    return value


def money(value) -> Decimal:
    """A published two-decimal price as an exact Decimal."""
    return Decimal(repr(float(value)))


class RawFiles:
    """NSE's raw F&O bhavcopies, downloaded once into `folder`, read with pandas only."""

    def __init__(self, folder: Path):
        self.folder = folder
        self.folder.mkdir(parents=True, exist_ok=True)

    def url(self, day: date) -> str:
        if day >= date(2024, 1, 1):
            return UDIFF.format(d=day)
        month = day.strftime("%b").upper()
        return LEGACY.format(y=day.year, m=month, d=day)

    def raw(self, day: date) -> bytes | None:
        """The day's file, or None when NSE has none (HTTP 404, remembered on disk)."""
        path, none = self.folder / f"{day}.zip", self.folder / f"{day}.none"
        if path.exists():
            return path.read_bytes()
        if none.exists():
            return None
        content = http.get(self.url(day), accept="application/zip", what=str(day), missing_ok=True)
        if content is None:
            none.write_text("404\n")
            return None
        path.write_bytes(content)
        return content

    def sessions(self, first: str, last: str) -> list[str]:
        """Every day in [first, last], weekends included, for which NSE published a file."""
        days, day = [], date.fromisoformat(first)
        while day <= date.fromisoformat(last):
            if self.raw(day) is not None:
                days.append(day.isoformat())
            day += timedelta(days=1)
        return days

    def futures(self, day: str, symbol: str) -> pd.DataFrame:
        """One underlying's futures that day: expiry, settlement, open interest, lot, token."""
        content = self.raw(date.fromisoformat(day))
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            raw = pd.read_csv(io.BytesIO(archive.read(archive.namelist()[0])), dtype=str)
        raw.columns = [str(c).strip() for c in raw.columns]
        if "TckrSymb" in raw:
            rows = raw[raw["FinInstrmTp"].isin(["IDF", "STF"]) & (raw["TckrSymb"] == symbol)]
            frame = pd.DataFrame(
                {
                    "expiry": rows["XpryDt"].str.strip(),
                    "settle": rows["SttlmPric"].astype(float),
                    "oi_units": rows["OpnIntrst"].astype(float).astype("int64"),
                    "lot": rows["NewBrdLotQty"].astype(float).astype("int64"),
                    "token": rows["FinInstrmId"].astype(float).astype("int64"),
                }
            )
        else:
            rows = raw[raw["INSTRUMENT"].isin(["FUTIDX", "FUTSTK"]) & (raw["SYMBOL"] == symbol)]
            frame = pd.DataFrame(
                {
                    "expiry": pd.to_datetime(rows["EXPIRY_DT"], format="%d-%b-%Y").dt.strftime(
                        "%Y-%m-%d"
                    ),
                    "settle": rows["SETTLE_PR"].astype(float),
                    "oi_units": rows["OPEN_INT"].astype(float).astype("int64"),
                    "lot": None,
                    "token": None,
                }
            )
        return frame.sort_values("expiry").reset_index(drop=True)

    def contract(self, day: str, symbol: str, expiry: str) -> pd.Series:
        rows = self.futures(day, symbol)
        return rows[rows["expiry"] == expiry].iloc[0]


def rows_of(frame: pd.DataFrame) -> pd.DataFrame:
    return frame.set_index(frame["session_date"].dt.strftime("%Y-%m-%d"))


def key(symbol: str, expiry: str) -> str:
    return f"NSE:FO:IDX:{symbol}:FUT:{expiry}"


def nth_session_before(sessions: list[str], expiry: str, n: int) -> str:
    """The session with exactly n published sessions after it up to and including `expiry`."""
    before = [d for d in sessions if d <= expiry]
    return before[-1 - n]


def roll_case(lake, raw, *, sessions_before: int, units: int = 75) -> dict:
    case = f"nifty_oct_nov_2024_n{sessions_before}"
    sessions = raw.sessions("2024-10-14", "2024-11-29")
    frame = rows_of(
        lake.get_continuous_futures(
            "NIFTY", "2024-10-21", "2024-11-29", units=units, sessions_before=sessions_before
        )
    )
    # Expected from NSE's files alone: each month's near future expires on the date in its
    # own row; the roll is the session with N published sessions after it.
    expiries = sorted(set(raw.futures("2024-10-21", "NIFTY")["expiry"]))[:2]
    expected = [nth_session_before(sessions, e, sessions_before) for e in expiries]
    rolled = list(frame.index[frame["roll"]])
    check(case, "roll sessions vs NSE's published sessions", rolled, expected)
    check(
        case,
        "sessions vs NSE's published sessions",
        list(frame.index),
        [d for d in sessions if d >= "2024-10-21"],
    )
    entry, exit_ = expected
    nov = expiries[1]
    first, last = raw.contract(entry, "NIFTY", nov), raw.contract(exit_, "NIFTY", nov)
    expected_inr = ((money(last.settle) - money(first.settle)) * units).quantize(Decimal("0.01"))
    lake_inr = frame[(frame.index > entry) & (frame.index <= exit_)]["pnl_inr"].sum()
    check(case, "November leg PnL vs raw settlements", lake_inr, expected_inr)
    check(
        case, "contracts held vs raw lot", frame.loc[exit_, "contracts_held"], units / int(last.lot)
    )
    roll = frame.loc[entry]
    raw_basis = float(
        money(raw.contract(entry, "NIFTY", nov).settle)
        - money(raw.contract(entry, "NIFTY", expiries[0]).settle)
    )
    check(case, "roll basis vs raw settlements", roll.roll_basis_points, raw_basis)
    return {
        "sessions_before": sessions_before,
        "lake_roll_sessions": rolled,
        "nse_expected_roll_sessions": expected,
        "november_leg": {
            "entry_session": entry,
            "exit_session": exit_,
            "raw_entry_settlement": float(first.settle),
            "raw_exit_settlement": float(last.settle),
            "raw_lot": int(last.lot),
            "units": units,
            "nse_pnl_inr": expected_inr,
            "lake_pnl_inr": lake_inr,
        },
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
                "sessions_left_min",
                "sessions_left_max",
                "calendar_basis",
                "calendar_evidence",
                "session_evidence_url",
                "session_evidence_sha256",
            ]
        },  # fmt: skip
    }


def crossover_case(lake, raw, label, start, end, held, nxt) -> dict:
    sessions = raw.sessions(start, end)
    counts = []
    for day in sessions:
        h, n = raw.contract(day, "NIFTY", held), raw.contract(day, "NIFTY", nxt)
        counts.append(
            (day, h.oi_units // h.lot, n.oi_units // n.lot, int(h.oi_units), int(n.oi_units))
        )
    # The rule: next > held on S after next <= held on the session before; roll on S + 1.
    crossing = next(
        (b[0] for a, b in zip(counts, counts[1:], strict=False) if b[2] > b[1] and a[2] <= a[1]),
        None,
    )
    units_crossing = next(
        (b[0] for a, b in zip(counts, counts[1:], strict=False) if b[4] > b[3] and a[4] <= a[3]),
        None,
    )
    after = [d for d in sessions if crossing and d > crossing]
    expected = after[0] if after and after[0] <= held else held  # else the expiry backstop
    frame = rows_of(lake.get_fo_roll_map("NIFTY", start, end, rule="open_interest"))
    rolled = list(frame.index[frame["roll"]])
    check(label, "OI roll session vs raw contract counts", rolled[:1], [expected])
    return {
        "held": held,
        "next": nxt,
        "nse_first_crossover_session_contracts": crossing,
        "nse_first_crossover_session_underlying_units": units_crossing,
        "nse_expected_roll_session": expected,
        "lake_roll_session": rolled[0] if rolled else None,
        "lake_trigger": frame.loc[rolled[0], "trigger"] if rolled else None,
        "contracts": [{"session": d, "held": int(a), "next": int(b)} for d, a, b, _, _ in counts],
    }


def lot_75_case(lake, raw) -> dict:
    result = {}
    jan, feb = "2025-01-30", "2025-02-27"
    jan_lot = int(raw.contract("2025-01-30", "NIFTY", jan).lot)
    feb_lot = int(raw.contract("2025-01-31", "NIFTY", feb).lot)
    for units in (75, 25):
        frame = rows_of(
            lake.get_continuous_futures("NIFTY", "2025-01-20", "2025-02-07", units=units)
        )
        before, after = frame.loc["2025-01-30"], frame.loc["2025-01-31"]
        case = f"jan_2025_25_into_75_units_{units}"
        check(case, "roll on the January expiry session", bool(before.roll), True)
        check(case, "contracts before vs raw lot", before.contracts_held, units / jan_lot)
        check(case, "contracts after vs raw lot", after.contracts_held, units / feb_lot)
        check(case, "fractional flag", bool(after.contracts_not_whole), units % feb_lot != 0)
        result[f"units_{units}"] = {
            "raw_lots": [jan_lot, feb_lot],
            "contracts_before": float(before.contracts_held),
            "contracts_after": float(after.contracts_held),
            "contracts_not_whole_after": bool(after.contracts_not_whole),
        }
    return result


def lot_change_case(lake, raw) -> dict:
    may = "2024-05-30"
    before, after = (
        raw.contract("2024-04-25", "NIFTY", may),
        raw.contract("2024-04-26", "NIFTY", may),
    )
    frame = rows_of(lake.get_continuous_futures("NIFTY", "2024-04-22", "2024-05-03", units=50))
    row = frame.loc["2024-04-26"]
    case = "lot_conversion_april_2024"
    check(
        case,
        "contracts 25 -> 26 Apr vs raw lots",
        [frame.loc["2024-04-25", "contracts_held"], row.contracts_held],
        [50 / int(before.lot), 50 / int(after.lot)],
    )
    expected = ((money(after.settle) - money(before.settle)) * 50).quantize(Decimal("0.01"))
    check(case, "PnL on 26-Apr vs raw settlements", row.pnl_inr, expected)
    check(case, "lot revision link", row.link, "lot_revision")
    return {
        "raw": {
            "lots": [int(before.lot), int(after.lot)],
            "settlements": [float(before.settle), float(after.settle)],
        },
        "nse_pnl_inr": expected,
        "lake_row": {
            c: jsonable(row[c])
            for c in [
                "held_contract_key",
                "units_per_contract",
                "contracts_held",
                "link",
                "link_status",
                "link_evidence",
                "pnl_inr",
            ]
        },
    }


def redating_case(
    lake, raw, label, symbol, last_old, first_new, old_expiry, new_expiry, start, end
) -> dict:
    old = raw.contract(last_old, symbol, old_expiry)
    new = raw.contract(first_new, symbol, new_expiry)
    old_listed_after = old_expiry in set(raw.futures(first_new, symbol)["expiry"])
    # NSE re-dated it: one token, the old expiry gone from the next file, the new one present.
    nse_redated = int(old.token) == int(new.token) and not old_listed_after
    check(label, "NSE re-dated the contract (same token)", nse_redated, True)
    frame = rows_of(lake.get_continuous_futures(symbol, start, end, units=15))
    row = frame.loc[first_new]
    check(
        label,
        "lake links it",
        [row.link, row.link_status, row.held_contract_key],
        ["expiry_revised", "reviewed", key(symbol, new_expiry)],
    )
    check(label, "no break", pd.isna(row.break_reason), True)
    check(
        label,
        "PnL across the link vs raw settlements",
        row.pnl_points,
        float(money(new.settle) - money(old.settle)),
    )
    return {
        "raw": {
            "token": int(old.token),
            "old_expiry": old_expiry,
            "new_expiry": new_expiry,
            "settlements": [float(old.settle), float(new.settle)],
        },
        "lake_row": {
            c: jsonable(row[c])
            for c in [
                "held_contract_key",
                "link",
                "link_status",
                "link_evidence",
                "reference_price",
                "settlement_price",
                "pnl_points",
                "pnl_status",
            ]
        },
    }


def legacy_case(lake, raw) -> dict:
    sessions = raw.sessions("2015-06-15", "2015-07-03")
    expected = nth_session_before(sessions, "2015-06-25", 0)
    frame = rows_of(lake.get_continuous_futures("NIFTY", "2015-06-15", "2015-07-03", units=25))
    rolled = list(frame.index[frame["roll"]])
    check("legacy_2015", "roll session vs published sessions", rolled, [expected])
    june = raw.contract("2015-06-25", "NIFTY", "2015-06-25")
    check(
        "legacy_2015",
        "expiry settlement vs raw",
        float(frame.loc["2015-06-25", "settlement_price"]),
        float(june.settle),
    )
    row = frame.loc["2015-06-24"]
    check("legacy_2015", "INR null outside reviewed terms", pd.isna(row.pnl_inr), True)
    return {
        "lake_roll_sessions": rolled,
        "nse_expected": [expected],
        "pnl_inr_status": row.pnl_inr_status,
        "raw_expiry_settlement": float(june.settle),
    }


def window_case(lake, raw) -> dict:
    result = {}
    for label, start, end, expiry in [
        ("2018", "2018-03-12", "2018-04-06", "2018-03-28"),
        ("2019", "2019-03-11", "2019-04-05", "2019-03-28"),
    ]:
        sessions = raw.sessions(start, end)
        expected = nth_session_before(sessions, expiry, 2)
        frame = rows_of(lake.get_fo_roll_map("NIFTY", start, end, sessions_before=2))
        lake_roll = frame.index[frame["roll"]][0]
        result[label] = {
            "expiry": expiry,
            "nse_two_sessions_before": expected,
            "lake_roll_session": lake_roll,
            "calendar_basis": sorted(set(frame["calendar_basis"])),
        }
        if label == "2019":  # point-in-time evidence: must be exact
            check("window_2019", "roll session vs published sessions", lake_roll, expected)
        else:  # no publication evidence: never earlier than the true rule (conservative)
            check(
                "window_2018", "not before the published-session rule", lake_roll >= expected, True
            )
    return result


def reproduction_case(lake, folder) -> dict:
    """Self-consistency, by nature: the lake against itself."""
    options = dict(units=75, rule="open_interest", adjustment="difference")
    wide = lake.get_continuous_futures("NIFTY", "2024-10-21", "2024-11-29", **options)
    narrow = lake.get_continuous_futures("NIFTY", "2024-11-04", "2024-11-20", **options)
    relative = ["continuous_price", "adjustment_offset", "adjustment_factor", "stretch_start"]
    window = wide[(wide["session_date"] >= "2024-11-04") & (wide["session_date"] <= "2024-11-20")]
    same = (
        narrow.drop(columns=relative)
        .reset_index(drop=True)
        .equals(window.drop(columns=relative).reset_index(drop=True))
    )
    offline = DataLake(root=folder).get_continuous_futures(
        "NIFTY", "2024-10-21", "2024-11-29", cache="offline", **options
    )
    pin = lake.snapshot_fo_contracts("2024-09-06", "2024-11-29")
    pinned = lake.get_continuous_futures(
        "NIFTY", "2024-10-21", "2024-11-29", snapshot_id=pin, **options
    )
    for what, value in [
        ("start/end invariance", same),
        ("offline restart", offline.equals(wide)),
        ("pinned read", pinned.equals(wide)),
    ]:
        check("reproduction", what, value, True)
    return {
        "kind": "lake against itself",
        "start_end_invariant": same,
        "offline_restart_equal": offline.equals(wide),
        "pinned_equal": pinned.equals(wide),
        "pin": pin,
    }


def session_2005_case(lake, raw) -> dict:
    day = date(2005, 6, 10)
    content = raw.raw(day)
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        text = archive.read(archive.namelist()[0]).decode("utf-8-sig")
    lines = text.splitlines()
    line = next(row for row in lines if row.startswith("FUTIDX,BANKNIFTY,30-Jun-2005"))
    contracts = sum(
        1 for row in lines[1:] if row.split(",")[0] in ("FUTIDX", "FUTSTK", "OPTIDX", "OPTSTK")
    )
    bars = lake.get_fo_prices(None, day, day)
    check("session_2005", "contracts stored vs raw rows", len(bars), contracts)
    bank = bars[(bars["underlying_symbol"] == "BANKNIFTY") & (bars["instrument"] == "FUTIDX")]
    row = bank.sort_values("expiry_date").iloc[0]
    return {
        "url": raw.url(day),
        "sha256": hashlib.sha256(content).hexdigest(),
        "header": lines[0],
        "raw_row": line,
        "raw_contract_rows": contracts,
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
        "independence": "expected values from raw NSE files only (published sessions, expiries, settlements, open interest, lots, tokens), read with pandas; reproduction checks compare the lake with itself",
    }
    sample["cases"] = {
        "nifty_oct_nov_2024": [roll_case(lake, raw, sessions_before=n) for n in (0, 2)],
        "oi_crossover_oct_2024": crossover_case(
            lake, raw, "oi_oct_2024", "2024-10-07", "2024-10-31", "2024-10-31", "2024-11-28"
        ),
        "oi_crossover_jan_2025": crossover_case(
            lake, raw, "oi_jan_2025", "2025-01-06", "2025-01-30", "2025-01-30", "2025-02-27"
        ),
        "jan_2025_25_lot_into_75_lot": lot_75_case(lake, raw),
        "lot_conversion_april_2024": lot_change_case(lake, raw),
        "redating_banknifty_2024_02_29": redating_case(
            lake,
            raw,
            "redating_2024_02_29",
            "BANKNIFTY",
            "2024-02-29",
            "2024-03-01",
            "2024-03-28",
            "2024-03-27",
            "2024-02-26",
            "2024-03-05",
        ),
        "redating_banknifty_2025_01_01": redating_case(
            lake,
            raw,
            "redating_2025_01_01",
            "BANKNIFTY",
            "2025-01-01",
            "2025-01-02",
            "2025-01-29",
            "2025-01-30",
            "2024-12-30",
            "2025-01-03",
        ),
        "legacy_2015": legacy_case(lake, raw),
        "windows_2018_vs_2019": window_case(lake, raw),
        "reproduction": reproduction_case(lake, folder),
        "session_2005_06_10": session_2005_case(lake, raw),
    }
    probe = folder.parent / "probe.json"
    if probe.exists():
        findings = json.loads(probe.read_text())
        findings.pop("4_open_interest", None)  # recomputed above from raw files
        sample["probe_findings_gate_0"] = {"kind": "lake reads during gate 0", **findings}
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
