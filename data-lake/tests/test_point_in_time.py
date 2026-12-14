"""No lookahead: `lake.at(moment)` shows only what was known at that moment.

The week is Thu 20 Feb 2025 to Fri 28 Feb 2025, with a holiday on Wed 26 Feb.
"""

import json
from datetime import date

import pytest
from corporate_action_fixtures import FakeHttp, record
from nse_equity_fixtures import ACME, CalendarFiles, bar, equity_lake, serve_session
from nse_fo_fixtures import fo_lake, future, serve_day

from dsc_datalake import DataLake, HistoryUnavailableError
from dsc_datalake.evidence.manifest import load_equity_evidence
from dsc_datalake.point_in_time import NotPointInTimeError
from dsc_datalake.sources.nse_corporate_actions import ACTIONS_URL, ANNOUNCEMENTS_URL

THU, FRI, MON, TUE, NEXT_THU, NEXT_FRI = (f"2025-02-{d}" for d in (20, 21, 24, 25, 27, 28))


def at(day, time="20:00"):
    return f"{day}T{time}+05:30"


@pytest.fixture
def http():
    return FakeHttp()


@pytest.fixture
def lake(make_lake, clock, http):
    for day, close in [(THU, 100), (FRI, 101), (MON, 102), (TUE, 103), (NEXT_THU, 104)]:
        serve_session(http, day, [bar("ACME", close, prev=close - 1, isin=ACME)])
    serve_actions(http)
    return equity_lake(
        make_lake,
        clock,
        http,
        CalendarFiles(),
        listing={"ACME": [{"series": "EQ", "isin": ACME}]},
        equity_evidence=load_equity_evidence(),
    )


def serve_actions(http, *records):
    http.payloads[f"{ACTIONS_URL}?index=equities&symbol=ACME&"] = json.dumps(list(records)).encode()
    http.payloads[f"{ANNOUNCEMENTS_URL}?index=equities&symbol=ACME&"] = b"[]"


def go(clock, day, hour=20):
    clock.set_india_time(*map(int, day.split("-")), hour)


def closes(bars, column="close"):
    return dict(zip(bars["date"].dt.date.astype(str), bars[column].round(6), strict=True))


def test_a_later_correction_is_invisible_before_it_arrived(lake, http, clock):
    """The rule in one case: published on the 21st, corrected on the 25th."""
    go(clock, FRI)
    lake.get_equity_prices("ACME", THU, FRI)
    go(clock, TUE)
    serve_session(http, FRI, [bar("ACME", 999, isin=ACME)])
    lake.get_equity_prices("ACME", FRI, FRI, cache="refresh")
    assert closes(lake.at(at(FRI)).get_equity_prices("ACME", THU)) == {THU: 100, FRI: 101}
    assert closes(lake.at(at(MON)).get_equity_prices("ACME", THU)) == {THU: 100, FRI: 101}
    assert closes(lake.at(at(TUE)).get_equity_prices("ACME", THU, FRI)) == {THU: 100, FRI: 999}


def test_every_one_of_several_corrections_stays_readable_at_its_time(lake, http, clock):
    for day, close in [(FRI, 101), (MON, 201), (TUE, 301), (NEXT_THU, 401)]:
        go(clock, day)
        serve_session(http, FRI, [bar("ACME", close, isin=ACME)])
        lake.get_equity_prices("ACME", FRI, FRI, cache="normal" if day == FRI else "refresh")
    seen = {
        day: closes(lake.at(at(day)).get_equity_prices("ACME", FRI, FRI))[FRI]
        for day in (FRI, MON, TUE, NEXT_THU)
    }
    assert seen == {FRI: 101, MON: 201, TUE: 301, NEXT_THU: 401}


def test_history_downloaded_later_uses_the_first_download_and_says_so(lake, http, clock):
    go(clock, NEXT_THU)
    lake.get_equity_prices("ACME", THU, NEXT_THU)
    go(clock, NEXT_FRI)
    serve_session(http, FRI, [bar("ACME", 999, isin=ACME)])
    lake.get_equity_prices("ACME", FRI, FRI, cache="refresh")
    past = lake.at(at(MON)).get_equity_prices("ACME", THU)
    assert closes(past) == {THU: 100, FRI: 101}
    assert set(past["point_in_time_basis"]) == {"first_download"}
    now = lake.at(at(NEXT_FRI)).get_equity_prices("ACME", THU)
    assert closes(now)[FRI] == 999 and set(now["point_in_time_basis"]) == {"observed"}


