"""Tests for the Indian stock datasets: symbols, dividend adjustment and the Yahoo Finance source.

Yahoo itself is replaced by fakes here, so these tests never touch the network.
See test_yahoo_live.py for tests against the real website.
"""

import logging
from datetime import date, timedelta

import numpy as np
import pandas as pd
import pytest
import yfinance
from yfinance.exceptions import YFPricesMissingError, YFRateLimitError, YFTzMissingError

from dsc_datalake import (
    FetchRequest,
    FetchResult,
    MigrationError,
    Source,
    SourceError,
    TemporarySourceError,
    UnknownKeyError,
)
from dsc_datalake.datasets import (
    CORPORATE_ACTION_NOTICES,
    CORPORATE_ACTION_OBSERVATION_LOG,
    CORPORATE_ACTION_OBSERVATIONS,
    EXCHANGE_CALENDAR,
    NSE_CM_BHAVCOPY,
    SECURITY_MASTER,
    STOCK_CORPORATE_ACTIONS,
    STOCK_DAILY_PRICES,
    stock_corporate_actions,
    stock_daily_prices,
)
from dsc_datalake.datasets.dividend_adjustment import adjust_for_dividends
from dsc_datalake.datasets.indian_stocks import clean_symbol, to_yahoo_ticker
from dsc_datalake.sources.yahoo_finance import YahooFinanceSource, split_history

BOTH_DATASETS = (STOCK_DAILY_PRICES, STOCK_CORPORATE_ACTIONS)

# ----- Symbols -----


@pytest.mark.parametrize(
    ("written", "standard"),
    [
        ("reliance", "NSE:RELIANCE"),
        (" NSE:tcs ", "NSE:TCS"),
        ("bse:reliance", "BSE:RELIANCE"),
        ("M&M.NS", "NSE:M&M"),
        ("RELIANCE.BO", "BSE:RELIANCE"),
        ("BAJAJ-AUTO", "NSE:BAJAJ-AUTO"),
        ("BSE:500325", "BSE:500325"),
    ],
)
def test_clean_symbol(written, standard):
    assert clean_symbol(written) == standard


@pytest.mark.parametrize("written", ["NYSE:IBM", "", "RELI ANCE", "NSE:", "TCS.L"])
def test_clean_symbol_refuses_what_is_not_an_indian_symbol(written):
    with pytest.raises(ValueError):
        clean_symbol(written)


def test_yahoo_tickers():
    assert to_yahoo_ticker("NSE:M&M") == "M&M.NS"
    assert to_yahoo_ticker("BSE:RELIANCE") == "RELIANCE.BO"


# ----- Dividend adjustment -----


def five_days_of_prices(closes=(100.0, 102.0, 98.0, 99.0, 101.0), symbol="NSE:TCS"):
    dates = pd.to_datetime(["2025-01-01", "2025-01-02", "2025-01-03", "2025-01-06", "2025-01-07"])
    closes = list(closes)
    return pd.DataFrame(
        {
            "symbol": symbol,
            "date": dates[: len(closes)],
            "open": closes,
            "high": closes,
            "low": closes,
            "close": closes,
            "volume": 1000,
        }
    )


def dividends(*rows, symbol="NSE:TCS"):
    """Corporate actions with dividends only, e.g. dividends(("2025-01-03", 2.0))."""
    return pd.DataFrame(
        {
            "symbol": symbol,
            "date": pd.to_datetime([day for day, _ in rows]),
            "dividend": [amount for _, amount in rows],
            "split_ratio": 1.0,
        }
    )


def test_no_dividends_means_no_change():
    prices = five_days_of_prices()
    pd.testing.assert_frame_equal(adjust_for_dividends(prices, dividends()), prices)


def test_prices_before_a_dividend_are_scaled_down():
    adjusted = adjust_for_dividends(five_days_of_prices(), dividends(("2025-01-03", 2.0)))
    factor = 1 - 2.0 / 102.0  # dividend / close on the day before the ex-date
    assert adjusted["close"].tolist() == pytest.approx(
        [100.0 * factor, 102.0 * factor, 98.0, 99.0, 101.0]
    )


