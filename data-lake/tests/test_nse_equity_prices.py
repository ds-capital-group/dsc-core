"""Canonical NSE daily equity bars built from shared bhavcopy session files.

All files here are synthetic fixtures in NSE's real layouts (see nse_equity_fixtures.py);
the live reconciliation is examples/nse_equity_prices_reconciliation.py.
"""

import json
import threading
import time
from datetime import UTC, date, datetime

import pandas as pd
import pytest
from corporate_action_fixtures import FakeHttp, record
from nse_calendar_fixtures import CLEARING_2024, TRADING_2024, master_json
from nse_equity_fixtures import (
    ACME,
    BETA,
    BOND,
    DVR,
    ETF,
    GAMMA,
    PREF,
    CalendarFiles,
    bar,
    equity_lake,
    legacy_file,
    make_isin,
    serve_session,
    udiff_file,
    url_of,
    zip_of,
)

from dsc_datalake import (
    ActionCoverageError,
    AmbiguousIdentityError,
    CacheMissError,
    FetchFailedError,
    HistoryUnavailableError,
    IncompatibleAdjustmentError,
    TemporarySourceError,
    UnknownIdentityError,
    adjust_prices,
    raw_prices_for_adjustment,
)
from dsc_datalake.datasets import (
    corporate_action_notices,
    corporate_action_observation_log,
    corporate_action_observations,
    nse_cm_bhavcopy,
)
from dsc_datalake.datasets.nse_bhavcopy import check_bhavcopy
from dsc_datalake.datasets.nse_equity_prices import (
    BAR_COLUMNS,
    build_bars,
    isin_class,
    match_session,
)
from dsc_datalake.sources.nse_bhavcopy import (
    ArchiveMissingError,
    NseBhavcopySource,
    SessionNotFinalError,
    parse_bhavcopy,
)
from dsc_datalake.sources.nse_corporate_actions import (
    ACTIONS_URL,
    ANNOUNCEMENTS_URL,
    NseCorporateActionSource,
)
from dsc_datalake.sources.nse_exchange_calendar import master_url
from dsc_datalake.sources.source import FetchRequest, SourceError

WEEK = ["2024-07-03", "2024-07-04", "2024-07-05", "2024-07-08", "2024-07-09"]
"""Wed-Fri in legacy format, then Mon-Tue in UDiFF; 6-7 Jul is a closed weekend."""


@pytest.fixture
def http():
    return FakeHttp()


@pytest.fixture
def calendar_files():
    return CalendarFiles()


@pytest.fixture
def lake(make_lake, clock, http, calendar_files):
    return equity_lake(make_lake, clock, http, calendar_files)


@pytest.fixture
def restart(make_lake, clock, http, calendar_files):
    """A new lake object on the same folder, as after a process restart."""
    return lambda: equity_lake(make_lake, clock, http, calendar_files)


def market(day, *extra, acme=100.0):
    return [
        bar("ACME", acme, prev=acme),
        bar("BETA", 50.0, isin=BETA),
        bar("GOLDBEES", 60.0, isin=ETF),
        bar("NCD24", 1000.0, series="N1", isin=BOND),
        bar("ACMEPREF", 90.0, series="P1", isin=PREF),
        *extra,
    ]


def serve_week(http, days=WEEK, **options):
    for day in days:
        serve_session(http, day, market(day), **options)


def bhav_calls(http):
    return [url for url in http.calls if "nsearchives" in url]


# ----- The query: range, identifiers, series, schema -----


def test_inclusive_range_for_two_symbols_is_sorted_raw_and_documented(lake, http):
    serve_week(http)
    bars = lake.get_nse_equity_prices(["BETA", "acme"], "2024-07-03", "2024-07-09")
    assert list(bars.columns) == BAR_COLUMNS
    assert bars[["query", "date"]].astype(str).agg(" ".join, axis=1).tolist() == [
        f"{q} {d}" for q in ("ACME", "BETA") for d in WEEK
    ]
    first = bars.iloc[0]
    assert (first["exchange"], first["segment"], first["currency"]) == ("NSE", "CM", "INR")
    assert (first["granularity"], first["price_basis"], first["bar_status"]) == (
        "1d",
        "raw",
        "traded",
    )
    assert first["close"] == 100.0 and first["volume"] == 1000 and first["turnover"] == 100000.0
    assert first["session_close_utc"] == pd.Timestamp("2024-07-03 10:00", tz="UTC")  # 15:30 IST
    assert (
        first["available_at"] >= first["fetched_at"]
        and first["availability_basis"] == "lake_commit"
    )
    assert bars.attrs["units"]["turnover"] == "INR" and bars.attrs["price_basis"] == "raw"
    assert bars.set_index("date")["file_format"].loc["2024-07-05"].iloc[0] == "legacy"
    assert bars.set_index("date")["file_format"].loc["2024-07-08"].iloc[0] == "udiff"
    assert len(bhav_calls(http)) == 5  # the closed weekend is never requested


def test_default_series_and_isin_policy_keep_equity_shares_only(lake, http):
    extra = [
        bar("GAMMA", 20.0, series="BE", isin=GAMMA),
        bar("SMECO", 30.0, series="SM", isin=make_isin("INE777Z0101")),
        bar("TATADVR", 40.0, isin=DVR),
        bar("ACME", 101.0, series="BL"),
    ]
    serve_session(http, "2024-07-08", market("2024-07-08", *extra))
    names = ["ACME", "GAMMA", "SMECO", "TATADVR", "GOLDBEES", "NCD24", "ACMEPREF"]
    bars = lake.get_nse_equity_prices(names, "2024-07-08", "2024-07-08")
    assert sorted(bars["query"]) == ["ACME", "GAMMA", "TATADVR"]
    assert bars.loc[bars["query"] == "ACME", "series"].tolist() == ["EQ"]
    coverage = lake.nse_equity_coverage(names, "2024-07-08", "2024-07-08")
    status = coverage.instruments.set_index("query")["instrument_status"]
    assert status["GOLDBEES"] == "excluded_not_equity"  # an ETF in series EQ
    assert status["SMECO"] == status["NCD24"] == status["ACMEPREF"] == "other_series_only"
    both = lake.get_nse_equity_prices("ACME", "2024-07-08", "2024-07-08", series=["EQ", "BL"])
    assert both["series"].tolist() == ["BL", "EQ"]  # separate rows, never merged
    pref = lake.get_nse_equity_prices("ACMEPREF", "2024-07-08", "2024-07-08", series="P1")
    assert pref.empty  # preference shares stay out even when their series is chosen
    assert len(bhav_calls(http)) == 1


