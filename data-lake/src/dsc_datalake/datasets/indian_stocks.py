"""The Indian stock datasets: daily prices and corporate actions for NSE and BSE stocks.

Symbols are written as "NSE:RELIANCE" or "BSE:RELIANCE". A symbol without an exchange, such as
"RELIANCE", means NSE. Yahoo-style symbols ("RELIANCE.NS", "RELIANCE.BO") are accepted too.

Both datasets are filled by the same Yahoo Finance call, so they are always fetched, saved and
deleted together.
"""

from __future__ import annotations

import re
from datetime import time
from functools import partial

import pandas as pd
import pyarrow as pa

from dsc_datalake.checks import (
    Problem,
    check_high_is_not_below_low,
    check_prices_are_positive,
    warn_about_big_jumps,
    warn_about_open_or_close_outside_high_low,
    warn_about_zero_volume,
)
from dsc_datalake.dataset import CacheMode, Dataset, ReadRequest
from dsc_datalake.datasets.dividend_adjustment import adjust_for_dividends
from dsc_datalake.datasets.provider_defects import QUARANTINE_CHOICES, quarantine

STOCK_DAILY_PRICES = "stock_daily_prices"
STOCK_CORPORATE_ACTIONS = "stock_corporate_actions"

YAHOO_SUFFIXES = {"NSE": ".NS", "BSE": ".BO"}
"""Yahoo writes NSE symbols as RELIANCE.NS and BSE symbols as RELIANCE.BO."""

DEFAULT_EXCHANGE = "NSE"
TICKER_PATTERN = re.compile(r"^[A-Z0-9&-]+$")
"""NSE and BSE symbols use capital letters, digits, & and -, e.g. M&M and BAJAJ-AUTO."""

INDIA_TIMEZONE = "Asia/Kolkata"
DAY_COMPLETE_AT = time(18, 30)
"""NSE normally closes at 15:30. Yahoo's final numbers for the day are usually in by 18:30.
Later sessions (Muhurat evenings, the 15:35 close from Aug 2026) delay this via session_segment."""

ADJUST_CHOICES = ("none", "total_return")
PRICE_BASIS = {
    "none": "provider_adjusted",
    "total_return": "provider_adjusted_yahoo_total_return",
}
"""Declared in the result's `attrs["price_basis"]` so later adjustment can't double-adjust."""


def clean_symbol(raw: str) -> str:
    """Turn a symbol as a person writes it into the standard form, e.g. "reliance" into "NSE:RELIANCE"."""
    text = raw.strip().upper()
    exchange = DEFAULT_EXCHANGE
    if ":" in text:
        exchange, text = (part.strip() for part in text.split(":", 1))
    else:
        for name, suffix in YAHOO_SUFFIXES.items():
            if text.endswith(suffix):
                exchange, text = name, text[: -len(suffix)]
                break
    if exchange not in YAHOO_SUFFIXES:
        raise ValueError(f"Unknown exchange {exchange!r} in {raw!r}; use NSE or BSE")
    if not TICKER_PATTERN.match(text):
        raise ValueError(f"{raw!r} doesn't look like an NSE or BSE stock symbol")
    return f"{exchange}:{text}"


def to_yahoo_ticker(symbol: str) -> str:
    """Write a symbol the way Yahoo does, e.g. "NSE:RELIANCE" becomes "RELIANCE.NS"."""
    exchange, ticker = clean_symbol(symbol).split(":")
    return ticker + YAHOO_SUFFIXES[exchange]


def clean_stock_key(key: dict[str, str]) -> dict[str, str]:
    return {"symbol": clean_symbol(key["symbol"])}


def nse_equity_session(key: dict[str, str]) -> str | None:
    """NSE symbols follow the NSE equity (CM) session; BSE keeps the fixed cutoff."""
    return "CM" if key["symbol"].startswith("NSE:") else None


def check_corporate_actions(frame: pd.DataFrame) -> list[Problem]:
    """Error: dividends can't be negative, and split ratios must be above zero."""
    bad = (frame["dividend"] < 0) | ~(frame["split_ratio"] > 0)
    if not bad.any():
        return []
    return [
        Problem("dividends must be zero or more, and split ratios above zero", True, frame[bad])
    ]


