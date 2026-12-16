"""NSE session evidence: closed, open and unknown must never be confused."""

from datetime import date, datetime, time, timedelta
from urllib.error import HTTPError
from zoneinfo import ZoneInfo

import pandas as pd
import pyarrow as pa
import pytest
from nse_calendar_fixtures import CLEARING_2024, TRADING_2024, master_json

from dsc_datalake import (
    CacheMode,
    FetchFailedError,
    FetchResult,
    HistoryUnavailableError,
    SessionUnknownError,
    Source,
    adjust_expiry,
    as_known_at,
    daily_completeness,
    next_session,
)
from dsc_datalake import data_lake as data_lake_module
from dsc_datalake.checks import find_problems, fix_column_types
from dsc_datalake.datasets import (
    EXCHANGE_CALENDAR,
    STOCK_CORPORATE_ACTIONS,
    STOCK_DAILY_PRICES,
    exchange_calendar,
    stock_corporate_actions,
    stock_daily_prices,
)
from dsc_datalake.sources import SourceError
from dsc_datalake.sources import nse_calendar_evidence as evidence
from dsc_datalake.sources.nse_exchange_calendar import (
    NseExchangeCalendarSource,
    master_url,
    parse_holiday_master,
    session_row,
)

SEGMENTS = ("CM", "FO")
INDIA = ZoneInfo("Asia/Kolkata")
LINEAGE = {
    kind: {"url": master_url(kind, 2024), "sha256": "a" * 64} for kind in ("trading", "clearing")
}


def utc(text):
    return pd.Timestamp(text, tz="UTC")


def lists(rows, year=2024):
    return parse_holiday_master(master_json(rows), kind="trading", year=year)


def row(day, segment="CM", trading=None, clearing=None):
    day = date.fromisoformat(day)
    no_holidays = {segment: {} for segment in SEGMENTS}
    # No clearing list at all means settlement evidence is unknown.
    return session_row(day, segment, trading or no_holidays, clearing or {}, LINEAGE)


def frame_of(*rows):
    return fix_column_types(pd.DataFrame(list(rows)), exchange_calendar)


@pytest.fixture
def nse(monkeypatch):
    source = NseExchangeCalendarSource(first_retry_wait_seconds=0)
    calls = []
    payloads = {
        master_url("trading", 2024): master_json(TRADING_2024),
        master_url("clearing", 2024): master_json(CLEARING_2024),
        master_url("trading", 2010): b"{}",
        master_url("clearing", 2010): b"{}",
    }

    def download(url):
        calls.append(url)
        result = payloads[url]
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(source, "_download", download)
    return source, calls, payloads


@pytest.fixture
def calendar_lake(make_lake, nse):
    lake = make_lake()
    lake.add_dataset(exchange_calendar, nse[0])
    return lake


# ----- Parsing the official holiday master -----


def test_parser_reads_cm_and_fo_and_ignores_other_segments():
    parsed = lists(TRADING_2024)
    assert set(parsed) == {"CM", "FO"}
    assert parsed["CM"][date(2024, 1, 26)] == "Republic Day"
    assert len(parsed["FO"]) == len(TRADING_2024)


@pytest.mark.parametrize(
    "raw",
    [b"", b"<html>blocked</html>", b"[]", b'{"CM": []}', master_json([("31-Feb-2024", "x")])],
)
def test_malformed_master_is_not_successful_empty_coverage(raw):
    with pytest.raises(SourceError):
        parse_holiday_master(raw, kind="trading", year=2024)


def test_wrong_year_or_duplicate_rows_are_rejected():
    with pytest.raises(SourceError):
        parse_holiday_master(master_json([("26-Jan-2023", "x")]), kind="trading", year=2024)
    duplicate = [("26-Jan-2024", "x"), ("26-Jan-2024", "y")]
    with pytest.raises(SourceError):
        parse_holiday_master(master_json(duplicate), kind="trading", year=2024)


def test_missing_trading_year_is_unavailable_but_missing_clearing_is_unknown():
    with pytest.raises(SourceError, match="coverage unavailable"):
        parse_holiday_master(b"{}", kind="trading", year=2010)
    assert parse_holiday_master(b"{}", kind="clearing", year=2010) == {}


# ----- Normal sessions, holidays and India time -----


def test_normal_session_converts_india_date_to_exact_utc_times():
    session = row("2024-01-10")
    assert (session["trading_status"], session["session_type"]) == ("open", "regular")
    assert session["open_local"] == pd.Timestamp("2024-01-10 09:15", tz="Asia/Kolkata")
    assert session["open_utc"] == utc("2024-01-10 03:45")
    assert session["close_utc"] == utc("2024-01-10 10:00")
    assert session["hours_basis"] == "standard_rule"
    assert session["hours_evidence"] == "NSE/CMTR/15981; NSE/CMTR/13705"
    # Circular dates are known from the start of the following India day: 18:30 UTC.
    assert session["status_available_at"] == utc("2023-12-12 18:30")
    assert session["hours_available_at"] == utc("2010-10-12 18:30")
    assert session["available_at"] == utc("2023-12-12 18:30")


def test_trading_holiday_has_no_hours_and_annual_list_knowledge_time():
    session = row("2024-01-26", trading=lists(TRADING_2024))
    assert (session["trading_status"], session["session_type"]) == ("closed", "trading_holiday")
    assert session["holiday_name"] == "Republic Day"
    assert pd.isna(session["open_utc"]) and session["hours_basis"] is None
    assert session["status_evidence"] == "NSE/CMTR/59722; NSE holiday master (trading, 2024)"
    assert session["available_at"] == utc("2023-12-12 18:30")


