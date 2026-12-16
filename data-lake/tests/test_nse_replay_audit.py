"""Independent adversarial public-API audit; every market record here is synthetic.

These fixtures use the real archive parsers, cache, revision store and query joins.
They do not read a production lake or call NSE.
"""

import json
from datetime import date
from decimal import Decimal

import pandas as pd
import pytest
from corporate_action_fixtures import FakeHttp
from nse_calendar_fixtures import TRADING_2024, master_json
from nse_equity_fixtures import ACME, BETA, CalendarFiles, bar, equity_lake, serve_session
from nse_fo_fixtures import (
    calendar_with,
    fo_lake,
    future,
    option,
    serve_cm,
    serve_day,
    serve_fo_session,
    serve_master,
)

from dsc_datalake import (
    FetchFailedError,
    HistoryUnavailableError,
    SessionEvidenceConflictError,
    SourceAvailabilityUnknownError,
)
from dsc_datalake.sources.nse_exchange_calendar import master_url as calendar_url


@pytest.fixture
def http():
    return FakeHttp()


@pytest.fixture(params=["local", "azurite"])
def audit_make_lake(request, make_lake, clock):
    if request.param == "local":
        yield make_lake
        return
    from storage_backends import azure_storage, azurite_connection_string, new_container

    from dsc_datalake import DataLake

    connection = azurite_connection_string()
    container = new_container(connection)
    storage = azure_storage(connection, container.container_name)

    def make(**options):
        return DataLake(storage=storage, clock=clock, add_built_in_datasets=False, **options)

    try:
        yield make
    finally:
        container.delete_container()


def test_fo_known_now_without_calendar_is_not_successful_empty(audit_make_lake, clock, http):
    lake = fo_lake(audit_make_lake, clock, http)
    # An archive-only lake is supported by latest reads, but proves no session close.
    del lake._datasets["exchange_calendar"]
    day = "2024-10-25"
    serve_fo_session(
        http,
        day,
        [future("NIFTY", "2024-10-31"), option("NIFTY", "2024-10-31", 24500, "CE", token=2)],
    )
    latest = lake.get_fo_prices("NIFTY", day, day)
    assert len(latest) == 2 and latest.session_close_utc.isna().all()
    calls = list(http.calls)
    with pytest.raises(SourceAvailabilityUnknownError, match="session completion.*2024-10-25"):
        lake.get_fo_prices("NIFTY", day, day, known_at=clock())
    assert http.calls == calls  # Failure is read-only; never fetch a substitute calendar.


def test_fo_known_now_after_review_horizon_with_hours_keeps_both_products(
    audit_make_lake, clock, http
):
    clock.set_india_time(2026, 11, 30)
    lake = fo_lake(audit_make_lake, clock, http, calendar_with(2026))
    day = "2026-11-27"
    serve_fo_session(
        http,
        day,
        [future("NIFTY", "2026-12-29"), option("NIFTY", "2026-12-29", 24500, "PE", token=2)],
    )
    latest = lake.get_fo_prices("NIFTY", day, day)
    assert len(latest) == 2 and latest.session_close_utc.notna().all()
    pd.testing.assert_frame_equal(latest, lake.get_fo_prices("NIFTY", day, day, known_at=clock()))


def test_raw_fo_replay_at_year_boundary_needs_no_prior_year_master_calendar(
    audit_make_lake, clock, http
):
    files = CalendarFiles()  # 2024 exists; 2023 deliberately has no calendar.
    lake = fo_lake(audit_make_lake, clock, http, files)
    day = "2024-01-02"
    serve_fo_session(http, day, [future("NIFTY", "2024-01-25", lot=50)])
    latest = lake.get_fo_prices("NIFTY", day, day)
    replayed = lake.get_fo_prices("NIFTY", day, day, known_at=clock())
    pd.testing.assert_frame_equal(latest, replayed)
    assert all("year=2023" not in url for url in files.calls)


