"""Reviewed manifest facts acting on the assertion-first corporate-action ledger."""

from datetime import timedelta

import pandas as pd
import pytest
from corporate_action_fixtures import india, ledger_from, record
from evidence_fixtures import document, evidence, fact

from dsc_datalake import build_ledger
from dsc_datalake.datasets.adjustment_factors import (
    adjust_prices,
    event_factors,
    holding_entitlements,
)
from dsc_datalake.temporal import SourceAvailabilityUnknownError

DIV = "Dividend - Rs 2 Per Share"
DAY1 = india(2025, 1, 6, 9)


def action_fact(fact_id, *, state="fact", documents=("doc",), **payload):
    body = {
        "provider": "issuer",
        "symbol": "ACME",
        "series": "EQ",
        "family": "cash_dividend",
        **payload,
    }
    if state != "known_gap":
        body.setdefault("ex_date", "2025-01-20")
        if body["family"] == "cash_dividend":
            body.setdefault("cash_amount", 2.0)
    return fact(fact_id, "action", body, state=state, documents=documents)


def facts_of(*records, **options):
    found = evidence(*records, **options)
    return [*found.facts("action"), *found.gaps("action")]


def nse_assertion(subject=DIV, ex="20-Jan-2025"):
    return ledger_from((DAY1, [record(subject, ex)], ())).actions.iloc[0]["assertion_id"]


def with_facts(observations, *records, documents=None, **options):
    from corporate_action_fixtures import observe

    parts = [observe(r, n, at=at) for at, r, n in observations]
    observed = pd.concat([p[0] for p in parts], ignore_index=True) if parts else pd.DataFrame()
    notices = pd.concat([p[1] for p in parts], ignore_index=True) if parts else pd.DataFrame()
    extra = {"documents": documents} if documents is not None else {}
    return build_ledger(observed, notices, facts=facts_of(*records, **extra), **options)


def test_a_corroborating_fact_verifies_the_assertion_and_dates_it_from_its_documents():
    target = nse_assertion()
    ledger = with_facts(
        [(DAY1, [record(DIV, "20-Jan-2025")], ())],
        action_fact("div_2025", corroborates=[target]),
        documents=[document("doc", published_on="2025-01-05")],
    )
    action = ledger.actions.iloc[0]
    assert len(ledger.actions) == 1  # one event, not an NSE row plus a fact row
    assert (action["provider"], action["verification_status"]) == ("nse", "verified")
    assert action["fact_ids"] == '["div_2025"]'
    assert action["source_available_at"] == pd.Timestamp("2025-01-06", tz="Asia/Kolkata")
    assert action["source_availability_basis"] == "reviewed_fact:div_2025"
    assert ledger.entitlements.iloc[0]["status"] == "supported"


def test_a_corroborating_fact_with_other_terms_blocks_instead_of_choosing():
    target = nse_assertion()
    ledger = with_facts(
        [(DAY1, [record(DIV, "20-Jan-2025")], ())],
        action_fact("div_2025", cash_amount=3.0, corroborates=[target]),
    )
    right = ledger.entitlements.iloc[0]
    assert (right["status"], right["status_reason"]) == ("unresolved", "reviewed_terms_disagree")
    assert right["verification_status"] == "conflicting"


def test_reviewed_terms_resolve_what_nse_wrote_as_a_percentage():
    subject = "Dividend - 160%"
    target = nse_assertion(subject)
    ledger = with_facts(
        [(DAY1, [record(subject, "20-Jan-2025")], ())],
        action_fact("div_pct", cash_amount=16.0, corroborates=[target]),
    )
    right = ledger.entitlements.iloc[0]
    assert (right["status"], right["cash_amount"]) == ("supported", 16.0)


def test_same_key_assertions_resolve_only_by_review_of_each():
    one, two = record(DIV, "20-Jan-2025"), record("Dividend - Rs 3 Per Share", "20-Jan-2025")
    ids = ledger_from((DAY1, [one, two], ())).actions.set_index("original_description")
    keep, drop = ids.loc[DIV, "assertion_id"], ids.loc["Dividend - Rs 3 Per Share", "assertion_id"]
    half = with_facts([(DAY1, [one, two], ())], action_fact("right_one", corroborates=[keep]))
    statuses = half.actions.set_index("assertion_id")["record_status"]
    assert statuses[keep] == "active" and statuses[drop] == "ambiguous"  # still blocks
    both = with_facts(
        [(DAY1, [one, two], ())],
        action_fact("right_one", corroborates=[keep]),
        action_fact("wrong_one", cash_amount=2.0, ex_date="2025-01-20", contradicts=[drop]),
    )
    by_assertion = both.actions.set_index("assertion_id")
    assert by_assertion.loc[keep, "record_status"] == "active"
    assert by_assertion.loc[drop, "record_status"] == "contradicted"
    factors = event_factors(both.entitlements, convention="split_adjusted")
    assert "unresolved" not in set(factors["status"])