def test_several_dividends_multiply():
    adjusted = adjust_for_dividends(
        five_days_of_prices(), dividends(("2025-01-03", 2.0), ("2025-01-07", 1.0))
    )
    first, second = 1 - 2.0 / 102.0, 1 - 1.0 / 99.0
    assert adjusted["close"].tolist() == pytest.approx(
        [100.0 * first * second, 102.0 * first * second, 98.0 * second, 99.0 * second, 101.0]
    )


def test_a_dividend_on_the_first_day_changes_nothing_inside_the_window():
    prices = five_days_of_prices()
    adjusted = adjust_for_dividends(prices, dividends(("2025-01-01", 5.0)))
    assert adjusted["close"].tolist() == prices["close"].tolist()


def test_a_dividend_on_a_holiday_counts_from_the_next_trading_day():
    # 4 January 2025 was a Saturday; the price drop shows on Monday the 6th.
    adjusted = adjust_for_dividends(five_days_of_prices(), dividends(("2025-01-04", 1.0)))
    factor = 1 - 1.0 / 98.0
    assert adjusted["close"].tolist() == pytest.approx(
        [100.0 * factor, 102.0 * factor, 98.0 * factor, 99.0, 101.0]
    )


def test_returns_do_not_depend_on_where_the_window_ends():
    actions = dividends(("2025-01-03", 2.0))
    long_window = adjust_for_dividends(five_days_of_prices(), actions)
    short_window = adjust_for_dividends(five_days_of_prices().head(4), actions)
    long_returns = long_window["close"].pct_change().head(4)
    short_returns = short_window["close"].pct_change()
    np.testing.assert_allclose(long_returns.to_numpy(), short_returns.to_numpy())


def test_each_symbol_is_adjusted_with_its_own_dividends():
    prices = pd.concat([five_days_of_prices(), five_days_of_prices(symbol="NSE:INFY")])
    adjusted = adjust_for_dividends(prices, dividends(("2025-01-03", 2.0), symbol="NSE:INFY"))
    assert adjusted[adjusted["symbol"] == "NSE:TCS"]["close"].tolist() == [
        100.0,
        102.0,
        98.0,
        99.0,
        101.0,
    ]
    assert adjusted[adjusted["symbol"] == "NSE:INFY"]["close"].iloc[0] < 100.0


# ----- Turning yfinance's table into our two tables -----


def yahoo_history(days, closes, dividends_paid, splits):
    """A table shaped like yfinance's: rows stamped at midnight India time."""
    index = pd.DatetimeIndex(pd.to_datetime(days)).tz_localize("Asia/Kolkata")
    index.name = "Date"
    return pd.DataFrame(
        {
            "Open": closes,
            "High": closes,
            "Low": closes,
            "Close": closes,
            "Adj Close": closes,
            "Volume": [1000] * len(days),
            "Dividends": dividends_paid,
            "Stock Splits": splits,
        },
        index=index,
    )


def test_split_history_keeps_india_dates_and_separates_actions():
    history = yahoo_history(
        days=["2024-10-24", "2024-10-25", "2024-10-26", "2024-10-28"],
        closes=[100.0, 101.0, np.nan, 50.0],  # the 26th only carries a dividend
        dividends_paid=[0.0, 5.0, 1.0, 0.0],
        splits=[0.0, 0.0, 0.0, 2.0],
    )
    prices, actions = split_history(history, "NSE:RELIANCE")
    assert prices["date"].dt.date.tolist() == [
        date(2024, 10, 24),
        date(2024, 10, 25),
        date(2024, 10, 28),
    ]
    assert actions["date"].dt.date.tolist() == [
        date(2024, 10, 25),
        date(2024, 10, 26),
        date(2024, 10, 28),
    ]
    assert actions["dividend"].tolist() == [5.0, 1.0, 0.0]
    assert actions["split_ratio"].tolist() == [1.0, 1.0, 2.0]
    assert set(prices.columns) == {"symbol", "date", "open", "high", "low", "close", "volume"}