def test_settlement_holidays_are_separate_from_trading_holidays():
    trading = lists(TRADING_2024)
    clearing = parse_holiday_master(master_json(CLEARING_2024), kind="clearing", year=2024)
    shivaji = row("2024-02-19", trading=trading, clearing=clearing)
    assert shivaji["trading_status"] == "open"
    assert shivaji["settlement_holiday"] is True
    assert shivaji["settlement_holiday_name"] == "Chhatrapati Shivaji Maharaj Jayanti"
    assert row("2024-02-20", trading=trading, clearing=clearing)["settlement_holiday"] is False
    weekend = row("2024-02-17", trading=trading, clearing=clearing)
    assert (weekend["session_type"], weekend["settlement_holiday"]) == ("weekend", True)
    # With no clearing list, settlement is unknown, not "no holiday".
    assert row("2024-02-19", trading=trading)["settlement_holiday"] is None


def test_weekend_inside_reviewed_window_is_closed_by_rule():
    session = row("2024-01-13")
    assert (session["trading_status"], session["status_basis"]) == ("closed", "weekend_rule")
    assert session["exceptions_reviewed"] is True


# ----- Exceptional closures and special sessions -----


def test_short_notice_closure_is_known_only_from_its_circular_date():
    closure = row("2024-01-22", "FO", trading=lists(TRADING_2024))
    assert closure["trading_status"] == "closed"
    assert closure["status_evidence"].startswith("NSE/FAOP/60337")
    calendar = frame_of(closure)
    before = as_known_at(calendar, "2024-01-19T12:00:00+05:30")
    assert before.trading_status.tolist() == ["unknown"]
    assert as_known_at(calendar, "2024-01-20T00:00:00+05:30").trading_status.tolist() == ["closed"]


def test_known_calendar_hides_unpublished_evidence_and_untimed_clearing(calendar_lake):
    fields = ["holiday_name", "status_evidence", "status_evidence_url", "status_evidence_sha256"]
    early = calendar_lake.get_exchange_calendar(
        "2024-01-22", "2024-01-22", segments="FO", known_at="2024-01-19T12:00+05:30"
    )
    assert early["trading_status"].item() == "unknown"
    assert early[fields + ["status_available_at", "available_at"]].isna().all().all()
    assert early[["settlement_holiday", "settlement_holiday_name"]].isna().all().all()
    later = calendar_lake.get_exchange_calendar(
        "2024-01-22", "2024-01-22", segments="FO", known_at="2024-01-20T00:00+05:30"
    )
    assert later["trading_status"].item() == "closed"
    assert later["status_evidence"].item().startswith("NSE/FAOP/60337")
    assert later["settlement_holiday"].isna().all()
    latest = calendar_lake.get_exchange_calendar("2024-01-22", "2024-01-22", segments="FO")
    assert latest["settlement_holiday"].item()


def test_saturday_live_session_listed_as_a_holiday_is_open_with_a_break():
    session = row("2024-03-02", trading=lists(TRADING_2024))
    assert (session["trading_status"], session["session_type"]) == ("open", "special")
    assert session["holiday_name"] is None
    assert session["close_local"] == pd.Timestamp("2024-03-02 12:30", tz="Asia/Kolkata")
    assert session["breaks"] == "10:00-11:30"
    assert session["status_evidence"] == "NSE/MSD/60677"
    assert session["status_evidence_sha256"] == evidence._SAT_2_MAR.sha256


def test_revised_special_session_hides_hours_until_final_circular():
    calendar = frame_of(row("2024-01-20"))
    assert calendar.close_local.iloc[0] == pd.Timestamp("2024-01-20 15:30", tz="Asia/Kolkata")
    known = as_known_at(calendar, "2024-01-10T00:00:00Z")
    # Announced on 28 Dec with split timings that were later withdrawn: open, hours unknown.
    assert known.trading_status.tolist() == ["open"]
    assert known.close_utc.isna().all() and known.hours_basis.tolist() == ["not_known_at"]
    assert not find_problems(known, exchange_calendar, {})


def test_muhurat_session_missing_from_trading_master_comes_from_circulars():
    trading = lists(TRADING_2024)
    assert date(2024, 11, 1) not in trading["CM"]
    session = row("2024-11-01", trading=trading)
    assert (session["trading_status"], session["session_type"]) == ("open", "muhurat")
    assert session["open_utc"] == utc("2024-11-01 12:30")
    assert session["close_utc"] == utc("2024-11-01 13:30")
    assert session["status_evidence"] == "NSE/CMTR/59722"
    assert session["hours_evidence"] == "NSE/CMTR/64628"
    assert session["available_at"] == utc("2024-10-19 18:30")


def test_budget_sessions_on_saturday_and_sunday():
    saturday = row("2025-02-01", "FO")
    sunday = row("2026-02-01")
    assert (saturday["session_type"], saturday["status_evidence"]) == ("special", "NSE/FAOP/65730")
    assert (sunday["session_type"], sunday["close_local"].time()) == ("special", time(15, 30))