def test_a_fact_alone_is_an_action_nse_never_served():
    ledger = with_facts([], action_fact("old_div", ex_date="2001-08-01", cash_amount=4.0))
    action = ledger.actions.iloc[0]
    assert (action["symbol"], action["provider"]) == ("NSE:ACME", "issuer")
    assert (action["verification_status"], action["link_basis"]) == ("verified", "manifest_fact")
    assert action["assertion_id"] == "old_div"
    right = ledger.entitlements.iloc[0]
    assert (right["status"], right["cash_amount"]) == ("supported", 4.0)


def test_corroborating_an_assertion_this_lake_never_saw_is_conflicting():
    missing = "ast_" + "0" * 64
    ledger = with_facts([], action_fact("div_2025", corroborates=[missing]))
    right = ledger.entitlements.iloc[0]
    assert right["verification_status"] == "conflicting"
    assert (right["status"], right["status_reason"]) == (
        "unresolved",
        "corroborated_assertion_not_observed",
    )


def test_the_old_available_at_is_kept_as_a_conservative_local_time():
    action = ledger_from((DAY1, [record(DIV, "20-Jan-2025")], ())).actions.iloc[0]
    assert action["available_at"] == action["first_seen_at"]
    assert action["availability_basis"] == "lake_first_seen"
    assert pd.isna(action["source_available_at"])


def test_an_unlinked_fact_and_an_nse_record_of_the_same_event_never_count_twice():
    ledger = with_facts([(DAY1, [record(DIV, "20-Jan-2025")], ())], action_fact("div_2025"))
    assert len(ledger.entitlements) == 2
    assert set(ledger.entitlements["status_reason"]) == {"unlinked_overlap"}
    assert set(ledger.entitlements["status"]) == {"unresolved"}


def test_an_approved_known_gap_blocks_its_window():
    gap = action_fact(
        "gap_1990s",
        state="known_gap",
        family="bonus",
        window_from="1995-01-01",
        window_to="1997-12-31",
    )
    ledger = with_facts([], gap)
    right = ledger.entitlements.iloc[0]
    assert (right["status"], right["status_reason"]) == ("unresolved", "known_gap")
    assert right["verification_status"] == "known_gap"
    assert right["window_to"] == pd.Timestamp("1997-12-31")
    factors = event_factors(ledger.entitlements, convention="split_adjusted")
    assert (factors.iloc[0]["status"], bool(factors.iloc[0]["in_convention"])) == (
        "unresolved",
        True,
    )


def test_leads_and_unapproved_facts_change_nothing():
    target = nse_assertion()
    lead = action_fact("lead", state="lead", corroborates=[target])
    pending = action_fact("pending", corroborates=[target])
    assert facts_of(lead) == []
    assert facts_of(pending, approve=False) == []
    ledger = with_facts([(DAY1, [record(DIV, "20-Jan-2025")], ())], lead)
    assert ledger.actions.iloc[0]["verification_status"] == "unverified"


def test_known_at_follows_a_facts_publication_not_its_review():
    published = [document("doc", published_on="2001-07-20")]
    record_ = action_fact("old_div", ex_date="2001-08-01", cash_amount=4.0)
    before = with_facts([], record_, documents=published, known_at="2001-07-20T12:00+05:30")
    assert before.actions.empty
    after = with_facts([], record_, documents=published, known_at="2001-07-21T00:00+05:30")
    assert after.actions.iloc[0]["known_at_status"] == "known"
    undated = [document("doc", published_on=None)]
    unknown = with_facts([], record_, documents=undated, known_at="2001-07-21T00:00+05:30")
    assert unknown.actions.iloc[0]["known_at_status"] == "source_availability_unknown"


def test_unprovable_point_in_time_terms_raise_unless_flagged():
    ledger = ledger_from(
        (DAY1, [record("Bonus 1:1", "08-Jan-2025")], ()), known_at=DAY1 - timedelta(days=30)
    )
    factors = event_factors(ledger.entitlements, convention="split_adjusted")
    assert factors.iloc[0]["status_reason"] == "source_availability_unknown"
    prices = pd.DataFrame(
        {
            "symbol": "NSE:ACME",
            "date": pd.to_datetime(["2025-01-07", "2025-01-08"]),
            "close": [100.0, 50.0],
        }
    )
    with pytest.raises(SourceAvailabilityUnknownError):
        adjust_prices(prices, factors, price_basis="raw", convention="split_adjusted")
    flagged = adjust_prices(
        prices, factors, price_basis="raw", convention="split_adjusted", on_unresolved="flag"
    )
    assert flagged["continuity_break"].tolist() == [False, True]


def test_a_contradicted_record_moves_no_shares():
    target = nse_assertion("Bonus 1:1", "20-Jan-2025")
    ledger = with_facts(
        [(DAY1, [record("Bonus 1:1", "20-Jan-2025")], ())],
        action_fact("no_bonus", family="bonus", old_shares=1, new_shares=3, contradicts=[target]),
    )
    held = holding_entitlements(ledger.entitlements, {"NSE:ACME": 10})
    assert held["shares_after"].tolist() == [30.0]  # only the reviewed 2:1 bonus