@pytest.mark.parametrize("segment", ["CM", "FO"])
def test_replay_rejects_cached_closure_after_calendar_corrects_to_open(
    audit_make_lake, clock, http, segment
):
    files = CalendarFiles()
    day = "2024-10-25"
    url = calendar_url("trading", 2024)
    original = files.payloads[url]
    files.payloads[url] = master_json([*TRADING_2024, ("25-Oct-2024", "Fixture holiday")])
    lake = fo_lake(audit_make_lake, clock, http, files)
    if segment == "CM":
        assert lake.get_bhavcopy(day).empty

        def read(cutoff):
            return lake.get_equity_prices("ACME", day, day, known_at=cutoff)
    else:
        assert lake.get("nse_fo_session_contracts", keys=day).empty

        def read(cutoff):
            return lake.get_fo_prices("NIFTY", day, day, known_at=cutoff)

    old_cutoff = clock()
    assert read(old_cutoff).empty
    clock.advance(seconds=1)
    files.payloads[url] = original
    revised = lake.get_exchange_calendar(day, day, segments=segment, cache="refresh")
    assert revised["trading_status"].item() == "open"

    calls = list(http.calls)
    with pytest.raises(HistoryUnavailableError, match=f"{day}.*stored.*closed"):
        read(clock())
    clock.advance(seconds=1)
    if segment == "CM":
        serve_cm(http, day, [bar("ACME", 10)])
        lake.get_bhavcopy(day, cache="refresh")
    else:
        serve_fo_session(http, day, [future("NIFTY", "2024-10-31")])
        lake.get_fo_prices("NIFTY", day, day, cache="refresh")
    calls = list(http.calls)
    assert read(old_cutoff).empty
    assert read(clock())["close"].item() == 10
    assert http.calls == calls


@pytest.mark.parametrize("segment", ["CM", "FO"])
def test_replay_reports_positive_volume_after_calendar_corrects_to_closed(
    audit_make_lake, clock, http, segment
):
    files = CalendarFiles()
    day, holiday = "2024-10-25", "2024-10-26"
    lake = fo_lake(audit_make_lake, clock, http, files)
    if segment == "CM":
        url = serve_cm(http, day, [bar("ACME", 10)])
        dataset = "nse_cm_bhavcopy"
        query, symbol, other = lake.get_equity_prices, "ACME", "BETA"
    else:
        url = serve_fo_session(http, day, [future("NIFTY", "2024-10-31")])
        dataset = "nse_fo_session_contracts"
        query, symbol, other = lake.get_fo_prices, "NIFTY", "RELIANCE"
    assert query(symbol, day, day)["close"].item() == 10
    earlier = clock()
    # The second commit at the same clock instant gets a subsecond commit time.
    assert query(symbol, day, day, cache="refresh")["close"].item() == 10
    clock.advance(seconds=1)
    files.payloads[calendar_url("trading", 2024)] = master_json(
        [*TRADING_2024, ("25-Oct-2024", "Fixture holiday")]
    )
    lake.get_exchange_calendar(day, holiday, cache="refresh")
    calls = list(http.calls)
    later = clock()
    with pytest.raises(
        SessionEvidenceConflictError, match=f"{segment}.*{day}.*positive volume"
    ) as conflict:
        query(other, day, day, known_at=later)
    assert conflict.value.segment == segment and conflict.value.session == day
    assert len(conflict.value.archive_sha256) == 64
    assert query(symbol, day, day, known_at=earlier)["close"].item() == 10
    if segment == "FO":
        assert query(symbol, day, day, known_at=later, as_of=earlier)["close"].item() == 10
    assert query(symbol, holiday, holiday, known_at=later).empty
    assert http.calls == calls

    # A later raw fetch may write an empty closure marker over the retained trading file.
    clock.advance(seconds=1)
    http.payloads[url] = None
    assert lake.get(dataset, day, cache="refresh").empty
    calls = list(http.calls)
    with pytest.raises(SessionEvidenceConflictError):
        query(symbol, day, day, known_at=clock())
    assert http.calls == calls


