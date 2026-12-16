"""The NSE corporate-action ledger: parsing, revisions, timing, identity, caching and failures.

No test touches the network: NSE answers come from FakeHttp with NSE-shaped JSON and files.
"""

import json
from datetime import UTC, date, datetime, timedelta

import pandas as pd
import pytest
from corporate_action_fixtures import (
    ISIN,
    SERVED,
    FakeHttp,
    india,
    ledger_from,
    legacy_zip,
    notice,
    record,
    udiff_zip,
)
from nse_equity_fixtures import BETA

from dsc_datalake import (
    CacheMissError,
    EvidenceRef,
    FetchFailedError,
    HistoryUnavailableError,
    PriceAdjustmentTerms,
    UnresolvedAdjustmentError,
    parse_subject,
)
from dsc_datalake.datasets import (
    corporate_action_notices,
    corporate_action_observation_log,
    corporate_action_observations,
    nse_cm_bhavcopy,
)
from dsc_datalake.datasets.corporate_actions import mentioned_dates, nse_time
from dsc_datalake.datasets.exchange_calendar import next_session
from dsc_datalake.sources.nse_bhavcopy import NseBhavcopySource, bhavcopy_url, parse_bhavcopy
from dsc_datalake.sources.nse_corporate_actions import (
    ACTIONS_URL,
    ANNOUNCEMENTS_URL,
    NseCorporateActionSource,
    actions_url,
    announcements_url,
)
from dsc_datalake.sources.source import SourceError, TemporarySourceError


def test_corporate_action_urls_use_direct_origin_and_encode_symbol():
    today = date(2026, 11, 28)
    assert actions_url("ARE&M", today) == (
        "https://www.nseindia.in/api/corporates-corporateActions"
        "?index=equities&symbol=ARE%26M&from_date=01-01-1990&to_date=29-11-2027"
    )
    assert announcements_url("ARE&M", date(2021, 1, 2), today) == (
        "https://www.nseindia.in/api/corporate-announcements"
        "?index=equities&symbol=ARE%26M&from_date=02-01-2021&to_date=28-11-2026"
    )


# ----- Parsing real NSE subjects -----


@pytest.mark.parametrize(
    ("subject", "expected"),
    [
        ("Dividend - Rs 6 Per Share", [("cash_dividend", "supported", 6.0, "ordinary")]),
        (
            "Int Div-Rs.11/- Per Sh   Purpose Revised",
            [("cash_dividend", "supported", 11.0, "ordinary")],
        ),
        ("Agm/Div.Rs.31/- Per Share", [("cash_dividend", "supported", 31.0, "ordinary")]),
        (" Special Dividend - Rs 5 Per Share", [("cash_dividend", "supported", 5.0, "special")]),
        (
            "Annual General Meeting/Dividend - Rs 1.5 Per Share/Special Dividend - Re 1 Per Share",
            [
                ("cash_dividend", "supported", 1.5, "ordinary"),
                ("cash_dividend", "supported", 1.0, "special"),
            ],
        ),
        ("Agm/Dividend - 160%", [("cash_dividend", "unresolved", None, "ordinary")]),
        ("Bonus 1:1", [("bonus", "supported", None, None)]),
        (
            "Face Value Split (Sub-Division) - From Rs 10/- Per Share To Re 1/- Per Share",
            [("split", "supported", None, None)],
        ),
        (" Rights 1:15 @ Premium Rs 1247", [("rights", "unresolved", None, None)]),
        ("Right-Eq1:5 & 9ccps:10eq", [("rights", "unresolved", None, None)]),
        ("Demerger", [("demerger", "unresolved", None, None)]),
        ("Buy Back", [("buyback", "not_adjusted", None, None)]),
        ("Annual General Meeting", [("meeting", "not_adjusted", None, None)]),
        ("Something new", [("other", "unrecognized", None, None)]),
        # nse-subject-3: spellings found in the DSC-47 backfill's stored records.
        ("Fv Splt Frm Rs 10 To Re 1", [("split", "supported", None, None)]),  # JSWSTEEL 2017
        ("Interim Divdend - Rs 7.60 Per Share", [("cash_dividend", "supported", 7.6, "ordinary")]),
        (
            "Interim Dividned - Rs 135 Per Share",
            [("cash_dividend", "supported", 135.0, "ordinary")],
        ),
        (
            "Annual General Meeting/ Divdend - Re 0.50/- Per Share",  # KOTAKBANK: was a meeting
            [("cash_dividend", "supported", 0.5, "ordinary")],
        ),
        ("Annual General Meetin", [("meeting", "not_adjusted", None, None)]),  # HFCL 2017
        (
            "Scheme Of Arangement- Bonus - 1 Debenture For 1 Equity Share Held",  # BRITANNIA
            [("non_equity_bonus", "unresolved", None, None)],
        ),
        (
            "Scheme Of Arrangement - Bonus Ncrps 4:1",  # TVSMOTOR 2025
            [("non_equity_bonus", "unresolved", None, None), ("merger", "unresolved", None, None)],
        ),
        ("Bonus Preference Shares 21:1", [("non_equity_bonus", "unresolved", None, None)]),
        ("Division Of Shares", [("other", "unrecognized", None, None)]),
        ("Divestment Of Unit", [("other", "unrecognized", None, None)]),
    ],
)
def test_real_nse_subjects(subject, expected):
    got = [
        (c.entitlement_type, c.status, c.cash_amount, c.dividend_kind)
        for c in parse_subject(subject)
    ]
    assert got == expected


def test_split_and_bonus_share_terms():
    split = parse_subject(
        "Face Value Split (Sub-Division) - From Rs 5/- Per Share To Rs 2/- Per Share"
    )[0]
    assert (split.old_shares, split.new_shares) == (1.0, 2.5)
    bonus = parse_subject("Bonus 3:2")[0]
    assert (bonus.old_shares, bonus.new_shares, bonus.terms) == (
        2.0,
        5.0,
        "3 new share(s) for every 2 held",
    )


def test_abbreviated_splits_carry_share_terms():
    split = parse_subject("Fv Splt Frm Rs 10 To Rs 2")[0]  # ICIL, KARURVYSYA, SOLARINDS
    assert (split.old_shares, split.new_shares) == (1.0, 5.0)


def test_a_bonus_of_debentures_or_preference_shares_never_becomes_a_share_bonus():
    # A ratio next to "preference" must not halve past equity prices.
    for subject in ("Bonus 1:1 Preference Shares", "Bonus 1:1 Redeemable Debentures"):
        kinds = {c.entitlement_type for c in parse_subject(subject)}
        assert kinds == {"non_equity_bonus"}


