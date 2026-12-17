"""DSC-67: get_equity_prices must not return less than was asked for without saying so.

OLDCO became MIDCO on 8-Jul-2024 and NEWCO on 22-Jul-2024, all on one ISIN, like MCDOWELL-N
becoming UNITDSPR. NSE's files hold each day's bar under that day's ticker. FRESH is a real IPO
that first trades on 29-Jul. The ticket allows either an error or a warning, so the tests accept
any signal that names the symbol.
"""

import json

import pandas as pd
import pytest
from corporate_action_fixtures import FakeHttp, record
from evidence_fixtures import evidence
from nse_equity_fixtures import (
    ACME,
    BETA,
    CalendarFiles,
    bar,
    equity_lake,
    make_isin,
    serve_session,
)
from quant_readiness_fixtures import signals_of

from dsc_datalake import CacheMissError, TemporarySourceError
from dsc_datalake.datasets import nse_symbol_changes, security_master
from dsc_datalake.sources.nse_corporate_actions import ACTIONS_URL, ANNOUNCEMENTS_URL
from dsc_datalake.sources.nse_security_master import (
    NSE_FILES,
    NseSecurityMasterSource,
    NseSymbolChangeSource,
)

FRESH = make_isin("INE555F0101")
START, END = "2024-06-24", "2024-08-09"
EQUITIES = (
    "SYMBOL,NAME OF COMPANY, SERIES, DATE OF LISTING, PAID UP VALUE, MARKET LOT, ISIN NUMBER, "
    "FACE VALUE\n"
    f"NEWCO,New Co Limited,EQ,01-JAN-2010,10,1,{ACME},10\n"
    f"STEADY,Steady Limited,EQ,01-JAN-2010,10,1,{BETA},10\n"
    f"FRESH,Fresh Limited,EQ,29-JUL-2024,10,1,{FRESH},10\n"
).encode()
CHANGES = (
    b"NAME OF THE COMPANY,OLD SYMBOL,NEW SYMBOL,EFFECTIVE DATE\n"
    b"New Co Limited,OLDCO,MIDCO,08-JUL-2024\n"
    b"New Co Limited,MIDCO,NEWCO,22-JUL-2024\n"
)
NAMES = b"SYMBOL,OLD NAME OF THE COMPANY,NEW NAME OF THE COMPANY,EFFECTIVE DATE\nNEWCO,Old Co,New Co,08-JUL-2024\n"
MOHARRAM = "2024-07-17"
TRADED = [d.date().isoformat() for d in pd.bdate_range(START, END)]
TRADED.remove(MOHARRAM)


@pytest.fixture
def http():
    http = FakeHttp()
    for day in TRADED:
        name = "OLDCO" if day < "2024-07-08" else "MIDCO" if day < "2024-07-22" else "NEWCO"
        rows = [bar(name, 200.0 if day < "2024-07-04" else 100.0), bar("STEADY", 50.0, isin=BETA)]
        if day >= "2024-07-29":
            rows.append(bar("FRESH", 10.0, isin=FRESH))
        serve_session(http, day, rows)
    bonus = record("Bonus 1:1", "04-Jul-2024", symbol="NEWCO", isin=ACME)
    for ticker, actions in (("NEWCO", [bonus]), ("STEADY", []), ("FRESH", []), ("OLDCO", [])):
        http.payloads[f"{ACTIONS_URL}?index=equities&symbol={ticker}&"] = json.dumps(
            actions
        ).encode()
        http.payloads[f"{ANNOUNCEMENTS_URL}?index=equities&symbol={ticker}&"] = b"[]"
    return http


@pytest.fixture
def open_lake(make_lake, clock, http):
    def build():
        listing = {
            "NEWCO": [{"series": "EQ", "isin": ACME}],
            "STEADY": [{"series": "EQ", "isin": BETA}],
            "FRESH": [{"series": "EQ", "isin": FRESH}],
        }
        lake = equity_lake(
            make_lake, clock, http, CalendarFiles(), listing=listing, equity_evidence=evidence()
        )
        downloads = {
            NSE_FILES["equities"]: EQUITIES,
            NSE_FILES["symbol_changes"]: CHANGES,
            NSE_FILES["name_changes"]: NAMES,
        }
        for dataset, kind in (
            (security_master, NseSecurityMasterSource),
            (nse_symbol_changes, NseSymbolChangeSource),
        ):
            source = kind(clock=clock, first_retry_wait_seconds=0)
            source._download = downloads.__getitem__
            lake.add_dataset(dataset, source)
        return lake

    return build