def test_dated_hour_changes_apply_from_their_effective_day_only():
    assert row("2026-07-31")["close_local"].time() == time(15, 30)
    assert row("2026-07-31", "FO")["close_local"].time() == time(15, 30)
    cm, fo = row("2026-08-03"), row("2026-08-03", "FO")
    assert cm["close_local"].time() == time(15, 35)
    assert fo["close_local"].time() == time(15, 40)
    assert "NSE/FAOP/74467" in fo["hours_evidence"]
    assert "Closing auction" in cm["hours_note"]
    assert cm["hours_available_at"] == utc("2026-07-30 18:30")


def test_current_hours_are_never_projected_before_the_first_dated_rule():
    assert evidence.hours_rule("CM", date(2010, 10, 17)) is None
    assert evidence.hours_rule("CM", date(2010, 10, 18)).open == time(9, 15)


# ----- Never treating missing evidence as closed -----


def test_unreviewed_weekend_and_muhurat_days_are_unknown():
    weekend = row("2018-06-09")
    assert (weekend["trading_status"], weekend["status_basis"]) == (
        "unknown",
        "weekend_unreviewed",
    )
    # 7-Nov-2018 Muhurat is absent from the 2018 holiday master; the circular index proves a
    # session, but its timings were not reviewed.
    muhurat = row("2018-11-07", "FO")
    assert (muhurat["trading_status"], muhurat["status_evidence"]) == ("unknown", "NSE/FAOP/39218")
    assert pd.isna(muhurat["open_utc"])


def test_unreviewed_weekdays_keep_status_but_flag_or_drop_hours():
    regular = row("2018-11-02")
    assert regular["hours_basis"] == "standard_rule_unreviewed"
    assert regular["available_at"] is None
    extended = row("2018-11-05")
    assert (extended["trading_status"], extended["hours_basis"]) == (
        "open",
        "exception_notice_unreviewed",
    )
    assert pd.isna(extended["close_utc"])
    assert row("2018-11-05", "FO")["hours_basis"] == "standard_rule_unreviewed"


def test_session_like_holiday_rows_and_post_review_dates_are_unknown(monkeypatch):
    monkeypatch.setattr(evidence, "EXCEPTIONS_REVIEWED_THROUGH", date(2026, 10, 19))
    trading = lists([("08-Nov-2026", "Diwali Laxmi Pujan*")], year=2026)
    assert row("2026-11-08", trading=trading)["trading_status"] == "unknown"
    assert row("2026-11-14")["status_basis"] == "weekend_unreviewed"
    after = row("2026-12-07", "FO")
    assert after["close_local"].time() == time(15, 45)
    assert after["hours_basis"] == "standard_rule_unreviewed"


def test_2026_muhurat_and_december_hours_are_reviewed():
    trading = lists([("08-Nov-2026", "Diwali Laxmi Pujan*")], year=2026)
    cm, fo = row("2026-11-08", trading=trading), row("2026-11-08", "FO", trading=trading)
    assert (cm["trading_status"], cm["status_evidence"]) == ("open", "NSE/CMTR/71775")
    assert "NSE/CMTR/76941" in cm["hours_evidence"]
    assert (cm["open_local"].time(), cm["close_local"].time()) == (time(14, 20), time(15, 35))
    assert (fo["open_local"].time(), fo["close_local"].time()) == (time(14, 20), time(15, 40))
    assert "NSE/FAOP/76940" in fo["hours_evidence"]
    for weekend in ("2026-11-14", "2026-12-05"):  # 5 Dec had mock trading only
        assert (row(weekend)["trading_status"], row(weekend)["status_basis"]) == (
            "closed",
            "weekend_rule",
        )
    after, after_fo = row("2026-12-07"), row("2026-12-07", "FO")
    assert after["close_local"].time() == time(15, 40)
    assert after["hours_basis"] == "standard_rule"
    assert "NSE/CMTR/77754" in after["hours_evidence"]
    assert after_fo["close_local"].time() == time(15, 45)
    assert "NSE/FAOP/77753" in after_fo["hours_evidence"]


def test_annual_list_holiday_missing_from_master_is_conflicting_not_open():
    session = row("2024-03-08")
    assert (session["trading_status"], session["status_basis"]) == (
        "unknown",
        "conflicting_evidence",
    )


def test_every_reviewed_special_session_and_late_holiday_has_a_hash():
    for item in [*evidence.SPECIAL_SESSIONS, *evidence.LATE_HOLIDAYS]:
        circulars = (
            [item.announced, item.timings] if hasattr(item, "announced") else [item.evidence]
        )
        assert all(len(c.sha256) == 64 and c.url.startswith(evidence.ARCHIVE) for c in circulars)
        assert evidence.reviewed(item.day)


def test_checks_reject_hours_on_closed_days():
    bad = row("2024-01-10")
    bad.update(trading_status="closed", session_type="trading_holiday")
    problems = find_problems(frame_of(bad), exchange_calendar, {})
    assert problems and problems[0].is_error


# ----- Caching, reuse, unavailable coverage and revisions -----


def test_one_yearly_fetch_is_reused_across_ranges_and_restarts(calendar_lake, nse, make_lake):
    source, calls, _ = nse
    first = calendar_lake.get_exchange_calendar("2024-03-01", "2024-03-05")
    assert calls == [master_url("trading", 2024), master_url("clearing", 2024)]
    assert set(first.segment) == {"CM", "FO"} and len(first) == 10
    july = calendar_lake.get_exchange_calendar("2024-07-01", "2024-07-05", segments="FO")
    assert len(calls) == 2 and set(july.segment) == {"FO"}
    restarted = make_lake()
    restarted.add_dataset(exchange_calendar, source)
    again = restarted.get_exchange_calendar("2024-03-01", "2024-03-05", cache="offline")
    pd.testing.assert_frame_equal(first, again)
    assert len(calls) == 2


