"""DSC-72: offline adjusted prices don't say when the corporate-action list is older than them.

In the audited lake 344 of 349 lists were last fetched on 29-Oct-2026 while prices ran to
27-Nov-2026: an event in between is missing from the adjusted series with no sign of it. The
ticket's checks of the lake's own contents need the real lake and are not here.
"""

import pandas as pd
import pytest
from corporate_action_fixtures import FakeHttp
from evidence_fixtures import evidence
from nse_equity_fixtures import ACME, BETA, CalendarFiles, bar, equity_lake, serve_session
from quant_readiness_fixtures import blocked_by, signals_of

from dsc_datalake.datasets.equity_coverage import NEEDED_FAMILIES
from dsc_datalake.sources.nse_corporate_actions import ACTIONS_URL, ANNOUNCEMENTS_URL

FIRST, OBSERVED, LAST = "2025-01-06", "2025-01-10", "2025-01-17"
STOCKS = {"ACME": ACME, "BETA": BETA}
OBSERVED_DAY, LAST_DAY = (2025, 1, 10), (2025, 1, 17)


@pytest.fixture
def make(make_lake, clock):
    """Lakes over one folder and one NSE; a new one has given no warning yet."""
    http, files = FakeHttp(), CalendarFiles()
    for moment in pd.bdate_range(FIRST, LAST):
        serve_session(
            http, str(moment.date()), [bar(s, 100.0, isin=isin) for s, isin in STOCKS.items()]
        )
    for symbol in STOCKS:
        http.payloads[f"{ACTIONS_URL}?index=equities&symbol={symbol}&"] = b"[]"
        http.payloads[f"{ANNOUNCEMENTS_URL}?index=equities&symbol={symbol}&"] = b"[]"
    listing = {s: [{"series": "EQ", "isin": isin}] for s, isin in STOCKS.items()}
    return lambda: equity_lake(
        make_lake, clock, http, files, listing=listing, equity_evidence=evidence()
    )


@pytest.fixture
def stale(make, clock):
    """Both action lists were fetched on 10 January; prices are stored to 17 January."""
    clock.set_india_time(*OBSERVED_DAY)
    read(make(), list(STOCKS), OBSERVED, cache="normal")
    clock.set_india_time(*LAST_DAY)
    make().get_equity_prices(list(STOCKS), FIRST, LAST)
    return make


def read(lake, symbols, end, *, adjust="split_adjusted", cache="offline"):
    return lake.get_equity_prices(
        symbols, FIRST, end, adjust=adjust, cache=cache, on_unverified_coverage="flag"
    )


def stale_list_signals(call, symbol):
    return signals_of(call).mentioning("action", symbol, OBSERVED)


@blocked_by("DSC-72", "offline adjusted reads never compare prices with the action list's date")
@pytest.mark.parametrize("convention", sorted(NEEDED_FAMILIES))
def test_prices_past_the_last_action_fetch_are_signalled(stale, convention):
    found = stale_list_signals(lambda: read(stale(), "ACME", LAST, adjust=convention), "ACME")
    assert found, f"nothing said ACME's action list was last fetched on {OBSERVED}"


@blocked_by("DSC-72", "offline adjusted reads never compare prices with the action list's date")
def test_only_the_stock_with_the_old_list_is_named(stale):
    read(stale(), "BETA", LAST, cache="normal")  # fetches BETA's list again, on the 17th
    found = signals_of(lambda: read(stale(), list(STOCKS), LAST))
    assert found.mentioning("action", "ACME", OBSERVED), "ACME's old list wasn't signalled"
    assert not found.mentioning("action", "BETA", OBSERVED), "BETA's list is up to date"


# ----- These pass today: no false alarms -----


@pytest.mark.parametrize("end", ["2025-01-08", OBSERVED])
def test_prices_the_action_list_covers_are_not_signalled(stale, end):
    found = signals_of(lambda: read(stale(), "ACME", end))
    assert found.error is None and len(found.result)
    assert not found.mentioning("action", OBSERVED)


def test_raw_prices_do_not_depend_on_the_action_list(stale):
    found = signals_of(lambda: read(stale(), "ACME", LAST, adjust="none"))
    assert found.error is None and len(found.result) == 10
    assert not found.mentioning("action", OBSERVED)


def test_a_normal_read_refetches_the_list_instead(stale):
    read(stale(), "ACME", LAST, cache="normal")
    found = signals_of(lambda: read(stale(), "ACME", LAST))
    assert found.error is None and not found.mentioning("action", OBSERVED)