@pytest.fixture
def lake(open_lake):
    """A lake that already stores the rename list and today's listing."""
    lake = open_lake()
    lake.get_symbol_changes()
    lake.get_security_master()
    return lake


ADJUSTED = {"adjust": "split_adjusted", "on_unverified_coverage": "flag"}
READS = [pytest.param({}, id="raw"), pytest.param(ADJUSTED, id="adjusted")]


# ----- Unknown symbols -----


@pytest.mark.parametrize("options", READS)
@pytest.mark.parametrize(
    "symbols",
    [["STEADY", "STEADYY"], ["STEADYY"], "STEADYY", ["STEADYY", "STEADY"]],
    ids=["after a good one", "alone in a list", "alone", "before a good one"],
)
def test_a_mistyped_symbol_is_named(lake, symbols, options):
    found = signals_of(lambda: lake.get_equity_prices(symbols, START, "2024-06-28", **options))
    assert found.mentioning("STEADYY")


def test_every_mistyped_symbol_is_named(lake):
    asked = ["STEADY", "TYPOONE", "TYPOTWO"]
    found = signals_of(lambda: lake.get_equity_prices(asked, START, "2024-06-28"))
    assert found.mentioning("TYPOONE") and found.mentioning("TYPOTWO")


def test_a_mistyped_symbol_is_named_offline(lake):
    lake.get_equity_prices("STEADY", START, "2024-06-28")
    asked = ["STEADY", "STEADYY"]
    found = signals_of(lambda: lake.get_equity_prices(asked, START, "2024-06-28", cache="offline"))
    assert found.mentioning("STEADYY")


def test_an_unknown_isin_is_named(lake):
    unknown = make_isin("INE888U0101")
    found = signals_of(
        lambda: lake.get_equity_prices([BETA, unknown], START, "2024-06-28", by="isin")
    )
    assert found.mentioning(unknown)


def test_a_real_symbol_asked_for_before_it_traded_is_named(lake):
    found = signals_of(lambda: lake.get_equity_prices(["STEADY", "FRESH"], START, "2024-06-28"))
    assert found.mentioning("FRESH")


# ----- Renamed stocks -----


@pytest.mark.parametrize("options", READS)
def test_history_under_an_earlier_symbol_is_named(lake, options):
    """UNITDSPR for 2024: the bars before 7-Jun are stored under MCDOWELL-N."""
    found = signals_of(lambda: lake.get_equity_prices("NEWCO", "2024-07-15", END, **options))
    assert found.mentioning("NEWCO", "MIDCO")


def test_every_earlier_symbol_in_the_range_is_named(lake):
    found = signals_of(lambda: lake.get_equity_prices("NEWCO", START, END))
    text = " ".join(found.mentioning("NEWCO"))
    assert "MIDCO" in text and "OLDCO" in text


def test_a_range_entirely_before_the_rename_names_the_earlier_symbol(lake):
    found = signals_of(lambda: lake.get_equity_prices("NEWCO", START, "2024-06-28"))
    assert found.mentioning("NEWCO", "OLDCO")


def test_an_old_symbol_that_stops_at_its_rename_names_the_new_one(lake):
    """The same loss from the other side: MCDOWELL-N for 2024 stops in June."""
    found = signals_of(lambda: lake.get_equity_prices("OLDCO", START, "2024-07-19"))
    assert found.mentioning("OLDCO", "MIDCO")


def test_only_the_shortened_symbol_is_named(lake):
    found = signals_of(lambda: lake.get_equity_prices(["STEADY", "NEWCO"], "2024-07-15", END))
    assert found.mentioning("NEWCO", "MIDCO")
    assert not found.mentioning("STEADY")


def test_the_rename_is_named_offline(lake):
    lake.get_equity_prices("STEADY", "2024-07-15", END)
    found = signals_of(lambda: lake.get_equity_prices("NEWCO", "2024-07-15", END, cache="offline"))
    assert found.mentioning("NEWCO", "MIDCO")


# ----- No false alarms -----


def test_an_ipo_is_not_reported_as_renamed(lake):
    found = signals_of(lambda: lake.get_equity_prices("FRESH", "2024-07-22", "2024-08-09"))
    assert found.error is None and found.result["date"].min() == pd.Timestamp("2024-07-29")
    assert not found.mentioning("FRESH", "renam")
    assert not any(found.mentioning(old) for old in ("OLDCO", "MIDCO", "NEWCO"))


