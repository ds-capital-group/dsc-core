"""Live tests against the real Yahoo Finance website.

They are skipped by default. Run them with:  uv run pytest -m live

They check the things the lake relies on about Yahoo's data, which unit tests can't.
"""

from datetime import date

import pandas as pd
import pytest

from dsc_datalake import DataLake, FetchFailedError, UnknownKeyError

pytestmark = pytest.mark.live


@pytest.fixture
def lake(tmp_path):
    return DataLake(root=tmp_path / "lake")


def test_prices_have_the_expected_columns_and_india_dates(lake):
    prices = lake.get_stock_prices(["RELIANCE"], start="2024-10-21", end="2024-10-31")
    assert prices.columns.tolist() == [
        "symbol",
        "date",
        "open",
        "high",
        "low",
        "close",
        "volume",
        "fetched_at",
    ]
    days = prices["date"].dt.date.tolist()
    assert date(2024, 10, 28) in days  # a Monday that NSE traded
    assert all(day.weekday() < 5 for day in days)  # a shift to UTC would put rows on Sundays


def test_a_bonus_issue_shows_as_a_split_and_past_prices_are_adjusted(lake):
    # Reliance's 1:1 bonus issue went ex on 28 October 2024; the share price halved that day.
    prices = lake.get_stock_prices(["RELIANCE"], start="2024-10-21", end="2024-10-31")
    actions = lake.get(
        "stock_corporate_actions", keys="RELIANCE", start="2024-10-21", end="2024-10-31"
    )
    bonus = actions[actions["date"] == pd.Timestamp("2024-10-28")]
    assert bonus["split_ratio"].tolist() == [2.0]
    close = prices.set_index("date")["close"]
    # Yahoo's close is adjusted for the bonus, so there is no 50% drop between these two days.
    assert close[pd.Timestamp("2024-10-28")] / close[pd.Timestamp("2024-10-25")] > 0.9


def test_an_unknown_symbol_fails_clearly_and_stores_nothing(lake):
    with pytest.raises(FetchFailedError) as raised:
        lake.get_stock_prices(["NOSUCHSTOCK123"], start="2024-01-01", end="2024-01-31")
    assert isinstance(raised.value.failures["NSE:NOSUCHSTOCK123"], UnknownKeyError)
    assert lake.summary("stock_daily_prices").empty


def test_days_before_a_listing_are_stored_as_empty(lake):
    # LIC listed on NSE on 17 May 2022.
    before_listing = lake.get_stock_prices(["LICI"], start="2022-01-01", end="2022-03-31")
    assert before_listing.empty
    again = lake.get_stock_prices(["LICI"], start="2022-01-01", end="2022-03-31", cache="offline")
    assert again.empty