def test_isin_classes_follow_the_security_type_digits():
    assert isin_class(ACME) == isin_class(DVR) == "equity_share"
    assert isin_class(ETF) == isin_class(BOND) == isin_class(PREF) == "not_equity_share"
    assert isin_class(None) == "isin_not_reported"
    assert isin_class("INE002A01019") == "isin_invalid"


def test_identifiers_are_validated_before_any_download(lake, http):
    for bad, by in (("BSE:ACME", "symbol"), ("ACME.NS", "symbol"), ("INE002A01019", "isin")):
        with pytest.raises(ValueError):
            lake.get_nse_equity_prices(bad, "2024-07-03", "2024-07-03", by=by)
    with pytest.raises(ValueError):
        lake.get_nse_equity_prices("ACME", "2024-07-03", "2024-07-03", by="instrument_id")
    with pytest.raises(ValueError):
        lake.get_nse_equity_prices("ACME", "2024-07-05", "2024-07-03")
    assert http.calls == []


def test_empty_results_have_the_same_schema(lake, http):
    serve_week(http)
    found = lake.get_nse_equity_prices("ACME", "2024-07-03", "2024-07-03")
    missing = lake.get_nse_equity_prices("NOSUCH", "2024-07-03", "2024-07-03")
    weekend = lake.get_nse_equity_prices("ACME", "2024-07-06", "2024-07-07")
    for empty in (missing, weekend):
        assert empty.empty and list(empty.columns) == BAR_COLUMNS
        assert (empty.dtypes == found.dtypes).all()
        assert empty.attrs["price_basis"] == "raw"


# ----- One shared download per session -----


def test_one_download_per_session_across_symbols_overlaps_and_restarts(lake, http, restart):
    serve_week(http, ["2024-07-01", "2024-07-02", *WEEK, "2024-07-10"])
    lake.get_nse_equity_prices("ACME", "2024-07-03", "2024-07-09")
    assert len(bhav_calls(http)) == 5
    lake.get_nse_equity_prices("BETA", "2024-07-04", "2024-07-08")  # another stock, same files
    assert len(bhav_calls(http)) == 5
    lake.get_nse_equity_prices(["ACME", "BETA"], "2024-07-01", "2024-07-10")  # overlap
    assert sorted(bhav_calls(http)[5:]) == sorted(
        url_of(d) for d in ("2024-07-01", "2024-07-02", "2024-07-10")
    )
    again = restart().get_nse_equity_prices("BETA", "2024-07-01", "2024-07-10", cache="offline")
    assert len(again) == 8 and len(bhav_calls(http)) == 8
    assert set(lake.summary(nse_cm_bhavcopy.name)["key"]) == {
        "2024-07-01",
        "2024-07-02",
        *WEEK,
        "2024-07-10",
    }


