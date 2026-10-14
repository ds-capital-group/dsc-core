"""Total-return adjustment: make past prices comparable once dividends are counted.

When a stock goes ex-dividend, its price drops by roughly the dividend. Looking at prices alone,
that drop looks like a loss, even though shareholders received the cash. The adjustment scales
every earlier price down, so the series moves as if each dividend had been reinvested.

For a dividend D whose ex-date is day t, every price before day t is multiplied by
(1 - D / the close on the trading day before t). The last day's prices stay as they are.

Splits and bonus issues are not handled here, because Yahoo's prices already include them.
"""

from __future__ import annotations

import logging

import pandas as pd

logger = logging.getLogger("dsc_datalake")

PRICE_COLUMNS = ["open", "high", "low", "close"]


def adjust_for_dividends(prices: pd.DataFrame, actions: pd.DataFrame) -> pd.DataFrame:
    """Return a copy of `prices` with open, high, low and close adjusted for dividends.

    `prices` needs symbol, date and the price columns; `actions` needs symbol, date and dividend.
    Each symbol is pinned to its last day in `prices`. So two windows that end on different days
    give different price levels, but the same day-to-day returns.
    """
    adjusted = [
        _adjust_one_symbol(symbol_prices, actions[actions["symbol"] == symbol])
        for symbol, symbol_prices in prices.groupby("symbol", sort=False)
    ]
    if not adjusted:
        return prices.copy()
    return pd.concat(adjusted).sort_values(["symbol", "date"], ignore_index=True)


def _adjust_one_symbol(prices: pd.DataFrame, actions: pd.DataFrame) -> pd.DataFrame:
    rows = prices.sort_values("date").reset_index(drop=True)
    factors = pd.Series(1.0, index=rows.index)

    for action in actions[actions["dividend"] > 0].itertuples():
        # The price drops on the first trading day on or after the ex-dividend date.
        position = int(rows["date"].searchsorted(action.date))
        if position == 0 or position >= len(rows):
            # A dividend on the first day, or after the last day, moves no price inside the window.
            continue
        previous_close = rows["close"].iloc[position - 1]
        factor = 1 - action.dividend / previous_close
        if factor <= 0:
            logger.warning(
                "ignoring a dividend of %s for %s on %s: it is bigger than the previous close (%s)",
                action.dividend,
                action.symbol,
                action.date.date(),
                previous_close,
            )
            continue
        factors.iloc[position] *= factor

    # Each row is scaled by the factors of all the dividends that come after it.
    scale = factors[::-1].cumprod()[::-1].shift(-1, fill_value=1.0)
    for column in PRICE_COLUMNS:
        rows[column] = rows[column] * scale
    return rows
