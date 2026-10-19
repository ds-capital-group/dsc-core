"""Built-in Indian datasets: daily prices/actions, dated identities and NSE sessions."""

from __future__ import annotations

from typing import TYPE_CHECKING

from dsc_datalake.datasets.exchange_calendar import EXCHANGE_CALENDAR, exchange_calendar
from dsc_datalake.datasets.indian_stocks import (
    STOCK_CORPORATE_ACTIONS,
    STOCK_DAILY_PRICES,
    stock_corporate_actions,
    stock_daily_prices,
)
from dsc_datalake.datasets.security_master import SECURITY_MASTER, security_master

if TYPE_CHECKING:
    from dsc_datalake.data_lake import DataLake

__all__ = [
    "EXCHANGE_CALENDAR",
    "exchange_calendar",
    "SECURITY_MASTER",
    "security_master",
    "STOCK_CORPORATE_ACTIONS",
    "STOCK_DAILY_PRICES",
    "add_built_in_datasets",
    "stock_corporate_actions",
    "stock_daily_prices",
]


def add_built_in_datasets(lake: DataLake) -> None:
    """Add Yahoo daily prices/actions and official NSE identity and session evidence."""
    # Imported here because the Yahoo source itself imports from this package.
    from dsc_datalake.sources.yahoo_finance import YahooFinanceSource

    yahoo = YahooFinanceSource()
    lake.add_dataset(stock_daily_prices, yahoo)
    lake.add_dataset(stock_corporate_actions, yahoo)

    from dsc_datalake.sources.nse_security_master import NseSecurityMasterSource

    lake.add_dataset(security_master, NseSecurityMasterSource(clock=lake._clock))

    from dsc_datalake.sources.nse_exchange_calendar import NseExchangeCalendarSource

    lake.add_dataset(exchange_calendar, NseExchangeCalendarSource())
