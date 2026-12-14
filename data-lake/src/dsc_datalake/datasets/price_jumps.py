"""Overnight price jumps that the corporate-action list doesn't explain (DSC-74).

The ledger holds only what NSE lists. When NSE omits an event, the prices still show it, so each
security's consecutive raw bars are compared and a jump becomes an *unresolved event* on its
date: it raises like any other unresolved event, and flagged reads get a `continuity_break` and
rows that aren't `verified`. Published prices are never changed and no factor is inferred.

A jump is one of two signs, because a large price move alone is usually real:

- **The previous close was restated.** NSE prints each bar's previous close. It normally equals
  the last bar's close, even on split ex-dates; a different one means NSE rebased the price.
  Between consecutive sessions `RESTATED` is enough. When the stock was absent in between
  (suspended, or trading in a series not asked for) the last trade may not be in these bars,
  so the restatement must be outside `ISIN_MOVE`.
- **The ISIN changed and the price moved outside `ISIN_MOVE`.**

Factors already applied between the two bars are divided out first. An event already unresolved
there is reported as itself.

NSE does not restate the previous close for ordinary splits and bonuses, and a bonus keeps its
ISIN, so one it left off the list looks exactly like a real crash. Those can't be blocked without
blocking real falls; `unlisted_gaps` names them so the caller can be warned.
"""

from __future__ import annotations

import math
from collections.abc import Iterator

import numpy as np
import pandas as pd

UNEXPLAINED_PRICE_JUMP = "unexplained_price_jump"
"""`entitlement_type` and `status_reason` of the event added for each jump."""

RESTATED = 0.05
"""Relative difference between NSE's previous close and the last close. Paise rounding is far
below it; the smallest usual bonus (1:10) is 9%."""

ISIN_MOVE = (0.75, 1.5)
"""Overnight move allowed across an ISIN change. Over the 51 changes of the 49 F&O stocks between
2016 and 2026, changes without a same-day split or consolidation moved -7.4% to +8.9%, except
YESBANK's real +45% on 16-Mar-2020, which stays inside. The smallest split move was -40%
(COCHINSHIP). A 2-to-1 consolidation that then falls by the 20% price band is still +60%."""


UNLISTED_GAP = 0.25
"""Overnight move, last close to open, that is worth a warning when nothing is listed for it. A
1:2 bonus is -33% and a 1:3 one is -25%; smaller ones are lost among real moves."""

POSSIBLE_MISSED_ACTION = "possible_missed_action"
"""`quality_flags` value on the first bar after such a move."""


def unexplained_jumps(bars: pd.DataFrame, factors: pd.DataFrame, *, symbol: str) -> pd.DataFrame:
    """One unresolved factor row per unexplained jump between consecutive bars of one security.

    `bars` are one query's raw bars, one per date. The first bar has nothing to be compared with.
    """
    if len(bars) < 2:
        return pd.DataFrame(columns=factors.columns)
    found = []
    for before, bar, last, share, dividend, _ in _candidates(bars, factors):
        # NSE may or may not rebase for a dividend, so a restatement may match either way.
        if _restated(before, bar, last, (1.0, share, dividend, share * dividend)) or _moved(
            before, bar, last, share * dividend
        ):
            found.append(
                {
                    "symbol": symbol,
                    "ex_date": pd.Timestamp(bar["date"]),
                    "entitlement_type": UNEXPLAINED_PRICE_JUMP,
                    "in_convention": True,
                    "status": "unresolved",
                    "status_reason": UNEXPLAINED_PRICE_JUMP,
                    "isin": bar["isin"],
                }
            )
    return pd.DataFrame(found).reindex(columns=factors.columns)


def unlisted_gaps(bars: pd.DataFrame, factors: pd.DataFrame) -> list[pd.Timestamp]:
    """Dates of overnight moves beyond `UNLISTED_GAP` that no listed event explains."""
    found = []
    for _, bar, last, share, dividend, other in _candidates(bars, factors):
        now = _price(bar["open"]) or _price(bar["close"])
        if not other and now is not None:
            if abs(now / last / (share * dividend) - 1) >= UNLISTED_GAP - 1e-9:
                found.append(pd.Timestamp(bar["date"]))
    return found


