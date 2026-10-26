"""Rights and demerger holder events in holding_entitlements (DSC-44 step 8).

Records are synthetic NSE-shaped actions (see corporate_action_fixtures.py); the ISINs are
RELIANCE's real parent, partly paid, rights entitlement and JFSL ones, used only as valid codes.
"""

from datetime import date

import pandas as pd
import pytest
from corporate_action_fixtures import india, ledger_from, record
from evidence_fixtures import evidence, fact

from dsc_datalake import holding_entitlements
from dsc_datalake.datasets.adjustment_factors import merge_terms
from dsc_datalake.datasets.corporate_actions import (
    EvidenceRef,
    HolderEvent,
    PortfolioEntitlementTerms,
    PriceAdjustmentTerms,
)

SEEN = india(2025, 3, 31, 9)
PARENT = "INE002A01018"
PARTLY_PAID = "IN9002A01024"
ENTITLEMENT = "INE002A20018"
CHILD = "INE758E01017"
CITED = (EvidenceRef("letter of offer, p. 12", "https://example.com/lof.pdf", "c" * 64),)
RIGHTS = record("Rights 1:4 @ Premium Rs 40/-", "08-Jan-2025")
DEMERGER = record("Demerger", "08-Jan-2025")


def dividend(ex):
    return record("Dividend - Rs 2 Per Share", ex)


def rights_terms(*extra, conversion=True):
    events = [
        HolderEvent("rights_entitlement_receipt", date(2025, 1, 9), ENTITLEMENT, new=1, held=4),
        *extra,
    ]
    if conversion:
        events.append(HolderEvent("conversion", date(2025, 3, 3), PARTLY_PAID, converts_to=PARENT))
    return PortfolioEntitlementTerms(
        "NSE:ACME", PARENT, date(2025, 1, 8), "rights", tuple(events), CITED, "rights_fact"
    )


SUBSCRIBED = (
    HolderEvent("subscription", date(2025, 1, 20), ENTITLEMENT, amount=20.0),
    HolderEvent("allotment", date(2025, 1, 30), PARTLY_PAID),
    HolderEvent("call", date(2025, 2, 20), PARTLY_PAID, amount=30.0),
)


def held_for(records, shares=10, **options):
    ledger = ledger_from((SEEN, records, ()))
    return holding_entitlements(ledger.entitlements, {"NSE:ACME": shares}, **options)


def test_without_a_policy_a_rights_issue_still_blocks_the_count():
    held = held_for([RIGHTS, dividend("10-Feb-2025")], terms=[rights_terms(*SUBSCRIBED)])
    assert held["status"].tolist() == ["unresolved", "unresolved"]
    assert held["shares_after"].isna().all() and held["cash_amount"].isna().all()


def test_subscribing_follows_every_dated_event_and_converts_into_the_parent():
    records = [RIGHTS, dividend("10-Feb-2025"), dividend("10-Mar-2025")]
    held = held_for(
        records, terms=[rights_terms(*SUBSCRIBED)], rights_policy="subscribe", shares=10
    )
    events = held[held["entitlement_type"] == "rights"]
    events = events.set_index(events["holder_event"].fillna("ex_date"))
    assert events.loc["ex_date", ["status", "shares_after", "fact_id"]].tolist() == [
        "supported",
        10.0,  # the parent count doesn't change on the ex-date
        "rights_fact",
    ]
    receipt = events.loc["rights_entitlement_receipt"]
    assert (receipt["instrument_isin"], receipt["units"], receipt["fractional_shares"]) == (
        ENTITLEMENT,
        2.0,
        0.5,
    )
    assert events.loc["subscription", "cash_amount"] == -40.0
    assert events.loc["allotment", ["instrument_isin", "units"]].tolist() == [PARTLY_PAID, 2.0]
    assert events.loc["call", "cash_amount"] == -60.0
    assert events.loc["conversion", ["shares_before", "shares_after"]].tolist() == [10.0, 12.0]
    dividends = held[held["entitlement_type"] == "cash_dividend"]
    assert dividends["cash_amount"].tolist() == [20.0, 24.0]  # 10 before, 12 after conversion
    order = held["holder_event"].fillna(held["entitlement_type"]).tolist()
    assert order == [
        "rights",
        "rights_entitlement_receipt",
        "subscription",
        "allotment",
        "cash_dividend",
        "call",
        "conversion",
        "cash_dividend",
    ]


def test_letting_rights_lapse_leaves_the_parent_count_alone():
    lapse = HolderEvent("lapse", date(2025, 1, 25), ENTITLEMENT)
    held = held_for(
        [RIGHTS, dividend("10-Feb-2025")],
        terms=[rights_terms(lapse, conversion=False)],
        rights_policy="lapse",
    )
    assert held["holder_event"].dropna().tolist() == ["rights_entitlement_receipt", "lapse"]
    assert held.loc[held["holder_event"] == "lapse", "units"].item() == -2.0
    assert held.loc[held["entitlement_type"] == "cash_dividend", "cash_amount"].item() == 20.0


def test_incomplete_subscription_terms_block_instead_of_guessing():
    held = held_for(
        [RIGHTS, dividend("10-Feb-2025")], terms=[rights_terms()], rights_policy="subscribe"
    )
    assert held.iloc[0]["status_reason"] == "subscription_terms_missing"
    assert held.iloc[-1]["status"] == "unresolved" and held["cash_amount"].isna().all()


