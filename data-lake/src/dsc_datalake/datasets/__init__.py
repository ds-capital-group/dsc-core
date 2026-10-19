"""Built-in Indian stock datasets: Yahoo daily prices/actions and Kite candles."""

from __future__ import annotations

from typing import TYPE_CHECKING

from dsc_datalake.datasets.indian_stocks import (
    STOCK_CORPORATE_ACTIONS,
    STOCK_DAILY_PRICES,
    stock_corporate_actions,
    stock_daily_prices,
)
from dsc_datalake.datasets.stock_candles import STOCK_PRICE_CANDLES, stock_price_candles

if TYPE_CHECKING:
    from dsc_datalake.data_lake import DataLake

__all__ = [
    "STOCK_CORPORATE_ACTIONS",
    "STOCK_DAILY_PRICES",
    "STOCK_PRICE_CANDLES",
    "stock_price_candles",
    "add_built_in_datasets",
    "stock_corporate_actions",
    "stock_daily_prices",
]


def add_built_in_datasets(lake: DataLake) -> None:
    """Add Yahoo daily prices/actions and read-only Kite historical candles."""
    # Imported here because the Yahoo source itself imports from this package.
    from dsc_datalake.sources.kite_connect import KiteConnectSource
    from dsc_datalake.sources.yahoo_finance import YahooFinanceSource

    yahoo = YahooFinanceSource()
    lake.add_dataset(stock_daily_prices, yahoo)
    lake.add_dataset(stock_corporate_actions, yahoo)

    lake.add_dataset(stock_price_candles, KiteConnectSource())