def test_records_on_a_bond_trade_line_never_adjust_equity():
    # IDFCFIRSTB's bond series (H1 to HE) carry interest payments under the equity symbol.
    ledger = ledger_from(
        (
            DAY1,
            [
                record("Interest Payment", "20-Jan-2025", series="H9"),
                record("Bonus 1:1", "21-Jan-2025", series="N3"),
                record("Bonus 1:1", "22-Jan-2025"),
            ],
            (),
        )
    )
    rows = ledger.entitlements.set_index("series")
    assert rows.loc["H9", ["status", "status_reason"]].tolist() == [
        "not_adjusted",
        "not_equity_trade_line",
    ]
    assert rows.loc["N3", "status"] == "not_adjusted"
    assert rows.loc["EQ", "status"] == "supported"
    actions = ledger.actions.set_index("series")
    assert actions.loc["H9", "processing_status"] == "not_adjusted"


def test_announcement_dates_and_times():
    text = "fixed Monday, August 19, 2024 as the Record Date; from May 12, 2015 to May 15, 2015; is 28-Oct-2024"
    assert {date(2024, 8, 19), date(2015, 5, 12), date(2024, 10, 28)} <= mentioned_dates(text)
    exact, basis = nse_time("16-Oct-2024 20:04:09")
    assert (exact, basis) == (pd.Timestamp("2024-10-16 14:34:09", tz="UTC"), "exact")
    day_only, basis = nse_time("27-Apr-2005 00:00:00")
    assert (day_only, basis) == (
        pd.Timestamp("2005-04-27 18:30", tz="UTC"),
        "announcement_date_only",
    )
    assert nse_time("-") == (None, "unknown")


# ----- Ledger: identity of actions, revisions, cancellations -----

DIV = "Dividend - Rs 2 Per Share"
DAY1, DAY2, DAY3 = india(2025, 1, 6, 9), india(2025, 1, 7, 9), india(2025, 1, 8, 9)


def test_issuer_actions_and_security_entitlements_are_separate_tables():
    subject = "Annual General Meeting/Dividend - Rs 5 Per Share/Special Dividend - Rs 5 Per Share"
    ledger = ledger_from((DAY1, [record(subject, "20-Jan-2025")], ()))
    assert len(ledger.actions) == 1 and len(ledger.entitlements) == 2
    action = ledger.actions.iloc[0]
    assert action["issuer_id"] is None  # never derived from the company name
    assert action["issuer_name_reported"] == "Acme Limited"
    assert (
        action["served_instrument_id"] == SERVED[0]["instrument_id"]
    )  # today's listing, provenance only
    assert set(ledger.entitlements["identity_basis"]) == {"unverified"}
    assert ledger.entitlements["action_id"].unique().tolist() == [action["action_id"]]
    assert pd.isna(action["payment_date"]) and pd.isna(action["effective_date"])
    assert action["parser_version"] == "nse-subject-5"


def test_action_ids_are_stable_across_observations_and_machines():
    one = ledger_from((DAY1, [record(DIV, "20-Jan-2025")], ())).actions.iloc[0]["action_id"]
    two = ledger_from((DAY2, [record(DIV, "20-Jan-2025")], ())).actions.iloc[0]["action_id"]
    assert one == two == "act_" + one[4:]


def test_exact_duplicate_records_collapse_into_one_action():
    ledger = ledger_from((DAY1, [record(DIV, "20-Jan-2025")] * 2, ()))
    assert len(ledger.actions) == 1
    assert ledger.actions.iloc[0]["record_status"] == "active"


def test_same_key_records_served_together_stay_separate_ambiguous_assertions():
    records = [record(DIV, "20-Jan-2025"), record("Dividend - Rs 3 Per Share", "20-Jan-2025")]
    ledger = ledger_from((DAY1, records, ()))
    assert len(ledger.actions) == 2  # two assertions, never merged or netted
    assert ledger.actions["assertion_id"].nunique() == 2
    assert ledger.actions["action_id"].nunique() == 2
    assert set(ledger.actions["record_status"]) == {"ambiguous"}
    assert set(ledger.actions["processing_status"]) == {"unresolved"}
    assert set(ledger.entitlements["status_reason"]) == {"same_key_assertions"}
    assert set(ledger.actions["provider"]) == {"nse"}
    assert set(ledger.actions["verification_status"]) == {"unverified"}


def test_dividends_of_different_kinds_on_one_date_are_separate_active_actions():
    # DSC-73: e.g. LT's 2-Aug-2023 final (Rs 24) and special (Rs 6) dividends.
    records = [
        record("Final Dividend - Rs 24 Per Share", "20-Jan-2025"),
        record("Special Dividend - Rs 6 Per Share", "20-Jan-2025"),
    ]
    ledger = ledger_from((DAY1, records, ()), (DAY2, records, ()))
    assert len(ledger.actions) == 2
    assert set(ledger.actions["record_status"]) == {"active"}
    assert set(ledger.actions["processing_status"]) == {"supported"}
    assert sorted(ledger.entitlements["cash_amount"]) == [6.0, 24.0]
    assert set(ledger.entitlements["status"]) == {"supported"}
    assert ledger.actions["action_id"].nunique() == 2


@pytest.mark.parametrize(
    "records",
    [
        ["Interim Dividend - Rs 6 Per Share", "Interim Dividend Rs 6"],  # same kind twice
        ["Final Dividend - Rs 7 Per Share", "Dividend"],  # one names no kind or amount
        ["Final Dividend - Rs 7 Per Share", "Special Dividend - Rs 2/Final Dividend - Rs 7"],
    ],
    ids=["same_kind", "unnamed_kind", "overlapping_kinds"],
)
def test_same_day_dividends_that_could_be_one_dividend_stay_ambiguous(records):
    ledger = ledger_from((DAY1, [record(r, "20-Jan-2025") for r in records], ()))
    assert set(ledger.actions["record_status"]) == {"ambiguous"}
    assert "same_key_assertions" in set(ledger.entitlements["status_reason"])


def test_a_second_kind_served_later_does_not_make_the_first_dividend_ambiguous():
    final = record("Final Dividend - Rs 24 Per Share", "20-Jan-2025")
    special = record("Special Dividend - Rs 6 Per Share", "20-Jan-2025")
    before = ledger_from((DAY1, [final], ())).actions.iloc[0]["action_id"]
    after = ledger_from((DAY1, [final], ()), (DAY2, [final, special], ())).actions
    assert set(after["record_status"]) == {"active"}
    assert before in set(after["action_id"])