def test_a_session_is_not_visible_before_its_file_was_out(lake, clock):
    go(clock, NEXT_THU)
    lake.get_equity_prices("ACME", THU, NEXT_THU)
    during = lake.at(at(MON, "15:00")).get_equity_prices("ACME", THU, NEXT_THU)
    assert max(closes(during)) == FRI
    # Nothing shows that Monday's file was out on Monday evening, because it was stored later.
    assert max(closes(lake.at(at(MON)).get_equity_prices("ACME", THU))) == FRI
    assert max(closes(lake.at(at(TUE, "09:00")).get_equity_prices("ACME", THU))) == MON


def test_a_file_stored_the_same_evening_is_visible_that_evening(lake, clock):
    go(clock, FRI)
    lake.get_equity_prices("ACME", THU, FRI)
    assert max(closes(lake.at(at(FRI)).get_equity_prices("ACME", THU))) == FRI
    assert max(closes(lake.at(at(FRI, "19:00")).get_equity_prices("ACME", THU, FRI))) == THU


def test_a_later_split_leaves_no_trace_in_adjusted_prices(lake, http, clock):
    """Split 1:2 on Tue 25 Feb. On Monday nothing is adjusted, not even the price level."""
    for day, close in [(TUE, 51), (NEXT_THU, 52)]:
        serve_session(http, day, [bar("ACME", close, prev=51 if day == TUE else 51, isin=ACME)])
    split = "Face Value Split (Sub-Division) - From Rs 10/- Per Share To Rs 5/- Per Share"
    serve_actions(http, record(split, "25-Feb-2025"))
    go(clock, NEXT_THU)
    lake.get_equity_prices("ACME", THU, NEXT_THU, adjust="split_adjusted", on_unresolved="flag")
    read = dict(adjust="split_adjusted", on_unverified_coverage="flag")
    before = lake.at(at(TUE, "09:00")).get_equity_prices("ACME", THU, **read)
    assert closes(before, "adj_close") == {THU: 100, FRI: 101, MON: 102}
    after = lake.at(at(NEXT_THU, "09:00")).get_equity_prices("ACME", THU, **read)
    assert closes(after, "adj_close") == {THU: 50, FRI: 50.5, MON: 51, TUE: 51}


def test_corrected_action_terms_are_not_used_before_the_correction(lake, http, clock):
    serve_actions(http, record("Dividend - Rs 10 Per Share", "24-Feb-2025"))
    go(clock, MON)
    lake.get_equity_prices("ACME", THU, MON, adjust="total_return")
    go(clock, TUE)
    serve_actions(http, record("Dividend - Rs 20 Per Share", "24-Feb-2025"))
    lake.get_corporate_action_ledger("ACME", cache="refresh")
    read = dict(adjust="total_return", on_unverified_coverage="flag")
    first = lake.at(at(MON)).get_equity_prices("ACME", THU, **read)
    assert closes(first, "adj_close")[FRI] == pytest.approx(101 * (1 - 10 / 101))
    actions = lake.at(at(MON)).get_corporate_actions("ACME")
    assert actions["cash_amount"].tolist() == [10.0]
    assert lake.at(at(TUE)).get_corporate_actions("ACME")["cash_amount"].tolist() == [20.0]


def test_an_action_is_hidden_until_its_terms_were_known_or_it_took_effect(lake, http, clock):
    serve_actions(http, record("Dividend - Rs 10 Per Share", "25-Feb-2025"))
    go(clock, NEXT_THU)
    lake.get_corporate_action_ledger("ACME")
    assert lake.at(at(MON)).get_corporate_actions("ACME").empty
    on_the_day = lake.at(at(TUE, "00:01")).get_corporate_actions("ACME")
    assert on_the_day["point_in_time_basis"].tolist() == ["first_download"]


def test_an_announced_action_is_visible_from_when_the_lake_saw_it(lake, http, clock):
    serve_actions(http, record("Dividend - Rs 10 Per Share", "27-Feb-2025"))
    go(clock, FRI)
    lake.get_corporate_action_ledger("ACME")
    go(clock, NEXT_FRI)
    assert lake.at(at(FRI, "19:00")).get_corporate_actions("ACME").empty
    seen = lake.at(at(MON)).get_corporate_actions("ACME")
    assert seen["point_in_time_basis"].tolist() == ["observed"]


def test_a_lost_original_is_refused_not_replaced_by_the_correction(lake, http, clock):
    go(clock, FRI)
    lake.get_equity_prices("ACME", THU, FRI)
    for day, close in [(MON, 201), (TUE, 301)]:
        go(clock, day)
        serve_session(http, FRI, [bar("ACME", close, isin=ACME)])
        lake.get_equity_prices("ACME", FRI, FRI, cache="refresh")
    lake.prune("nse_cm_bhavcopy", FRI)
    with pytest.raises(HistoryUnavailableError, match="was deleted"):
        lake.at(at(FRI)).get_equity_prices("ACME", THU)
    assert closes(lake.at(at(MON)).get_equity_prices("ACME", FRI, FRI)) == {FRI: 201}