@pytest.mark.parametrize("segment", ["CM", "FO"])
def test_empty_trading_segment_never_commits_an_open_calendar(
    audit_make_lake, clock, http, segment
):
    files = CalendarFiles()
    url = calendar_url("trading", 2024)
    payload = json.loads(files.payloads[url])
    payload[segment] = []
    files.payloads[url] = json.dumps(payload).encode()
    lake = fo_lake(audit_make_lake, clock, http, files)
    with pytest.raises(FetchFailedError, match="trading calendar.*coverage unavailable"):
        lake.get_exchange_calendar("2024-10-25", "2024-10-25")
    assert lake.history("exchange_calendar").empty


@pytest.mark.parametrize("segment", ["CM", "FO"])
def test_empty_clearing_segment_is_unknown_settlement_evidence(
    audit_make_lake, clock, http, segment
):
    files = CalendarFiles()
    url = calendar_url("clearing", 2024)
    payload = json.loads(files.payloads[url])
    payload[segment] = []
    files.payloads[url] = json.dumps(payload).encode()
    lake = fo_lake(audit_make_lake, clock, http, files)
    frame = lake.get_exchange_calendar("2024-10-25", "2024-10-25", segments=segment)
    assert frame.iloc[0].trading_status == "open"
    assert pd.isna(frame.iloc[0].settlement_holiday)


def test_specs_known_at_cannot_read_a_corrected_master(audit_make_lake, clock, http):
    lake = fo_lake(audit_make_lake, clock, http)
    day, previous = "2024-10-25", "2024-10-24"
    contract = future("NIFTY", "2024-10-31", token=35382, lot=25)
    key = "NSE:FO:IDX:NIFTY:FUT:2024-10-31"
    serve_day(http, day, previous, [contract])
    original = lake.get_fo_contract_specs(key, day, resolve_underlying=False)
    cutoff = pd.Timestamp(clock())
    clock.advance(seconds=1)
    serve_master(http, previous, [contract.but(tick=10)])
    corrected = lake.get_fo_contract_specs(key, day, cache="refresh", resolve_underlying=False)
    assert original.iloc[0].tick_size == Decimal("0.05")
    assert corrected.iloc[0].tick_size == Decimal("0.10")
    calls = list(http.calls)
    replayed = lake.get_fo_contract_specs(key, day, known_at=cutoff, resolve_underlying=False)
    assert replayed.iloc[0].tick_size == Decimal("0.05")
    assert replayed.iloc[0].master_revision_id == original.iloc[0].master_revision_id
    assert replayed.iloc[0].session_revision_id == original.iloc[0].session_revision_id
    assert http.calls == calls


def test_specs_known_at_late_backfill_fails_without_fetch(audit_make_lake, clock, http):
    lake = fo_lake(audit_make_lake, clock, http)
    contract = future("NIFTY", "2024-10-31", lot=25)
    serve_day(http, "2024-10-25", "2024-10-24", [contract])
    with pytest.raises(HistoryUnavailableError):
        lake.get_fo_contract_specs(
            "NSE:FO:IDX:NIFTY:FUT:2024-10-31",
            "2024-10-25",
            known_at="2024-10-25T10:00:00+05:30",
            resolve_underlying=False,
        )
    assert http.calls == []


def test_stock_spec_replay_joins_the_old_cm_identity(audit_make_lake, clock, http):
    lake = fo_lake(audit_make_lake, clock, http)
    day = "2024-10-25"
    contract = future("RELIANCE", "2024-10-31", token=40241, lot=250, settle="P", stock=True)
    key = "NSE:FO:STK:RELIANCE:FUT:2024-10-31"
    serve_day(http, day, "2024-10-24", [contract])
    serve_cm(http, day, [bar("RELIANCE", 2700, isin=ACME)])
    original = lake.get_fo_contract_specs(key, day)
    cutoff = pd.Timestamp(clock())
    clock.advance(seconds=1)
    serve_cm(http, day, [bar("RELIANCE", 2700, isin=BETA)])
    lake.get_bhavcopy(day, cache="refresh")
    current = lake.get_fo_contract_specs(key, day)
    assert current.iloc[0].underlying_isin == BETA
    replayed = lake.get_fo_contract_specs(key, day, known_at=cutoff)
    assert replayed.iloc[0].underlying_isin == original.iloc[0].underlying_isin == ACME
    clock.advance(seconds=1)
    lake.get_bhavcopy(day, cache="refresh")
    assert lake.get_fo_contract_specs(key, day, known_at=cutoff).iloc[0].underlying_isin == ACME
    lake.prune("nse_cm_bhavcopy", day)
    with pytest.raises(HistoryUnavailableError):
        lake.get_fo_contract_specs(key, day, known_at=cutoff)


