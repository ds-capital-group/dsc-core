"""YahooFinanceSource: Indian stock prices and corporate actions from Yahoo Finance, via yfinance.

Yahoo Finance is free but unofficial, and its terms allow personal use only. It's fine for
building and research; switch to a licensed source before trading real money.
"""

from __future__ import annotations

import threading
import time
from datetime import date

import numpy as np
import pandas as pd

from dsc_datalake.datasets.indian_stocks import (
    INDIA_TIMEZONE,
    STOCK_CORPORATE_ACTIONS,
    STOCK_DAILY_PRICES,
    to_yahoo_ticker,
)
from dsc_datalake.date_ranges import ONE_DAY
from dsc_datalake.sources.source import (
    FetchRequest,
    FetchResult,
    Source,
    SourceError,
    TemporarySourceError,
    UnknownKeyError,
    retry_with_backoff,
)

PRICE_COLUMNS = ["symbol", "date", "open", "high", "low", "close", "volume"]
ACTION_COLUMNS = ["symbol", "date", "dividend", "split_ratio"]


class YahooFinanceSource(Source):
    """Fills the stock_daily_prices and stock_corporate_actions datasets from Yahoo Finance."""

    name = "yahoo_finance"

    def __init__(
        self,
        *,
        seconds_between_calls: float = 0.5,
        attempts: int = 4,
        first_retry_wait_seconds: float = 2.0,
        repair: bool = False,
    ):
        """
        Args:
            seconds_between_calls: The smallest gap between two calls to Yahoo, to stay under
                its rate limit.
            attempts: How many times to try a call before giving up on rate limits and network
                errors.
            first_retry_wait_seconds: The wait before the first retry. It doubles on each retry.
            repair: Let yfinance try to fix known Yahoo data errors. Off by default because it
                changes the data (and needs scipy installed). It is part of `settings()`, so
                switching it on makes stored data be fetched again rather than mixed.
        """
        self.seconds_between_calls = seconds_between_calls
        self.attempts = attempts
        self.first_retry_wait_seconds = first_retry_wait_seconds
        self.repair = repair
        self._turn_lock = threading.Lock()
        self._next_call_at = 0.0

    def settings(self) -> dict[str, bool]:
        return {"repair": self.repair}

    def fetch(self, request: FetchRequest) -> FetchResult:
        unknown = set(request.datasets) - {STOCK_DAILY_PRICES, STOCK_CORPORATE_ACTIONS}
        if unknown:
            raise SourceError(f"{self.name} can't fill {sorted(unknown)}")
        if request.start is None or request.end is None:
            raise SourceError(f"{self.name} needs a start and an end date")

        symbol = request.key["symbol"]
        history = retry_with_backoff(
            lambda: self._download(symbol, request.start, request.end),
            attempts=self.attempts,
            first_wait_seconds=self.first_retry_wait_seconds,
            description=f"Yahoo Finance for {symbol}",
        )
        prices, actions = split_history(history, symbol)
        tables = {STOCK_DAILY_PRICES: prices, STOCK_CORPORATE_ACTIONS: actions}
        return FetchResult(
            {name: tables[name] for name in request.datasets},
            raw_payload=history.to_json(orient="table", date_format="iso").encode(),
            raw_media_type="application/json; representation=yfinance-history-dataframe",
            source_uri=f"https://finance.yahoo.com/quote/{to_yahoo_ticker(symbol)}/history/",
            completeness_evidence=None,  # Yahoo supplies no exchange-session completeness proof.
        )

    def _download(self, symbol: str, start: date, end: date) -> pd.DataFrame:
        """Make one call to Yahoo, and turn yfinance's errors into the lake's error types."""
        # Imported here so that `import dsc_datalake` stays quick.
        import yfinance as yf
        from yfinance.exceptions import (
            YFDataException,
            YFPricesMissingError,
            YFRateLimitError,
            YFTzMissingError,
        )

        # Make yfinance raise its errors. By default it logs them and returns an empty table,
        # which looks exactly like "no data" and could be stored as if it were true.
        yf.config.debug.hide_exceptions = False
        _forget_yfinance_memory_cache()
        self._wait_for_turn()

        ticker = to_yahoo_ticker(symbol)
        try:
            return yf.Ticker(ticker).history(
                start=start.isoformat(),
                # Yahoo leaves out the end day, so ask for one day more.
                end=(end + ONE_DAY).isoformat(),
                interval="1d",
                # This must be False. yfinance's default adjusts prices for dividends, and those
                # numbers change every time a dividend is paid. Dividends are adjusted for when
                # reading instead (adjust="total_return").
                auto_adjust=False,
                actions=True,
                repair=self.repair,
            )
        except YFPricesMissingError:
            # Yahoo answered, but has no prices for these days (e.g. before the stock was listed).
            return pd.DataFrame()
        except YFTzMissingError as error:
            # Yahoo doesn't know this symbol at all.
            raise UnknownKeyError(f"Yahoo Finance doesn't know {ticker}") from error
        except (YFRateLimitError, YFDataException) as error:
            raise TemporarySourceError(
                f"Yahoo Finance is rate-limiting or down: {error}"
            ) from error
        except OSError as error:
            # Network problems. The errors of both curl_cffi and requests are OSErrors.
            raise TemporarySourceError(f"couldn't reach Yahoo Finance: {error}") from error
        except Exception as error:
            raise SourceError(f"unexpected error from yfinance for {ticker}: {error!r}") from error

    def _wait_for_turn(self) -> None:
        """Keep at least `seconds_between_calls` between calls, across all threads."""
        with self._turn_lock:
            wait = self._next_call_at - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            self._next_call_at = time.monotonic() + self.seconds_between_calls


