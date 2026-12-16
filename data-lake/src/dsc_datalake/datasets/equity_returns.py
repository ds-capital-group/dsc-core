"""Daily total returns by cash accounting: what a holder of the stock actually earned.

On each session t, for a holder at the close of t-1 (the last cum session of any event on t):

    total_return(t) = price_return(t) + dividend_yield(t)
    price_return(t) = P_t / (P_{t-1} * F_t) - 1
    dividend_yield(t) = sum(D_t) / P_ref

- `P` is the raw close.
- `F_t` is the product of the day's share and capital factors (split, bonus, consolidation, rights, demerger), so `P_t / F_t` is the ex-date price on the pre-event share basis.
- `D_t` are the cash dividends going ex on t.
- `P_ref` is the raw close the dividend factor was set against: NSE's ex-date `prev_close`, which equals P_{t-1} on a normal session.

This is CRSP's convention. It is also the one in Isichenko's *Quantitative Portfolio Management*: the ex-date return counts the dividend as cash due, valued at its amount on the ex-date.

The lake's back-adjusted `total_return` series instead reinvests the cash at P_ref - D, so its return on a dividend day is (1 + price_return) / (1 - dividend_yield) - 1. Both agree exactly on every other day; on a dividend day they differ by about dividend_yield * return.

Both inputs are rows of `get_equity_prices` (or `adjust_prices`) for the same bars: one in the `total_return` convention, one in `split_adjusted`. `split_adjusted` holds every non-cash factor and `total_return` adds every cash dividend, so their day factors differ by exactly the dividends.

Day factors come from consecutive rows' chained `price_factor`, so the anchor cancels. A return uses only the factors of events going ex after the previous row and up to its own (a weekend or holiday ex-date lands on the next session's return), so later events can't change it. Two dividend days inside one data gap combine as y1 + y2 - y1*y2, a negligible cross term.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

RETURN_COLUMNS = ["total_return", "price_return", "dividend_yield"]


def cash_total_returns(total: pd.DataFrame, split: pd.DataFrame, *, by: str) -> pd.DataFrame:
    """`total` with RETURN_COLUMNS added, one row per bar, grouped by column `by`.

    A query's first row has no return. Nor does a row on a `continuity_break` (the first row on
    a new basis after an unresolved event or identity change), or a row whose adjusted close,
    or the one before it, is missing (an unidentified bar): such a return would mix two
    securities or an unresolved event. A dividend yield outside [0, 1) means the two inputs
    disagree, and raises.
    """
    keys = [by, "date"]
    if not total[keys].equals(split[keys]):
        raise ValueError("total and split must hold the same bars in the same order")
    out = total.copy()
    for column in RETURN_COLUMNS:
        out[column] = np.nan
    for _, rows in out.groupby(by, sort=False):
        index = rows.sort_values("date").index
        tr_factor = total.loc[index, "price_factor"].astype(float).to_numpy()
        sa_factor = split.loc[index, "price_factor"].astype(float).to_numpy()
        sa_close = split.loc[index, "adj_close"].astype(float).to_numpy()
        tr_close = total.loc[index, "adj_close"].astype(float).to_numpy()
        broken = (
            total.loc[index, "continuity_break"].fillna(True).astype(bool).to_numpy()
            | split.loc[index, "continuity_break"].fillna(True).astype(bool).to_numpy()
        )
        if len(index) < 2:
            continue
        # price_factor(d) = C(d) / C(anchor), so the factor of session t is pf(t-1) / pf(t).
        day_total = tr_factor[:-1] / tr_factor[1:]
        day_split = sa_factor[:-1] / sa_factor[1:]
        dividend = 1 - day_total / day_split
        price = sa_close[1:] / sa_close[:-1] - 1
        valid = (
            ~broken[1:]
            & np.isfinite(price)
            & np.isfinite(dividend)
            & np.isfinite(tr_close[1:])
            & np.isfinite(tr_close[:-1])
        )
        dividend = np.where(np.abs(dividend) < 1e-12, 0.0, dividend)
        odd = valid & ~((dividend >= 0) & (dividend < 1))
        if odd.any():
            raise ValueError(
                f"dividend yield {dividend[odd][0]!r} outside [0, 1): the total-return and "
                "split-adjusted inputs don't hold the same non-dividend factors"
            )
        later = index[1:]
        out.loc[later, "price_return"] = np.where(valid, price, np.nan)
        out.loc[later, "dividend_yield"] = np.where(valid, dividend, np.nan)
        out.loc[later, "total_return"] = np.where(valid, price + dividend, np.nan)
    return out
