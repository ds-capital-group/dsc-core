"""Following NSE ticker renames: the symbol-change list, ISIN-verified hops and their uses.

Synthetic chain mirroring LTI -> LTIM -> LTM: OLDCO became MIDCO on 8-Jul-2024 and NEWCO on
14-Oct-2024, all on one ISIN. NSE serves the whole action history under NEWCO only.
"""

import json
from datetime import date

import pandas as pd
import pytest
from corporate_action_fixtures import FakeHttp, record
from evidence_fixtures import evidence
from nse_equity_fixtures import (
    ACME,
    BETA,
    GAMMA,
    CalendarFiles,
    bar,
    equity_lake,
    make_isin,
    serve_session,
)

from dsc_datalake import AmbiguousIdentityError, CacheMissError, FetchFailedError, SourceError
from dsc_datalake.datasets import nse_symbol_changes, security_master
from dsc_datalake.datasets.symbol_lineage import rename_chain
from dsc_datalake.sources.nse_corporate_actions import ACTIONS_URL, ANNOUNCEMENTS_URL
from dsc_datalake.sources.nse_security_master import (
    NSE_FILES,
    NseSecurityMasterSource,
    NseSymbolChangeSource,
)

EQUITIES = (
    "SYMBOL,NAME OF COMPANY, SERIES, DATE OF LISTING, PAID UP VALUE, MARKET LOT, ISIN NUMBER, "
    "FACE VALUE\n"
    f"NEWCO,New Co Limited,EQ,01-JAN-2010,10,1,{ACME},10\n"
    f"REUSED,Reused Ticker Limited,EQ,01-JAN-2020,10,1,{GAMMA},10\n"
).encode()
CHANGES = (
    b"NAME OF THE COMPANY,OLD SYMBOL,NEW SYMBOL,EFFECTIVE DATE\n"
    b"New Co Limited,OLDCO,MIDCO,08-JUL-2024\n"
    b"New Co Limited,MIDCO,NEWCO,14-OCT-2024\n"
    b"Other Limited,XCO,YCO,08-JUL-2024\n"
    b"Quiet Limited,QCO,RCO,08-JUL-2024\n"
    b"Long Ago Limited,ANCIENT,MODERN,01-JUL-2005\n"
    b"Reused Ticker Limited,REUSED,ZCO,08-JUL-2024\n"
)
GONE = make_isin("INE777Z0101")
"""GONECO: merged away (like MINDTREE), never renamed, not listed today; NSE still serves it."""
NAMES = b"SYMBOL,OLD NAME OF THE COMPANY,NEW NAME OF THE COMPANY,EFFECTIVE DATE\nNEWCO,Old Co,New Co,08-JUL-2024\n"


def weekdays(start: str, end: str) -> list[str]:
    return [d.date().isoformat() for d in pd.bdate_range(start, end)]


def serve_market(http):
    """Session files for Jun to Nov 2024: OLDCO, then MIDCO, then NEWCO on ACME's ISIN."""
    for day in weekdays("2024-06-01", "2024-11-30"):
        rows = [bar("OTHER", 50.0, isin=BETA)]
        rows += [bar("GONECO", 200.0 if day < "2024-07-04" else 100.0, isin=GONE)]
        if day < "2024-07-08":
            rows += [bar("OLDCO", 200.0 if day < "2024-07-04" else 100.0, isin=ACME)]
            rows += [bar("XCO", 10.0, isin=BETA)]
        elif day < "2024-10-14":
            rows += [bar("MIDCO", 100.0, isin=ACME), bar("YCO", 10.0, isin=GAMMA)]
        else:
            rows += [bar("NEWCO", 100.0, isin=ACME)]
        serve_session(http, day, rows)


def serve_actions(http):
    http.payloads[f"{ACTIONS_URL}?index=equities&symbol=NEWCO&"] = json.dumps(
        [record("Bonus 1:1", "04-Jul-2024", symbol="NEWCO", isin=ACME)]
    ).encode()
    http.payloads[f"{ANNOUNCEMENTS_URL}?index=equities&symbol=NEWCO&"] = b"[]"
    http.payloads[f"{ACTIONS_URL}?index=equities&symbol=GONECO&"] = json.dumps(
        [record("Bonus 1:1", "04-Jul-2024", symbol="GONECO", isin=GONE)]
    ).encode()
    http.payloads[f"{ANNOUNCEMENTS_URL}?index=equities&symbol=GONECO&"] = b"[]"
    for ticker in ("OLDCO", "MIDCO"):
        http.payloads[f"{ACTIONS_URL}?index=equities&symbol={ticker}&"] = b"[]"