def test_split_history_of_nothing_is_two_empty_tables():
    prices, actions = split_history(pd.DataFrame(), "NSE:TCS")
    assert prices.empty and actions.empty


# ----- YahooFinanceSource, with yfinance replaced by a fake -----


class FakeTicker:
    """Stands in for yfinance.Ticker. Each call to history() takes the next planned outcome."""

    outcomes: list = []
    calls: list = []

    def __init__(self, ticker):
        self.ticker = ticker

    def history(self, **arguments):
        FakeTicker.calls.append({"ticker": self.ticker, **arguments})
        outcome = FakeTicker.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


@pytest.fixture
def fake_yahoo(monkeypatch):
    FakeTicker.outcomes = []
    FakeTicker.calls = []
    monkeypatch.setattr(yfinance, "Ticker", FakeTicker)
    return FakeTicker


@pytest.fixture
def yahoo_source():
    return YahooFinanceSource(seconds_between_calls=0, first_retry_wait_seconds=0, attempts=3)


def request_for(symbol="NSE:RELIANCE", start=date(2024, 10, 24), end=date(2024, 10, 28)):
    return FetchRequest(datasets=BOTH_DATASETS, key={"symbol": symbol}, start=start, end=end)


def test_the_source_asks_yahoo_the_right_way(fake_yahoo, yahoo_source):
    fake_yahoo.outcomes = [yahoo_history(["2024-10-24"], [100.0], [0.0], [0.0])]
    result = yahoo_source.fetch(request_for())
    call = fake_yahoo.calls[0]
    assert call["ticker"] == "RELIANCE.NS"
    assert call["start"] == "2024-10-24"
    assert call["end"] == "2024-10-29"  # Yahoo leaves out the end day
    assert call["auto_adjust"] is False
    assert call["actions"] is True
    assert set(result.tables) == set(BOTH_DATASETS)
    assert yfinance.config.debug.hide_exceptions is False


def test_no_prices_in_range_is_an_empty_answer(fake_yahoo, yahoo_source):
    fake_yahoo.outcomes = [YFPricesMissingError("RELIANCE.NS", "")]
    result = yahoo_source.fetch(request_for())
    assert all(table.empty for table in result.tables.values())


def test_an_unknown_symbol_is_an_unknown_key(fake_yahoo, yahoo_source):
    fake_yahoo.outcomes = [YFTzMissingError("NOPE.NS")]
    with pytest.raises(UnknownKeyError):
        yahoo_source.fetch(request_for("NSE:NOPE"))


def test_rate_limits_are_retried(fake_yahoo, yahoo_source, caplog):
    fake_yahoo.outcomes = [
        YFRateLimitError(),
        OSError("connection reset"),
        yahoo_history(["2024-10-24"], [100.0], [0.0], [0.0]),
    ]
    with caplog.at_level(logging.INFO, logger="dsc_datalake"):
        result = yahoo_source.fetch(request_for())
    assert len(fake_yahoo.calls) == 3
    assert "retrying" in caplog.text
    assert len(result.tables[STOCK_DAILY_PRICES]) == 1


def test_giving_up_after_the_last_attempt(fake_yahoo, yahoo_source):
    fake_yahoo.outcomes = [YFRateLimitError()] * 3
    with pytest.raises(TemporarySourceError):
        yahoo_source.fetch(request_for())
    assert len(fake_yahoo.calls) == 3


def test_unexpected_errors_are_not_retried(fake_yahoo, yahoo_source):
    fake_yahoo.outcomes = [ValueError("something odd")]
    with pytest.raises(SourceError, match="something odd"):
        yahoo_source.fetch(request_for())
    assert len(fake_yahoo.calls) == 1