def test_the_calendar_ends_at_the_moment_and_uses_what_was_published(lake, clock):
    go(clock, NEXT_THU)
    lake.get_exchange_calendar("2025-01-01", "2025-02-28")
    for day in (TUE, "2025-02-26"):
        seen = lake.at(at(day)).get_exchange_calendar(FRI, "2025-02-28", segments="CM")
        assert str(seen["session_date"].max().date()) == day
        plain = lake.get_exchange_calendar(FRI, day, segments="CM", known_at=at(day))
        assert seen["trading_status"].tolist() == plain["trading_status"].tolist()


def test_reads_nobody_can_vouch_for_are_refused(lake, clock):
    go(clock, FRI)
    past = lake.at(at(THU))
    public = [n for n in dir(DataLake) if not n.startswith("_")]
    offered = {n for n in public if n in type(past).__dict__}
    assert offered == {
        "get_equity_prices",
        "get_fo_prices",
        "get_corporate_actions",
        "get_exchange_calendar",
    } & set(public)
    for name in set(public) - offered:
        with pytest.raises(NotPointInTimeError, match=name):
            getattr(past, name)
    with pytest.raises(NotPointInTimeError, match="with_specs"):
        past.get_fo_prices("NIFTY", THU, with_specs=True)


def test_the_view_never_downloads_or_writes(lake, http, clock):
    go(clock, FRI)
    lake.get_equity_prices("ACME", THU, FRI)
    calls, files = len(http.calls), sorted(lake.storage.walk_files())
    past = lake.at(at(FRI))
    past.get_equity_prices("ACME", THU)
    with pytest.raises(Exception, match="ACME"):
        past.get_corporate_actions("ACME")  # never stored
    with pytest.raises(PermissionError):
        past._lake.storage.write_json("x.json", {})
    assert len(http.calls) == calls
    assert sorted(lake.storage.walk_files()) == files


def test_the_moment_must_be_a_past_one_with_a_timezone(lake, clock):
    go(clock, FRI)
    with pytest.raises(ValueError, match="timezone"):
        lake.at("2025-02-20")
    with pytest.raises(ValueError, match="future"):
        lake.at(at(MON))
    with pytest.raises(ValueError, match="was public"):
        lake.at(at(THU)).get_equity_prices("ACME", FRI)


def test_a_later_futures_correction_is_invisible_before_it_arrived(make_lake, clock, http):
    day = "2024-10-25"
    contract = future("NIFTY", "2024-10-31", lot=25)
    lake = fo_lake(make_lake, clock, http)
    serve_day(http, day, "2024-10-24", [contract.but(close="10")])
    go(clock, "2024-10-28")
    lake.get_fo_prices("NIFTY", day, day)
    go(clock, "2024-10-30")
    serve_day(http, day, "2024-10-24", [contract.but(close="99")])
    lake.get_fo_prices("NIFTY", day, day, cache="refresh")
    old = lake.at(at("2024-10-28", "09:00")).get_fo_prices("NIFTY", day)
    assert old["close"].tolist() == [10] and old["point_in_time_basis"].tolist() == [
        "first_download"
    ]
    assert lake.at(at("2024-10-29")).get_fo_prices("NIFTY", day, day)["close"].tolist() == [10]
    assert lake.at(at("2024-10-30")).get_fo_prices("NIFTY", day, day)["close"].tolist() == [99]
    assert old["session_date"].max().date() == date(2024, 10, 25)


def test_a_calendar_whose_first_version_is_gone_still_hides_later_evidence(lake, clock):
    go(clock, NEXT_THU)
    lake.get_equity_prices("ACME", THU, NEXT_THU)
    for _ in range(2):
        clock.advance(minutes=1)
        lake.get_exchange_calendar("2025-01-01", NEXT_THU, cache="refresh")
    lake.prune("exchange_calendar")
    past = lake.at(at(TUE, "09:00"))
    assert max(closes(past.get_equity_prices("ACME", THU))) == MON
    seen = past.get_exchange_calendar(THU, NEXT_THU, segments="CM")
    plain = lake.get_exchange_calendar(THU, TUE, segments="CM", known_at=at(TUE, "09:00"))
    assert seen["trading_status"].tolist() == plain["trading_status"].tolist()