def test_a_correction_is_a_new_revision_and_known_at_labels_what_it_cant_prove():
    before = (DAY1, [record(DIV, "20-Jan-2025")], ())
    after = (DAY2, [record("Dividend - Rs 2.5 Per Share Purpose Revised", "20-Jan-2025")], ())
    latest = ledger_from(before, after)
    assert latest.actions.iloc[0]["revision"] == 2
    assert latest.actions.iloc[0]["link_basis"] == "same_key_replacement"
    assert latest.entitlements.iloc[0]["cash_amount"] == 2.5
    assert pd.isna(latest.actions.iloc[0]["source_available_at"])
    assert latest.actions.iloc[0]["source_availability_basis"] == "unknown"
    # Revision 1 was seen on NSE by DAY1; the correction's public time is unknown, and NSE
    # was not seen still serving revision 1 at the moment asked about.
    known = ledger_from(before, after, known_at=DAY1 + timedelta(hours=1))
    assert known.entitlements.iloc[0]["cash_amount"] == 2.0
    assert known.actions.iloc[0]["record_status"] == "active"
    assert known.actions.iloc[0]["known_at_status"] == "later_revision_time_unknown"
    served_after = (DAY1 + timedelta(hours=2), [record(DIV, "20-Jan-2025")], ())
    proven = ledger_from(before, served_after, after, known_at=DAY1 + timedelta(hours=1))
    assert proven.actions.iloc[0]["known_at_status"] == "known"
    history = ledger_from(before, after, include_history=True)
    assert history.actions["record_status"].tolist() == ["superseded", "active"]
    assert history.actions.iloc[0]["superseded_at"] == pd.Timestamp(DAY2).tz_convert(UTC)


def test_a_record_that_disappears_is_withdrawn_from_then_on():
    first = (DAY1, [record(DIV, "20-Jan-2025"), record("Bonus 1:1", "25-Jan-2025")], ())
    gone = (DAY2, [record("Bonus 1:1", "25-Jan-2025")], ())
    ledger = ledger_from(first, gone).actions.set_index("action_type")
    assert ledger.loc["cash_dividend", "record_status"] == "withdrawn"
    assert ledger.loc["cash_dividend", "withdrawn_at"] == pd.Timestamp(DAY2).tz_convert(UTC)
    assert ledger.loc["bonus", "record_status"] == "active"
    earlier = ledger_from(first, gone, known_at=DAY1 + timedelta(hours=1)).actions
    assert set(earlier["record_status"]) == {"active"}


def test_a_cancelled_subject_is_kept_with_a_cancelled_status():
    ledger = ledger_from(
        (DAY1, [record("Dividend - Rs 2 Per Share (Cancelled)", "20-Jan-2025")], ())
    )
    assert ledger.actions.iloc[0]["record_status"] == "cancelled"
    assert ledger.entitlements.iloc[0]["record_status"] == "cancelled"


def test_missing_dates_stay_null_and_unresolved():
    ledger = ledger_from((DAY1, [record(DIV, "-", rec="-")], ()))
    action = ledger.actions.iloc[0]
    assert pd.isna(action["ex_date"]) and pd.isna(action["record_date"])
    assert action["processing_status"] == "unresolved"
    assert ledger.entitlements.iloc[0]["status_reason"] == "missing_ex_date"


def test_a_missing_ex_date_with_a_record_date_is_kept_but_not_adjusted():
    ledger = ledger_from((DAY1, [record(DIV, "-", rec="20-Jan-2025")], ()))
    assert ledger.actions.iloc[0]["record_date"] == pd.Timestamp("2025-01-20")
    assert ledger.entitlements.iloc[0]["status"] == "unresolved"


# ----- Information availability is not the ex-date -----

RECORD_NOTICE = notice(
    "Acme Limited has informed the Exchange that Record date for the purpose of Dividend is 20-Jan-2025.",
    "06-Jan-2025 20:04:09",
)


def test_a_record_date_notice_gives_the_exchange_dissemination_time():
    ledger = ledger_from((DAY3, [record(DIV, "20-Jan-2025")], [RECORD_NOTICE]))
    action = ledger.actions.iloc[0]
    published = pd.Timestamp("2025-01-06 20:04:09", tz="Asia/Kolkata").tz_convert(UTC)
    assert action["announced_at"] == published
    assert action["timestamp_confidence"] == "exchange_dissemination"
    assert pd.isna(action["source_available_at"])
    assert action["ex_date"] == pd.Timestamp("2025-01-20")  # effectiveness is separate


def test_after_close_availability_maps_to_the_next_session_and_hides_earlier():
    ledger_kwargs = {"known_at": india(2025, 1, 6, 19)}  # before the 20:04 notice
    hidden = ledger_from(
        (DAY1 - timedelta(days=3), [], ()),
        (DAY3, [record(DIV, "20-Jan-2025")], [RECORD_NOTICE]),
        **ledger_kwargs,
    )
    assert hidden.actions.empty
    available = ledger_from((DAY3, [record(DIV, "20-Jan-2025")], [RECORD_NOTICE])).actions.iloc[0][
        "announced_at"
    ]
    calendar = pd.DataFrame(
        {
            "segment": "CM",
            "session_date": pd.to_datetime(["2025-01-06", "2025-01-07"]),
            "trading_status": "open",
            "session_type": "regular",
            "open_utc": pd.to_datetime(["2025-01-06 03:45", "2025-01-07 03:45"], utc=True),
            "close_utc": pd.to_datetime(["2025-01-06 10:00", "2025-01-07 10:00"], utc=True),
            "status_evidence": "test",
        }
    )
    assert next_session(calendar, available).session_date == date(2025, 1, 7)


def test_date_only_notices_count_from_the_next_india_day():
    old = notice(
        "has fixed Record Date as January 20, 2017 for the purpose of dividend",
        "06-Jan-2017 00:00:00",
        disseminated=False,
    )
    ledger = ledger_from((DAY1, [record(DIV, "20-Jan-2017")], [old]))
    action = ledger.actions.iloc[0]
    expected = pd.Timestamp("2017-01-07", tz="Asia/Kolkata").tz_convert(UTC)
    assert action["announced_at"] == expected
    assert pd.isna(action["source_available_at"])
    assert action["timestamp_confidence"] == "announcement_date_only"


def test_without_a_notice_the_public_time_is_unknown_not_the_download_time():
    action = ledger_from((DAY1, [record(DIV, "20-Jan-2017")], ())).actions.iloc[0]
    assert pd.isna(action["announced_at"])
    assert pd.isna(action["source_available_at"])
    assert action["source_availability_basis"] == "unknown"
    assert action["first_seen_at"] == pd.Timestamp(DAY1).tz_convert(UTC)  # a lake time
    before = ledger_from(
        (DAY1, [record(DIV, "20-Jan-2017")], ()), known_at="2017-01-30T00:00:00+05:30"
    )
    # Not hidden (it may well have been public in 2017) and not trusted: labelled.
    assert before.actions.iloc[0]["known_at_status"] == "source_availability_unknown"
    assert before.entitlements.iloc[0]["known_at_status"] == "source_availability_unknown"
    after = ledger_from((DAY1, [record(DIV, "20-Jan-2017")], ()), known_at=DAY1)
    assert after.actions.iloc[0]["known_at_status"] == "known"  # seen on NSE by then