def _candidates(bars: pd.DataFrame, factors: pd.DataFrame) -> Iterator[tuple]:
    """The pairs of consecutive bars that could be a jump or a gap, with what is listed there:
    (bar before, bar, last close, share factor, dividend factor, other events listed).

    Nearly every pair is quiet, so columns are compared first. Pairs across an already
    unresolved event are left out.
    """
    if len(bars) < 2:
        return
    rows = bars.sort_values("date")
    days = pd.to_datetime(rows["date"]).to_numpy()
    dates = pd.to_datetime(factors["ex_date"])
    last = rows["close"].astype(float).shift().to_numpy()
    with np.errstate(divide="ignore", invalid="ignore"):
        restated = np.abs(rows["prev_close"].astype(float).to_numpy() / last - 1) > RESTATED
        opened = rows["open"].astype(float)
        opened = opened.where(opened > 0, rows["close"].astype(float)).to_numpy()
        gap = np.abs(opened / last - 1) >= UNLISTED_GAP - 1e-9
    isin = rows["isin"].astype(object)
    changed = (isin.notna() & isin.shift().notna() & (isin != isin.shift())).to_numpy()
    look = restated | gap | changed
    # An event with no price move is also wrong, so its first bar is always looked at.
    first = np.searchsorted(days, dates.dropna().to_numpy(dtype=days.dtype))
    look[first[first < len(rows)]] = True
    look[0] = False

    in_convention = factors["in_convention"].eq(True)
    blocked = factors["status"].eq("unresolved") & in_convention
    applied = factors["status"].eq("applied") & in_convention
    cash = factors["entitlement_type"].eq("cash_dividend")
    live = ~factors["status"].eq("inactive")
    for at in np.flatnonzero(look):
        before, bar = rows.iloc[at - 1].to_dict(), rows.iloc[at].to_dict()
        close = _price(before["close"])
        if close is None:
            continue
        between = (dates > pd.Timestamp(before["date"])) & (dates <= pd.Timestamp(bar["date"]))
        if (between & blocked).any():
            continue
        share = math.prod(factors.loc[between & applied & ~cash, "price_factor"].astype(float))
        paid = factors.loc[between & cash & live, "cash_amount"]
        dividend = 1 - min(float(paid.fillna(0).astype(float).sum()) / close, 0.99)
        other = bool((between & live & ~cash & ~in_convention).any())
        yield before, bar, close, share, dividend, other


def with_unexplained_jumps(
    factors: pd.DataFrame, bars: pd.DataFrame, *, symbol: str, convention: str
) -> pd.DataFrame:
    """`factors` plus its `unexplained_jumps`, keeping dtypes and attrs when there are none."""
    jumps = unexplained_jumps(bars, factors, symbol=symbol)
    if jumps.empty:
        return factors
    jumps["convention"] = convention
    records = [*factors.to_dict("records"), *jumps.to_dict("records")]
    joined = pd.DataFrame(records, columns=factors.columns)
    for column in ("ex_date", "factor_available_at"):
        joined[column] = pd.to_datetime(joined[column], utc=column != "ex_date")
    joined["in_convention"] = joined["in_convention"].astype(bool)
    joined.attrs = dict(factors.attrs)
    return joined


def _price(value) -> float | None:
    """A usable published price; zero and blank are NSE's "no value"."""
    return float(value) if pd.notna(value) and value > 0 else None


def _restated(before: dict, bar: dict, last: float, explained: tuple) -> bool:
    published = _price(bar["prev_close"])
    flags = str(bar.get("quality_flags") or "").split(";")
    if published is None or "after_unverified_session" in flags:
        return False  # the last trade may be in a file that couldn't be read
    ratios = [published / last / factor for factor in explained if factor > 0]
    if "after_absence" in flags:
        return all(_outside(ratio) for ratio in ratios)
    return all(abs(ratio - 1) > RESTATED for ratio in ratios)


def _moved(before: dict, bar: dict, last: float, explained: float) -> bool:
    if before["isin"] == bar["isin"] or pd.isna(before["isin"]) or pd.isna(bar["isin"]):
        return False
    now = _price(bar["open"]) or _price(bar["close"])
    return now is not None and _outside(now / last / explained)


def _outside(ratio: float) -> bool:
    return not ISIN_MOVE[0] <= ratio <= ISIN_MOVE[1]