@pytest.mark.parametrize(
    "options, message",
    [
        ({"replay": "guess"}, "replay"),
        ({"known_at": "2024-10-25"}, "timezone-aware"),
        ({"known_at": "2024-10-25T10:00+05:30", "snapshot_id": "not-read"}, "snapshot_id"),
        ({"known_at": "2024-10-25T10:00+05:30", "as_of": "2024-10-26T10:00+05:30"}, "later"),
        ({"known_at": "2024-10-25T10:00+05:30", "cache": "refresh"}, "never refresh"),
    ],
)
def test_spec_replay_conflicts_fail_before_reading(audit_make_lake, clock, http, options, message):
    lake = fo_lake(audit_make_lake, clock, http)
    with pytest.raises(ValueError, match=message):
        lake.get_fo_contract_specs("NSE:FO:IDX:NIFTY:FUT:2024-10-31", "2024-10-25", **options)
    assert http.calls == []


def test_current_gap_review_cannot_hide_missing_observed_vintage(audit_make_lake, clock, http):
    from evidence_fixtures import evidence
    from test_nse_fo_prices import _gap

    lake = fo_lake(audit_make_lake, clock, http)
    # Store the calendar, but deliberately never ingest the requested open session.
    lake.get_exchange_calendar("2024-10-14", "2024-10-28")
    lake._equity_evidence = evidence(_gap())
    assert lake.get_fo_prices("NIFTY", "2024-10-28", "2024-10-28", cache="offline").empty
    calls = list(http.calls)
    with pytest.raises(HistoryUnavailableError):
        lake.get_fo_prices("NIFTY", "2024-10-28", "2024-10-28", known_at=clock())
    assert http.calls == calls


@pytest.mark.parametrize("product", ["equity", "future", "option"])
def test_raw_replay_uses_old_bytes_until_they_are_pruned(audit_make_lake, clock, http, product):
    day = "2024-10-25"
    if product == "equity":
        lake = equity_lake(audit_make_lake, clock, http, CalendarFiles())

        def publish(close):
            serve_session(http, day, [bar("ACME", close, isin=ACME)])

        def read(**kwargs):
            return lake.get_equity_prices("ACME", day, day, **kwargs)
    else:
        lake = fo_lake(audit_make_lake, clock, http)
        contract = (
            future("NIFTY", "2024-10-31", lot=25)
            if product == "future"
            else option("NIFTY", "2024-10-31", 24500, "CE", lot=25)
        )

        def publish(close):
            serve_fo_session(http, day, [contract.but(close=str(close))])

        def read(**kwargs):
            return lake.get_fo_prices("NIFTY", day, day, **kwargs)

    publish(10)
    original = read()
    cutoff = original.available_at.max()
    clock.advance(seconds=1)
    publish(10.5)
    assert read(cache="refresh").close.iloc[0] == 10.5
    replayed = read(known_at=cutoff)
    assert replayed.close.iloc[0] == 10
    assert replayed.revision_id.iloc[0] == original.revision_id.iloc[0]
    clock.advance(seconds=1)
    publish(10.75)
    assert read(cache="refresh").close.iloc[0] == 10.75
    assert read(known_at=cutoff).close.iloc[0] == 10
    lake.prune("nse_cm_bhavcopy" if product == "equity" else "nse_fo_session_contracts", day)
    with pytest.raises(HistoryUnavailableError):
        read(known_at=cutoff)