def test_repair_is_part_of_the_settings():
    assert YahooFinanceSource().settings() == {"repair": False}
    assert YahooFinanceSource(repair=True).settings() == {"repair": True}


# ----- The stock datasets inside a DataLake, with a fake source -----


class FakeStockSource(Source):
    """Weekday prices that rise by 1 a day, and a 4.0 dividend on 6 January 2025.

    Set `split_on` to pretend a 1:1 bonus issue happened: Yahoo then halves every earlier price.
    """

    name = "fake_stocks"

    def __init__(self):
        self.calls: list[FetchRequest] = []
        self.split_on: date | None = None

    def fetch(self, request: FetchRequest) -> FetchResult:
        self.calls.append(request)
        weekdays = [
            request.start + timedelta(days=offset)
            for offset in range((request.end - request.start).days + 1)
            if (request.start + timedelta(days=offset)).weekday() < 5
        ]
        closes = [100.0 + day.toordinal() - date(2025, 1, 1).toordinal() for day in weekdays]
        if self.split_on is not None:
            closes = [
                close / 2 if day < self.split_on else close
                for day, close in zip(weekdays, closes, strict=True)
            ]
        symbol = request.key["symbol"]
        prices = pd.DataFrame(
            {
                "symbol": symbol,
                "date": weekdays,
                "open": closes,
                "high": closes,
                "low": closes,
                "close": closes,
                "volume": 1000,
            }
        )
        action_rows = []
        if request.start <= date(2025, 1, 6) <= request.end:
            action_rows.append((date(2025, 1, 6), 4.0, 1.0))
        if self.split_on is not None and request.start <= self.split_on <= request.end:
            action_rows.append((self.split_on, 0.0, 2.0))
        actions = pd.DataFrame(action_rows, columns=["date", "dividend", "split_ratio"])
        actions.insert(0, "symbol", symbol)
        tables = {STOCK_DAILY_PRICES: prices, STOCK_CORPORATE_ACTIONS: actions}
        return FetchResult({name: tables[name] for name in request.datasets})


@pytest.fixture
def stock_source():
    return FakeStockSource()


@pytest.fixture
def stock_lake(make_lake, clock, stock_source):
    clock.set_india_time(2025, 2, 1)
    lake = make_lake()
    lake.add_dataset(stock_daily_prices, stock_source)
    lake.add_dataset(stock_corporate_actions, stock_source)
    return lake


def test_symbols_are_cleaned_and_prices_come_back(stock_lake):
    prices = stock_lake.get_yahoo_prices(["reliance"], start="2025-01-01", end="2025-01-10")
    assert prices["symbol"].unique().tolist() == ["NSE:RELIANCE"]
    assert prices["date"].dt.date.tolist()[:3] == [
        date(2025, 1, 1),
        date(2025, 1, 2),
        date(2025, 1, 3),
    ]


def test_total_return_prices_use_the_stored_dividends(stock_lake, stock_source):
    plain = stock_lake.get_yahoo_prices(["TCS"], start="2025-01-01", end="2025-01-10")
    adjusted = stock_lake.get_yahoo_prices(
        ["TCS"], start="2025-01-01", end="2025-01-10", adjust="total_return"
    )
    assert len(stock_source.calls) == 1  # the dividends were saved with the prices
    before_dividend = plain["date"] < pd.Timestamp("2025-01-06")
    assert (adjusted.loc[before_dividend, "close"] < plain.loc[before_dividend, "close"]).all()
    assert (
        adjusted.loc[~before_dividend, "close"].tolist()
        == plain.loc[~before_dividend, "close"].tolist()
    )


def test_refreshing_adjusted_prices_fetches_once(stock_lake, stock_source):
    stock_lake.get_yahoo_prices(["TCS"], start="2025-01-01", end="2025-01-10")
    stock_lake.get_yahoo_prices(
        ["TCS"], start="2025-01-01", end="2025-01-10", adjust="total_return", cache="refresh"
    )
    assert len(stock_source.calls) == 2  # the refresh fetched prices and dividends in one call