def test_concurrent_callers_fetch_each_session_once(http, restart):
    for day in WEEK:
        payload = (
            legacy_file(day, market(day)) if day < "2024-07-08" else udiff_file(day, market(day))
        )

        def slow(payload=payload):
            time.sleep(0.05)
            return payload

        http.payloads[url_of(day)] = slow
    results, errors = {}, []

    def ask(name):
        try:
            results[name] = restart().get_nse_equity_prices(name, WEEK[0], WEEK[-1])
        except Exception as error:  # surfaced below
            errors.append(error)

    threads = [threading.Thread(target=ask, args=(n,)) for n in ("ACME", "BETA", "ACME")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert not errors
    assert sorted(bhav_calls(http)) == sorted(url_of(d) for d in WEEK)
    assert len(results["ACME"]) == len(results["BETA"]) == 5


def test_offline_misses_and_explicit_refresh(lake, http, clock):
    serve_week(http)
    lake.get_nse_equity_prices("ACME", "2024-07-03", "2024-07-04")
    with pytest.raises(CacheMissError, match="2024-07-05"):
        lake.get_nse_equity_prices("ACME", "2024-07-03", "2024-07-08", cache="offline")
    coverage = lake.nse_equity_coverage("ACME", "2024-07-03", "2024-07-08", cache="offline")
    status = coverage.sessions.set_index("date")["file_status"].astype(str)
    assert status.loc["2024-07-05"] == status.loc["2024-07-08"] == "not_stored"
    assert len(bhav_calls(http)) == 2
    serve_session(http, "2024-07-04", market("2024-07-04", acme=105.0))  # an NSE correction
    clock.advance(hours=1)
    assert lake.get_nse_equity_prices("ACME", "2024-07-04", "2024-07-04")["close"].item() == 100.0
    refreshed = lake.get_nse_equity_prices("ACME", "2024-07-04", "2024-07-04", cache="refresh")
    assert refreshed["close"].item() == 105.0 and len(bhav_calls(http)) == 3
    assert len(lake.history(nse_cm_bhavcopy.name, keys="2024-07-04")) == 2


# ----- File formats and validation -----


def test_legacy_and_udiff_files_around_the_transition(lake, http):
    serve_session(http, "2024-07-05", [bar("ACME", 100.0, last=0.0)])
    serve_session(http, "2024-07-08", [bar("ACME", 101.0, prev=100.0, last="")])
    bars = lake.get_nse_equity_prices("ACME", "2024-07-05", "2024-07-08").set_index("date")
    assert sorted(bhav_calls(http)) == [
        "https://nsearchives.nseindia.com/content/cm/BhavCopy_NSE_CM_0_0_0_20240708_F_0000.csv.zip",
        "https://nsearchives.nseindia.com/content/historical/EQUITIES/2024/JUL/cm05JUL2024bhav.csv.zip",
    ]
    # Legacy writes 0 where UDiFF leaves "last" blank; neither is a price.
    assert pd.isna(bars.loc["2024-07-05", "last"]) and pd.isna(bars.loc["2024-07-08", "last"])
    assert bars.loc["2024-07-05", "quality_flags"] == "zero_sentinel:last"
    assert bars.loc["2024-07-08", "quality_flags"] == "not_published:last"
    assert lake.get_bhavcopy("2024-07-05")["last"].item() == 0.0  # the stored file is unchanged


def test_udiff_rows_outside_the_cm_segment_are_ignored():
    raw = udiff_file("2024-07-08", [bar("ACME", 1.0)])
    frame = parse_bhavcopy(raw, day=date(2024, 7, 8), file_format="udiff", url="u")
    assert len(frame) == 1
    with pytest.raises(SourceError, match="no CM rows") as raised:
        parse_bhavcopy(
            udiff_file("2024-07-08", [bar("ACME", 1.0)], segment="FO"),
            day=date(2024, 7, 8),
            file_format="udiff",
            url="u",
        )
    assert raised.value.reason == "no CM rows" and raised.value.payload is not None


def test_a_rejected_cm_file_names_the_failed_check():
    raw = b"<html>blocked</html>"
    with pytest.raises(SourceError, match="File is not a zip file") as raised:
        parse_bhavcopy(raw, day=date(2024, 7, 8), file_format="udiff", url="u")
    assert raised.value.payload == raw and raised.value.source_uri == "u"


def _bad_files():
    good = [bar("ACME", 100.0)]
    lines = [
        "SYMBOL,SERIES,OPEN,HIGH,LOW,CLOSE,LAST,PREVCLOSE,TOTTRDQTY,TOTTRDVAL,TIMESTAMP,CLOSE,",
        "ACME,EQ,1,1,1,1,1,1,1,1,04-JUL-2024,1,",
    ]
    return {
        "wrong date": legacy_file("2024-07-03", good),
        "duplicate rows": legacy_file("2024-07-04", good * 2),
        "not a zip": b"<html>blocked</html>",
        "missing column": zip_of(
            "x.csv", ["SYMBOL,SERIES,OPEN,HIGH,LOW,TIMESTAMP", "ACME,EQ,1,1,1,04-JUL-2024"]
        ),
        "repeated header": zip_of("x.csv", lines),
        "negative price": legacy_file("2024-07-04", [bar("ACME", 100.0, low=-1.0)]),
        "high below low": legacy_file("2024-07-04", [bar("ACME", 100.0, high=90.0, low=95.0)]),
        "negative volume": legacy_file("2024-07-04", [bar("ACME", 100.0, volume=-5)]),
        "fractional volume": legacy_file("2024-07-04", [bar("ACME", 100.0, volume=1.5)]),
        "no rows": legacy_file("2024-07-04", []),
        "infinite price": legacy_file("2024-07-04", [bar("ACME", float("inf"), high=1.0, low=1.0)]),
        "infinite turnover": legacy_file("2024-07-04", [bar("ACME", 100.0, turnover="inf")]),
        "nan text": legacy_file("2024-07-04", [bar("ACME", 100.0, prev="nan")]),
        "infinite volume": legacy_file(
            "2024-07-04", [bar("ACME", 100.0, volume="Infinity", turnover=1.0)]
        ),
    }


@pytest.mark.parametrize("problem", list(_bad_files()))
def test_bad_files_publish_nothing(lake, http, problem):
    http.payloads[url_of("2024-07-04")] = _bad_files()[problem]
    with pytest.raises(FetchFailedError):
        lake.get_nse_equity_prices("ACME", "2024-07-04", "2024-07-04")
    coverage = lake.nse_equity_coverage("ACME", "2024-07-04", "2024-07-04")
    assert coverage.sessions["file_status"].tolist() == ["invalid_file"]
    assert coverage.summary["failed_sessions"].item() == 1
    assert lake.summary(nse_cm_bhavcopy.name).empty


def test_odd_but_possible_values_are_flagged_not_rejected(lake, http):
    serve_session(
        http,
        "2024-07-04",
        [
            bar("ACME", 50.0, prev=100.0, open=98.0, high=99.0, low=49.0),  # e.g. an ex-date
            bar("BETA", 50.0, isin=BETA, volume=0, trades=0),
            bar("GAMMA", 10.0, isin=GAMMA, open=12.0, high=11.0, low=9.0),
        ],
    )
    bars = lake.get_nse_equity_prices(["ACME", "BETA", "GAMMA"], "2024-07-04", "2024-07-04")
    flags = bars.set_index("query")
    assert flags.loc["ACME", "quality_flags"] == "large_move" and flags.loc["ACME", "close"] == 50.0
    assert flags.loc["BETA", "bar_status"] == "no_trades_reported"
    assert flags.loc["GAMMA", "quality_flags"] == "outside_high_low"


def test_non_finite_values_already_stored_are_never_traded_bars(lake, http):
    serve_session(http, "2024-07-04", [bar("ACME", 100.0)])
    coverage = lake.nse_equity_coverage("ACME", "2024-07-04", "2024-07-04")
    file = lake.get_bhavcopy("2024-07-04").assign(close=float("inf"), turnover=float("-inf"))
    assert any(p.is_error for p in check_bhavcopy(file))
    rows, presence = match_session(file, ["ACME"], "symbol", ("EQ",))
    presence = pd.DataFrame([dict(p, date=pd.Timestamp("2024-07-04")) for p in presence])
    bars = build_bars([rows], coverage.sessions, presence, by="symbol")
    row = bars.iloc[0]
    assert pd.isna(row["close"]) and pd.isna(row["turnover"])
    assert row["bar_status"] == "prices_missing"
    assert (
        "non_finite:close" in row["quality_flags"] and "non_finite:turnover" in row["quality_flags"]
    )


# ----- Calendar, availability and missing data -----


def test_ranges_reaching_past_now_are_never_complete(lake, http, clock):
    serve_session(http, "2025-01-09", market("2025-01-09"))
    serve_session(http, "2025-01-10", market("2025-01-10"))
    clock.set_india_time(2025, 1, 10, 17)  # today's session is not final yet

    def summary(start, end):
        return lake.nse_equity_coverage("ACME", start, end).summary.iloc[0]

    unfinished = summary("2025-01-09", "2025-01-10")
    assert unfinished["valid_files"] == 1 and unfinished["not_yet_available_days"] == 1
    assert not unfinished["market_files_complete"]
    future = summary("2025-01-13", "2025-01-17")
    assert future["not_yet_available_days"] == 5 and not future["market_files_complete"]
    assert summary("2025-01-09", "2025-01-09")["market_files_complete"]
    assert summary("2024-07-06", "2024-07-07")["market_files_complete"]  # proven closed
    clock.set_india_time(2025, 1, 10, 19)
    assert summary("2025-01-09", "2025-01-10")["market_files_complete"]


def test_holidays_are_never_fetched_and_special_sessions_are(lake, http):
    serve_session(http, "2024-03-01", market("2024-03-01"))
    serve_session(http, "2024-03-02", market("2024-03-02"))  # Saturday live trading session
    bars = lake.get_nse_equity_prices("ACME", "2024-03-01", "2024-03-03")
    assert bars["date"].dt.date.tolist() == [date(2024, 3, 1), date(2024, 3, 2)]
    assert bars["session_type"].tolist() == ["regular", "special"]
    holiday = lake.nse_equity_coverage("ACME", "2024-07-17", "2024-07-17")  # Moharram
    assert holiday.sessions["file_status"].tolist() == ["closed"]
    assert url_of("2024-03-03") not in http.calls and url_of("2024-07-17") not in http.calls


def test_today_waits_for_publication_including_late_special_sessions(lake, http, clock):
    serve_session(http, "2025-01-10", market("2025-01-10"))
    clock.set_india_time(2025, 1, 10, 17)
    early = lake.nse_equity_coverage("ACME", "2025-01-09", "2025-01-11")
    assert early.sessions["file_status"].tolist()[1:] == ["not_yet_available", "future"]
    assert lake.get_nse_equity_prices("ACME", "2025-01-10", "2025-01-10").empty
    assert http.calls == [url_of("2025-01-09")]  # only the finished session was asked for
    clock.set_india_time(2025, 1, 10, 19)
    assert len(lake.get_nse_equity_prices("ACME", "2025-01-10", "2025-01-10")) == 1

    serve_session(http, "2024-11-01", market("2024-11-01"))  # Muhurat 18:00-19:00
    clock.set_india_time(2024, 11, 1, 21)
    assert lake.get_nse_equity_prices("ACME", "2024-11-01", "2024-11-01").empty
    assert url_of("2024-11-01") not in http.calls
    clock.set_india_time(2024, 11, 1, 22, 5)
    assert (
        lake.get_nse_equity_prices("ACME", "2024-11-01", "2024-11-01")["session_type"].item()
        == "muhurat"
    )


def test_source_never_finalizes_today_without_a_known_close(clock):
    clock.set_india_time(2025, 1, 11, 21)  # a Saturday after 18:30
    source = NseBhavcopySource(calendar=lambda day: ("unknown", None), clock=clock, http=FakeHttp())
    request = FetchRequest(datasets=("nse_cm_bhavcopy",), key={"session": "2025-01-11"})
    with pytest.raises(SessionNotFinalError):
        source.fetch(request)
    assert source.http.calls == []


def test_unknown_calendar_days_are_unresolved_never_closed(lake, http, caplog):
    # 2018 is outside the reviewed window, so its weekends are unknown.
    weekend = lake.nse_equity_coverage("ACME", "2018-03-03", "2018-03-04")
    assert set(weekend.sessions["file_status"]) == {"calendar_unknown_not_probed"}
    assert set(weekend.sessions["calendar_status"]) == {"unknown"}
    assert bhav_calls(http) == []
    serve_session(http, "2018-03-03", market("2018-03-03"))
    with caplog.at_level("WARNING", logger="dsc_datalake"):
        probed = lake.get_nse_equity_prices(
            "ACME", "2018-03-03", "2018-03-04", probe_unknown_weekends=True
        )
    assert probed["date"].dt.date.tolist() == [date(2018, 3, 3)]
    assert "session_coverage_unresolved" in caplog.text  # Sunday: 404, but not proven closed
    sunday = lake.nse_equity_coverage(
        "ACME", "2018-03-04", "2018-03-04", probe_unknown_weekends=True
    )
    assert sunday.sessions["file_status"].tolist() == ["archive_missing_calendar_unknown"]
    assert set(lake.summary(nse_cm_bhavcopy.name)["key"]) == {"2018-03-03"}


def test_years_without_a_calendar_and_files_without_isins(lake, http, calendar_files):
    rows = [bar("ACME", 100.0, isin=None)]
    serve_session(http, "2010-06-01", rows, with_isin=False)
    coverage = lake.nse_equity_coverage("ACME", "2010-06-01", "2010-06-02")
    assert coverage.sessions["calendar_status"].tolist() == ["no_nse_calendar"] * 2
    assert coverage.sessions["file_status"].tolist() == [
        "valid",
        "archive_missing_calendar_unknown",
    ]
    assert any("2010" in note for note in coverage.limitations)
    assert not any("2010" in url for url in calendar_files.calls)  # no master exists; not asked
    with pytest.raises(UnknownIdentityError, match="no valid reported ISIN"):
        lake.get_nse_equity_prices("ACME", "2010-06-01", "2010-06-01")
    loose = lake.get_nse_equity_prices("ACME", "2010-06-01", "2010-06-01", identity="unresolved")
    row = loose.iloc[0]
    assert row["identity_status"] == "isin_not_reported" and pd.isna(row["instrument_id"])
    assert row["classification"] == "unverified_no_isin" and pd.isna(row["trades"])
    by_isin = lake.nse_equity_coverage(ACME, "2010-06-01", "2010-06-01", by="isin")
    assert by_isin.instruments["instrument_status"].tolist() == ["isin_not_in_file"]


def test_missing_open_archive_and_http_failures_never_become_coverage(lake, http, caplog):
    serve_week(http)
    http.payloads[url_of("2024-07-04")] = None  # 404 on an open session
    http.payloads[url_of("2024-07-05")] = SourceError("NSE HTTP 403 for bhavcopy; no coverage")
    http.payloads[url_of("2024-07-08")] = TemporarySourceError("NSE HTTP 429")
    with pytest.raises(FetchFailedError) as raised:
        lake.get_nse_equity_prices("ACME", "2024-07-03", "2024-07-09")
    assert set(raised.value.failures) == {"2024-07-04", "2024-07-05", "2024-07-08"}
    assert isinstance(raised.value.failures["2024-07-04"], ArchiveMissingError)
    with caplog.at_level("WARNING", logger="dsc_datalake"):
        kept = lake.get_nse_equity_prices("ACME", "2024-07-03", "2024-07-09", on_error="skip")
    assert kept["date"].dt.date.astype(str).tolist() == ["2024-07-03", "2024-07-09"]
    assert "skipped" in caplog.text
    coverage = lake.nse_equity_coverage("ACME", "2024-07-03", "2024-07-09")
    status = coverage.sessions.set_index("date")["file_status"].astype(str)
    assert status.loc["2024-07-04"] == "archive_missing_open"
    assert status.loc["2024-07-05"] == status.loc["2024-07-08"] == "fetch_failed"
    assert not coverage.summary["market_files_complete"].item()
    assert set(lake.summary(nse_cm_bhavcopy.name)["key"]) == {"2024-07-03", "2024-07-09"}
    assert kept.set_index("date").loc["2024-07-09", "quality_flags"] == "after_unverified_session"


def test_an_absent_instrument_is_reported_not_filled(lake, http):
    for day in WEEK:
        rows = [r for r in market(day) if not (day == "2024-07-04" and r["symbol"] == "ACME")]
        serve_session(http, day, rows)
    bars = lake.get_nse_equity_prices("ACME", WEEK[0], WEEK[-1])
    assert "2024-07-04" not in set(bars["date"].dt.date.astype(str))  # never forward-filled
    assert (bars["close"] > 0).all()
    assert bars.set_index("date").loc["2024-07-05", "quality_flags"] == "after_absence"
    coverage = lake.nse_equity_coverage(["ACME", "BETA"], WEEK[0], WEEK[-1])
    summary = coverage.summary.set_index("query")
    assert summary.loc["ACME", "absent_sessions"] == 1
    assert not summary.loc["ACME", "present_in_every_valid_file"]
    assert summary.loc["ACME", "market_files_complete"]  # the market files are fine
    assert summary.loc["BETA", "present_in_every_valid_file"]
    assert summary.loc["ACME", "first_observed_date"] == pd.Timestamp("2024-07-03")
    assert summary.loc["ACME", "last_observed_date"] == pd.Timestamp("2024-07-09")


# ----- Identity -----


def test_a_rename_is_followed_by_isin_but_not_by_literal_symbol(lake, http):
    for day in WEEK:
        name = "OLDCO" if day < "2024-07-08" else "NEWCO"
        serve_session(http, day, [bar(name, 10.0, isin=GAMMA)])
    old = lake.get_nse_equity_prices("OLDCO", WEEK[0], WEEK[-1])
    assert len(old) == 3
    followed = lake.get_nse_equity_prices(GAMMA, WEEK[0], WEEK[-1], by="isin")
    assert followed["symbol"].tolist() == ["OLDCO"] * 3 + ["NEWCO"] * 2
    assert followed["instrument_id"].nunique() == 1 and followed["query"].unique().tolist() == [
        GAMMA
    ]
    same = lake.get_nse_equity_prices(
        followed["instrument_id"].iloc[0], WEEK[0], WEEK[-1], by="instrument_id"
    )
    assert same["symbol"].tolist() == followed["symbol"].tolist()
    coverage = lake.nse_equity_coverage(GAMMA, WEEK[0], WEEK[-1], by="isin").summary
    assert coverage["symbols_observed"].item() == "NEWCO;OLDCO"


def test_a_reused_ticker_or_changed_isin_is_never_joined_silently(lake, http):
    other = make_isin("INE555E0101")
    for day in WEEK:
        serve_session(http, day, [bar("REUSED", 10.0, isin=GAMMA if day < "2024-07-08" else other)])
    with pytest.raises(AmbiguousIdentityError, match="several ISINs"):
        lake.get_nse_equity_prices("REUSED", WEEK[0], WEEK[-1])
    literal = lake.get_nse_equity_prices("REUSED", WEEK[0], WEEK[-1], identity="unresolved")
    assert set(literal["identity_status"]) == {"multiple_isins_for_symbol"}
    assert literal["instrument_id"].nunique() == 2
    assert len(lake.get_nse_equity_prices(GAMMA, WEEK[0], WEEK[-1], by="isin")) == 3
    summary = lake.nse_equity_coverage("REUSED", WEEK[0], WEEK[-1]).summary
    assert summary["identity_status"].item() == "multiple_isins_for_symbol"


def test_an_invalid_reported_isin_is_unresolved(lake, http):
    serve_session(http, "2024-07-04", [bar("ODD", 10.0, isin="INE002A01019")])
    with pytest.raises(UnknownIdentityError):
        lake.get_nse_equity_prices("ODD", "2024-07-04", "2024-07-04")
    row = lake.get_nse_equity_prices("ODD", "2024-07-04", "2024-07-04", identity="unresolved")
    assert row["identity_basis"].item() == "isin_invalid" and pd.isna(row["instrument_id"].item())


# ----- Raw prices and adjustment -----


def test_raw_prices_stay_unchanged_and_feed_the_existing_factor_engine(
    lake, http, clock, make_lake
):
    actions = NseCorporateActionSource(
        listing=lambda ticker: [{"series": "EQ", "isin": ACME}] if ticker == "ACME" else [],
        clock=clock,
        http=http,
    )
    for dataset in (
        corporate_action_observations,
        corporate_action_notices,
        corporate_action_observation_log,
    ):
        lake.add_dataset(dataset, actions)
    http.payloads[f"{ACTIONS_URL}?index=equities&symbol=ACME&"] = json.dumps(
        [record("Bonus 1:1", "08-Jul-2024", isin=ACME)]
    ).encode()
    http.payloads[f"{ANNOUNCEMENTS_URL}?index=equities&symbol=ACME&"] = b"[]"
    for day in WEEK:
        close = 200.0 if day < "2024-07-08" else 100.0
        prev = 200.0 if day <= "2024-07-08" else 100.0
        serve_session(http, day, [bar("ACME", close, prev=prev)])
    bars = lake.get_nse_equity_prices("ACME", WEEK[0], WEEK[-1])
    before = bars.copy()
    with pytest.raises(IncompatibleAdjustmentError, match="raw_prices_for_adjustment"):
        lake.get_adjusted_prices("ACME", WEEK[0], WEEK[-1], prices=bars, price_basis="raw")
    raw = raw_prices_for_adjustment(bars)
    with pytest.raises(ActionCoverageError, match="exchange_ledger_only"):
        lake.get_adjusted_prices(
            "ACME",
            WEEK[0],
            WEEK[-1],
            prices=raw,
            price_basis="raw",
            convention="split_adjusted",
            on_unverified_coverage="raise",
        )
    adjusted = lake.get_adjusted_prices(
        "ACME",
        WEEK[0],
        WEEK[-1],
        prices=raw,
        price_basis="raw",
        convention="split_adjusted",
        on_unverified_coverage="flag",
    )
    assert adjusted["adj_close"].tolist() == [100.0] * 5
    assert adjusted["close"].tolist() == [200.0] * 3 + [100.0] * 2
    assert set(adjusted["action_coverage"]) == {"exchange_ledger_only"}
    pd.testing.assert_frame_equal(bars, before)  # the query result itself is untouched
    assert bars.set_index("date").loc["2024-07-08", "quality_flags"] == "large_move"
    with pytest.raises(IncompatibleAdjustmentError):
        adjust_prices(adjusted, adjusted.head(0), price_basis="raw", convention="split_adjusted")
    with pytest.raises(IncompatibleAdjustmentError):
        lake.get_adjusted_prices(
            "ACME", WEEK[0], WEEK[-1], prices=raw, price_basis="provider_adjusted"
        )


def test_the_adjustment_adapter_never_joins_different_securities(lake, http):
    other = make_isin("INE555E0101")
    for day in WEEK:
        serve_session(http, day, [bar("REUSED", 10.0, isin=GAMMA if day < "2024-07-08" else other)])
    literal = lake.get_nse_equity_prices("REUSED", WEEK[0], WEEK[-1], identity="unresolved")
    with pytest.raises(UnknownIdentityError, match="not one proven security"):
        raw_prices_for_adjustment(literal)
    relabelled = literal.assign(identity_status="resolved")  # even if a caller edits the label
    with pytest.raises(AmbiguousIdentityError, match="several securities"):
        raw_prices_for_adjustment(relabelled)
    first = lake.get_nse_equity_prices(GAMMA, WEEK[0], WEEK[-1], by="isin")
    assert set(raw_prices_for_adjustment(first)["isin"]) == {GAMMA}
    serve_session(http, "2010-06-01", [bar("OLD", 10.0, isin=None)], with_isin=False)
    no_isin = lake.get_nse_equity_prices("OLD", "2010-06-01", "2010-06-01", identity="unresolved")
    with pytest.raises(UnknownIdentityError):
        raw_prices_for_adjustment(no_isin)


def test_the_adjustment_adapter_refuses_ambiguous_shapes(lake, http):
    for day in WEEK:
        name = "OLDCO" if day < "2024-07-08" else "NEWCO"
        serve_session(
            http, day, [bar(name, 10.0, isin=GAMMA), bar(name, 10.0, isin=GAMMA, series="BE")]
        )
    both = lake.get_nse_equity_prices(GAMMA, WEEK[0], WEEK[-1], by="isin")
    with pytest.raises(ValueError, match="select one series"):
        raw_prices_for_adjustment(both)
    eq = both[both["series"] == "EQ"]
    with pytest.raises(ValueError, match="ledger_symbol"):
        raw_prices_for_adjustment(eq)
    shaped = raw_prices_for_adjustment(eq, ledger_symbol="NEWCO")
    assert set(shaped["symbol"]) == {"NSE:NEWCO"} and shaped.attrs["price_basis"] == "raw"
    with pytest.raises(ValueError):
        raw_prices_for_adjustment(pd.DataFrame({"symbol": ["X"]}))


# ----- Reproducibility and retention -----


def test_a_multi_session_pin_and_as_of_reproduce_bars_after_corrections(lake, http, clock):
    serve_week(http)
    first = lake.get_nse_equity_prices(["ACME", "BETA"], WEEK[0], WEEK[-1])
    pin = lake.snapshot_nse_equity_prices(WEEK[0], WEEK[-1])
    recorded = first["available_at"].max()
    clock.advance(hours=1)
    serve_session(http, "2024-07-04", market("2024-07-04", acme=111.0))
    lake.get_nse_equity_prices("ACME", "2024-07-04", "2024-07-04", cache="refresh")
    calls = len(http.calls)
    current = lake.get_nse_equity_prices(["ACME", "BETA"], WEEK[0], WEEK[-1])
    pinned = lake.get_nse_equity_prices(["ACME", "BETA"], WEEK[0], WEEK[-1], snapshot_id=pin)
    as_of = lake.get_nse_equity_prices(["ACME", "BETA"], WEEK[0], WEEK[-1], as_of=recorded)
    assert current.set_index(["query", "date"]).loc[("ACME", "2024-07-04"), "close"] == 111.0
    for old in (pinned, as_of):
        pd.testing.assert_frame_equal(old, first)
    narrower = lake.get_nse_equity_prices("BETA", "2024-07-04", "2024-07-05", snapshot_id=pin)
    assert len(narrower) == 2
    assert len(http.calls) == calls  # historical reads never fetch
    with pytest.raises(ValueError, match="outside"):
        lake.get_nse_equity_prices("ACME", "2024-07-01", "2024-07-09", snapshot_id=pin)
    with pytest.raises(ValueError):
        lake.get_nse_equity_prices("ACME", WEEK[0], WEEK[-1], snapshot_id=pin, cache="refresh")
    with pytest.raises(ValueError, match="snapshot_nse_equity_prices"):
        bhav_pin = lake.snapshot(nse_cm_bhavcopy.name, keys=WEEK[0])
        lake.get_nse_equity_prices("ACME", WEEK[0], WEEK[0], snapshot_id=bhav_pin)


def test_pruned_pins_expire_without_substitution(lake, http, clock):
    serve_week(http)
    first = lake.get_nse_equity_prices("ACME", WEEK[0], WEEK[-1])
    pin = lake.snapshot_nse_equity_prices(WEEK[0], WEEK[-1])
    recorded = first["available_at"].max()
    for price in (111.0, 122.0):
        clock.advance(hours=1)
        serve_session(http, "2024-07-04", market("2024-07-04", acme=price))
        lake.get_nse_equity_prices("ACME", "2024-07-04", "2024-07-04", cache="refresh")
    calls = len(http.calls)
    pinned = lake.get_nse_equity_prices("ACME", WEEK[0], WEEK[-1], snapshot_id=pin)
    assert pinned["close"].tolist() == first["close"].tolist()
    lake.prune("nse_cm_bhavcopy", "2024-07-04")
    with pytest.raises(HistoryUnavailableError):
        lake.get_nse_equity_prices("ACME", WEEK[0], WEEK[-1], snapshot_id=pin)
    with pytest.raises(HistoryUnavailableError):
        lake.get_nse_equity_prices("ACME", WEEK[0], WEEK[-1], as_of=recorded)
    coverage = lake.nse_equity_coverage("ACME", WEEK[0], WEEK[-1], snapshot_id=pin)
    status = coverage.sessions.set_index("date")["file_status"].astype(str)
    assert status.loc["2024-07-04"] == "history_unavailable" and status.loc["2024-07-03"] == "valid"
    assert len(http.calls) == calls


def test_pinned_reads_use_the_pinned_calendar_not_todays(lake, http, calendar_files, clock):
    serve_week(http)
    first = lake.get_nse_equity_prices("ACME", WEEK[0], WEEK[-1])
    pin = lake.snapshot_nse_equity_prices(WEEK[0], WEEK[-1])
    # NSE later lists 4-Jul as a holiday; the current calendar changes, the pin must not.
    holidays = [*TRADING_2024, ("04-Jul-2024", "Late holiday")]
    calendar_files.payloads[master_url("trading", 2024)] = master_json(holidays)
    calendar_files.payloads[master_url("clearing", 2024)] = master_json(CLEARING_2024)
    clock.advance(hours=1)
    lake.get_exchange_calendar("2024-01-01", "2024-12-31", cache="refresh")
    current = lake.nse_equity_coverage("ACME", WEEK[0], WEEK[-1])
    assert current.sessions.set_index("date").loc["2024-07-04", "calendar_status"] != "open"
    pinned = lake.get_nse_equity_prices("ACME", WEEK[0], WEEK[-1], snapshot_id=pin)
    pd.testing.assert_frame_equal(pinned, first)


def test_a_pin_never_fetches_sessions_it_does_not_hold(lake, http):
    serve_week(http)
    lake.get_nse_equity_prices("ACME", WEEK[0], WEEK[1])
    pin = lake.snapshot_nse_equity_prices(WEEK[0], WEEK[-1])
    calls = len(http.calls)
    with pytest.raises(HistoryUnavailableError, match="2024-07-05"):
        lake.get_nse_equity_prices("ACME", WEEK[0], WEEK[-1], snapshot_id=pin)
    coverage = lake.nse_equity_coverage("ACME", WEEK[0], WEEK[-1], snapshot_id=pin)
    assert (coverage.sessions["file_status"] == "not_in_snapshot").sum() == 3
    assert len(http.calls) == calls
    assert lake.snapshot_info(pin)["components"]["exchange_calendar"] is not None


def test_bundle_pins_are_refused_by_the_generic_get(lake, http):
    serve_week(http)
    lake.get_nse_equity_prices("ACME", WEEK[0], WEEK[0])
    pin = lake.snapshot_nse_equity_prices(WEEK[0], WEEK[0])
    with pytest.raises(ValueError, match="does not contain"):
        lake.get(nse_cm_bhavcopy.name, keys=WEEK[0], snapshot_id=pin)


def test_receipts_keep_the_original_archive_for_every_session(lake, http):
    serve_week(http)
    bars = lake.get_nse_equity_prices("ACME", WEEK[0], WEEK[-1])
    receipts = lake.receipts(nse_cm_bhavcopy.name, keys=WEEK)
    assert len(receipts) == 5 and all(r["payload_retained"] for r in receipts)
    hashes = {p["sha256"] for r in receipts for p in r["payloads"] if p["file"] == "original.bin"}
    assert set(bars["evidence_sha256"]) == hashes
    assert {r["source_uri"] for r in receipts} == set(bars["evidence_url"])


def test_as_of_before_any_download_is_unavailable_not_empty(lake, http):
    serve_week(http)
    lake.get_nse_equity_prices("ACME", WEEK[0], WEEK[-1])
    with pytest.raises(HistoryUnavailableError):
        lake.get_nse_equity_prices(
            "ACME", WEEK[0], WEEK[-1], as_of=datetime(2020, 1, 1, tzinfo=UTC)
        )


# ----- QA regressions: missing evidence must fail, not come back empty -----


def test_pinning_a_range_with_no_stored_session_fails_clearly(lake, http):
    with pytest.raises(CacheMissError, match="run get_nse_equity_prices"):
        lake.snapshot_nse_equity_prices(WEEK[0], WEEK[-1])  # empty lake
    serve_week(http)
    lake.get_nse_equity_prices("ACME", WEEK[0], WEEK[0])
    with pytest.raises(CacheMissError):
        lake.snapshot_nse_equity_prices("2024-07-15", "2024-07-16")  # other sessions stored


def test_offline_reads_without_the_calendar_or_before_2011_fail(lake, http):
    with pytest.raises(CacheMissError):
        lake.get_nse_equity_prices("ACME", WEEK[0], WEEK[-1], cache="offline")  # empty lake
    with pytest.raises(CacheMissError):
        lake.get_nse_equity_prices(
            "ACME", "2010-06-01", "2010-06-05", identity="unresolved", cache="offline"
        )
    coverage = lake.nse_equity_coverage("ACME", "2010-06-04", "2010-06-05", cache="offline")
    assert coverage.sessions["file_status"].tolist() == [
        "not_stored",
        "calendar_unknown_not_stored",
    ]
    assert http.calls == []


def test_as_of_before_a_file_was_downloaded_fails_even_on_unknown_days(lake, http, clock):
    serve_session(http, "2010-06-01", [bar("ACME", 100.0, isin=None)], with_isin=False)
    serve_session(http, "2018-03-03", market("2018-03-03"))  # an unknown-calendar Saturday
    lake.get_nse_equity_prices("ACME", "2010-06-01", "2010-06-01", identity="unresolved")
    lake.get_nse_equity_prices("ACME", "2018-03-03", "2018-03-03", probe_unknown_weekends=True)
    before = datetime(2020, 1, 1, tzinfo=UTC)
    with pytest.raises(HistoryUnavailableError):
        lake.get_nse_equity_prices(
            "ACME", "2010-06-01", "2010-06-01", identity="unresolved", as_of=before
        )
    with pytest.raises(HistoryUnavailableError):
        lake.get_nse_equity_prices("ACME", "2018-03-03", "2018-03-03", as_of=before)


def test_a_failed_calendar_never_downgrades_a_missing_weekday_archive(lake, http, calendar_files):
    calendar_files.payloads[master_url("trading", 2024)] = SourceError("NSE HTTP 503")
    serve_session(http, "2024-07-03", market("2024-07-03"))
    serve_session(http, "2024-07-05", market("2024-07-05"))
    http.payloads[url_of("2024-07-04")] = None  # 404
    with pytest.raises(FetchFailedError) as raised:
        lake.get_nse_equity_prices("ACME", "2024-07-03", "2024-07-07")
    assert set(raised.value.failures) == {"2024-07-04"}
    coverage = lake.nse_equity_coverage("ACME", "2024-07-03", "2024-07-07")
    status = coverage.sessions.set_index("date")
    assert set(status["calendar_status"]) == {"calendar_unavailable"}
    assert status.loc["2024-07-04", "file_status"] == "archive_missing_open"
    assert status.loc["2024-07-06", "file_status"] == "calendar_unknown_not_probed"
    assert url_of("2024-07-06") not in http.calls


def test_coverage_reports_an_unavailable_calendar_history_instead_of_raising(lake, http):
    serve_week(http)
    lake.get_nse_equity_prices("ACME", WEEK[0], WEEK[-1])
    before = datetime(2020, 1, 1, tzinfo=UTC)
    with pytest.raises(HistoryUnavailableError):
        lake.get_nse_equity_prices("ACME", WEEK[0], WEEK[-1], as_of=before)
    coverage = lake.nse_equity_coverage("ACME", WEEK[0], WEEK[-1], as_of=before)
    sessions = coverage.sessions.set_index("date")
    assert set(sessions["calendar_status"]) == {"calendar_unavailable"}
    assert sessions.loc["2024-07-03", "file_status"] == "history_unavailable"
    assert not coverage.summary["market_files_complete"].item()
    assert any("calendar unavailable" in note for note in coverage.limitations)


def test_isin_queries_on_files_without_isins_are_not_silently_empty(lake, http, caplog):
    serve_session(http, "2010-06-01", [bar("ACME", 100.0, isin=None)], with_isin=False)
    with pytest.raises(UnknownIdentityError, match="no ISIN column"):
        lake.get_nse_equity_prices(ACME, "2010-06-01", "2010-06-01", by="isin")
    with caplog.at_level("WARNING", logger="dsc_datalake"):
        loose = lake.get_nse_equity_prices(
            ACME, "2010-06-01", "2010-06-01", by="isin", identity="unresolved"
        )
    assert loose.empty and "no ISIN column" in caplog.text


def test_continuity_follows_the_security_across_series_changes(lake, http):
    days = ["2024-07-03", "2024-07-04", "2024-07-05", "2024-07-08", "2024-07-09"]
    plan = [("EQ", 100.0, 99.0), ("BE", 105.0, 100.0), ("EQ", 108.0, 105.0), (None, 0, 0)]
    plan.append(("EQ", 110.0, 108.0))
    for day, (series, close, prev) in zip(days, plan, strict=True):
        rows = [] if series is None else [bar("ACME", close, prev=prev, series=series)]
        serve_session(http, day, [*rows, bar("BETA", 50.0, isin=BETA)])
    bars = lake.get_nse_equity_prices("ACME", days[0], days[-1]).set_index("date")
    assert bars["series"].tolist() == ["EQ", "BE", "EQ", "EQ"]
    assert not bars["quality_flags"].str.contains("prev_close_differs").any()
    assert bars.loc["2024-07-09", "quality_flags"] == "after_absence"


def test_adjustment_inputs_that_would_silently_match_no_factor_are_refused(lake, http):
    serve_week(http)
    weekend = lake.get_nse_equity_prices("ACME", "2024-07-06", "2024-07-07")
    shaped = raw_prices_for_adjustment(weekend)
    assert shaped.empty and shaped.attrs["price_basis"] == "raw"
    bars = lake.get_nse_equity_prices("ACME", WEEK[0], WEEK[-1])
    raw = raw_prices_for_adjustment(bars, ledger_symbol="ACMENEW")
    with pytest.raises(ValueError, match="isn't among the requested symbols"):
        lake.get_adjusted_prices("ACME", WEEK[0], WEEK[-1], prices=raw, price_basis="raw")
    file = lake.get_bhavcopy(WEEK[0]).assign(date=pd.Timestamp(WEEK[0]))
    with pytest.raises(IncompatibleAdjustmentError, match="exchange-qualified"):
        adjust_prices(file, pd.DataFrame(), price_basis="raw", convention="split_adjusted")
