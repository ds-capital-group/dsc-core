"""DSC-66: a calendar stored under the previous settings must stay readable, offline too.

PR #20 added `parser_version` to the calendar source's settings. Stored settings must match
exactly, so `main` treats the shared lake's calendar as not stored and reports market holidays
as missing sessions. These tests write a lake with the previous settings and read it with the
current code.
"""

import json

import pytest
from corporate_action_fixtures import FakeHttp
from nse_equity_fixtures import CalendarFiles, bar, equity_lake, serve_session
from quant_readiness_fixtures import signals_of

import dsc_datalake
from dsc_datalake import CacheMissError
from dsc_datalake.sources.nse_exchange_calendar import NseExchangeCalendarSource, master_url

current_settings = NseExchangeCalendarSource.settings
FIRST, HOLIDAY, LAST = "2024-08-14", "2024-08-15", "2024-08-16"  # Independence Day


def previous_settings(self) -> dict:
    """What the source reported before PR #20, as stored in the shared lake on 6-Nov-2026."""
    return {k: v for k, v in current_settings(self).items() if k != "parser_version"}


@pytest.fixture
def http():
    http = FakeHttp()
    serve_session(http, FIRST, [bar("ACME", 100.0)])
    serve_session(http, LAST, [bar("ACME", 101.0)])
    return http


@pytest.fixture
def calendar_files():
    return CalendarFiles()


@pytest.fixture
def open_lake(make_lake, clock, http, calendar_files):
    return lambda: equity_lake(make_lake, clock, http, calendar_files)


@pytest.fixture
def old_lake(open_lake, http, calendar_files, monkeypatch):
    """Opens, with the current code, a lake filled by the previous version."""
    with monkeypatch.context() as patch:
        patch.setattr(NseExchangeCalendarSource, "settings", previous_settings)
        open_lake().get_equity_prices("ACME", FIRST, LAST)
    http.calls.clear()
    calendar_files.calls.clear()
    return open_lake


def test_the_previous_calendar_is_readable_offline(old_lake, calendar_files):
    frame = old_lake().get_exchange_calendar(FIRST, LAST, segments="CM", cache="offline")
    assert frame["trading_status"].tolist() == ["open", "closed", "open"]
    assert not calendar_files.calls


@pytest.mark.parametrize("quality", ["raw", "flag", "strict"])
def test_prices_across_a_holiday_are_readable_offline(old_lake, http, quality):
    frame = old_lake().get_equity_prices(
        "ACME", FIRST, LAST, cache="offline", price_quality=quality
    )
    assert frame["close"].tolist() == [100.0, 101.0]
    assert not http.calls


def test_the_coverage_report_knows_the_holiday_offline(old_lake):
    sessions = old_lake().nse_equity_coverage("ACME", FIRST, LAST, cache="offline").sessions
    assert sessions["file_status"].tolist() == ["valid", "closed", "valid"]


def test_a_missing_calendar_is_named_as_the_cause(open_lake, http, calendar_files, tmp_path):
    """When no calendar is usable at all, the error says so instead of blaming the holiday."""
    lake = open_lake()
    lake.get_equity_prices("ACME", FIRST, LAST)
    lake.delete("exchange_calendar")
    found = signals_of(
        lambda: open_lake().get_equity_prices("ACME", FIRST, LAST, cache="offline"),
        errors=(CacheMissError,),
    )
    assert found.error is not None, "without a calendar the holiday can't be told from a gap"
    assert "calendar" in str(found.error).lower(), str(found.error)


def test_the_release_is_distinguishable_from_the_incompatible_one():
    version = tuple(int(part) for part in dsc_datalake.__version__.split(".")[:3])
    assert version > (0, 3, 0)


# ----- Must keep working -----


def test_online_reads_of_an_old_lake_work_and_leave_it_readable_offline(old_lake):
    assert len(old_lake().get_equity_prices("ACME", FIRST, LAST)) == 2
    offline = old_lake().get_equity_prices("ACME", FIRST, LAST, cache="offline")
    assert offline["close"].tolist() == [100.0, 101.0]


def test_a_calendar_from_other_reviewed_evidence_is_still_refused(open_lake, monkeypatch):
    """Accepting the previous settings must not turn the settings check off."""

    def other_evidence(self):
        return {**previous_settings(self), "evidence_version": "another-review"}

    with monkeypatch.context() as patch:
        patch.setattr(NseExchangeCalendarSource, "settings", other_evidence)
        open_lake().get_exchange_calendar(FIRST, LAST)
    with pytest.raises(CacheMissError):
        open_lake().get_exchange_calendar(FIRST, LAST, cache="offline")


def test_a_real_missing_session_is_still_an_error(open_lake, http):
    lake = open_lake()
    lake.get_equity_prices("ACME", FIRST, FIRST)  # stores the year's calendar, not LAST
    with pytest.raises(CacheMissError, match=LAST):
        open_lake().get_equity_prices("ACME", FIRST, LAST, cache="offline")


@pytest.mark.parametrize("kind", ["trading", "clearing"])
def test_an_empty_list_stored_by_the_older_parser_is_refused(
    open_lake, calendar_files, monkeypatch, kind
):
    """The older parser read an empty CM list as a year with no holidays."""
    from dsc_datalake.sources import nse_exchange_calendar as module

    parse = module.parse_holiday_master

    def older_parse(raw, *, kind, year):
        document = json.loads(raw)
        empty = [segment for segment, rows in document.items() if rows == []]
        for segment in empty:  # parse something valid, then forget it
            document[segment] = document["FO"]
        parsed = parse(json.dumps(document).encode(), kind=kind, year=year)
        return parsed | dict.fromkeys(empty, {})

    url = master_url(kind, 2024)
    good = calendar_files.payloads[url]
    calendar_files.payloads[url] = json.dumps({**json.loads(good), "CM": []}).encode()
    with monkeypatch.context() as patch:
        patch.setattr(NseExchangeCalendarSource, "settings", previous_settings)
        patch.setattr(module, "parse_holiday_master", older_parse)
        open_lake().get_exchange_calendar(FIRST, LAST)
    with pytest.raises(CacheMissError):
        open_lake().get_exchange_calendar(FIRST, LAST, cache="offline")

    calendar_files.payloads[url] = good
    fixed = open_lake().get_exchange_calendar(FIRST, LAST, segments="CM")
    assert fixed["trading_status"].tolist() == ["open", "closed", "open"]