@pytest.fixture
def http():
    return FakeHttp()


@pytest.fixture
def downloads():
    return {
        NSE_FILES["equities"]: EQUITIES,
        NSE_FILES["symbol_changes"]: CHANGES,
        NSE_FILES["name_changes"]: NAMES,
    }


@pytest.fixture
def make(make_lake, clock, http, downloads):
    def build(**options):
        listing = {"NEWCO": [{"series": "EQ", "isin": ACME}]}
        lake = equity_lake(
            make_lake, clock, http, CalendarFiles(), listing=listing, equity_evidence=evidence()
        )
        for dataset, kind in (
            (security_master, NseSecurityMasterSource),
            (nse_symbol_changes, NseSymbolChangeSource),
        ):
            source = kind(clock=clock, first_retry_wait_seconds=0)
            source._download = lambda url: _answer(downloads[url])
            lake.add_dataset(dataset, source)
        return lake

    return build


def _answer(value):
    if isinstance(value, Exception):
        raise value
    return value


def statuses(lineage, symbol):
    rows = lineage[lineage["requested_symbol"] == symbol]
    return rows["status"].tolist(), rows["ledger_symbol"].iloc[0]


def test_the_symbol_change_list_is_a_dated_observation(make):
    changes = make().get_symbol_changes()
    assert set(changes["observation_date"].astype(str)) == {"2025-01-10"}
    assert len(changes) == 6 and changes["evidence_sha256"].nunique() == 1


def test_a_chain_is_followed_hop_by_hop_when_the_isin_matches(make, http):
    serve_market(http)
    lineage = make().nse_symbol_lineage(["OLDCO", "MIDCO"])
    assert statuses(lineage, "NSE:OLDCO") == (["isin_verified", "isin_verified"], "NSE:NEWCO")
    assert statuses(lineage, "NSE:MIDCO") == (["isin_verified"], "NSE:NEWCO")
    first = lineage.iloc[0]
    assert (first["isin_before"], first["isin_after"]) == (ACME, ACME)
    assert first["effective_date"] == pd.Timestamp("2024-07-08")


def test_a_changed_isin_stops_the_chain(make, http):
    serve_market(http)
    assert statuses(make().nse_symbol_lineage("XCO"), "NSE:XCO") == (["isin_changed"], "NSE:XCO")


def test_a_stock_not_traded_near_its_rename_is_not_followed(make, http):
    serve_market(http)
    assert statuses(make().nse_symbol_lineage("QCO"), "NSE:QCO") == (
        ["not_traded_near_rename"],
        "NSE:QCO",
    )


def test_missing_files_near_a_rename_are_reported_not_stored(make, http):
    lake = make()
    lake.get_symbol_changes()  # the list is stored; the session files around the rename aren't
    assert statuses(lake.nse_symbol_lineage("QCO", cache="offline"), "NSE:QCO") == (
        ["not_stored"],
        "NSE:QCO",
    )


def test_renames_before_isins_existed_and_listed_tickers_are_never_followed(make, http):
    lineage = make().nse_symbol_lineage(["ANCIENT", "REUSED", "NEWCO", "PLAIN"])
    assert statuses(lineage, "NSE:ANCIENT") == (["no_isin"], "NSE:ANCIENT")
    assert statuses(lineage, "NSE:REUSED") == (["currently_listed"], "NSE:REUSED")
    assert statuses(lineage, "NSE:NEWCO") == (["currently_listed"], "NSE:NEWCO")
    assert statuses(lineage, "NSE:PLAIN") == (["not_renamed"], "NSE:PLAIN")


def test_two_next_symbols_need_a_date_to_choose():
    changes = pd.DataFrame(
        {
            "old_symbol": ["AMB", "AMB"],
            "new_symbol": ["B1", "B2"],
            "effective_date": [date(2010, 3, 1), date(2020, 9, 1)],
            "company_name": ["First", "Second"],
        }
    )
    with pytest.raises(AmbiguousIdentityError):
        rename_chain(changes, "AMB")
    assert [h["new_symbol"] for h in rename_chain(changes, "AMB", on=date(2015, 1, 1))] == ["B2"]
    assert [h["new_symbol"] for h in rename_chain(changes, "AMB", on=date(2005, 1, 1))] == ["B1"]