def test_a_revised_subject_does_not_borrow_the_original_notice_time():
    revised = record("Dividend - Rs 2 Per Share Purpose Revised", "20-Jan-2025")
    action = ledger_from((DAY3, [revised], [RECORD_NOTICE])).actions.iloc[0]
    assert action["announced_at"] is not None
    assert action["source_availability_basis"] == "unknown"


def test_duplicate_notices_use_the_earliest():
    later = {
        **RECORD_NOTICE,
        "seq_id": "2",
        "an_dt": "06-Jan-2025 20:10:00",
        "exchdisstime": "06-Jan-2025 20:10:00",
    }
    action = ledger_from((DAY3, [record(DIV, "20-Jan-2025")], [later, RECORD_NOTICE])).actions.iloc[
        0
    ]
    assert action["announcement_seq_id"] == "1"


def test_a_notice_for_another_purpose_on_a_shared_date_is_not_matched():
    bonus_notice = notice(
        "Record date for the purpose of Bonus is 20-Jan-2025.", "06-Jan-2025 20:04:09"
    )
    records = [record(DIV, "20-Jan-2025"), record("Bonus 1:1", "20-Jan-2025")]
    actions = ledger_from((DAY3, records, [bonus_notice])).actions.set_index("action_type")
    assert pd.notna(actions.loc["bonus", "announced_at"])
    assert pd.isna(actions.loc["cash_dividend", "announced_at"])


# ----- Sources -----


@pytest.fixture
def http():
    return FakeHttp()


@pytest.fixture
def listing():
    return {"ACME": SERVED, "NEWNAME": SERVED}


@pytest.fixture
def calendar():
    return {}


@pytest.fixture
def ca_lake(make_lake, clock, http, listing, calendar):
    actions = NseCorporateActionSource(
        listing=lambda ticker: listing.get(ticker, []), clock=clock, http=http
    )
    files = NseBhavcopySource(
        calendar=lambda day: calendar.get(day, ("open", None)), clock=clock, http=http
    )
    lake = make_lake()
    lake.add_dataset(corporate_action_observations, actions)
    lake.add_dataset(corporate_action_notices, actions)
    lake.add_dataset(corporate_action_observation_log, actions)
    lake.add_dataset(nse_cm_bhavcopy, files)
    return lake


def serve(http, records, notices=(), symbol="ACME"):
    http.payloads[f"{ACTIONS_URL}?index=equities&symbol={symbol}&"] = json.dumps(records).encode()
    http.payloads[f"{ANNOUNCEMENTS_URL}?index=equities&symbol={symbol}&"] = json.dumps(
        list(notices)
    ).encode()


def test_one_observation_per_day_is_reused_across_requests_and_restarts(
    ca_lake, http, make_lake, clock, listing, calendar
):
    serve(http, [record(DIV, "08-Jan-2025")], [RECORD_NOTICE])
    first = ca_lake.get_corporate_action_ledger("ACME")
    assert http.count(ACTIONS_URL) == 1 and http.count(ANNOUNCEMENTS_URL) == 1
    ca_lake.get_corporate_action_ledger("NSE:ACME", "2025-01-01", "2025-12-31")
    restarted = make_lake()
    source = NseCorporateActionSource(listing=lambda t: listing.get(t, []), clock=clock, http=http)
    restarted.add_dataset(corporate_action_observations, source)
    restarted.add_dataset(corporate_action_notices, source)
    restarted.add_dataset(corporate_action_observation_log, source)
    again = restarted.get_corporate_action_ledger("ACME")
    assert http.count(ACTIONS_URL) == 1
    pd.testing.assert_frame_equal(first.actions, again.actions)


def test_a_new_day_re_observes_only_when_the_window_reaches_the_last_observation(
    ca_lake, http, clock
):
    serve(http, [record(DIV, "08-Jan-2025")])
    ca_lake.get_corporate_action_ledger("ACME")
    clock.advance(days=1)
    ca_lake.get_corporate_action_ledger("ACME", "2024-01-01", "2024-12-31")  # old window: stored
    assert http.count(ACTIONS_URL) == 1
    ca_lake.get_corporate_action_ledger("ACME", "2025-01-01", "2025-01-31")  # reaches the last day
    assert http.count(ACTIONS_URL) == 2
    ca_lake.get_corporate_action_ledger("ACME", "2025-01-01", "2025-01-31", cache="refresh")
    assert http.count(ACTIONS_URL) == 3


def test_offline_and_failed_reads_publish_nothing(ca_lake, http):
    with pytest.raises(CacheMissError):
        ca_lake.get_corporate_action_ledger("ACME", cache="offline")
    http.payloads[ACTIONS_URL] = TemporarySourceError("NSE down")
    with pytest.raises(FetchFailedError):
        ca_lake.get_corporate_action_ledger("ACME")
    assert ca_lake.summary(corporate_action_observations.name).empty
    serve(http, [record(DIV, "08-Jan-2025")])
    http.payloads[f"{ANNOUNCEMENTS_URL}?index=equities&symbol=ACME&"] = SourceError("HTTP 403")
    with pytest.raises(FetchFailedError, match="403"):
        ca_lake.get_corporate_action_ledger("ACME")
    assert ca_lake.summary(corporate_action_observations.name).empty


def test_an_empty_answer_is_coverage_only_for_a_current_listing(ca_lake, http):
    serve(http, [], symbol="OLDNAME")
    with pytest.raises(FetchFailedError, match="not in today's NSE equity list"):
        ca_lake.get_corporate_action_ledger("OLDNAME")
    assert ca_lake.summary(corporate_action_observations.name).empty
    serve(http, [], symbol="NEWNAME")
    assert ca_lake.get_corporate_action_ledger("NEWNAME").actions.empty
    assert len(ca_lake.summary(corporate_action_observations.name)) == 1


def test_a_renamed_stock_keeps_its_history_under_the_new_symbol_without_identity_claims(
    ca_lake, http
):
    old = record(DIV, "08-Jan-2020", symbol="NEWNAME") | {"comp": "Old Name Limited"}
    serve(http, [old], symbol="NEWNAME")
    ledger = ca_lake.get_corporate_action_ledger("NEWNAME")
    action = ledger.actions.iloc[0]
    assert action["issuer_name_reported"] == "Old Name Limited"
    assert ledger.entitlements.iloc[0]["instrument_id"] is None  # not today's ID for 2020


def test_records_for_another_symbol_are_rejected(ca_lake, http):
    serve(http, [record(DIV, "08-Jan-2025", symbol="OTHER")])
    with pytest.raises(FetchFailedError, match="other than ACME"):
        ca_lake.get_corporate_action_ledger("ACME")


def test_bse_symbols_are_refused_before_any_fetch(ca_lake, http):
    with pytest.raises(ValueError, match="NSE-only"):
        ca_lake.get_corporate_action_ledger("BSE:ACME")
    assert http.calls == []