def test_reused_ticker_is_not_one_equity_identity(audit_make_lake, clock, http):
    from dsc_datalake import AmbiguousIdentityError

    lake = equity_lake(audit_make_lake, clock, http, CalendarFiles())
    serve_session(http, "2024-10-24", [bar("ACME", 10, isin=ACME)])
    serve_session(http, "2024-10-25", [bar("ACME", 20, isin=BETA)])
    with pytest.raises(AmbiguousIdentityError):
        lake.get_equity_prices("ACME", "2024-10-24", "2024-10-25")
    old = lake.get_equity_prices(ACME, "2024-10-24", "2024-10-25", by="isin")
    assert old.date.tolist() == [pd.Timestamp("2024-10-24")]


def test_expired_token_reuse_keeps_distinct_contracts(audit_make_lake, clock, http):
    lake = fo_lake(audit_make_lake, clock, http)
    old = future("NIFTY", "2024-10-31", token=42, lot=25)
    new = future("NIFTY", "2024-11-28", token=42, lot=25)
    serve_day(http, "2024-10-31", "2024-10-30", [old])
    serve_day(http, "2024-11-01", "2024-10-31", [new])
    before = lake.resolve_fo_contract(42, "2024-10-31")
    after = lake.resolve_fo_contract(42, "2024-11-01")
    assert before.contract_id != after.contract_id
    assert before.expiry_date == date(2024, 10, 31)
    assert after.expiry_date == date(2024, 11, 28)


def test_option_expiry_settlement_and_oi_keep_different_units(audit_make_lake, clock, http):
    lake = fo_lake(audit_make_lake, clock, http)
    contract = option(
        "NIFTY",
        "2024-10-31",
        24500,
        "CE",
        lot=25,
        oi="250",
        settle_price="24200",
        volume="0",
        close="10",
    )
    serve_fo_session(http, "2024-10-31", [contract])
    row = lake.get_fo_prices("NIFTY", "2024-10-31", "2024-10-31").iloc[0]
    assert row.open_interest_raw == 250 and row.open_interest_contracts == 10
    assert pd.isna(row.settlement_price) and row.underlying_settlement_price == 24200
    assert pd.isna(row.close) and row.bar_status == "no_trades_reported"


@pytest.mark.parametrize(
    "crossover_day, decision_day", [("2026-11-27", "2026-11-30"), ("2026-11-30", "2026-12-01")]
)
def test_oi_crossover_resets_across_calendar_unknown_weekend(
    audit_make_lake, clock, http, crossover_day, decision_day, monkeypatch
):
    from test_dsc69_default_coverage import pin_old_calendar_review
    from test_fo_rolls import serve_range

    pin_old_calendar_review(monkeypatch)

    clock.set_india_time(2026, 12, 2)
    lake = fo_lake(audit_make_lake, clock, http, calendar_with(2026))
    expiries = ["2026-10-27", "2026-11-23", "2026-12-29", "2027-01-26"]

    def market(day):
        return [
            future(
                "NIFTY",
                expiry,
                token=30000 + n,
                lot=65,
                oi=("130000" if day >= crossover_day else "32500")
                if expiry == "2027-01-26"
                else "65000",
            )
            for n, expiry in enumerate(expiries)
            if expiry >= day
        ]

    serve_range(http, lake, "2026-10-10", decision_day, market)
    frame = lake.get_fo_roll_map("NIFTY", "2026-11-25", decision_day, rule="open_interest")
    rows = frame.set_index("session_date")
    assert rows.loc[pd.Timestamp("2026-11-30")].unverified_days_before == 2
    decision = rows.loc[pd.Timestamp(decision_day)]
    assert decision.target_oi_contracts > decision.held_oi_contracts
    assert not decision.roll
    assert pd.isna(decision.trigger)
    assert frame.attrs["replay"] == "retrospective" and not frame.attrs["point_in_time_safe"]