def test_offline_lineage_reads_only_what_is_stored(make, http):
    serve_market(http)
    live = make().nse_symbol_lineage("OLDCO")
    calls = len(http.calls)
    offline = make().nse_symbol_lineage("OLDCO", cache="offline")
    pd.testing.assert_frame_equal(live, offline)
    assert len(http.calls) == calls


def test_offline_lineage_without_a_stored_list_raises(make):
    with pytest.raises(CacheMissError):
        make().nse_symbol_lineage("OLDCO", cache="offline")


def test_adjusted_prices_of_a_renamed_range_use_the_current_symbols_actions(make, http):
    serve_market(http)
    serve_actions(http)
    lake = make()
    bars = lake.get_equity_prices(
        "OLDCO",
        "2024-07-03",
        "2024-07-05",
        adjust="split_adjusted",
        on_unverified_coverage="flag",
    )
    assert bars["adj_close"].round(6).tolist() == [100.0, 100.0, 100.0]
    assert bars.attrs["ledger_symbols"] == ["NEWCO"]
    assert bars.attrs["symbol_lineage"]["OLDCO"][0] == "NEWCO"
    assert not any("symbol=OLDCO" in url for url in http.calls if ACTIONS_URL in url)


def test_follow_renames_keeps_the_requested_symbol_for_joins(make, http):
    serve_market(http)
    serve_actions(http)
    factors = make().get_adjustment_factors(
        "NSE:OLDCO", "2024-07-01", "2024-07-05", convention="split_adjusted", follow_renames=True
    )
    assert factors["symbol"].unique().tolist() == ["NSE:OLDCO"]
    assert factors["ledger_symbol"].unique().tolist() == ["NSE:NEWCO"]
    ledger = make().get_corporate_action_ledger("NSE:OLDCO", follow_renames=True)
    for frame in (ledger.actions, ledger.entitlements):  # the same shape as factors
        assert frame["symbol"].unique().tolist() == ["NSE:OLDCO"]
        assert frame["ledger_symbol"].unique().tolist() == ["NSE:NEWCO"]


def test_follow_renames_refuses_a_pin_it_cant_reproduce(make):
    with pytest.raises(ValueError, match="nse_symbol_lineage"):
        make().get_corporate_action_ledger("NSE:OLDCO", follow_renames=True, snapshot_id="x")
    with pytest.raises(ValueError, match="nse_symbol_lineage"):
        make().get_adjustment_factors("NSE:OLDCO", follow_renames=True, snapshot_id="x")


def test_two_renames_on_one_day_are_ambiguous_even_with_a_date():
    changes = pd.DataFrame(
        {
            "old_symbol": ["AMB", "AMB"],
            "new_symbol": ["B1", "B2"],
            "effective_date": [date(2020, 9, 1), date(2020, 9, 1)],
            "company_name": ["One", "Two"],
        }
    )
    with pytest.raises(AmbiguousIdentityError, match="same day"):
        rename_chain(changes, "AMB", on=date(2015, 1, 1))


# ----- The rename lookup fails safe: prices never depend on the rename list being readable ---


def _store_goneco(lake):
    """CM files and GONECO's actions, read normally without ever reading the rename list."""
    lake.get_equity_prices("GONECO", "2024-07-03", "2024-07-05")
    lake.get_corporate_action_ledger("NSE:GONECO")


def _adjusted_goneco(lake, **options):
    bars = lake.get_equity_prices(
        "GONECO",
        "2024-07-03",
        "2024-07-05",
        adjust="split_adjusted",
        on_unverified_coverage="flag",
        **options,
    )
    return bars["adj_close"].round(6).tolist()


def test_a_merged_away_stock_reads_offline_without_a_stored_rename_list(make, http, caplog):
    serve_market(http)
    serve_actions(http)
    lake = make()
    lake.get_security_master()
    _store_goneco(lake)
    assert _adjusted_goneco(lake, cache="offline") == [100.0, 100.0, 100.0]
    assert "rename_lookup_unavailable" in caplog.text


def test_any_stock_reads_offline_with_no_security_master_stored(make, http):
    serve_market(http)
    serve_actions(http)
    lake = make()
    _store_goneco(lake)
    assert _adjusted_goneco(lake, cache="offline") == [100.0, 100.0, 100.0]