def test_future_dates_are_not_stored_or_returned(calendar_lake, nse, clock):
    clock.set_india_time(2024, 6, 1, 9, 0)
    frame = calendar_lake.get_exchange_calendar("2024-05-30", "2024-06-30")
    assert frame.session_date.max() == pd.Timestamp("2024-06-01")
    assert calendar_lake.summary(EXCHANGE_CALENDAR).stored_to.iloc[0] == date(2024, 6, 1)


def test_unavailable_year_publishes_no_coverage(calendar_lake, nse):
    _, calls, _ = nse
    with pytest.raises(FetchFailedError, match="coverage unavailable"):
        calendar_lake.get_exchange_calendar("2010-06-01", "2010-06-30")
    assert calls == [master_url("trading", 2010)]
    assert calendar_lake.summary(EXCHANGE_CALENDAR).empty


def test_http_failure_publishes_no_coverage(calendar_lake, nse):
    _, _, payloads = nse
    payloads[master_url("clearing", 2024)] = SourceError("NSE HTTP 403")
    with pytest.raises(FetchFailedError):
        calendar_lake.get_exchange_calendar("2024-03-01", "2024-03-05")
    assert calendar_lake.summary(EXCHANGE_CALENDAR).empty


def test_nse_http_errors_are_mapped_without_leaking_responses(monkeypatch):
    import dsc_datalake.sources.nse_exchange_calendar as module

    results = [HTTPError("private", 503, "private", {}, None), HTTPError("x", 404, "x", {}, None)]

    class Opener:
        def open(self, *args, **kwargs):
            raise results.pop(0)

    monkeypatch.setattr(module, "build_opener", lambda *args: Opener())
    source = NseExchangeCalendarSource(attempts=1)
    with pytest.raises(SourceError) as temporary:
        source._download(master_url("trading", 2024))
    assert "private" not in str(temporary.value)
    with pytest.raises(SourceError, match="no calendar coverage"):
        source._download(master_url("trading", 2024))


def test_receipt_preserves_both_original_files(calendar_lake, nse):
    calendar_lake.get_exchange_calendar("2024-03-01", "2024-03-05")
    (receipt,) = calendar_lake.receipts(EXCHANGE_CALENDAR)
    assert receipt["payload_retained"]
    assert "evidence_version" in receipt["source_settings"]
    assert "circulars reviewed" in receipt["completeness_evidence"]


def test_lake_commit_time_and_nse_publication_time_are_separate(calendar_lake, nse, clock):
    calendar_lake.get_exchange_calendar("2024-01-01", "2024-03-31")
    committed = calendar_lake.history(EXCHANGE_CALENDAR).iloc[0].published_at
    # The lake downloaded this on 10 Jan 2025, so a 2024 as_of read has no local knowledge.
    with pytest.raises(HistoryUnavailableError):
        calendar_lake.get_exchange_calendar("2024-01-20", "2024-01-22", as_of="2024-01-21T00:00Z")
    pinned = calendar_lake.get_exchange_calendar(
        "2024-01-20", "2024-03-02", as_of=committed, known_at="2024-01-21T00:00:00Z"
    )
    by_day = pinned[pinned.segment == "CM"].set_index("session_date").trading_status
    assert by_day[pd.Timestamp("2024-01-22")] == "closed"  # notified 19 Jan
    assert by_day[pd.Timestamp("2024-03-02")] == "unknown"  # notified 14 Feb


def test_pruning_leaves_the_current_and_previous_revision(calendar_lake, nse, clock):
    _, calls, _ = nse
    calendar_lake.get_exchange_calendar("2024-01-01", "2024-01-31")
    pin = calendar_lake.snapshot(EXCHANGE_CALENDAR)
    for _ in range(2):
        clock.advance(minutes=1)
        calendar_lake.get_exchange_calendar("2024-01-01", "2024-01-31", cache="refresh")
    assert len(calendar_lake.history(EXCHANGE_CALENDAR)) == 3
    calendar_lake.prune(EXCHANGE_CALENDAR)
    assert len(calendar_lake.history(EXCHANGE_CALENDAR)) == 2
    count = len(calls)
    with pytest.raises(HistoryUnavailableError):
        calendar_lake.get_exchange_calendar("2024-01-01", "2024-01-31", snapshot_id=pin)
    assert len(calls) == count
    receipts = calendar_lake.receipts(EXCHANGE_CALENDAR)
    assert [r["payload_retained"] for r in receipts] == [False, True, True]


# ----- Daily completeness -----


class FakePrices(Source):
    name = "fake_prices"

    def __init__(self, bars):
        self.bars = bars
        self.calls = []

    def fetch(self, request):
        self.calls.append(request)
        symbol = request.key["symbol"]
        rows = [b for b in self.bars if b[0] == symbol and request.start <= b[1] <= request.end]
        prices = pd.DataFrame(
            [
                {
                    "symbol": s,
                    "date": d,
                    "open": 1.0,
                    "high": 1.0,
                    "low": 1.0,
                    "close": 1.0,
                    "volume": v,
                }
                for s, d, v in rows
            ],
            columns=stock_daily_prices.columns.names,
        )
        actions = pd.DataFrame(columns=stock_corporate_actions.columns.names)
        return FetchResult({STOCK_DAILY_PRICES: prices, STOCK_CORPORATE_ACTIONS: actions})