def test_snapshots_and_as_of_read_the_ledger_that_was_stored(ca_lake, http, clock):
    serve(http, [record(DIV, "08-Jan-2025")])
    ca_lake.get_corporate_action_ledger("ACME")
    pin = ca_lake.snapshot(corporate_action_observations.name, keys="ACME")
    recorded = ca_lake.history(corporate_action_observations.name, keys="ACME").iloc[0][
        "published_at"
    ]
    clock.advance(days=1)
    serve(http, [record("Dividend - Rs 2.5 Per Share Purpose Revised", "08-Jan-2025")])
    assert ca_lake.get_corporate_action_ledger("ACME").entitlements.iloc[0]["cash_amount"] == 2.5
    pinned = ca_lake.get_corporate_action_ledger("ACME", snapshot_id=pin)
    as_of = ca_lake.get_corporate_action_ledger("ACME", as_of=recorded)
    assert (
        pinned.entitlements.iloc[0]["cash_amount"]
        == as_of.entitlements.iloc[0]["cash_amount"]
        == 2.0
    )
    calls = len(http.calls)
    with pytest.raises(ValueError):
        ca_lake.get_corporate_action_ledger("ACME", snapshot_id=pin, cache="refresh")
    assert len(http.calls) == calls


def test_pruning_leaves_two_revisions_while_event_facts_stay(ca_lake, http, clock):
    serve(http, [record(DIV, "08-Jan-2025")])
    ca_lake.get_corporate_action_ledger("ACME")
    pin = ca_lake.snapshot(corporate_action_observations.name, keys="ACME")
    for amount in ("2.5", "3"):
        clock.advance(days=1)
        serve(http, [record(f"Dividend - Rs {amount} Per Share Purpose Revised", "08-Jan-2025")])
        ca_lake.get_corporate_action_ledger("ACME")
    assert len(ca_lake.history(corporate_action_observations.name, keys="ACME")) == 3
    ca_lake.prune(corporate_action_observations.name, keys="ACME")
    assert len(ca_lake.history(corporate_action_observations.name, keys="ACME")) == 2
    with pytest.raises(HistoryUnavailableError):
        ca_lake.get_corporate_action_ledger("ACME", snapshot_id=pin)
    history = ca_lake.get_corporate_action_ledger("ACME", include_history=True)
    assert history.entitlements["cash_amount"].tolist() == [2.0, 2.5, 3.0]  # facts kept
    assert history.actions["revision"].tolist() == [1, 2, 3]


# ----- Bhavcopy reference prices -----


def test_bhavcopy_urls_follow_the_nse_format_change():
    assert bhavcopy_url(date(2024, 7, 5)) == (
        "https://nsearchives.nseindia.com/content/historical/EQUITIES/2024/JUL/cm05JUL2024bhav.csv.zip",
        "legacy",
    )
    assert bhavcopy_url(date(2024, 7, 8))[1] == "udiff"


@pytest.mark.parametrize(("maker", "file_format"), [(legacy_zip, "legacy"), (udiff_zip, "udiff")])
def test_both_bhavcopy_formats_parse_to_raw_prices(maker, file_format):
    raw = maker("2024-10-28", [("ACME", 1334.35, 2655.7, ISIN)])
    frame = parse_bhavcopy(raw, day=date(2024, 10, 28), file_format=file_format, url="u")
    row = frame.iloc[0]
    assert (row["symbol"], row["close"], row["prev_close"], row["isin"]) == (
        "ACME",
        1334.35,
        2655.7,
        ISIN,
    )
    with pytest.raises(SourceError, match="other dates"):
        parse_bhavcopy(raw, day=date(2024, 10, 29), file_format=file_format, url="u")


def test_a_missing_file_is_no_session_only_on_a_closed_day(ca_lake, http, calendar):
    calendar[date(2025, 1, 4)] = ("closed", None)
    assert ca_lake.get_bhavcopy("2025-01-04").empty
    for day, status in ((date(2025, 1, 3), "open"), (date(2018, 1, 6), "unknown")):
        calendar[day] = (status, None)
        with pytest.raises(FetchFailedError, match="not closed"):
            ca_lake.get_bhavcopy(day)
    assert set(ca_lake.summary(nse_cm_bhavcopy.name)["key"]) == {"2025-01-04"}


def test_todays_bhavcopy_waits_for_the_session_and_publication(ca_lake, http, clock, calendar):
    clock.set_india_time(2025, 1, 10, 17)
    with pytest.raises(FetchFailedError, match="not final"):
        ca_lake.get_bhavcopy("2025-01-10")
    close = datetime(2025, 1, 10, 13, 30, tzinfo=UTC)  # a 19:00 India close
    calendar[date(2025, 1, 10)] = ("open", close)
    clock.set_india_time(2025, 1, 10, 21)
    with pytest.raises(FetchFailedError, match="not final"):
        ca_lake.get_bhavcopy("2025-01-10")
    assert http.calls == []


def test_known_at_factors_use_the_retained_reference_revision(ca_lake, http, clock):
    day = "2025-01-08"
    url, _ = bhavcopy_url(date.fromisoformat(day))
    serve(http, [record(DIV, "08-Jan-2025")])
    ca_lake.get_corporate_action_ledger("ACME")
    before_reference = clock()
    clock.advance(seconds=1)
    http.payloads[url] = udiff_zip(day, [("ACME", 98.5, 100.0, ISIN)])
    ca_lake.get_bhavcopy(day)
    first_cutoff = clock()
    first = ca_lake.get_adjustment_factors("ACME", known_at=first_cutoff)
    assert first["price_factor"].item() == pytest.approx(0.98)

    clock.advance(seconds=1)
    http.payloads[url] = udiff_zip(day, [("ACME", 198.5, 200.0, ISIN)])
    ca_lake.get_bhavcopy(day, cache="refresh")
    later_cutoff = clock()
    calls = list(http.calls)
    replay = ca_lake.get_adjustment_factors("ACME", known_at=first_cutoff)
    pd.testing.assert_frame_equal(first, replay)
    assert replay.attrs["reference_availability_basis"] == "lake_commit"
    assert replay["reference_available_at"].item() == pd.Timestamp(first_cutoff)
    assert replay["factor_available_at"].item() == pd.Timestamp(first_cutoff)
    with pytest.raises(HistoryUnavailableError, match=day):
        ca_lake.get_adjustment_factors("ACME", known_at=before_reference)
    unresolved = ca_lake.get_adjustment_factors("ACME", known_at=before_reference, on_error="skip")
    assert unresolved["status"].item() == "unresolved"
    assert pd.isna(unresolved["price_factor"].item())
    latest = ca_lake.get_adjustment_factors("ACME", known_at=later_cutoff)
    assert latest["price_factor"].item() == pytest.approx(0.99)
    assert latest["reference_available_at"].item() == pd.Timestamp(later_cutoff)
    earlier = ca_lake.get_adjustment_factors("ACME", known_at=later_cutoff, as_of=first_cutoff)
    pd.testing.assert_frame_equal(first, earlier)
    with pytest.raises(ValueError, match="as_of cannot be later than known_at"):
        ca_lake.get_adjustment_factors("ACME", known_at=first_cutoff, as_of=later_cutoff)
    assert http.calls == calls