def test_an_nse_outage_on_the_rename_list_doesnt_stop_prices(make, http, downloads, caplog):
    serve_market(http)
    serve_actions(http)
    downloads[NSE_FILES["symbol_changes"]] = SourceError("NSE HTTP 403; no coverage published")
    lake = make()
    _store_goneco(lake)
    assert _adjusted_goneco(lake) == [100.0, 100.0, 100.0]
    warned = [r for r in caplog.records if getattr(r, "event", "") == "rename_lookup_unavailable"]
    assert len(warned) == 1


def test_one_adjusted_call_reads_the_listing_and_rename_list_once(make, http, monkeypatch):
    serve_market(http)
    serve_actions(http)
    lake = make()
    lake.get_security_master()
    lake.get_symbol_changes()
    _store_goneco(lake)
    reads = []
    original = lake._latest_observation
    monkeypatch.setattr(
        lake, "_latest_observation", lambda name, **o: reads.append(name) or original(name, **o)
    )
    lake.get_equity_prices(
        ["GONECO", "OLDCO", "NEWCO"],
        "2024-07-03",
        "2024-07-05",
        adjust="split_adjusted",
        on_unresolved="flag",  # OLDCO's actions are skipped, so its halving is unexplained
        on_unverified_coverage="flag",
        cache="offline",
        on_error="skip",
    )
    assert sorted(reads) == ["nse_symbol_changes", "security_master"]


def test_an_adjusted_pin_replays_its_renames(make, http, monkeypatch):
    serve_market(http)
    serve_actions(http)
    lake = make()
    window = ("OLDCO", "2024-07-03", "2024-07-05")
    first = lake.get_equity_prices(*window, adjust="split_adjusted", on_unverified_coverage="flag")
    pin = lake.snapshot_adjusted_equity_prices(*window, convention="split_adjusted")

    def no_lookups(*args, **kwargs):
        raise AssertionError("a pinned read must not look renames up again")

    monkeypatch.setattr(lake, "_ledger_symbol", no_lookups)
    pinned = lake.get_equity_prices(
        *window, adjust="split_adjusted", on_unverified_coverage="flag", snapshot_id=pin
    )
    assert pinned["adj_close"].tolist() == first["adj_close"].tolist()


def test_an_unknown_renamed_symbol_names_its_current_symbol(make, http):
    serve_market(http)
    serve_actions(http)
    lake = make()
    lake.get_symbol_changes()
    with pytest.raises(FetchFailedError, match=r"OLDCO -> MIDCO \(2024-07-08\) -> NEWCO"):
        lake.get_corporate_action_ledger("NSE:OLDCO")


def test_a_backtest_before_a_rename_never_follows_it(make, http):
    serve_market(http)
    serve_actions(http)
    lake = make()
    now = lake.get_equity_prices(
        "OLDCO", "2024-07-03", "2024-07-05", adjust="split_adjusted", on_unverified_coverage="flag"
    )
    assert now.attrs["ledger_symbols"] == ["NEWCO"]
    # On 6-Jul nobody knew OLDCO would become MIDCO (8-Jul) and NEWCO (14-Oct), so NEWCO's list,
    # downloaded later, isn't used; the list NSE served under OLDCO then was never stored.
    past = lake.at("2024-07-06T20:00+05:30")
    with pytest.raises(CacheMissError, match="NSE:OLDCO"):
        past.get_equity_prices(
            "OLDCO", "2024-07-03", "2024-07-05", adjust="split_adjusted",
            on_unverified_coverage="flag",
        )  # fmt: skip


def test_rows_that_rename_a_symbol_to_itself_are_dropped_not_fatal():
    from datetime import UTC, datetime

    from dsc_datalake.datasets.symbol_lineage import parse_symbol_changes
    from dsc_datalake.sources.nse_security_master import read_csv

    raw = (
        b"NAME OF THE COMPANY,OLD SYMBOL,NEW SYMBOL,EFFECTIVE DATE\n"
        b"Mitsu Chem Plast Limited,MITSU,MITSU,20-Nov-2026\n"
        b"Zomato Limited,ZOMATO,ETERNAL,24-Mar-2025\n"
    )
    frame = parse_symbol_changes(
        read_csv(raw, "symbol_changes"), raw=raw, observed_at=datetime(2026, 12, 16, tzinfo=UTC)
    )
    assert list(zip(frame["old_symbol"], frame["new_symbol"], strict=True)) == [
        ("ZOMATO", "ETERNAL")
    ]