def test_completeness_separates_calendar_from_instrument_facts(calendar_lake, nse, clock):
    clock.set_india_time(2024, 11, 1, 18, 31)  # Muhurat runs 18:00-19:00
    days = [date(2024, 10, 28) + timedelta(days=n) for n in range(5)]
    bars = [("NSE:TCS", day, 100) for day in days]
    bars += [("NSE:INFY", date(2024, 10, 28), 50), ("NSE:INFY", date(2024, 10, 29), 50)]
    bars += [("NSE:INFY", date(2024, 10, 31), 0)]
    prices = FakePrices(bars)
    calendar_lake.add_dataset(stock_daily_prices, prices)
    calendar_lake.add_dataset(stock_corporate_actions, prices)
    _, calls, _ = nse

    report = calendar_lake.daily_completeness(["TCS", "infy"], "2024-10-28", "2024-11-01")
    status = report.set_index(["symbol", "date"]).status
    assert len(calls) == 2  # one calendar fetch serves every instrument
    assert status["NSE:TCS", pd.Timestamp("2024-10-30")] == "present"
    # The Muhurat session closes at 19:00, so its partial bar is not fetched at 18:31.
    assert status["NSE:TCS", pd.Timestamp("2024-11-01")] == "session_not_closed"
    stored = calendar_lake.summary(STOCK_DAILY_PRICES).set_index("key").stored_to
    assert stored["NSE:TCS"] == date(2024, 10, 31)
    assert status["NSE:INFY", pd.Timestamp("2024-10-30")] == "missing"
    assert status["NSE:INFY", pd.Timestamp("2024-10-31")] == "reported_no_trade"
    assert status["NSE:INFY", pd.Timestamp("2024-11-01")] == "session_not_closed"
    with pytest.raises(ValueError, match="NSE symbols only"):
        calendar_lake.daily_completeness(["BSE:TCS"], "2024-10-28", "2024-11-01")


def test_completeness_reports_closed_unknown_and_awaiting_publication():
    calendar = frame_of(
        row("2024-01-26", trading=lists(TRADING_2024)),
        row("2024-01-29"),
        row("2024-01-30"),
        row("2018-06-09"),
    )
    bars = pd.DataFrame(
        {
            "symbol": ["NSE:TCS"] * 2,
            "date": pd.to_datetime(["2024-01-26", "2018-06-09"]),
            "volume": [10, 10],
            "fetched_at": [utc("2024-02-01")] * 2,
        }
    )
    now = datetime(2024, 1, 30, 17, 0, tzinfo=INDIA)
    report = daily_completeness(calendar, bars, ["NSE:TCS", "NSE:SBIN"], now)
    status = report.set_index(["symbol", "date"]).status
    assert status["NSE:TCS", pd.Timestamp("2024-01-26")] == "bar_on_closed_session"
    assert status["NSE:SBIN", pd.Timestamp("2024-01-26")] == "closed"
    assert status["NSE:SBIN", pd.Timestamp("2024-01-29")] == "missing"
    # Closed at 15:30; the bar is not expected before 18:30.
    assert status["NSE:SBIN", pd.Timestamp("2024-01-30")] == "awaiting_publication"
    assert status["NSE:TCS", pd.Timestamp("2018-06-09")] == "calendar_unknown"
    assert status["NSE:SBIN", pd.Timestamp("2018-06-09")] == "calendar_unknown"
    later = daily_completeness(calendar, bars, ["NSE:SBIN"], now, publication_lag=timedelta(0))
    assert later.set_index("date").status[pd.Timestamp("2024-01-30")] == "missing"


def test_completeness_flags_bars_cached_before_their_session_closed():
    calendar = frame_of(row("2024-11-01"))  # Muhurat 18:00-19:00
    early = pd.DataFrame(
        {
            "symbol": ["NSE:TCS"],
            "date": pd.to_datetime(["2024-11-01"]),
            "volume": [10],
            "fetched_at": [pd.Timestamp("2024-11-01 18:31", tz="Asia/Kolkata").tz_convert("UTC")],
        }
    )
    now = datetime(2024, 11, 2, 9, 0, tzinfo=INDIA)
    report = daily_completeness(calendar, early, ["NSE:TCS"], now)
    assert report.status.tolist() == ["fetched_before_close"]


def test_naive_times_are_refused():
    calendar = frame_of(row("2024-01-29"))
    with pytest.raises(ValueError, match="timezone-aware"):
        as_known_at(calendar, "2024-01-01")
    no_bars = pd.DataFrame(columns=["symbol", "date", "volume", "fetched_at"])
    with pytest.raises(ValueError, match="timezone-aware"):
        daily_completeness(calendar, no_bars, [], datetime(2024, 1, 1))


def test_dataset_is_one_shared_unkeyed_item_with_exact_timestamps():
    assert exchange_calendar.key_columns == []
    assert exchange_calendar.cache_mode is CacheMode.DATE_RANGE
    assert exchange_calendar.columns.field("open_utc").type == pa.timestamp("us", tz="UTC")
    local = exchange_calendar.columns.field("open_local").type
    assert local == pa.timestamp("us", tz="Asia/Kolkata")