def split_history(history: pd.DataFrame, symbol: str) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Split yfinance's table into a prices table and a corporate actions table.

    yfinance returns one row per day with Open, High, Low, Close, Adj Close, Volume, Dividends
    and Stock Splits. Close is adjusted for splits and bonus issues, but not for dividends.
    Adj Close is left out on purpose: Yahoo changes it after every dividend.
    """
    if history.empty:
        return pd.DataFrame(columns=PRICE_COLUMNS), pd.DataFrame(columns=ACTION_COLUMNS)

    days = trading_days(history.index)
    prices = pd.DataFrame(
        {
            "symbol": symbol,
            "date": days,
            "open": history["Open"].to_numpy(),
            "high": history["High"].to_numpy(),
            "low": history["Low"].to_numpy(),
            "close": history["Close"].to_numpy(),
            "volume": history["Volume"].to_numpy(),
        }
    )
    # Rows without a close only carry a dividend or split, so they belong to actions only.
    prices = prices.loc[history["Close"].notna().to_numpy()]

    dividends = history["Dividends"].fillna(0.0).to_numpy()
    splits = history["Stock Splits"].fillna(0.0).to_numpy()
    actions = pd.DataFrame(
        {
            "symbol": symbol,
            "date": days,
            "dividend": dividends,
            # Yahoo writes 0 when there was no split; we write 1.0, which means "no change".
            "split_ratio": np.where(splits != 0, splits, 1.0),
        }
    )
    actions = actions.loc[(dividends != 0) | (splits != 0)]
    return prices.reset_index(drop=True), actions.reset_index(drop=True)


def trading_days(index: pd.Index) -> pd.DatetimeIndex:
    """The trading day of each row, as midnight timestamps without a time zone.

    yfinance stamps daily rows at midnight India time. The day is taken in India time on purpose:
    converting to UTC first would turn midnight on the 2nd into 18:30 on the 1st, moving every
    row back by a day.
    """
    stamps = pd.DatetimeIndex(index)
    if stamps.tz is not None:
        stamps = stamps.tz_convert(INDIA_TIMEZONE).tz_localize(None)
    return stamps.normalize()


def _forget_yfinance_memory_cache() -> None:
    """Clear the answers yfinance keeps in memory.

    yfinance remembers its answers for past date ranges for as long as the program runs. We want
    Yahoo's current answer every time (for example, to notice that it rewrote history after a
    split), so that memory is cleared before each call. This relies on a yfinance internal, so it
    quietly does nothing if yfinance changes.
    """
    try:
        from yfinance.data import YfData

        YfData.cache_get.cache_clear()
    except (ImportError, AttributeError):
        pass
