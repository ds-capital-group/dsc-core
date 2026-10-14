"""Datasets that come with the lake: daily prices and corporate actions for Indian stocks."""

from __future__ import annotations

from typing import TYPE_CHECKING

from dsc_datalake.datasets.indian_stocks import (
    STOCK_CORPORATE_ACTIONS,
    STOCK_DAILY_PRICES,
    stock_corporate_actions,
    stock_daily_prices,
)

if TYPE_CHECKING:
    from dsc_datalake.data_lake import DataLake

__all__ = [
    "STOCK_CORPORATE_ACTIONS",
    "STOCK_DAILY_PRICES",
    "add_built_in_datasets",
    "stock_corporate_actions",
    "stock_daily_prices",
]


def add_built_in_datasets(lake: DataLake) -> None:
    """Add the built-in datasets to `lake`, filled from Yahoo Finance."""
    # Imported here because the Yahoo source itself imports from this package.
    from dsc_datalake.sources.yahoo_finance import YahooFinanceSource

    yahoo = YahooFinanceSource()
    lake.add_dataset(stock_daily_prices, yahoo)
    lake.add_dataset(stock_corporate_actions, yahoo)