# ----- Session-aware daily price cutoff -----


@pytest.fixture
def price_lake(calendar_lake):
    days = [date(2024, 10, 28) + timedelta(days=n) for n in range(19)]
    bars = [(symbol, day, 100) for symbol in ("NSE:TCS", "BSE:TCS") for day in days]
    prices = FakePrices(bars)
    calendar_lake.add_dataset(stock_daily_prices, prices)
    calendar_lake.add_dataset(stock_corporate_actions, prices)
    return calendar_lake, prices


def test_muhurat_evening_bar_waits_for_session_close_plus_publication(price_lake, clock, caplog):
    lake, prices = price_lake
    clock.set_india_time(2024, 11, 1, 18, 31)
    with caplog.at_level("INFO", logger="dsc_datalake"):
        assert lake.get_yahoo_prices("TCS", "2024-11-01", "2024-11-01").empty
    assert prices.calls == [] and "cutoff_delayed" in caplog.text
    clock.set_india_time(2024, 11, 1, 21, 59)
    assert lake.get_yahoo_prices("TCS", "2024-11-01", "2024-11-01").empty
    clock.set_india_time(2024, 11, 1, 22, 0)  # 19:00 close + 3 hours
    assert lake.get_yahoo_prices("TCS", "2024-11-01", "2024-11-01").date.tolist() == [
        pd.Timestamp("2024-11-01")
    ]


def test_normal_session_keeps_the_1830_cutoff(price_lake, clock):
    lake, prices = price_lake
    clock.set_india_time(2024, 10, 30, 18, 29)
    assert lake.get_yahoo_prices("TCS", "2024-10-30", "2024-10-30").empty
    clock.set_india_time(2024, 10, 30, 18, 30)
    assert len(lake.get_yahoo_prices("TCS", "2024-10-30", "2024-10-30")) == 1


def test_calendar_never_brings_the_cutoff_forward(price_lake, clock):
    lake, prices = price_lake
    clock.set_india_time(2024, 11, 15, 17, 0)  # trading holiday
    lake.get_yahoo_prices("TCS", "2024-11-14", "2024-11-15")
    assert [call.end for call in prices.calls] == [date(2024, 11, 14)]


def test_bse_keys_keep_the_fixed_cutoff(price_lake, clock):
    lake, prices = price_lake
    clock.set_india_time(2024, 11, 1, 18, 31)
    assert len(lake.get_yahoo_prices("BSE:TCS", "2024-11-01", "2024-11-01")) == 1


def test_offline_price_reads_never_download_the_calendar(make_lake, nse, clock, caplog):
    source, calls, _ = nse
    prices = FakePrices([("NSE:TCS", date(2024, 10, 30), 100)])
    first = make_lake()
    first.add_dataset(stock_daily_prices, prices)
    first.add_dataset(stock_corporate_actions, prices)
    clock.set_india_time(2024, 10, 30, 20, 0)
    first.get_yahoo_prices("TCS", "2024-10-30", "2024-10-30")
    second = make_lake()
    for dataset in (stock_daily_prices, stock_corporate_actions):
        second.add_dataset(dataset, prices)
    second.add_dataset(exchange_calendar, source)
    with caplog.at_level("WARNING", logger="dsc_datalake"):
        frame = second.get_yahoo_prices("TCS", "2024-10-30", "2024-10-30", cache="offline")
    assert len(frame) == 1 and calls == []
    assert "calendar_unavailable" in caplog.text


def test_unavailable_calendar_falls_back_to_the_fixed_cutoff(price_lake, nse, clock, caplog):
    lake, prices = price_lake
    _, _, payloads = nse
    payloads[master_url("trading", 2024)] = SourceError("NSE HTTP 403")
    clock.set_india_time(2024, 11, 1, 18, 31)
    with caplog.at_level("WARNING", logger="dsc_datalake"):
        frame = lake.get_yahoo_prices("TCS", "2024-11-01", "2024-11-01")
    assert len(frame) == 1 and "calendar_unavailable" in caplog.text


def test_session_cutoff_settings_are_validated():
    from dataclasses import replace

    with pytest.raises(ValueError, match="publication_lag"):
        replace(stock_daily_prices, publication_lag=timedelta(hours=-1))


# ----- Holiday-adjusted expiry -----


def calendar_between(first, last, trading=None, segment="FO"):
    start, end = date.fromisoformat(first), date.fromisoformat(last)
    days = [start + timedelta(days=n) for n in range((end - start).days + 1)]
    return frame_of(*(row(day.isoformat(), segment, trading=trading) for day in days))


def test_late_holiday_expiry_follows_the_circular_not_a_generic_rule():
    calendar = calendar_between("2024-01-15", "2024-01-22", lists(TRADING_2024))
    midcap = adjust_expiry(calendar, "midcpnifty", "2024-01-22", notices=evidence.EXPIRY_NOTICES)
    assert (midcap.effective, midcap.basis) == (date(2024, 1, 20), "circular")
    assert midcap.evidence == "NSE/FAOP/60337"
    assert midcap.available_at == utc("2024-01-19 18:30")
    # Without a circular, special Saturday sessions are never chosen by rule.
    other = adjust_expiry(calendar, "NIFTY", "2024-01-22", notices=evidence.EXPIRY_NOTICES)
    assert (other.effective, other.basis) == (date(2024, 1, 19), "previous_regular_session_rule")


