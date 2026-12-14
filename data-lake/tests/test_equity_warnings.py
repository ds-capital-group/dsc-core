"""Which renames a short price range is blamed on (pure rules; see test_dsc67 for full reads)."""

from datetime import date

import pandas as pd

from dsc_datalake.datasets.equity_warnings import other_symbols, short_queries

DAYS = list(pd.bdate_range("2024-07-01", "2024-07-31"))
NOTHING = (None, None)


def changes(*rows):
    return pd.DataFrame(rows, columns=["old_symbol", "new_symbol", "effective_date"])


def renames(rows, query="NOW", span=NOTHING, status="isin_verified"):
    found = other_symbols(changes(*rows), query, span, DAYS, lambda hop: status)
    return [(old, new, proven) for old, new, _, proven in found]


def test_a_reused_ticker_is_not_the_same_stock():
    rows = [("OLD", "NOW", date(2024, 7, 15))]
    assert renames(rows) == [("OLD", "NOW", True)]
    assert renames(rows, status="isin_changed") == []
    assert renames(rows, status="not_stored") == [("OLD", "NOW", False)]


def test_a_rename_the_bars_already_reach_is_not_reported():
    """A late first bar is blamed on a rename only when a missed session precedes it."""
    rows = [("OLD", "NOW", date(2024, 7, 1))]
    assert renames(rows, span=(DAYS[5], DAYS[-1])) == []


def test_renaming_back_and_forth_stops():
    rows = [("OLD", "NOW", date(2024, 7, 20)), ("NOW", "OLD", date(2024, 7, 10))]
    assert renames(rows, span=(DAYS[15], DAYS[-1])) == [("OLD", "NOW", True)]


def test_only_short_queries_are_looked_at():
    bars = pd.DataFrame({"query": ["FULL", "FULL", "LATE"], "date": [DAYS[0], DAYS[-1], DAYS[-1]]})
    found = short_queries(["FULL", "LATE", "NONE"], bars, DAYS)
    assert found == {"LATE": (DAYS[-1], DAYS[-1]), "NONE": NOTHING}
    assert short_queries(["NONE"], bars, []) == {}  # the market was closed throughout
