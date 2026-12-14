"""Checks of the stored NSE data against itself, one session at a time. Only reads.

A file can be whole, well-formed and still wrong: stale, truncated or for another day. So besides
each value's own limits, these compare things NSE publishes twice:

- a session's `prev_close` with the close stored for the session before it, which breaks when a
  session is missing or a file is stale;
- turnover over volume with the day's low and high, which breaks when columns or units are mixed;
- open interest less its change with the open interest of the session before;
- stock futures with the share price in the separate cash-market file.

`validate_sessions` measures, `failures` judges against `LIMITS`, and
`scripts/validate_lake.py` writes validated.md from the result.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import date
from typing import TYPE_CHECKING

import numpy as np
import pandas as pd

from dsc_datalake.cache import CacheMissError
from dsc_datalake.datasets.security_master import clean_isin

if TYPE_CHECKING:
    from dsc_datalake.data_lake import DataLake

EQUITY = "nse_cm_bhavcopy"
FO = "nse_fo_session_contracts"
MASTER = "nse_fo_contract_master"
EQUITY_SERIES = ("EQ", "BE", "BZ")
LIMITS = {
    "bad_prices": 0.0,
    "outside_high_low": 0.0,
    "average_price_outside_range": 0.005,
    "bad_isin": 0.0,
    "prev_close_differs": 0.03,
    "same_as_previous_session": 0.05,
    "open_interest_differs": 0.03,
    "after_expiry": 0.0,
    "far_from_share_price": 0.01,
}
"""The largest share of a session's rows that may fail each check. Prices of single stocks do
legitimately restate (splits, dividends), so the cross-session checks allow a few."""
FO_LIMITS = {**LIMITS, "bad_prices": 0.005, "outside_high_low": 0.005}
"""NSE's own derivative files hold a few traded contracts without usable prices. Reads label them
(`backtest_eligible`), so they don't fail the session unless there are many."""
JUMP = 1.6
"""A one-day move beyond this factor in series EQ needs a corporate action to explain it: NSE's
widest daily price band for stocks without derivatives is 20%."""
ROW_COUNT_RANGE = (0.8, 1.25)
"""Rows over the median of the 21 sessions around it."""


def validate_sessions(
    lake: DataLake, dataset: str, days: Iterable[date], before: date | None = None
) -> list[dict]:
    """Measure the stored files of `days`, in order; `before` is the session ahead of the first.

    Long ranges can be split over processes by passing the last day of the part before. A file
    that can't be read or breaks its own dataset's checks becomes an `error`, not an exception.
    """

    def read(name: str, day: date) -> pd.DataFrame:
        return lake.get(name, keys=day.isoformat(), cache="offline")

    previous = read(dataset, before) if before is not None else None
    results = []
    for day in days:
        found: dict = {"day": day, "dataset": dataset}
        try:
            rows = read(dataset, day)
            if dataset == EQUITY:
                found |= check_equity_session(day, rows, previous)
            elif dataset == FO:
                try:
                    equity = read(EQUITY, day)
                except CacheMissError:
                    equity = None
                found |= check_fo_session(day, rows, previous, equity)
            else:
                found |= check_contract_master(rows)
            previous = rows
        except Exception as error:  # every other session must still be measured
            found["error"] = f"{type(error).__name__}: {error}"[:300]
            previous = None
        results.append(found)
    return results


def check_contract_master(rows: pd.DataFrame) -> dict[str, float | int | None]:
    """One contract-master file: the terms every contract needs, and one row per token."""
    lots, ticks = rows["lot_size"].fillna(0), rows["tick_paise"].fillna(0)
    expiry = pd.to_datetime(rows["expiry_date"])
    return {
        "rows": len(rows),
        "duplicates": int(rows.duplicated("token").sum()),
        "bad_terms": int(((lots <= 0) | (ticks <= 0) | expiry.isna()).sum()),
    }


def check_equity_session(
    day: date, rows: pd.DataFrame, before: pd.DataFrame | None
) -> dict[str, float | int | None]:
    """Shares of failing rows for one cash-market file; None where a check has nothing to test."""
    found = _common(day, rows)
    shares = rows[rows["series"].isin(EQUITY_SERIES)]
    found["shares"] = len(shares)
    found |= _price_checks(shares, shares["volume"].astype(float), shares["turnover"])
    with_isin = shares["isin"].dropna()
    found["bad_isin"] = _share(~with_isin.map(_valid_isin)) if len(with_isin) else None
    if before is not None:
        key = ["symbol", "series"]
        both = shares.merge(before[[*key, "close", "volume"]], on=key, suffixes=("", "_before"))
        changed = (both["prev_close"] - both["close_before"]).abs() > 0.0051
        found["prev_close_differs"] = _share(changed)
        same = both["close"].eq(both["close_before"]) & both["volume"].eq(both["volume_before"])
        found["same_as_previous_session"] = _share(same)
    main = shares[shares["series"].eq("EQ") & (shares["prev_close"] > 0)]
    move = main["close"] / main["prev_close"]
    jumped = main[(move < 1 / JUMP) | (move > JUMP)]
    found["jumps"] = dict(zip(jumped["symbol"], move[jumped.index].round(4), strict=True))
    return found