@pytest.mark.parametrize(
    ("old_symbols", "reference_failure"),
    [
        ([], "reference_identity_mismatch"),
        (["OLDNAME"], None),
        (["OLDNAME", "OTHEROLD"], "reference_ambiguous_identity"),
    ],
    ids=["reused_ticker", "renamed_issuer", "ambiguous_issuer"],
)
def test_observed_dividend_reference_follows_reported_isin(
    ca_lake, http, clock, old_symbols, reference_failure
):
    day = "2025-01-08"
    serve(http, [record(DIV, "08-Jan-2025")])
    ca_lake.get_corporate_action_ledger("ACME")
    rows = [("ACME", 198.5, 200.0, BETA)]
    rows.extend((symbol, 98.5, 100.0, ISIN) for symbol in old_symbols)
    http.payloads[bhavcopy_url(date.fromisoformat(day))[0]] = udiff_zip(day, rows)
    ca_lake.get_bhavcopy(day)
    factor = ca_lake.get_adjustment_factors("ACME", known_at=clock()).iloc[0]
    if reference_failure is None:
        assert factor["price_factor"] == pytest.approx(0.98)
        assert factor["isin"] == ISIN
    else:
        assert factor["status"] == "unresolved"
        assert factor["status_reason"] == reference_failure
        assert pd.isna(factor["price_factor"])


@pytest.mark.parametrize(("price", "reason"), [("", "missing"), ("0", "invalid")])
def test_observed_dividend_requires_a_finite_positive_reference(
    ca_lake, http, clock, price, reason
):
    day = "2025-01-08"
    serve(http, [record(DIV, "08-Jan-2025")])
    ca_lake.get_corporate_action_ledger("ACME")
    http.payloads[bhavcopy_url(date.fromisoformat(day))[0]] = udiff_zip(
        day, [("ACME", 98.5, price, ISIN)]
    )
    ca_lake.get_bhavcopy(day)
    factor = ca_lake.get_adjustment_factors("ACME", known_at=clock()).iloc[0]
    assert factor["status"] == "unresolved"
    assert factor["status_reason"] == f"reference_price_{reason}"
    assert pd.isna(factor["price_factor"])


def test_matching_invalid_isin_cannot_prove_dividend_reference_identity(ca_lake, http, clock):
    day = "2025-01-08"
    invalid = "INVALID-ISIN"
    serve(http, [record(DIV, "08-Jan-2025", isin=invalid)])
    ca_lake.get_corporate_action_ledger("ACME")
    http.payloads[bhavcopy_url(date.fromisoformat(day))[0]] = udiff_zip(
        day, [("ACME", 98.5, 100.0, invalid)]
    )
    ca_lake.get_bhavcopy(day)
    factor = ca_lake.get_adjustment_factors("ACME", known_at=clock()).iloc[0]
    assert factor["status"] == "unresolved"
    assert factor["status_reason"] == "reference_invalid_reported_isin"
    assert pd.isna(factor["price_factor"])


def test_observed_dividend_availability_waits_for_action_commit(ca_lake, http, clock, monkeypatch):
    day = "2025-01-08"
    http.payloads[bhavcopy_url(date.fromisoformat(day))[0]] = udiff_zip(
        day, [("ACME", 98.5, 100.0, ISIN)]
    )
    ca_lake.get_bhavcopy(day)
    observed = clock()
    committed = observed + timedelta(seconds=10)
    monkeypatch.setattr(ca_lake._cache.revisions, "clock", lambda: committed)
    serve(http, [record(DIV, "08-Jan-2025")])
    action = ca_lake.get_corporate_action_ledger("ACME").actions.iloc[0]
    assert action["first_seen_at"] == observed
    with pytest.raises(HistoryUnavailableError):
        ca_lake.get_adjustment_factors("ACME", known_at=observed)
    factor = ca_lake.get_adjustment_factors("ACME", known_at=committed).iloc[0]
    assert factor["price_factor"] == pytest.approx(0.98)
    assert factor["reference_available_at"] == observed
    assert factor["factor_available_at"] == committed


def test_ledger_factors_end_to_end_with_one_reused_file_per_ex_date(ca_lake, http):
    serve(http, [record(DIV, "08-Jan-2025"), record("Rights 1:4 @ Premium Rs 40/-", "06-Jan-2025")])
    http.payloads[bhavcopy_url(date(2025, 1, 8))[0]] = udiff_zip(
        "2025-01-08", [("ACME", 98.5, 100.0, ISIN)]
    )
    http.payloads[bhavcopy_url(date(2025, 1, 6))[0]] = udiff_zip(
        "2025-01-06", [("ACME", 91.0, 100.0, ISIN)]
    )
    factors = ca_lake.get_adjustment_factors("ACME", "2025-01-01", "2025-01-31")
    by_type = factors.set_index("entitlement_type")
    assert by_type.loc["cash_dividend", "price_factor"] == pytest.approx(0.98)
    assert by_type.loc["cash_dividend", "identity_basis"] == "nse_bhavcopy_isin_on_ex_date"
    assert by_type.loc["rights", "status"] == "unresolved"
    ca_lake.get_adjustment_factors("ACME", "2025-01-01", "2025-01-31")
    assert http.count("https://nsearchives") == 2  # one per ex-date session, then reused
    raw = pd.DataFrame(
        {
            "symbol": "NSE:ACME",
            "date": pd.to_datetime(["2025-01-03", "2025-01-07", "2025-01-08"]),
            "close": [100.0, 100.0, 98.5],
        }
    )
    with pytest.raises(UnresolvedAdjustmentError, match="rights"):
        ca_lake.get_adjusted_prices(
            "ACME", "2025-01-01", "2025-01-08", prices=raw, price_basis="raw"
        )
    flagged = ca_lake.get_adjusted_prices(
        "ACME",
        "2025-01-01",
        "2025-01-08",
        prices=raw,
        price_basis="raw",
        on_unresolved="flag",
        on_unverified_coverage="flag",
    )
    assert set(flagged["action_coverage"]) == {"exchange_ledger_only", "unverified"}
    assert flagged["adj_close"].tolist() == pytest.approx([98.0, 98.0, 98.5])
    assert flagged["continuity_break"].tolist() == [False, True, False]
    with pytest.raises(ValueError, match="price_basis"):
        ca_lake.get_adjusted_prices("ACME", "2025-01-01", "2025-01-08", prices=raw)