def adjust_prices_after_read(prices: pd.DataFrame, request: ReadRequest) -> pd.DataFrame:
    """Handles the `adjust` option of `lake.get("stock_daily_prices", ...)`.

    adjust="none" (the default) returns Yahoo's prices, which already include splits and bonus
    issues. adjust="total_return" also adjusts for dividends. Rows matching an approved Yahoo
    defect are dropped first, or kept and marked with quarantine="keep" (see provider_defects).
    """
    options = dict(request.options)
    adjust = options.pop("adjust", "none")
    mode = options.pop("quarantine", "drop")
    if options:
        raise TypeError(f"{STOCK_DAILY_PRICES} doesn't take these options: {sorted(options)}")
    if adjust not in ADJUST_CHOICES:
        raise ValueError(f"adjust must be one of {ADJUST_CHOICES}, not {adjust!r}")
    evidence = getattr(request.lake, "equity_evidence", None)
    if evidence is not None:
        prices = quarantine(prices, evidence, mode)
    elif mode not in QUARANTINE_CHOICES:
        raise ValueError(f"quarantine must be one of {QUARANTINE_CHOICES}, not {mode!r}")
    if adjust == "none" or prices.empty:
        prices.attrs["price_basis"] = PRICE_BASIS[adjust]
        return prices

    # The hook must not read today's actions alongside prices from another revision.
    reader = request.read_related or partial(
        request.lake.get, cache="normal" if request.cache == "refresh" else request.cache
    )
    actions = reader(
        STOCK_CORPORATE_ACTIONS,
        keys=prices["symbol"].unique().tolist(),
        start=prices["date"].min(),
        end=prices["date"].max(),
    )
    adjusted = adjust_for_dividends(prices, actions)
    adjusted.attrs["price_basis"] = PRICE_BASIS[adjust]
    if "defects" in prices.attrs:
        adjusted.attrs["defects"] = prices.attrs["defects"]
    return adjusted


stock_daily_prices = Dataset(
    name=STOCK_DAILY_PRICES,
    description=(
        "Daily open, high, low, close and volume for Indian stocks. Prices include splits and "
        "bonus issues, not dividends; pass adjust='total_return' to include dividends too."
    ),
    columns=pa.schema(
        [
            ("symbol", pa.string()),
            ("date", pa.date32()),
            ("open", pa.float64()),
            ("high", pa.float64()),
            ("low", pa.float64()),
            ("close", pa.float64()),
            ("volume", pa.int64()),
        ]
    ),
    key_columns=["symbol"],
    unique_columns=["symbol", "date"],
    cache_mode=CacheMode.DATE_RANGE,
    version=2,
    date_column="date",
    market_timezone=INDIA_TIMEZONE,
    day_complete_at=DAY_COMPLETE_AT,
    session_segment=nse_equity_session,
    settle_days=2,
    # Yahoo rewrites all past prices after a split or bonus issue, so stored closes are
    # compared with re-fetched ones, and everything is fetched again if they differ.
    keep_one_continuous_range=True,
    history_check_columns=["close"],
    fetched_with=[STOCK_CORPORATE_ACTIONS],
    clean_key=clean_stock_key,
    checks=[
        check_prices_are_positive,
        check_high_is_not_below_low,
        warn_about_zero_volume,
        warn_about_open_or_close_outside_high_low,
        warn_about_big_jumps,
    ],
    after_read=adjust_prices_after_read,
)

stock_corporate_actions = Dataset(
    name=STOCK_CORPORATE_ACTIONS,
    description=(
        "Dividends and splits for Indian stocks, one row per day with an action. Bonus issues "
        "show up as splits (a 1:1 bonus is a split ratio of 2). split_ratio is 1.0 when there "
        "was no split that day, and dividend is 0.0 when there was no dividend."
    ),
    columns=pa.schema(
        [
            ("symbol", pa.string()),
            ("date", pa.date32()),
            ("dividend", pa.float64()),
            ("split_ratio", pa.float64()),
        ]
    ),
    key_columns=["symbol"],
    unique_columns=["symbol", "date"],
    cache_mode=CacheMode.DATE_RANGE,
    date_column="date",
    market_timezone=INDIA_TIMEZONE,
    day_complete_at=DAY_COMPLETE_AT,
    session_segment=nse_equity_session,
    settle_days=2,
    keep_one_continuous_range=True,
    fetched_with=[STOCK_DAILY_PRICES],
    clean_key=clean_stock_key,
    checks=[check_corporate_actions],
)