def test_expiry_skips_a_later_special_drill_session():
    calendar = calendar_between("2024-05-13", "2024-05-20", lists(TRADING_2024))
    ruled = adjust_expiry(calendar, "MIDCPNIFTY", "2024-05-20")
    confirmed = adjust_expiry(calendar, "MIDCPNIFTY", "2024-05-20", notices=evidence.EXPIRY_NOTICES)
    assert ruled.effective == confirmed.effective == date(2024, 5, 17)
    assert confirmed.evidence == "NSE/FAOP/62001"


def test_expiry_adjustment_is_unknown_before_the_holiday_was_published():
    calendar = calendar_between("2024-01-15", "2024-01-22", lists(TRADING_2024))
    with pytest.raises(SessionUnknownError):
        adjust_expiry(
            calendar,
            "MIDCPNIFTY",
            "2024-01-22",
            notices=evidence.EXPIRY_NOTICES,
            known_at="2024-01-19T12:00:00+05:30",
        )
    known = adjust_expiry(
        calendar,
        "MIDCPNIFTY",
        "2024-01-22",
        notices=evidence.EXPIRY_NOTICES,
        known_at="2024-01-20T00:00:00+05:30",
    )
    assert known.effective == date(2024, 1, 20)


def test_expiry_on_a_muhurat_day_moves_to_the_previous_regular_session():
    calendar = calendar_between("2025-10-14", "2025-10-21")
    moved = adjust_expiry(calendar, "NIFTY", "2025-10-21")
    assert (moved.effective, moved.adjusted) == (date(2025, 10, 20), True)


def test_published_holiday_expiry_circulars_for_any_or_one_underlying():
    christmas = calendar_between(
        "2025-12-18", "2025-12-25", lists([("25-Dec-2025", "Christmas")], 2025)
    )
    assert adjust_expiry(
        christmas, "BANKNIFTY", "2025-12-25", notices=evidence.EXPIRY_NOTICES
    ).effective == date(2025, 12, 24)
    mahavir = calendar_between(
        "2026-03-24", "2026-03-31", lists([("31-Mar-2026", "Shri Mahavir Jayanti")], 2026)
    )
    every = adjust_expiry(mahavir, "RELIANCE", "2026-03-31", notices=evidence.EXPIRY_NOTICES)
    assert (every.effective, every.evidence) == (date(2026, 3, 30), "NSE/FAOP/71876")


def test_regular_expiry_day_is_unchanged_and_unknown_days_raise():
    calendar = calendar_between("2024-01-08", "2024-01-11")
    same = adjust_expiry(calendar, "NIFTY", "2024-01-11")
    assert (same.effective, same.adjusted, same.basis) == (
        date(2024, 1, 11),
        False,
        "scheduled_session",
    )
    unreviewed = calendar_between("2018-11-01", "2018-11-07")
    with pytest.raises(SessionUnknownError):
        adjust_expiry(unreviewed, "NIFTY", "2018-11-07")


def test_lake_expiry_session_uses_stored_calendar_and_refuses_future(calendar_lake, nse):
    result = calendar_lake.expiry_session("MIDCPNIFTY", "2024-05-20")
    assert (result.effective, result.evidence) == (date(2024, 5, 17), "NSE/FAOP/62001")
    with pytest.raises(ValueError, match="Future"):
        calendar_lake.expiry_session("NIFTY", "2025-01-16")


def test_every_expiry_notice_has_a_pinned_circular():
    for notice in evidence.EXPIRY_NOTICES:
        assert len(notice.circular.sha256) == 64 and notice.effective < notice.scheduled


# ----- After-close earnings: event time to first tradable session -----


def india(text):
    return pd.Timestamp(text, tz="Asia/Kolkata")


def entry_price(bars, calendar, published_at, **options):
    """A toy event strategy: buy at the close of the first session after the results."""
    session = next_session(calendar, published_at, **options)
    return bars.set_index("date").close[pd.Timestamp(session.session_date)], session


def test_friday_evening_results_trade_in_the_next_session_not_at_fridays_close():
    calendar = calendar_between("2024-10-25", "2024-10-28", segment="CM")
    bars = pd.DataFrame(
        {"date": pd.to_datetime(["2024-10-25", "2024-10-28"]), "close": [100.0, 110.0]}
    )
    price, session = entry_price(bars, calendar, india("2024-10-25 19:00"))
    assert session.session_date == date(2024, 10, 28)
    assert price == 110.0  # never Friday's 100, which predates the results
    assert session.open_utc == utc("2024-10-28 03:45") > india("2024-10-25 19:00")
    # A release during Friday's session is also first actionable on Monday.
    assert next_session(calendar, india("2024-10-25 11:00")).session_date == date(2024, 10, 28)
    # A pre-open release on Monday trades the same day.
    assert next_session(calendar, india("2024-10-28 08:00")).session_date == date(2024, 10, 28)


def test_results_before_a_holiday_skip_to_the_next_open_session():
    calendar = calendar_between("2024-11-14", "2024-11-18", lists(TRADING_2024))
    session = next_session(calendar, india("2024-11-14 19:00"), segment="FO")
    assert session.session_date == date(2024, 11, 18)  # 15 Nov holiday, then the weekend