# ----- Regressions -----


def test_reviewed_facts_reach_the_lake_ledger_even_when_nse_serves_nothing(
    make_lake, clock, http, listing
):
    from evidence_fixtures import evidence, fact

    old = fact(
        "acme_2001_div",
        "action",
        {
            "provider": "issuer",
            "symbol": "ACME",
            "series": "EQ",
            "family": "cash_dividend",
            "ex_date": "2001-08-01",
            "cash_amount": 4.0,
        },
    )
    source = NseCorporateActionSource(listing=lambda t: listing.get(t, []), clock=clock, http=http)
    lake = make_lake(equity_evidence=evidence(old))
    for dataset in (
        corporate_action_observations,
        corporate_action_notices,
        corporate_action_observation_log,
    ):
        lake.add_dataset(dataset, source)
    serve(http, [])
    ledger = lake.get_corporate_action_ledger("ACME")
    assert ledger.actions["assertion_id"].tolist() == ["acme_2001_div"]
    assert ledger.evidence_digest == lake.equity_evidence.digest
    assert lake.get_corporate_action_ledger("ACME", "2002-01-01").actions.empty


def test_an_empty_re_observation_withdraws_every_stored_action(ca_lake, http, clock):
    serve(http, [record(DIV, "08-Jan-2025"), record("Bonus 1:1", "25-Jan-2025")])
    ca_lake.get_corporate_action_ledger("ACME")
    clock.advance(days=1)
    serve(http, [])  # ACME is still listed today, so NSE's [] is a valid answer
    ledger = ca_lake.get_corporate_action_ledger("ACME")
    assert set(ledger.actions["record_status"]) == {"withdrawn"}
    assert set(ledger.entitlements["record_status"]) == {"withdrawn"}
    observed = pd.Timestamp(clock()).tz_convert(UTC)
    assert set(ledger.actions["withdrawn_at"]) == {observed}
    before = ca_lake.get_corporate_action_ledger("ACME", known_at=observed - timedelta(seconds=1))
    assert set(before.actions["record_status"]) == {"active"}


def test_a_withdrawal_after_the_ex_date_is_unresolved_not_silently_dropped(ca_lake, http, clock):
    serve(http, [record("Bonus 1:1", "08-Jan-2025")])
    ca_lake.get_corporate_action_ledger("ACME")
    clock.advance(days=1)
    serve(http, [])
    factors = ca_lake.get_adjustment_factors("ACME", convention="split_adjusted")
    row = factors.iloc[0]
    assert (row["status"], row["status_reason"], row["in_convention"]) == (
        "unresolved",
        "withdrawn_after_ex_date",
        True,
    )


def test_same_day_refresh_preserves_corrections_and_withdrawals(ca_lake, http, clock):
    first = clock()
    serve(http, [record(DIV, "08-Jan-2025")])
    ca_lake.get_corporate_action_ledger("ACME")
    clock.advance(hours=1)
    serve(http, [record("Dividend - Rs 3 Per Share", "08-Jan-2025")])
    ca_lake.get_corporate_action_ledger("ACME", cache="refresh")
    clock.advance(hours=1)
    withdrawn = clock()
    serve(http, [])
    ca_lake.get_corporate_action_ledger("ACME", cache="refresh")
    clock.advance(hours=1)
    serve(http, [record("Dividend - Rs 4 Per Share", "08-Jan-2025")])
    ca_lake.get_corporate_action_ledger("ACME", cache="refresh")

    history = ca_lake.get_corporate_action_ledger("ACME", cache="offline", include_history=True)
    assert history.entitlements["cash_amount"].tolist() == [2.0, 3.0, 4.0]
    assert history.actions["record_status"].tolist() == ["superseded", "withdrawn", "active"]
    assert history.actions["revision"].tolist() == [1, 2, 3]
    known = ca_lake.get_corporate_action_ledger("ACME", known_at=first, cache="offline")
    assert known.entitlements["cash_amount"].item() == 2.0
    assert known.actions["record_status"].item() == "active"
    gap = ca_lake.get_corporate_action_ledger("ACME", known_at=withdrawn, cache="offline")
    assert gap.actions["record_status"].item() == "withdrawn"
    assert gap.actions["withdrawn_at"].item() == pd.Timestamp(withdrawn)
    original = ca_lake.get_corporate_action_ledger("ACME", as_of=first)
    assert original.entitlements["cash_amount"].item() == 2.0
    ca_lake.prune(corporate_action_observations.name, keys="ACME")
    with pytest.raises(HistoryUnavailableError):
        ca_lake.get_corporate_action_ledger("ACME", as_of=first)


def test_conflicting_refresh_at_the_same_observation_time_fails_atomically(ca_lake, http):
    serve(http, [record(DIV, "08-Jan-2025")])
    ca_lake.get_corporate_action_ledger("ACME")
    ca_lake.get_corporate_action_ledger("ACME", cache="refresh")  # same bytes at the same time
    serve(http, [])  # the second answer cannot be ordered at this exact timestamp
    with pytest.raises(FetchFailedError, match="appear more than once"):
        ca_lake.get_corporate_action_ledger("ACME", cache="refresh")
    kept = ca_lake.get_corporate_action_ledger("ACME", cache="offline", include_history=True)
    assert kept.actions["record_status"].item() == "active"
    assert kept.entitlements["cash_amount"].item() == 2.0


@pytest.mark.parametrize("category", ["Record Date", "Investor Meeting"])
def test_same_timestamp_notice_payload_must_match(ca_lake, http, clock, category):
    action = record(DIV, "08-Jan-2025")
    first = notice("Original text", "07-Jan-2025 20:00:00", category=category)
    serve(http, [action], [first])
    ca_lake.get_corporate_action_ledger("ACME")
    ca_lake.get_corporate_action_ledger("ACME", cache="refresh")
    history = ca_lake.history("corporate_action_observation_log", "ACME")
    args = ("corporate_action_notices", "ACME", clock().date(), clock().date())
    old_notices = ca_lake.get(*args, cache="offline")
    assert len(old_notices) == int(category == "Record Date")
    serve(http, [action], [first | {"attchmntText": "Conflicting text"}])
    with pytest.raises(FetchFailedError, match="appear more than once"):
        ca_lake.get_corporate_action_ledger("ACME", cache="refresh")
    pd.testing.assert_frame_equal(
        history, ca_lake.history("corporate_action_observation_log", "ACME")
    )
    pd.testing.assert_frame_equal(old_notices, ca_lake.get(*args, cache="offline"))


