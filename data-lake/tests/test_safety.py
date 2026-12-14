"""Tests for the safety rules: no mixing of old and new data, crash safety and parallel requests."""

import json
import logging
import threading
from dataclasses import replace
from datetime import UTC, date

import pytest
from fake_source import (
    ALL_TEST_DATASETS,
    DAILY_VALUES,
    PAIRED_EVENTS,
    PAIRED_VALUES,
    FakeSource,
    days,
    expected_values,
)

from dsc_datalake import FetchFailedError, PriceQualityError
from dsc_datalake.storage.folder_names import to_folder_name


@pytest.fixture
def source():
    return FakeSource()


@pytest.fixture
def lake(make_lake, source):
    lake = make_lake()
    for dataset in ALL_TEST_DATASETS:
        lake.add_dataset(dataset, source)
    return lake


def get_apples(lake, dataset="daily_values", start="2025-01-01", end="2025-01-05", **options):
    return lake.get(dataset, keys="apple", start=start, end=end, **options)


def test_strict_equity_price_quality_refuses_an_explicitly_skipped_open_session(make_lake, clock):
    from corporate_action_fixtures import FakeHttp
    from nse_equity_fixtures import CalendarFiles, bar, equity_lake, serve_session

    http = FakeHttp()
    lake = equity_lake(make_lake, clock, http, CalendarFiles())
    serve_session(http, "2024-07-03", [bar("ACME", 10)])
    args = ("ACME", "2024-07-03", "2024-07-04")
    flagged = lake.get_equity_prices(*args, on_error="skip", price_quality="flag")
    assert flagged["backtest_eligible"].tolist() == [True]
    assert flagged.attrs["session_gaps"] == {"2024-07-04": "archive_missing_open"}
    with pytest.raises(PriceQualityError, match="2024-07-04.*archive_missing_open"):
        lake.get_equity_prices(*args, on_error="skip", price_quality="strict")


def test_skip_cannot_discard_observed_bars_on_a_conflicting_closure(make_lake, clock):
    from corporate_action_fixtures import FakeHttp
    from nse_calendar_fixtures import TRADING_2024, master_json
    from nse_equity_fixtures import CalendarFiles, bar, equity_lake, serve_session

    from dsc_datalake import SessionEvidenceConflictError
    from dsc_datalake.sources.nse_exchange_calendar import master_url

    day = "2024-10-25"
    http, calendar = FakeHttp(), CalendarFiles()
    lake = equity_lake(make_lake, clock, http, calendar)
    serve_session(http, day, [bar("ACME", 10)])
    lake.get_equity_prices("ACME", day, day)
    clock.advance(seconds=1)
    calendar.payloads[master_url("trading", 2024)] = master_json(
        [*TRADING_2024, ("25-Oct-2024", "Fixture holiday")]
    )
    lake.get_exchange_calendar(day, day, cache="refresh")
    with pytest.raises(SessionEvidenceConflictError, match=day):
        lake.get_equity_prices("ACME", day, day, known_at=clock(), on_error="skip")


def test_a_new_dataset_version_counts_as_a_miss(make_lake, source, caplog):
    old_lake = make_lake()
    old_lake.add_dataset(DAILY_VALUES, source)
    get_apples(old_lake)

    new_lake = make_lake()
    new_lake.add_dataset(replace(DAILY_VALUES, version=2), source)
    with caplog.at_level(logging.INFO, logger="dsc_datalake"):
        frame = get_apples(new_lake)
    assert "cache_outdated" in caplog.text
    assert len(source.calls) == 2
    assert len(frame) == 5


def test_changed_source_settings_count_as_a_miss(lake, source):
    get_apples(lake)
    source.mode = "adjusted"
    get_apples(lake)
    assert len(source.calls) == 2


def test_rewritten_history_is_fetched_again_in_full(lake, source, caplog):
    get_apples(lake, "continuous_values", "2024-12-01", "2024-12-20")
    source.multiplier = 2.0  # the source rewrote its history, as Yahoo does after a split
    with caplog.at_level(logging.WARNING, logger="dsc_datalake"):
        frame = get_apples(lake, "continuous_values", "2024-12-01", "2024-12-31")
    assert "history_rewritten" in caplog.text
    assert source.fetched_ranges()[1:] == [
        days("2024-12-18", "2024-12-31"),  # the normal fetch, which spotted the change
        days("2024-12-01", "2024-12-31"),  # everything again
    ]
    assert frame["value"].tolist() == expected_values(frame, multiplier=2.0)


def test_a_source_that_suddenly_returns_nothing_does_not_wipe_stored_history(lake, source):
    stored = get_apples(lake, "continuous_values", "2024-12-01", "2024-12-20")
    source.only_days = set()  # the source breaks and starts returning no rows at all
    with pytest.raises(FetchFailedError, match="keeping the stored data"):
        get_apples(lake, "continuous_values", "2024-12-01", "2024-12-31")
    still_stored = get_apples(
        lake, "continuous_values", "2024-12-01", "2024-12-20", cache="offline"
    )
    assert still_stored["value"].tolist() == stored["value"].tolist()


def test_unchanged_history_is_not_fetched_again(lake, source):
    get_apples(lake, "continuous_values", "2024-12-01", "2024-12-20")
    get_apples(lake, "continuous_values", "2024-12-01", "2024-12-31")
    assert len(source.calls) == 2