def test_unknown_adjust_options_are_refused(stock_lake):
    with pytest.raises(ValueError, match="adjust must be"):
        stock_lake.get_yahoo_prices(
            ["TCS"], start="2025-01-01", end="2025-01-10", adjust="dividends"
        )
    with pytest.raises(TypeError, match="options"):
        stock_lake.get(
            "stock_daily_prices", keys="TCS", start="2025-01-01", end="2025-01-10", colour="red"
        )


def yahoo_defect(close, *, state="fact", day="2025-01-03"):
    from evidence_fixtures import fact

    return fact(
        "yahoo_tcs_defect",
        "provider_defect",
        {
            "source": "yahoo",
            "symbol": "NSE:TCS",
            "date": day,
            "fingerprint": {"close": close, "volume": 1000},
            "payload_sha256": "b" * 64,
            "alternative_evidence_sha256": "c" * 64,
            "session_status": "open",
            "resolution": "open",
        },
        state=state,
    )


def defect_lake(make_lake, clock, source, *facts):
    from evidence_fixtures import evidence

    clock.set_india_time(2025, 2, 1)
    lake = make_lake(equity_evidence=evidence(*facts))
    lake.add_dataset(stock_daily_prices, source)
    lake.add_dataset(stock_corporate_actions, source)
    return lake


def test_rows_matching_an_approved_yahoo_defect_are_dropped_or_marked(
    make_lake, clock, stock_source
):
    lake = defect_lake(make_lake, clock, stock_source, yahoo_defect(102.0))
    window = dict(start="2025-01-01", end="2025-01-10")
    dropped = lake.get_yahoo_prices(["TCS"], **window)
    assert pd.Timestamp("2025-01-03") not in set(dropped["date"])
    assert dropped.attrs["defects"]["status"].tolist() == ["dropped"]
    kept = lake.get_yahoo_prices(["TCS"], quarantine="keep", **window)
    marked = kept.set_index("date")["provider_defect"]
    assert marked["2025-01-03"] == "yahoo_tcs_defect" and marked.drop("2025-01-03").isna().all()
    total = lake.get_yahoo_prices(["TCS"], adjust="total_return", **window)
    assert len(total) == len(dropped) and len(total.attrs["defects"]) == 1
    assert lake.provider_defects(["TCS"], **window)["fact_id"].tolist() == ["yahoo_tcs_defect"]
    assert len(stock_source.calls) == 1
    with pytest.raises(ValueError, match="quarantine must be"):
        lake.get_yahoo_prices(["TCS"], quarantine="mark", **window)


def test_a_corrected_row_is_kept_and_the_defect_is_reported(make_lake, clock, stock_source, caplog):
    lake = defect_lake(make_lake, clock, stock_source, yahoo_defect(55.5))
    with caplog.at_level(logging.WARNING, logger="dsc_datalake"):
        prices = lake.get_yahoo_prices(["TCS"], start="2025-01-01", end="2025-01-10")
    assert pd.Timestamp("2025-01-03") in set(prices["date"])
    assert prices.attrs["defects"]["status"].tolist() == ["not_reproduced"]
    assert any(getattr(r, "event", None) == "defect_not_reproduced" for r in caplog.records)


def test_an_unapproved_defect_changes_nothing(make_lake, clock, stock_source):
    lake = defect_lake(make_lake, clock, stock_source, yahoo_defect(102.0, state="lead"))
    prices = lake.get_yahoo_prices(["TCS"], start="2025-01-01", end="2025-01-10")
    assert pd.Timestamp("2025-01-03") in set(prices["date"]) and prices.attrs["defects"].empty