def test_a_bonus_while_partly_paid_shares_are_outstanding_makes_the_count_unknown():
    bonus = record("Bonus 1:1", "10-Feb-2025")
    held = held_for([RIGHTS, bonus], terms=[rights_terms(*SUBSCRIBED)], rights_policy="subscribe")
    assert (
        held.loc[held["entitlement_type"] == "bonus", "status_reason"].item()
        == "share_event_while_partly_paid_outstanding"
    )
    conversion = held[held["holder_event"] == "conversion"].iloc[0]
    assert conversion["status"] == "unresolved" and pd.isna(conversion["shares_after"])


def test_a_reviewed_demerger_allots_the_child_and_keeps_the_parent():
    terms = PortfolioEntitlementTerms(
        "ACME",
        PARENT,
        date(2025, 1, 8),
        "demerger",
        (
            {
                "kind": "demerger_allotment",
                "on": date(2025, 1, 15),
                "instrument_isin": CHILD,
                "new": 1,
                "held": 3,
            },
        ),
        CITED,
    )
    held = held_for([DEMERGER, dividend("10-Feb-2025")], terms=[terms], shares=10)
    child = held[held["holder_event"] == "demerger_allotment"].iloc[0]
    assert (child["instrument_isin"], child["units"], child["fractional_shares"]) == (
        CHILD,
        3.0,
        pytest.approx(0.333333333),
    )
    assert held.loc[held["entitlement_type"] == "cash_dividend", "cash_amount"].item() == 20.0
    unreviewed = held_for([DEMERGER, dividend("10-Feb-2025")])
    assert set(unreviewed["status"]) == {"unresolved"}


def test_prices_and_holdings_never_take_each_others_terms():
    price_terms = PriceAdjustmentTerms(
        "NSE:ACME",
        date(2025, 1, 8),
        "rights",
        "terp",
        CITED,
        CITED,
        rights_new=1,
        rights_held=4,
        issue_price=50.0,
    )
    with pytest.raises(TypeError, match="never change holdings"):
        held_for([RIGHTS], terms=[price_terms], rights_policy="subscribe")
    with pytest.raises(TypeError, match="holding_entitlements"):
        merge_terms([rights_terms(*SUBSCRIBED)], [])


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"evidence": ()}, "evidence"),
        ({"entitlement_type": "bonus"}, "rights issues and demergers"),
        ({"events": ()}, "exactly one rights_entitlement_receipt"),
        (
            {"events": (HolderEvent("allotment", date(2025, 1, 1), PARTLY_PAID),)},
            "on or after the ex-date",
        ),
    ],
)
def test_malformed_holder_terms_are_refused(change, message):
    fields = {
        "symbol": "NSE:ACME",
        "isin": PARENT,
        "ex_date": date(2025, 1, 8),
        "entitlement_type": "rights",
        "events": rights_terms().events,
        "evidence": CITED,
    } | change
    with pytest.raises(ValueError, match=message):
        PortfolioEntitlementTerms(**fields)
    with pytest.raises(ValueError, match="amount"):
        HolderEvent("call", date(2025, 2, 1), PARTLY_PAID)


def test_only_approved_evidence_gives_portfolio_terms():
    payload = {
        "symbol": "ACME",
        "isin": PARENT,
        "ex_date": "2025-01-08",
        "entitlement_type": "demerger",
        "events": [
            {
                "kind": "demerger_allotment",
                "date": "2025-01-15",
                "instrument_isin": CHILD,
                "new": 1,
                "held": 1,
            }
        ],
    }
    approved = evidence(fact("child", "portfolio_entitlement_terms", payload))
    (terms,) = approved.portfolio_terms()
    assert (terms.symbol, terms.fact_id, terms.events[0].instrument_isin) == (
        "NSE:ACME",
        "child",
        CHILD,
    )
    assert terms.evidence[0].sha256 and terms.evidence[0].url
    lead = evidence(fact("child", "portfolio_entitlement_terms", payload, state="lead"))
    assert lead.portfolio_terms() == []


def test_partly_paid_units_without_a_conversion_still_block_a_later_bonus():
    bonus = record("Bonus 1:1", "10-Mar-2025")
    held = held_for(
        [RIGHTS, bonus],
        terms=[rights_terms(*SUBSCRIBED, conversion=False)],
        rights_policy="subscribe",
    )
    bonus_row = held[held["entitlement_type"] == "bonus"].iloc[0]
    assert bonus_row["status_reason"] == "share_event_while_partly_paid_outstanding"
    assert pd.isna(bonus_row["shares_after"])


def test_units_converted_on_an_ex_date_miss_that_dividend():
    held = held_for(
        [RIGHTS, dividend("03-Mar-2025"), dividend("04-Mar-2025")],
        terms=[rights_terms(*SUBSCRIBED)],  # conversion dated 3-Mar-2025
        rights_policy="subscribe",
        shares=12,
    )
    dividends = held[held["entitlement_type"] == "cash_dividend"]
    assert dividends["shares_before"].tolist() == [12.0, 15.0]
    assert dividends["cash_amount"].tolist() == [24.0, 30.0]