def test_results_before_a_special_session_use_it_even_if_hours_were_published_later():
    calendar = frame_of(row("2024-01-19"), row("2024-01-20"))
    published = india("2024-01-19 19:00")
    session = next_session(calendar, published, known_at=published)
    # Announced on 28 Dec; final timings came on 19 Jan, after the results.
    assert (session.session_date, session.session_type) == (date(2024, 1, 20), "special")
    assert session.open_utc is None
    assert next_session(calendar, published).open_utc == utc("2024-01-20 03:45")


def test_results_before_an_unknown_day_raise_instead_of_guessing():
    calendar = frame_of(row("2018-06-08"), row("2018-06-09"), row("2018-06-10"), row("2018-06-11"))
    with pytest.raises(SessionUnknownError):
        next_session(calendar, india("2018-06-08 19:00"))
    with pytest.raises(SessionUnknownError, match="No calendar row"):
        next_session(frame_of(row("2024-10-25"), row("2024-10-28")), india("2024-10-25 19:00"))
    with pytest.raises(ValueError, match="timezone-aware"):
        next_session(calendar, "2018-06-08 19:00")


def test_lake_next_session_reads_the_stored_calendar(calendar_lake, nse, clock):
    clock.set_india_time(2024, 11, 20, 12, 0)
    session = calendar_lake.next_session(india("2024-11-14 19:00"))
    assert session.session_date == date(2024, 11, 18)
    with pytest.raises(ValueError, match="after today"):
        calendar_lake.next_session(india("2024-11-20 16:00"))  # tomorrow isn't stored
    with pytest.raises(ValueError, match="future"):
        calendar_lake.next_session(india("2024-11-21 09:00"))


# ----- Calling out unverified calendar evidence -----


def test_unknown_rows_and_unreviewed_changes_are_logged(calendar_lake, nse, caplog):
    _, _, payloads = nse
    extra = [*TRADING_2024, ("05-Jun-2024", "Newly announced holiday")]
    payloads[master_url("trading", 2024)] = master_json(extra)
    with caplog.at_level("WARNING", logger="dsc_datalake"):
        calendar_lake.get_exchange_calendar("2024-06-01", "2024-06-07")
        calendar_lake.get_exchange_calendar("2024-06-01", "2024-06-07")
    changes = [r for r in caplog.records if getattr(r, "event", "") == "calendar_unreviewed_change"]
    assert {r.day for r in changes} == {"2024-06-05"} and len(changes) == 2  # CM and FO, once


def test_rows_after_the_review_horizon_are_called_out(make_lake, clock, monkeypatch, caplog):
    from nse_fo_fixtures import calendar_with

    for module in (evidence, data_lake_module):
        monkeypatch.setattr(module, "EXCEPTIONS_REVIEWED_THROUGH", date(2026, 10, 19))
    source = NseExchangeCalendarSource()
    monkeypatch.setattr(source, "_download", calendar_with(2026))
    clock.set_india_time(2026, 11, 20, 12, 0)
    lake = make_lake()
    lake.add_dataset(exchange_calendar, source)
    with caplog.at_level("WARNING", logger="dsc_datalake"):
        frame = lake.get_exchange_calendar("2026-11-14", "2026-11-16")
    events = {getattr(r, "event", "") for r in caplog.records}
    assert {"calendar_review_stale", "calendar_unverified"} <= events
    assert set(frame[frame.session_date.dt.dayofweek >= 5].trading_status) == {"unknown"}


# ----- 2019-2023 reviewed exceptions -----


def test_holiday_moved_by_one_day_reopens_the_annual_list_date():
    trading = lists([("29-Jun-2023", "Bakri Id")], 2023)
    reopened, moved = row("2023-06-28", trading=trading), row("2023-06-29", trading=trading)
    assert (reopened["trading_status"], reopened["status_basis"]) == ("open", "holiday_master")
    assert reopened["status_evidence"].startswith("NSE/CMTR/57285")
    assert reopened["status_available_at"] == utc("2023-06-27 18:30")
    assert moved["trading_status"] == "closed"
    calendar = calendar_between("2023-06-22", "2023-06-29", trading)
    expiry = adjust_expiry(calendar, "NIFTY", "2023-06-29", notices=evidence.EXPIRY_NOTICES)
    assert (expiry.effective, expiry.evidence) == (date(2023, 6, 28), "NSE/FAOP/57286")


def test_gold_etf_extended_session_keeps_regular_equity_hours():
    session = row("2019-10-25")
    assert session["close_local"].time() == time(15, 30)
    assert "Gold ETFs" in session["hours_note"] and "NSE/CMTR/42455" in session["hours_evidence"]


def test_2019_to_2023_special_and_muhurat_sessions_have_reviewed_hours():
    budget = row("2020-02-01", "FO")
    assert (budget["session_type"], budget["status_evidence"]) == ("special", "NSE/FAOP/43291")
    for day in ("2019-10-27", "2020-11-14", "2021-11-04", "2022-10-24", "2023-11-12"):
        muhurat = row(day)
        assert muhurat["session_type"] == "muhurat"
        assert (muhurat["open_local"].time(), muhurat["close_local"].time()) == (
            time(18, 15),
            time(19, 15),
        )
    # The Sunday 2019 Muhurat timings were revised a week after first notice.
    assert row("2019-10-27")["hours_evidence"] == "NSE/CMTR/42483"


def test_weekends_from_2019_are_closed_by_reviewed_rule():
    assert row("2019-01-05")["trading_status"] == "closed"
    assert row("2018-12-29")["trading_status"] == "unknown"