def check_fo_session(
    day: date,
    rows: pd.DataFrame,
    before: pd.DataFrame | None,
    equity: pd.DataFrame | None,
) -> dict[str, float | int | None]:
    """Shares of failing rows for one futures and options file."""
    found = _common(day, rows)
    traded = rows[rows["volume"].fillna(0) > 0]
    found["traded"] = len(traded)
    found |= _price_checks(traded, None, None)
    expiry = pd.to_datetime(rows["actual_expiry_date"].fillna(rows["expiry_date"]))
    found["after_expiry"] = _share(expiry < pd.Timestamp(day))
    found["negative_open_interest"] = int((rows["open_interest"] < 0).sum())
    futures = rows[rows["option_type"].fillna("XX").isin(["XX", "FF", ""])]
    found["futures"] = len(futures)
    if before is not None:
        both = rows.merge(
            before[["contract_id", "open_interest"]], on="contract_id", suffixes=("", "_before")
        )
        held = both[both["open_interest_before"].fillna(0) > 0]
        carried = held["open_interest"] - held["change_in_oi"]
        found["open_interest_differs"] = _share(carried != held["open_interest_before"])
    if equity is not None:
        near = futures.sort_values("expiry_date").drop_duplicates("underlying_symbol")
        close = equity[equity["series"].eq("EQ")].set_index("symbol")["close"]
        ratio = near["settlement_price"] / near["underlying_symbol"].map(close)
        ratio = ratio[near["settlement_price"] > 0].dropna()
        found["compared_with_shares"] = len(ratio)
        found["far_from_share_price"] = _share((ratio - 1).abs() > 0.1) if len(ratio) else None
    return found


def failures(checks: dict) -> list[str]:
    """What is wrong with one session's measurements, in words."""
    problems = []
    if checks.get("error"):
        return [checks["error"]]
    if checks["rows"] == 0:
        return ["the file has no rows"]
    for name in ("wrong_day", "duplicates", "negative_open_interest", "bad_terms"):
        if checks.get(name):
            problems.append(f"{name}: {checks[name]} rows")
    for name, limit in (FO_LIMITS if checks.get("dataset") == FO else LIMITS).items():
        value = checks.get(name)
        if value is not None and value > limit:
            problems.append(f"{name}: {value:.2%} of rows (limit {limit:.1%})")
    return problems


def unusual_row_counts(counts: pd.Series) -> pd.Series:
    """Sessions whose row count is far from that of the sessions around them."""
    usual = counts.rolling(21, center=True, min_periods=5).median()
    ratio = counts / usual
    return counts[(ratio < ROW_COUNT_RANGE[0]) | (ratio > ROW_COUNT_RANGE[1])]


def _common(day: date, rows: pd.DataFrame) -> dict:
    key = ["contract_id"] if "contract_id" in rows else ["symbol", "series"]
    return {
        "rows": len(rows),
        "wrong_day": int((pd.to_datetime(rows["trade_date"]) != pd.Timestamp(day)).sum()),
        "duplicates": int(rows.duplicated(key).sum()),
    }


def _price_checks(rows: pd.DataFrame, volume, turnover) -> dict:
    prices = rows[["open", "high", "low", "close"]].astype(float)
    good = (np.isfinite(prices) & (prices > 0)).all(axis=1)
    allowance = 1e-6 * prices["high"].abs()
    outside = (prices[["open", "close"]].max(axis=1) > prices["high"] + allowance) | (
        prices[["open", "close"]].min(axis=1) < prices["low"] - allowance
    )
    found = {"bad_prices": _share(~good), "outside_high_low": _share(good & outside)}
    if volume is not None:
        sold = good & (volume > 0)
        average = (turnover.astype(float) / volume)[sold]
        low, high = prices["low"][sold], prices["high"][sold]
        wrong = (average < low * 0.995 - 0.01) | (average > high * 1.005 + 0.01)
        found["average_price_outside_range"] = _share(wrong)
    return found


def _share(mask: pd.Series) -> float:
    return float(mask.fillna(False).mean()) if len(mask) else 0.0


def _valid_isin(value: str) -> bool:
    try:
        return clean_isin(value) == value
    except ValueError:
        return False