def test_record_date_notice_does_not_publish_the_observed_bonus_ratio(ca_lake, http):
    published = notice(
        "Record date for the purpose of Bonus is 20-Jan-2025.", "06-Jan-2025 20:04:09"
    )
    serve(http, [record("Bonus 5:1", "20-Jan-2025")], [published])
    cutoff = india(2025, 1, 7, 10)
    ledger = ca_lake.get_corporate_action_ledger("ACME", known_at=cutoff)
    assert ledger.actions["announced_at"].item() < cutoff
    assert ledger.entitlements["known_at_status"].item() == "source_availability_unknown"
    factors = ca_lake.get_adjustment_factors(
        "ACME", convention="split_adjusted", known_at=cutoff, replay="assume_original"
    )
    assert factors["status"].item() == "unresolved"


@pytest.mark.parametrize("dated", [True, False])
def test_reviewed_price_factors_wait_for_the_terms_publication(ca_lake, http, clock, dated):
    serve(http, [record("Demerger", "20-Jan-2025")])
    ca_lake.get_corporate_action_ledger("ACME")
    cutoff = clock()
    publication = pd.Timestamp(cutoff + timedelta(days=1))
    doc = (EvidenceRef("NSE circular", "https://example.test/notice.pdf", "a" * 64),)
    terms = PriceAdjustmentTerms(
        "NSE:ACME",
        date(2025, 1, 20),
        "demerger",
        "exchange_price_discovery",
        doc,
        doc,
        price_factor=0.8,
        source_available_at=publication if dated else None,
    )

    def read(known_at):
        return ca_lake.get_adjustment_factors(
            "ACME", known_at=known_at, reviewed_terms=[terms]
        ).iloc[0]

    early = read(cutoff)
    assert early.status == "unresolved" and early.in_convention and pd.isna(early.price_factor)
    if dated:
        assert read(publication).price_factor == pytest.approx(0.8)


def test_later_co_presence_does_not_make_the_only_observed_action_ambiguous():
    first = (DAY1, [record(DIV, "20-Jan-2025")], ())
    later = (DAY2, [record(DIV, "20-Jan-2025"), record("Dividend Rs 5", "20-Jan-2025")], ())
    before = ledger_from(first, known_at=DAY1).actions.iloc[0]
    after = ledger_from(first, later, known_at=DAY1).actions
    first_action = after.loc[after["original_description"] == DIV].iloc[0]
    assert (first_action["record_status"], first_action["action_id"]) == (
        "active",
        before["action_id"],
    )
    assert set(ledger_from(first, later).actions["record_status"]) == {"ambiguous"}


def test_a_cached_empty_history_is_served_offline_and_not_refetched(ca_lake, http):
    serve(http, [], symbol="NEWNAME")
    assert ca_lake.get_corporate_action_ledger("NEWNAME").actions.empty
    assert ca_lake.get_corporate_action_ledger("NEWNAME", cache="offline").actions.empty
    assert ca_lake.get_corporate_action_ledger("NEWNAME").actions.empty
    assert http.count(ACTIONS_URL) == 1
    with pytest.raises(CacheMissError):
        ca_lake.get_corporate_action_ledger("ACME", cache="offline")


@pytest.mark.parametrize(
    "blocking",
    [
        record("Rights 1:4 @ Premium Rs 40/-", "10-Jan-2025"),
        record("Bonus", "10-Jan-2025"),  # bonus without a ratio
        record("Scheme of Amalgamation", "10-Jan-2025"),
        record("Something new", "10-Jan-2025"),
    ],
)
def test_holdings_stop_after_an_event_that_may_change_the_share_count(blocking):
    from dsc_datalake import holding_entitlements

    records = [
        record(DIV, "08-Jan-2025"),
        blocking,
        record("Dividend - Rs 3 Per Share", "20-Jan-2025"),
    ]
    ledger = ledger_from((DAY3, records, ()))
    held = holding_entitlements(ledger.entitlements, {"NSE:ACME": 10})
    first, event, later = held.iloc[0], held.iloc[1], held.iloc[-1]
    assert (first["cash_amount"], first["status"]) == (20.0, "supported")
    assert event["status"] in ("unresolved", "unrecognized")
    assert pd.isna(event["shares_after"])
    assert later["status"] == "unresolved"
    assert later["status_reason"] == "share_count_unknown_after_2025-01-10"
    assert pd.isna(later["shares_before"]) and pd.isna(later["cash_amount"])


def test_holdings_stop_after_an_ambiguous_share_event():
    from dsc_datalake import holding_entitlements

    records = [
        record("Bonus 1:1", "10-Jan-2025"),
        record("Bonus 1:2", "10-Jan-2025"),
        record("Dividend - Rs 3 Per Share", "20-Jan-2025"),
    ]
    held = holding_entitlements(ledger_from((DAY3, records, ())).entitlements, {"NSE:ACME": 10})
    later = held[held["entitlement_type"] == "cash_dividend"].iloc[0]
    assert later["status"] == "unresolved" and pd.isna(later["cash_amount"])


def test_the_early_history_reproduction_now_refuses_unverified_coverage(ca_lake, http, monkeypatch):
    """DSC-44 acceptance 2: get_adjusted_prices("RELIANCE", "1996-01-01", "2004-12-31") used
    to return every Yahoo row labelled total_return with nothing marking the missing actions."""
    from dsc_datalake import ActionCoverageError
    from dsc_datalake.datasets import stock_corporate_actions, stock_daily_prices
    from dsc_datalake.sources.yahoo_finance import YahooFinanceSource

    days = pd.DatetimeIndex(["1996-01-01", "1996-01-02", "1996-01-03"], name="Date")
    history = pd.DataFrame(
        {
            "Open": 10.0,
            "High": 10.0,
            "Low": 10.0,
            "Close": 10.0,
            "Adj Close": 10.0,
            "Volume": 1000,
            "Dividends": 0.0,
            "Stock Splits": 0.0,
        },
        index=days.tz_localize("Asia/Kolkata"),
    )
    yahoo = YahooFinanceSource(seconds_between_calls=0)
    monkeypatch.setattr(yahoo, "_download", lambda *args: history)
    ca_lake.add_dataset(stock_daily_prices, yahoo)
    ca_lake.add_dataset(stock_corporate_actions, yahoo)
    http.payloads[f"{ACTIONS_URL}?index=equities&symbol=ACME&"] = b"[]"
    http.payloads[f"{ANNOUNCEMENTS_URL}?index=equities&symbol=ACME&"] = b"[]"
    with pytest.raises(ActionCoverageError, match="exchange_ledger_only"):
        ca_lake.get_adjusted_prices(
            "ACME", "1996-01-01", "1996-01-03", on_unverified_coverage="raise"
        )
    flagged = ca_lake.get_adjusted_prices(
        "ACME", "1996-01-01", "1996-01-03", on_unverified_coverage="flag"
    )
    assert len(flagged) == 3
    assert set(flagged["action_coverage"]) == {"exchange_ledger_only"}
    assert set(flagged["coverage_reason"]) == {"no_action_coverage"}