def test_a_bonus_issue_refetches_the_whole_history(stock_lake, stock_source, clock, caplog):
    stock_lake.get_yahoo_prices(["TCS"], start="2025-01-01", end="2025-01-20")
    stock_source.split_on = date(2025, 1, 27)  # Yahoo halves every earlier price
    with caplog.at_level(logging.WARNING, logger="dsc_datalake"):
        prices = stock_lake.get_yahoo_prices(["TCS"], start="2025-01-01", end="2025-01-31")
    assert "history_rewritten" in caplog.text
    jan_2 = prices.loc[prices["date"] == pd.Timestamp("2025-01-02"), "close"].item()
    assert jan_2 == 101.0 / 2  # every stored price is on the new basis
    actions = stock_lake.get(
        "stock_corporate_actions", keys="TCS", start="2025-01-01", end="2025-01-31"
    )
    assert actions["split_ratio"].tolist() == [1.0, 2.0]


def test_built_in_datasets_are_added_by_default(tmp_path):
    from dsc_datalake import DataLake

    lake = DataLake(root=tmp_path)
    assert lake.list_datasets()["dataset"].tolist() == [
        STOCK_DAILY_PRICES,
        STOCK_CORPORATE_ACTIONS,
        SECURITY_MASTER,
        "nse_symbol_changes",
        EXCHANGE_CALENDAR,
        CORPORATE_ACTION_OBSERVATIONS,
        CORPORATE_ACTION_NOTICES,
        CORPORATE_ACTION_OBSERVATION_LOG,
        NSE_CM_BHAVCOPY,
        "nse_fo_contract_master",
        "nse_fo_session_contracts",
    ]
    assert set(lake.list_datasets()["source"]) == {
        "yahoo_finance",
        "nse_security_master",
        "nse_symbol_changes",
        "nse_exchange_calendar",
        "nse_corporate_actions",
        "nse_bhavcopy",
        "nse_fo_contract_master",
        "nse_fo_session_contracts",
    }


def test_total_return_uses_the_pinned_actions_not_current_actions(make_lake, monkeypatch, clock):
    source = YahooFinanceSource(seconds_between_calls=0)
    history = yahoo_history(
        ["2025-01-01", "2025-01-02", "2025-01-03"],
        [100.0, 100.0, 100.0],
        [0.0, 0.0, 2.0],
        [0.0, 0.0, 0.0],
    )
    monkeypatch.setattr(source, "_download", lambda *args: history)
    lake = make_lake()
    lake.add_dataset(stock_daily_prices, source)
    lake.add_dataset(stock_corporate_actions, source)
    before = lake.get_yahoo_prices("TCS", "2025-01-01", "2025-01-03", adjust="total_return")
    pin = lake.snapshot("stock_daily_prices", keys="TCS")
    clock.advance(hours=1)
    history.loc[:, "Dividends"] = [0.0, 0.0, 10.0]
    lake.refresh("stock_daily_prices", keys="TCS")
    pd.testing.assert_frame_equal(
        before,
        lake.get_yahoo_prices(
            "TCS", "2025-01-01", "2025-01-03", adjust="total_return", snapshot_id=pin
        ),
    )
    assert (
        lake.get_yahoo_prices("TCS", "2025-01-01", "2025-01-03", adjust="total_return").close.iloc[
            0
        ]
        == 90.0
    )
    with pytest.raises(MigrationError, match="get_yahoo_prices"):
        lake.get_equity_prices("TCS", "2025-01-01", "2025-01-03", snapshot_id=pin)
    with pytest.warns(FutureWarning), pytest.raises(MigrationError, match="get_yahoo"):
        lake.get_stock_prices("TCS", "2025-01-01", "2025-01-03", snapshot_id=pin)


def test_direct_after_read_fallback_preserves_offline_policy(stock_lake, stock_source):
    from dsc_datalake import CacheMissError, ReadRequest
    from dsc_datalake.datasets.indian_stocks import adjust_prices_after_read

    with pytest.raises(CacheMissError):
        adjust_prices_after_read(
            five_days_of_prices(),
            ReadRequest(lake=stock_lake, cache="offline", options={"adjust": "total_return"}),
        )
    assert stock_source.calls == []