@pytest.mark.parametrize(
    ("symbol", "start", "end"),
    [("STEADY", START, END), ("NEWCO", "2024-07-22", END), ("OLDCO", START, "2024-07-05")],
)
def test_complete_history_gives_no_signal(lake, symbol, start, end):
    found = signals_of(lambda: lake.get_equity_prices(symbol, start, end))
    assert found.error is None and not found.mentioning(symbol)
    assert found.result["date"].min() == pd.Timestamp(start)


def test_the_full_history_is_available_by_isin(lake):
    bars = lake.get_equity_prices(ACME, START, END, by="isin")
    assert bars["date"].dt.date.astype(str).tolist() == TRADED
    assert bars["symbol"].unique().tolist() == ["OLDCO", "MIDCO", "NEWCO"]


# ----- Adjusted prices of an old symbol, offline -----


def test_an_old_symbol_adjusts_offline_once_the_rename_list_is_stored(lake, http):
    online = lake.get_equity_prices("OLDCO", "2024-07-01", "2024-07-05", **ADJUSTED)
    calls = len(http.calls)
    offline = lake.get_equity_prices(
        "OLDCO", "2024-07-01", "2024-07-05", cache="offline", **ADJUSTED
    )
    assert offline["adj_close"].tolist() == online["adj_close"].tolist() == [100.0] * 5
    assert len(http.calls) == calls


def test_a_missing_rename_list_is_named_offline(open_lake):
    """Today's shared lake: prices and actions are stored, NSE's rename list isn't."""
    lake = open_lake()
    lake.get_equity_prices("STEADY", START, END)
    lake.get_corporate_action_ledger("NEWCO")
    found = signals_of(
        lambda: lake.get_equity_prices(
            "OLDCO", "2024-07-01", "2024-07-05", cache="offline", **ADJUSTED
        )
    )
    assert isinstance(found.error, CacheMissError) and found.mentioning("rename")


# ----- When the rename check itself can't be made -----


def test_a_short_range_says_renames_could_not_be_checked(open_lake):
    """The rename list isn't stored, so 9 rows of a longer range must not look complete."""
    lake = open_lake()
    lake.get_equity_prices("STEADY", START, END)
    found = signals_of(lambda: lake.get_equity_prices("NEWCO", START, END, cache="offline"))
    assert found.error is None and len(found.result) > 0
    assert found.mentioning("NEWCO", "current rename list couldn't be read")
    complete = signals_of(lambda: lake.get_equity_prices("STEADY", START, END, cache="offline"))
    assert complete.messages == []


def test_a_damaged_rename_list_does_not_fail_a_raw_read(lake, open_lake):
    lake.get_equity_prices("STEADY", START, END)
    damaged = list(lake._cache.storage.root.glob("nse_symbol_changes/**/*.parquet"))
    for file in damaged:
        file.write_bytes(b"junk")
    found = signals_of(
        lambda: open_lake().get_equity_prices(["STEADY", "FRESH"], START, END, cache="offline")
    )
    assert damaged and found.error is None and set(found.result["query"]) == {"STEADY", "FRESH"}
    assert found.mentioning("warning_check_failed") and found.mentioning("FRESH", "rename list")


def test_an_older_rename_list_is_not_taken_as_current(lake, clock):
    """Today's list can't be fetched, so a rename since the stored one can't be ruled out."""
    clock.advance(days=1)
    lake._find("nse_symbol_changes")[1]._download = lambda url: (_ for _ in ()).throw(
        TemporarySourceError("NSE HTTP 503")
    )
    found = signals_of(lambda: lake.get_equity_prices(["STEADY", "FRESH"], START, END))
    assert found.error is None and found.mentioning("FRESH", "couldn't be read")
    renamed = signals_of(lambda: lake.get_equity_prices("NEWCO", START, END))
    assert renamed.mentioning("NEWCO", "OLDCO")  # what the older list has is still said
    assert renamed.mentioning("NEWCO", "couldn't be read")  # and that it may not be all


def test_a_rename_check_that_fails_is_said(lake, monkeypatch):
    def broken(*args, **options):
        raise RuntimeError("damaged file")

    monkeypatch.setattr(lake, "_check_rename", broken)
    found = signals_of(lambda: lake.get_equity_prices("NEWCO", START, END))
    assert found.error is None and found.mentioning("NEWCO", "couldn't be read")