def test_a_crash_while_saving_keeps_the_old_data(make_lake, source, lake_folder, monkeypatch):
    lake = make_lake()
    lake.add_dataset(DAILY_VALUES, source)
    get_apples(lake)

    write_json = lake.storage.write_json

    def power_cut(path, data):
        if path.endswith("/_head.json"):
            raise RuntimeError("the power went out")
        return write_json(path, data)

    # The manifest is staged, but its atomic group pointer never commits.
    monkeypatch.setattr(lake.storage, "write_json", power_cut)
    with pytest.raises(RuntimeError):
        get_apples(lake, end="2025-01-10")
    monkeypatch.undo()

    after_restart = make_lake()
    after_restart.add_dataset(DAILY_VALUES, source)
    assert len(get_apples(after_restart, cache="offline")) == 5

    folder = lake_folder / "daily_values" / "fake" / to_folder_name("apple")
    assert len(list(folder.glob("data-*.parquet"))) == 2  # the old file, and the unused new one
    get_apples(after_restart, end="2025-01-10")
    assert len(list(folder.glob("data-*.parquet"))) == 3  # both versions, and the orphan
    after_restart.prune("daily_values", keys="apple")
    assert len(list(folder.glob("data-*.parquet"))) == 2  # the orphan is gone


def test_two_lakes_asking_at_once_cause_one_fetch(make_lake, source):
    source.delay_seconds = 0.3
    lakes = []
    for _ in range(2):
        lake = make_lake()
        lake.add_dataset(DAILY_VALUES, source)
        lakes.append(lake)

    results = []
    threads = [
        threading.Thread(target=lambda lake=lake: results.append(get_apples(lake)))
        for lake in lakes
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(source.calls) == 1
    assert [len(frame) for frame in results] == [5, 5]


def test_datasets_fetched_together_are_saved_together(lake, source):
    get_apples(lake, "paired_values")
    assert source.calls[0].datasets == ("paired_values", "paired_events")
    assert len(get_apples(lake, "paired_events")) == 5
    assert len(source.calls) == 1  # one fetch filled both

    lake.delete("paired_values", keys="apple")
    assert lake.summary("paired_events").empty  # deleted together too


def test_datasets_out_of_step_are_fetched_afresh(lake, source, lake_folder, caplog):
    get_apples(lake, "paired_values")
    # Emulate a pre-manifest cache with one legacy dataset entry missing.
    from dsc_datalake.revisions import revision_folder

    folder = revision_folder(PAIRED_VALUES, source, {"item": "apple"})
    head = lake.storage.read_json(f"{folder}/_head.json")
    manifest = lake.storage.read_json(f"{folder}/{head['current']}.json")
    legacy_folder = lake_folder / "paired_values" / "fake" / to_folder_name("apple")
    (legacy_folder / "_cache_entry.json").write_text(
        json.dumps(manifest["entries"]["paired_values"])
    )
    lake.storage.delete_file(f"{folder}/_head.json")
    with caplog.at_level(logging.WARNING, logger="dsc_datalake"):
        get_apples(lake, "paired_values")
    assert "cache_out_of_step" in caplog.text
    assert len(source.calls) == 2
    assert len(get_apples(lake, "paired_events", cache="offline")) == 5


def test_datasets_fetched_together_need_the_same_source(make_lake, source):
    lake = make_lake()
    lake.add_dataset(PAIRED_VALUES, source)
    lake.add_dataset(PAIRED_EVENTS, FakeSource())
    with pytest.raises(ValueError, match="same source"):
        get_apples(lake, "paired_values")


def test_paired_publication_keeps_both_old_members_after_staging_failure(lake, source, monkeypatch):
    before = get_apples(lake, "paired_values")
    pin = lake.snapshot("paired_values", keys="apple")
    source.multiplier = 2
    write = lake.storage.write_table

    def interrupted(path, table):
        if path.startswith("paired_events/"):
            raise RuntimeError("interrupted between group members")
        return write(path, table)

    monkeypatch.setattr(lake.storage, "write_table", interrupted)
    with pytest.raises(RuntimeError, match="between group"):
        get_apples(lake, "paired_values", cache="refresh")
    monkeypatch.undo()
    after = get_apples(lake, "paired_values", cache="offline")
    events = get_apples(lake, "paired_events", cache="offline")
    assert after.value.tolist() == events.value.tolist() == before.value.tolist()
    assert (
        get_apples(lake, "paired_values", snapshot_id=pin).value.tolist() == before.value.tolist()
    )


def test_pinned_read_expires_instead_of_returning_a_new_version(lake, source, clock):
    from dsc_datalake import HistoryUnavailableError

    get_apples(lake)
    pin = lake.snapshot("daily_values", keys="apple")
    for multiplier in (2, 3):
        clock.advance(hours=1)
        source.multiplier = multiplier
        get_apples(lake, cache="refresh")
    lake.prune("daily_values", keys="apple")
    with pytest.raises(HistoryUnavailableError):
        get_apples(lake, snapshot_id=pin)


def test_current_security_lists_never_establish_historical_identity_coverage(
    make_lake, clock, monkeypatch
):
    from dsc_datalake import FetchFailedError
    from dsc_datalake.datasets import security_master
    from dsc_datalake.sources.nse_security_master import NseSecurityMasterSource

    source = NseSecurityMasterSource(clock=clock)
    calls = []
    monkeypatch.setattr(source, "_download", lambda url: calls.append(url))
    lake = make_lake()
    lake.add_dataset(security_master, source)
    with pytest.raises(FetchFailedError, match="cannot establish missing historical"):
        lake.get_security_master("2020-01-01")
    assert calls == []
    assert lake.summary("security_master").empty


def test_missing_calendar_evidence_is_never_a_closed_session(make_lake, monkeypatch):
    from nse_calendar_fixtures import master_json

    from dsc_datalake import FetchFailedError
    from dsc_datalake.datasets import exchange_calendar
    from dsc_datalake.sources.nse_exchange_calendar import NseExchangeCalendarSource

    source = NseExchangeCalendarSource()
    # 2018: a Muhurat weekday absent from the holiday master, and an unreviewed weekend.
    pages = {2018: master_json([("08-Nov-2018", "Diwali-Balipratipada")]), 2010: b"{}"}
    monkeypatch.setattr(source, "_download", lambda url: pages[int(url[-4:])])
    lake = make_lake()
    lake.add_dataset(exchange_calendar, source)
    rows = lake.get_exchange_calendar("2018-11-03", "2018-11-07").set_index("session_date")
    assert set(rows.trading_status) == {"unknown", "open"}
    assert rows.loc[rows.index.dayofweek >= 5, "trading_status"].eq("unknown").all()
    assert (rows.loc["2018-11-07", "trading_status"] == "unknown").all()
    with pytest.raises(FetchFailedError, match="coverage unavailable"):
        lake.get_exchange_calendar("2010-01-01", "2010-01-31")
    assert lake.summary("exchange_calendar").stored_from.tolist() == [date(2018, 1, 1)]


def test_session_evidence_delays_but_never_advances_daily_completeness(make_lake, clock):
    from datetime import datetime

    from dsc_datalake.cache import Cache
    from dsc_datalake.datasets import stock_daily_prices

    closes = {}
    lake = make_lake()
    cache = Cache(lake.storage, lake.settings, clock, lambda seg, day, cache: closes.get(day))
    key = {"symbol": "NSE:TCS"}

    def last_day():
        return cache._last_complete_day(stock_daily_prices, FakeSource(), key, clock(), "normal")

    clock.set_india_time(2024, 11, 1, 17, 0)
    closes[date(2024, 10, 31)] = datetime(2024, 10, 31, 10, 0, tzinfo=UTC)
    assert last_day() == date(2024, 10, 31)  # an early close can't advance today
    clock.set_india_time(2024, 11, 1, 18, 31)
    closes[date(2024, 11, 1)] = datetime(2024, 11, 1, 13, 30, tzinfo=UTC)  # 19:00 IST
    assert last_day() == date(2024, 10, 31)
    del closes[date(2024, 11, 1)]  # unknown or closed session: the fixed cutoff applies
    assert last_day() == date(2024, 11, 1)


def test_capital_events_without_reviewed_terms_never_become_factors():
    from corporate_action_fixtures import bhav, india, ledger_from, prices, record

    from dsc_datalake import (
        UnresolvedAdjustmentError,
        adjust_prices,
        event_factors,
        reference_prices,
    )

    ledger = ledger_from((india(2025, 1, 10, 9), [record("Demerger", "08-Jan-2025")], ()))
    files = {"2025-01-08": bhav("2025-01-08", ("ACME", 100.0, 90.0, None))}
    factors = event_factors(ledger.entitlements, reference_prices(ledger.entitlements, files))
    assert factors["price_factor"].isna().all()
    raw = prices("NSE:ACME", [("2025-01-07", 100.0, 1), ("2025-01-08", 90.0, 1)])
    with pytest.raises(UnresolvedAdjustmentError):
        adjust_prices(raw, factors, price_basis="raw", convention="total_return")


def test_adjusted_prices_are_never_adjusted_again(make_lake, clock):
    from corporate_action_fixtures import bhav, india, ledger_from, prices, record

    from dsc_datalake import (
        IncompatibleAdjustmentError,
        adjust_prices,
        event_factors,
        reference_prices,
    )

    ledger = ledger_from((india(2025, 1, 10, 9), [record("Bonus 1:1", "08-Jan-2025")], ()))
    files = {"2025-01-08": bhav("2025-01-08", ("ACME", 200.0, 101.0, None))}
    factors = event_factors(ledger.entitlements, reference_prices(ledger.entitlements, files))
    raw = prices("NSE:ACME", [("2025-01-07", 200.0, 1), ("2025-01-08", 101.0, 1)])
    yahoo = raw.assign(close=[100.0, 101.0])
    yahoo.attrs["price_basis"] = "provider_adjusted"
    once = adjust_prices(yahoo, factors, price_basis="provider_adjusted", convention="total_return")
    assert once["adj_close"].tolist() == [100.0, 101.0]  # the provider's bonus is not applied twice
    for frame, basis in ((once, "provider_adjusted"), (yahoo, "raw")):
        with pytest.raises(IncompatibleAdjustmentError):
            adjust_prices(frame, factors, price_basis=basis, convention="total_return")


def test_an_empty_action_answer_or_missing_file_never_becomes_no_data(make_lake, clock):
    import json

    from corporate_action_fixtures import FakeHttp

    from dsc_datalake.datasets import (
        corporate_action_notices,
        corporate_action_observation_log,
        corporate_action_observations,
        nse_cm_bhavcopy,
    )
    from dsc_datalake.sources.nse_bhavcopy import NseBhavcopySource
    from dsc_datalake.sources.nse_corporate_actions import ACTIONS_URL, NseCorporateActionSource

    http = FakeHttp()
    http.payloads[ACTIONS_URL] = json.dumps([]).encode()
    actions = NseCorporateActionSource(listing=lambda ticker: [], clock=clock, http=http)
    files = NseBhavcopySource(calendar=lambda day: ("unknown", None), clock=clock, http=http)
    lake = make_lake()
    lake.add_dataset(corporate_action_observations, actions)
    lake.add_dataset(corporate_action_notices, actions)
    lake.add_dataset(corporate_action_observation_log, actions)
    lake.add_dataset(nse_cm_bhavcopy, files)
    with pytest.raises(FetchFailedError):
        lake.get_corporate_action_ledger("TATAMOTORS")  # renamed away: NSE says []
    with pytest.raises(FetchFailedError):
        lake.get_bhavcopy("2018-01-06")  # 404 on an unknown session
    assert lake.summary("corporate_action_observations").empty
    assert lake.summary("nse_cm_bhavcopy").empty


def test_known_at_never_sees_corrections_received_later():
    from datetime import timedelta

    from corporate_action_fixtures import india, ledger_from, record

    first, second = india(2025, 1, 6, 9), india(2025, 1, 7, 9)
    observations = (
        (first, [record("Dividend - Rs 2 Per Share", "20-Jan-2025")], ()),
        (second, [record("Dividend - Rs 9 Per Share Purpose Revised", "20-Jan-2025")], ()),
    )
    known = ledger_from(*observations, known_at=second - timedelta(seconds=1))
    assert known.entitlements["cash_amount"].tolist() == [2.0]
    # ...but the correction may have been public before the lake saw it: never claimed known.
    assert known.entitlements["known_at_status"].tolist() == ["later_revision_time_unknown"]


def test_download_time_is_never_used_as_publication_time():
    from datetime import timedelta

    from corporate_action_fixtures import india, ledger_from, prices, record

    from dsc_datalake import adjust_prices, event_factors
    from dsc_datalake.temporal import SourceAvailabilityUnknownError

    seen = india(2025, 1, 10, 9)
    ledger = ledger_from((seen, [record("Bonus 1:1", "08-Jan-2025")], ()))
    assert ledger.actions["source_available_at"].isna().all()
    early = ledger_from(
        (seen, [record("Bonus 1:1", "08-Jan-2025")], ()), known_at=seen - timedelta(days=5)
    )
    factors = event_factors(early.entitlements, convention="split_adjusted")
    raw = prices("NSE:ACME", [("2025-01-07", 200.0, 1), ("2025-01-08", 100.0, 1)])
    with pytest.raises(SourceAvailabilityUnknownError):
        adjust_prices(raw, factors, price_basis="raw", convention="split_adjusted")


def test_unproven_or_unlinked_evidence_never_becomes_a_factor():
    from corporate_action_fixtures import india, ledger_from, observe, record
    from evidence_fixtures import evidence, fact

    from dsc_datalake import build_ledger, event_factors

    day = india(2025, 1, 6, 9)
    bonus = [record("Bonus 1:1", "20-Jan-2025"), record("Bonus 2:1", "20-Jan-2025")]
    together = ledger_from((day, bonus, ()))
    factors = event_factors(together.entitlements, convention="split_adjusted")
    assert factors["price_factor"].isna().all()  # neither, and never both

    payload = {
        "provider": "issuer",
        "symbol": "ACME",
        "series": "EQ",
        "family": "bonus",
        "ex_date": "2025-01-20",
        "old_shares": 1,
        "new_shares": 2,
    }
    observed, notices = observe([bonus[0]], at=day)
    for found in (
        evidence(fact("lead", "action", payload, state="lead")),
        evidence(fact("pending", "action", payload), approve=False),
        evidence(fact("unlinked", "action", payload)),
    ):
        ledger = build_ledger(observed, notices, facts=found.facts("action"))
        factors = event_factors(ledger.entitlements, convention="split_adjusted")
        assert factors["status"].tolist().count("applied") <= 1
        if found.facts("action"):
            assert factors["price_factor"].isna().all()


def test_official_nse_bars_are_never_filled_fabricated_or_relabelled(make_lake, clock):
    import pandas as pd
    from corporate_action_fixtures import FakeHttp
    from nse_equity_fixtures import CalendarFiles, bar, equity_lake, serve_session

    http = FakeHttp()
    lake = equity_lake(make_lake, clock, http, CalendarFiles())
    serve_session(http, "2024-07-03", [bar("ACME", 100.0), bar("BETA", 5.0, last=0.0)])
    serve_session(http, "2024-07-05", [bar("BETA", 5.0)])  # ACME absent; 4-Jul has no file
    with pytest.raises(FetchFailedError):  # a missing file on an open session is an error
        lake.get_nse_equity_prices("ACME", "2024-07-03", "2024-07-05")
    bars = lake.get_nse_equity_prices(["ACME", "BETA"], "2024-07-03", "2024-07-05", on_error="skip")
    assert bars.groupby("query")["date"].count().to_dict() == {"ACME": 1, "BETA": 2}  # no fill
    assert pd.isna(bars.loc[bars["query"] == "BETA", "last"].iloc[0])  # NSE's 0 is not a price
    assert set(lake.summary("nse_cm_bhavcopy")["key"]) == {"2024-07-03", "2024-07-05"}
    assert set(bars["price_basis"]) == {"raw"} and bars.attrs["price_basis"] == "raw"


def test_adjusted_equity_rows_are_never_verified_or_bridged_without_approved_evidence(
    make_lake, clock
):
    import json

    from corporate_action_fixtures import FakeHttp, record
    from evidence_fixtures import evidence, fact
    from nse_equity_fixtures import ACME, BETA, CalendarFiles, bar, equity_lake, serve_session

    from dsc_datalake import AmbiguousIdentityError
    from dsc_datalake.datasets.equity_coverage import ActionCoverageError
    from dsc_datalake.sources.nse_corporate_actions import ACTIONS_URL, ANNOUNCEMENTS_URL

    http = FakeHttp()
    week = ["2024-07-03", "2024-07-04", "2024-07-05"]
    http.payloads[f"{ACTIONS_URL}?index=equities&symbol=ACME&"] = json.dumps(
        [record("Bonus 1:1", "04-Jul-2024", isin=ACME)]
    ).encode()
    http.payloads[f"{ANNOUNCEMENTS_URL}?index=equities&symbol=ACME&"] = b"[]"
    for day in week:
        serve_session(http, day, [bar("ACME", 100.0)])
    # A coverage fact that is only a lead (unapproved) proves nothing.
    lead = fact(
        "cover",
        "action_coverage",
        {
            "isin": ACME,
            "verified_from": "2024-01-01",
            "verified_through": "2024-12-31",
            "families": ["bonus", "split", "consolidation", "rights", "demerger"],
            "census": "census",
        },
        state="lead",
    )
    listing = {"ACME": [{"series": "EQ", "isin": ACME}]}
    lake = equity_lake(
        make_lake, clock, http, CalendarFiles(), listing=listing, equity_evidence=evidence(lead)
    )
    with pytest.raises(ActionCoverageError):
        lake.get_equity_prices(
            "ACME", week[0], week[-1], adjust="split_adjusted", on_unverified_coverage="raise"
        )
    flagged = lake.get_equity_prices(
        "ACME", week[0], week[-1], adjust="split_adjusted", on_unverified_coverage="flag"
    )
    assert "verified" not in set(flagged["action_coverage"])
    # A changed ISIN without an approved lineage fact is a different security.
    serve_session(http, "2024-07-08", [bar("ACME", 100.0, isin=BETA)])
    with pytest.raises(AmbiguousIdentityError):
        lake.get_equity_prices("ACME", week[0], "2024-07-08")


def test_a_provider_defect_never_drops_a_row_it_does_not_match():
    import pandas as pd
    from evidence_fixtures import evidence, fact

    from dsc_datalake.datasets.provider_defects import quarantine

    prices = pd.DataFrame(
        {
            "symbol": ["NSE:TCS", "NSE:TCS", "NSE:INFY"],
            "date": pd.to_datetime(["2025-01-02", "2025-01-03", "2025-01-03"]),
            "open": [1.0, 2.0, 2.0],
            "high": [1.0, 2.0, 2.0],
            "low": [1.0, 2.0, 2.0],
            "close": [1.0, 2.0, 2.0],
            "volume": [10, 10, 10],
        }
    )
    defect = fact(
        "d",
        "provider_defect",
        {
            "source": "yahoo",
            "symbol": "TCS",
            "date": "2025-01-03",
            "fingerprint": {"close": 2.0000001},
            "payload_sha256": "b" * 64,
            "resolution": "open",
        },
    )
    out = quarantine(prices, evidence(defect))
    assert (
        out[["symbol", "date"]].values.tolist()
        == prices.drop(index=1)[["symbol", "date"]].values.tolist()
    )  # only TCS on 3-Jan; INFY the same day is untouched
    moved = defect | {"payload": defect["payload"] | {"fingerprint": {"close": 2.5}}}
    assert len(quarantine(prices, evidence(moved))) == 3


def test_fo_terms_are_never_filled_from_another_dates_file(make_lake, clock):
    import pandas as pd
    from corporate_action_fixtures import FakeHttp
    from nse_fo_fixtures import fo_lake, future, serve_fo_session, serve_master

    http = FakeHttp()
    lake = fo_lake(make_lake, clock, http)
    contract = future("NIFTY", "2024-10-31", token=35382, lot=25)
    serve_fo_session(http, "2024-10-25", [contract])
    serve_master(http, "2024-10-25", [contract])  # a later master, not the one for 25-Oct
    with pytest.raises(FetchFailedError):  # the prior session's master is missing: an error
        lake.get_fo_contract_specs("NSE:FO:IDX:NIFTY:FUT:2024-10-31", "2024-10-25")
    assert lake.summary("nse_fo_contract_master").empty  # nothing stored as "no contracts"
    serve_fo_session(http, "2023-06-01", [contract.but(expiry="2023-06-29")])
    old = lake.get_fo_contract_specs("NSE:FO:IDX:NIFTY:FUT:2023-06-29", "2023-06-01").iloc[0]
    assert pd.isna(old.units_per_contract) and pd.isna(old.tick_size)  # not today's terms
    assert old.settlement_method is None


def test_untraded_fo_contract_never_gets_a_traded_price(make_lake, clock):
    from corporate_action_fixtures import FakeHttp
    from nse_fo_fixtures import fo_lake, option, serve_fo_session

    http = FakeHttp()
    lake = fo_lake(make_lake, clock, http)
    # NSE lists untraded contracts with zero OHLC and the previous close carried forward.
    untraded = option("NIFTY", "2024-10-31", "26000", "CE", open="0.00", high="0.00", low="0.00")
    serve_fo_session(http, "2024-10-25", [untraded.but(close="12.40", last="12.40", volume="0")])
    bar = lake.get_fo_prices("NIFTY", "2024-10-25", "2024-10-25").iloc[0]
    assert bar.bar_status == "no_trades_reported"
    assert bar[["open", "high", "low", "close", "last"]].isna().all()
    assert lake.get("nse_fo_session_contracts", keys="2024-10-25")["close"].tolist() == [12.4]


def test_zero_futures_settlement_is_never_presented_as_a_price(make_lake, clock):
    import pandas as pd
    from corporate_action_fixtures import FakeHttp
    from nse_fo_fixtures import fo_lake, future, option, serve_fo_session

    http = FakeHttp()
    lake = fo_lake(make_lake, clock, http)
    serve_fo_session(
        http,
        "2024-10-25",
        [
            future("NIFTY", "2024-10-31", token=1, settle_price="0.00"),
            option("NIFTY", "2024-10-25", "24000", "CE", token=2, settle_price="24180.80"),
        ],
    )
    bars = lake.get_fo_prices("NIFTY", "2024-10-25", "2024-10-25").set_index("instrument")
    assert pd.isna(bars.loc["FUTIDX", "settlement_price"])  # 0 is NSE's "no value"
    # An expiring option's settlement field is the underlying's price, never its premium.
    assert pd.isna(bars.loc["OPTIDX", "settlement_price"])
    assert bars.loc["OPTIDX", "underlying_settlement_price"] == 24180.8


def test_adjust_prices_refuses_fo_bars(make_lake, clock):
    import pandas as pd
    from corporate_action_fixtures import FakeHttp
    from nse_fo_fixtures import fo_lake, future, serve_fo_session

    from dsc_datalake import IncompatibleAdjustmentError, adjust_prices

    http = FakeHttp()
    lake = fo_lake(make_lake, clock, http)
    serve_fo_session(http, "2024-10-25", [future("RELIANCE", "2024-10-31", stock=True)])
    bars = lake.get_fo_prices("RELIANCE", "2024-10-25", "2024-10-25")
    # Even reshaped to look like equity prices, F&O bars keep their marker and are refused.
    shaped = bars.assign(symbol="NSE:RELIANCE", date=bars["session_date"])[
        ["symbol", "date", "open", "high", "low", "close"]
    ]
    assert shaped.attrs["dsc_frame"] == "nse_fo_prices"
    for prices in (bars, shaped):
        with pytest.raises(IncompatibleAdjustmentError, match="futures or options"):
            adjust_prices(prices, pd.DataFrame(), price_basis="raw", convention="split_adjusted")


def test_fo_calculations_never_assume_a_contract_size():
    from dsc_datalake import (
        UnresolvedContractTermsError,
        fo_notional,
        fo_tick_value,
        requires_delivery,
    )

    unresolved = {"instrument": "FUTIDX", "units_per_contract": None, "lot_status": None}
    for call in (
        lambda: fo_notional(unresolved, 100),
        lambda: fo_tick_value(unresolved),
        lambda: requires_delivery(unresolved),
    ):
        with pytest.raises(UnresolvedContractTermsError):
            call()


def _roll_inputs(legs, days, **options):
    from datetime import date

    import pandas as pd
    from nse_fo_fixtures import roll_bars, roll_calendar

    from dsc_datalake.datasets.fo_contract_specs import AMENDMENT_COLUMNS
    from dsc_datalake.datasets.fo_rolls import RollInputs

    return RollInputs(
        bars=roll_bars(days, legs),
        calendar=roll_calendar(days[0], "2025-03-31", ["2024-10-02"]),
        amendments=pd.DataFrame(columns=AMENDMENT_COLUMNS),
        start=date.fromisoformat(options.get("start", "2024-10-14")),
        today=date(2025, 1, 10),
        evidence_version="test",
    )


def _roll_legs():
    from nse_fo_fixtures import Leg

    return [
        Leg("2024-09-26", base=23900),
        Leg("2024-10-31", base=24000, oi={}),
        Leg("2024-11-28", base=24100),
    ]


def test_a_roll_decision_never_uses_its_own_sessions_or_later_data():
    from dataclasses import replace

    import pandas as pd
    from nse_fo_fixtures import Leg, session_days

    from dsc_datalake.datasets.fo_rolls import build_roll_map

    days = session_days("2024-09-02", "2024-11-08", ["2024-10-02"])
    legs = _roll_legs()
    plain = build_roll_map(_roll_inputs(legs, days), rule="open_interest").set_index("session_date")
    # A contract first listed on the expiry session, a same-day open-interest spike and wild
    # later data change nothing about the decision on that session or before it.
    late = Leg("2024-11-07", base=1, listed_from="2024-10-31")
    spiked = [
        legs[0],
        replace(legs[1], oi={"2024-10-31": 1}),
        replace(legs[2], oi={"2024-10-31": 10**9}),
    ]
    spiked = [
        *spiked[:2],
        replace(spiked[2], settle={d: 99999.0 for d in days if d > "2024-10-31"}),
        late,
    ]
    changed = build_roll_map(_roll_inputs(spiked, days), rule="open_interest").set_index(
        "session_date"
    )
    up_to = pd.Timestamp("2024-10-31")
    columns = ["held_contract_id", "target_contract_id", "roll", "trigger", "decision_status"]
    pd.testing.assert_frame_equal(changed.loc[:up_to, columns], plain.loc[:up_to, columns])


def test_a_continuous_futures_value_is_never_a_contract_price():
    import pandas as pd
    from nse_fo_fixtures import session_days

    from dsc_datalake import IncompatibleAdjustmentError, adjust_prices
    from dsc_datalake.datasets.fo_rolls import build_continuous_futures, build_roll_map

    days = session_days("2024-09-02", "2024-11-08", ["2024-10-02"])
    inputs = _roll_inputs(_roll_legs(), days)
    series = build_continuous_futures(inputs, units=25, adjustment="ratio")
    assert series.attrs["executable"] is False and "slippage" in series.attrs["execution_model"]
    assert series["settlement_price"].notna().all()  # the actual contract's price stays beside it
    for frame in (series, build_roll_map(inputs)):
        shaped = frame.assign(symbol="NSE:NIFTY", date=frame["session_date"], close=1.0)
        with pytest.raises(IncompatibleAdjustmentError):  # declares a settlement basis
            adjust_prices(shaped, pd.DataFrame(), price_basis="raw", convention="split_adjusted")
        shaped.attrs.pop("price_basis")  # even relabelled, the frame marker refuses it
        with pytest.raises(IncompatibleAdjustmentError, match="futures or options"):
            adjust_prices(shaped, pd.DataFrame(), price_basis="raw", convention="split_adjusted")


def test_pnl_never_includes_a_roll_basis_or_bridges_a_break():
    from dataclasses import replace

    from nse_fo_fixtures import session_days

    from dsc_datalake.datasets.fo_rolls import build_continuous_futures

    days = session_days("2024-09-02", "2024-11-08", ["2024-10-02"])
    legs = _roll_legs()
    legs[1] = replace(legs[1], settle={"2024-10-30": 99.0, "2024-10-31": 100.0})
    legs[2] = replace(legs[2], settle={"2024-10-31": 110.0, "2024-11-01": 111.0})
    frame = build_continuous_futures(_roll_inputs(legs, days), units=1).set_index("session_date")
    assert frame.loc["2024-10-31", "pnl_points"] == 1.0
    assert frame.loc["2024-11-01", "pnl_points"] == 1.0
    assert frame.loc["2024-10-31", "roll_basis_points"] == 10.0
    broken = [d for d in days if d != "2024-10-31"]  # the expiry session is never observed
    gap = build_continuous_futures(_roll_inputs(_roll_legs(), broken), units=1).set_index(
        "session_date"
    )
    restart = gap.loc["2024-11-01"]
    assert restart.break_reason == "held_expired_unobserved"
    assert restart.pnl_status == "break" and restart.pnl_points != restart.pnl_points  # NaN


def test_a_theoretical_position_is_never_presented_as_tradable():
    from nse_fo_fixtures import session_days

    from dsc_datalake.datasets.fo_rolls import build_continuous_futures

    days = session_days("2024-09-02", "2024-11-08", ["2024-10-02"])
    frame = build_continuous_futures(_roll_inputs(_roll_legs(), days), units=10)
    assert frame["contracts_not_whole"].all() and (frame["contracts_held"] == 0.4).all()
    assert (frame["units"] == 10).all()  # exposure is kept, never rounded to a contract


def test_the_deprecated_get_stock_prices_never_serves_yahoo_or_raw_closes(make_lake, monkeypatch):
    lake = make_lake()
    calls = []
    monkeypatch.setattr(lake, "get_yahoo_prices", lambda *a, **k: pytest.fail("served Yahoo"))
    monkeypatch.setattr(lake, "get_equity_prices", lambda *a, **k: calls.append(k["adjust"]))
    for adjust in ("none", "total_return"):
        with pytest.warns(FutureWarning):
            lake.get_stock_prices("TCS", "2025-01-01", "2025-01-03", adjust=adjust)
    assert calls == ["split_adjusted", "total_return"]  # "none" was Yahoo's split-adjusted


def test_no_adjusted_read_returns_rows_without_a_coverage_label(make_lake, clock):
    import json

    from corporate_action_fixtures import FakeHttp, record
    from nse_equity_fixtures import ACME, CalendarFiles, bar, equity_lake, serve_session

    from dsc_datalake import ActionCoverageError, ActionCoverageWarning
    from dsc_datalake.datasets.nse_equity_prices import raw_prices_for_adjustment
    from dsc_datalake.sources.nse_corporate_actions import ACTIONS_URL, ANNOUNCEMENTS_URL

    http = FakeHttp()
    http.payloads[f"{ACTIONS_URL}?index=equities&symbol=ACME&"] = json.dumps(
        [record("Bonus 1:1", "08-Jul-2024", isin=ACME)]
    ).encode()
    http.payloads[f"{ANNOUNCEMENTS_URL}?index=equities&symbol=ACME&"] = b"[]"
    week = ["2024-07-03", "2024-07-04", "2024-07-05", "2024-07-08", "2024-07-09"]
    for day in week:
        close = 200.0 if day < "2024-07-08" else 100.0
        serve_session(http, day, [bar("ACME", close, prev=close)])
    lake = equity_lake(
        make_lake, clock, http, CalendarFiles(), listing={"ACME": [{"series": "EQ", "isin": ACME}]}
    )
    raw = raw_prices_for_adjustment(lake.get_nse_equity_prices("ACME", week[0], week[-1]))
    reads = (
        lambda **o: lake.get_equity_prices("ACME", week[0], week[-1], adjust="total_return", **o),
        lambda **o: lake.get_adjusted_prices(
            "ACME", week[0], week[-1], prices=raw, price_basis="raw", **o
        ),
    )
    for read in reads:
        with pytest.raises(ActionCoverageError):
            read(on_unverified_coverage="raise")
        with pytest.warns(ActionCoverageWarning, match="ACME"):
            read()
        assert read(on_unverified_coverage="flag")["action_coverage"].notna().all()


def test_unusable_storage_settings_never_fall_back_to_the_local_folder(monkeypatch, tmp_path):
    from dsc_datalake import DataLake, StorageConfigError

    folder = tmp_path / "lake"
    monkeypatch.setenv("DSC_DATALAKE_ROOT", str(folder))
    unusable = [
        {"DSC_DATALAKE_AZURE_CONNECTION_STRING": "AccountName=a;AccountKey=b"},  # no container
        {"DSC_DATALAKE_AZURE_CONTAINER": "dsc-lake"},  # no credentials
        {
            "DSC_DATALAKE_AZURE_CONTAINER": "dsc-lake",
            "DSC_DATALAKE_AZURE_ACCOUNT_URL": "http://127.0.0.1:9/acct",  # unreachable
            "DSC_DATALAKE_AZURE_ACCOUNT_KEY": "a2V5",
        },
    ]
    from dsc_datalake.storage import azure_blob_storage

    monkeypatch.setattr(azure_blob_storage, "_RETRY", dict(retry_total=0))
    for values in unusable:
        with monkeypatch.context() as context:
            for name, value in values.items():
                context.setenv(name, value)
            with pytest.raises(StorageConfigError):
                DataLake(add_built_in_datasets=False)
        assert not folder.exists()


def test_holdings_across_a_rights_issue_need_approved_terms_and_a_policy():
    from corporate_action_fixtures import india, ledger_from, record
    from evidence_fixtures import evidence, fact

    from dsc_datalake import holding_entitlements

    payload = {
        "symbol": "ACME",
        "isin": "INE002A01018",
        "ex_date": "2025-01-08",
        "entitlement_type": "rights",
        "events": [
            {
                "kind": "rights_entitlement_receipt",
                "date": "2025-01-09",
                "instrument_isin": "INE002A20018",
                "new": 1,
                "held": 4,
            },
            {"kind": "lapse", "date": "2025-01-25", "instrument_isin": "INE002A20018"},
        ],
    }
    ledger = ledger_from((india(2025, 3, 31, 9), [record("Rights 1:4", "08-Jan-2025")], ()))
    approved = evidence(fact("r", "portfolio_entitlement_terms", payload)).portfolio_terms()
    lead = evidence(fact("r", "portfolio_entitlement_terms", payload, state="lead"))
    for terms, policy in ((lead.portfolio_terms(), "lapse"), (approved, None)):
        held = holding_entitlements(
            ledger.entitlements, {"NSE:ACME": 8}, terms=terms, rights_policy=policy
        )
        assert set(held["status"]) == {"unresolved"} and held["shares_after"].isna().all()
    held = holding_entitlements(
        ledger.entitlements, {"NSE:ACME": 8}, terms=approved, rights_policy="lapse"
    )
    assert held["holder_event"].dropna().tolist() == ["rights_entitlement_receipt", "lapse"]


def test_observed_nse_contract_terms_never_fetch_a_late_backfill(make_lake, clock):
    from corporate_action_fixtures import FakeHttp
    from nse_fo_fixtures import fo_lake, future, serve_day

    from dsc_datalake import HistoryUnavailableError

    http = FakeHttp()
    lake = fo_lake(make_lake, clock, http)
    serve_day(http, "2024-10-25", "2024-10-24", [future("NIFTY", "2024-10-31", lot=25)])
    with pytest.raises(HistoryUnavailableError):
        lake.get_fo_contract_specs(
            "NSE:FO:IDX:NIFTY:FUT:2024-10-31",
            "2024-10-25",
            known_at="2024-10-25T10:00+05:30",
            resolve_underlying=False,
        )
    assert http.calls == []
