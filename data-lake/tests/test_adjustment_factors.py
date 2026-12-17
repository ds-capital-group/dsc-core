"""Adjustment factors on hand-checkable numbers: each convention, basis and entitlement.

Every fixture is small enough to verify on paper; the expected numbers are written out.
"""

import pandas as pd
import pytest
from corporate_action_fixtures import OLD_ISIN, bhav, india, ledger_from, prices, record

from dsc_datalake import (
    IncompatibleAdjustmentError,
    ReviewedTerms,
    UnresolvedAdjustmentError,
    adjust_prices,
    compare_provider_actions,
    event_factors,
    holding_entitlements,
    reference_prices,
)
from dsc_datalake.datasets.adjustment_factors import merge_terms
from dsc_datalake.datasets.corporate_actions import EvidenceRef, PriceAdjustmentTerms
from dsc_datalake.datasets.security_master import security_id

SEEN = india(2025, 1, 10, 9)
SPLIT = "Face Value Split (Sub-Division) - From Rs 10/- Per Share To Rs 2/- Per Share"


def factors_for(records, *, convention="total_return", references=(), **options):
    ledger = ledger_from((SEEN, records, ()))
    files = {day: bhav(day, *rows) for day, rows in references}
    reference = reference_prices(ledger.entitlements, files)
    return event_factors(ledger.entitlements, reference, convention=convention, **options)


def adjusted(raw, factors, convention="total_return", **options):
    options.setdefault("price_basis", "raw")
    return adjust_prices(raw, factors, convention=convention, **options)


# ----- Splits and bonus issues -----


def test_a_one_to_five_split_scales_earlier_prices_and_volumes():
    raw = prices(
        "NSE:ACME",
        [
            ("2025-01-06", 500.0, 1000),
            ("2025-01-07", 510.0, 1000),
            ("2025-01-08", 104.0, 5000),
            ("2025-01-09", 105.0, 5000),
        ],
    )
    factors = factors_for([record(SPLIT, "08-Jan-2025")], convention="split_adjusted")
    row = factors.iloc[0]
    assert (row.status, row.price_factor, row.volume_factor) == ("applied", 0.2, 5.0)
    out = adjusted(raw, factors, "split_adjusted")
    assert out["adj_close"].tolist() == pytest.approx([100.0, 102.0, 104.0, 105.0])
    assert out["adj_volume"].tolist() == pytest.approx([5000, 5000, 5000, 5000])
    assert out["close"].tolist() == [500.0, 510.0, 104.0, 105.0]  # raw prices untouched
    returns = out["adj_close"].pct_change()
    assert returns.iloc[2] == pytest.approx(104 / 102 - 1)  # no fake -80% on the ex-date


def test_a_one_for_one_bonus_halves_earlier_prices():
    raw = prices(
        "NSE:ACME",
        [("2025-01-06", 200.0, 10), ("2025-01-07", 204.0, 10), ("2025-01-08", 101.0, 20)],
    )
    factors = factors_for([record("Bonus 1:1", "08-Jan-2025")], convention="split_adjusted")
    assert factors.iloc[0][["price_factor", "volume_factor"]].tolist() == [0.5, 2.0]
    out = adjusted(raw, factors, "split_adjusted")
    assert out["adj_close"].tolist() == pytest.approx([100.0, 102.0, 101.0])


def test_bonus_ratio_is_new_for_held_as_nse_writes_it():
    factors = factors_for([record("Bonus 1:4", "08-Jan-2025")], convention="split_adjusted")
    assert factors.iloc[0]["price_factor"] == pytest.approx(4 / 5)
    factors = factors_for([record("Bonus 10:1", "08-Jan-2025")], convention="split_adjusted")
    assert factors.iloc[0]["price_factor"] == pytest.approx(1 / 11)


def test_the_anchor_day_is_unadjusted_and_returns_do_not_depend_on_it():
    raw = prices(
        "NSE:ACME",
        [
            ("2025-01-06", 500.0, 1),
            ("2025-01-07", 510.0, 1),
            ("2025-01-08", 104.0, 1),
            ("2025-01-09", 105.0, 1),
        ],
    )
    factors = factors_for([record(SPLIT, "08-Jan-2025")], convention="split_adjusted")
    at_end = adjusted(raw, factors, "split_adjusted")
    at_start = adjusted(raw, factors, "split_adjusted", anchor="2025-01-06")
    assert at_start["adj_close"].tolist() == pytest.approx([500.0, 510.0, 520.0, 525.0])
    pd.testing.assert_series_equal(
        at_end["adj_close"].pct_change(), at_start["adj_close"].pct_change(), check_names=False
    )


def test_events_outside_the_window_move_nothing_inside_it():
    raw = prices("NSE:ACME", [("2025-01-08", 104.0, 1), ("2025-01-09", 105.0, 1)])
    factors = factors_for(
        [record(SPLIT, "08-Jan-2025"), record("Bonus 1:1", "15-Jan-2025")],
        convention="split_adjusted",
    )
    out = adjusted(raw, factors, "split_adjusted")
    assert out["adj_close"].tolist() == [104.0, 105.0]


# ----- Dividends -----

DIVIDEND = [record("Dividend - Rs 2 Per Share", "08-Jan-2025")]
DIVIDEND_REF = [("2025-01-08", [("ACME", 100.0, 98.5, None)])]
DIVIDEND_PRICES = [("2025-01-06", 99.0, 1), ("2025-01-07", 100.0, 1), ("2025-01-08", 98.5, 1)]


def test_an_ordinary_dividend_uses_the_raw_previous_close():
    factors = factors_for(DIVIDEND, references=DIVIDEND_REF)
    row = factors.iloc[0]
    assert (row.status, row.reference_close, row.price_factor) == ("applied", 100.0, 0.98)
    out = adjusted(prices("NSE:ACME", DIVIDEND_PRICES), factors)
    assert out["adj_close"].tolist() == pytest.approx([97.02, 98.0, 98.5])
    assert out["adj_close"].pct_change().iloc[2] == pytest.approx(98.5 / 98 - 1)


def test_each_convention_treats_the_same_dividend_as_declared():
    raw = prices("NSE:ACME", DIVIDEND_PRICES)
    split = adjusted(
        raw,
        factors_for(DIVIDEND, convention="split_adjusted", references=DIVIDEND_REF),
        "split_adjusted",
    )
    assert split["adj_close"].tolist() == [99.0, 100.0, 98.5]  # price return: dividend drop stays
    special = factors_for(DIVIDEND, convention="special_dividend_adjusted", references=DIVIDEND_REF)
    assert special.iloc[0]["status"] == "not_in_convention"
    assert special.iloc[0]["price_factor"] == 0.98  # computed, shown, not applied


def test_a_special_dividend_is_adjusted_in_the_special_and_total_return_conventions():
    records = [
        record("Special Dividend - Rs 30 Per Share", "08-Jan-2025"),
        record("Interim Dividend - Rs 2 Per Share", "20-Jan-2025"),
    ]
    refs = [
        ("2025-01-08", [("ACME", 150.0, 121.0, None)]),
        ("2025-01-20", [("ACME", 125.0, 123.0, None)]),
    ]
    raw = prices(
        "NSE:ACME",
        [
            ("2025-01-07", 150.0, 1),
            ("2025-01-08", 121.0, 1),
            ("2025-01-17", 125.0, 1),
            ("2025-01-20", 123.0, 1),
        ],
    )
    special = adjusted(
        raw,
        factors_for(records, convention="special_dividend_adjusted", references=refs),
        "special_dividend_adjusted",
    )
    assert special["adj_close"].tolist() == pytest.approx([120.0, 121.0, 125.0, 123.0])
    total = adjusted(raw, factors_for(records, references=refs))
    second = 1 - 2 / 125
    assert total["adj_close"].tolist() == pytest.approx(
        [150 * 0.8 * second, 121 * second, 125 * second, 123.0]
    )
    split = adjusted(
        raw, factors_for(records, convention="split_adjusted", references=refs), "split_adjusted"
    )
    assert split["adj_close"].tolist() == [150.0, 121.0, 125.0, 123.0]


def test_an_explicit_threshold_can_treat_a_large_ordinary_dividend_as_extraordinary():
    records = [record("Dividend - Rs 40 Per Share", "08-Jan-2025")]
    refs = [("2025-01-08", [("ACME", 100.0, 61.0, None)])]
    plain = factors_for(records, convention="special_dividend_adjusted", references=refs)
    assert plain.iloc[0]["status"] == "not_in_convention"
    marked = factors_for(
        records,
        convention="special_dividend_adjusted",
        references=refs,
        extraordinary_threshold=0.25,
    )
    assert (marked.iloc[0]["status"], marked.iloc[0]["dividend_class_basis"]) == (
        "applied",
        "threshold_0.25",
    )


def test_two_dividends_on_one_ex_date_are_subtracted_together_not_compounded():
    records = [
        record(
            "Annual General Meeting/Dividend - Rs 5 Per Share/Special Dividend - Rs 5 Per Share",
            "08-Jan-2025",
        )
    ]
    refs = [("2025-01-08", [("ACME", 100.0, 90.0, None)])]
    out = adjusted(
        prices("NSE:ACME", [("2025-01-07", 100.0, 1), ("2025-01-08", 90.0, 1)]),
        factors_for(records, references=refs),
    )
    assert out["adj_close"].iloc[0] == pytest.approx(
        90.0
    )  # 100 * (1 - 10/100), not 100 * 0.95 * 0.95


def test_a_final_and_a_special_dividend_in_two_records_on_one_ex_date_add_up():
    # DSC-73: NSE lists NESTLEIND's 29-Apr-2021 final and special dividends as two records.
    records = [
        record("Final Dividend - Rs 6 Per Share", "08-Jan-2025"),
        record("Special Dividend - Rs 4 Per Share", "08-Jan-2025"),
    ]
    refs = [("2025-01-08", [("ACME", 100.0, 90.0, None)])]
    factors = factors_for(records, references=refs)
    assert set(factors["status"]) == {"applied"}
    out = adjusted(
        prices("NSE:ACME", [("2025-01-07", 100.0, 1), ("2025-01-08", 90.0, 1)]),
        factors,
    )
    assert out["adj_close"].iloc[0] == pytest.approx(90.0)  # 100 * (1 - 10/100)


@pytest.mark.parametrize(
    "second",
    ["Final Dividend Rs 6", "Dividend - Rs 4 Per Share", "Special Dividend"],
    ids=["same_kind", "no_kind", "no_amount"],
)
def test_same_day_dividends_that_are_unclear_still_block_total_return(second):
    records = [
        record("Final Dividend - Rs 6 Per Share", "08-Jan-2025"),
        record(second, "08-Jan-2025"),
    ]
    refs = [("2025-01-08", [("ACME", 100.0, 90.0, None)])]
    factors = factors_for(records, references=refs)
    # A special with no amount is a separate dividend, but its amount still blocks the read.
    assert "unresolved" in set(factors["status"])
    with pytest.raises(UnresolvedAdjustmentError):
        adjusted(
            prices("NSE:ACME", [("2025-01-07", 100.0, 1), ("2025-01-08", 90.0, 1)]),
            factors,
        )


def test_a_dividend_without_a_reference_close_is_unresolved_and_blocks_total_return():
    factors = factors_for(DIVIDEND)
    assert (factors.iloc[0]["status"], factors.iloc[0]["status_reason"]) == (
        "unresolved",
        "reference_unavailable",
    )
    with pytest.raises(UnresolvedAdjustmentError, match="reference_unavailable"):
        adjusted(prices("NSE:ACME", DIVIDEND_PRICES), factors)
    # A split-adjusted series does not need the dividend, so it is fine.
    split = factors_for(DIVIDEND, convention="split_adjusted")
    assert adjusted(prices("NSE:ACME", DIVIDEND_PRICES), split, "split_adjusted")[
        "adj_close"
    ].tolist() == [99.0, 100.0, 98.5]


def test_a_dividend_at_or_above_the_reference_close_is_unresolved():
    factors = factors_for(
        [record("Dividend - Rs 100 Per Share", "08-Jan-2025")], references=DIVIDEND_REF
    )
    assert factors.iloc[0]["status_reason"] == "dividend_not_below_reference"


def test_a_dividend_on_a_share_event_day_is_unresolved_but_the_split_still_applies():
    records = [
        record("Dividend - Rs 2 Per Share", "08-Jan-2025"),
        record("Bonus 1:1", "08-Jan-2025"),
    ]
    factors = factors_for(records, references=DIVIDEND_REF).set_index("entitlement_type")
    assert factors.loc["cash_dividend", "status_reason"] == "same_day_cash_and_share_event"
    assert factors.loc["bonus", "status"] == "applied"


def test_percent_dividends_are_not_turned_into_amounts():
    factors = factors_for([record("Agm/Dividend - 160%", "08-Jan-2025")], references=DIVIDEND_REF)
    assert (factors.iloc[0]["status"], factors.iloc[0]["status_reason"]) == (
        "unresolved",
        "percent_of_face_value",
    )


# ----- Return continuity across conventions and cash/share accounting -----


def test_raw_cash_accounting_and_total_return_agree_when_cash_is_reinvested_at_p_minus_d():
    raw = prices("NSE:ACME", DIVIDEND_PRICES)
    ledger = ledger_from((SEEN, DIVIDEND, ()))
    held = holding_entitlements(ledger.entitlements, {"NSE:ACME": 100})
    cash = held.iloc[0]["cash_amount"]
    assert cash == 200.0
    # Price return with cash kept: (98.5 * 100 + 200) / (100 * 100) - 1.
    assert (98.5 * 100 + cash) / 10000 - 1 == pytest.approx(0.005)
    total = adjusted(raw, factors_for(DIVIDEND, references=DIVIDEND_REF))
    tr_return = total["adj_close"].iloc[2] / total["adj_close"].iloc[1] - 1
    # The factor convention equals reinvesting the cash at P - D = 98 on the ex-date.
    reinvested = (100 + cash / 98) * 98.5 / 10000 - 1
    assert tr_return == pytest.approx(reinvested)
    assert tr_return != pytest.approx(0.005)  # the two conventions differ; never mix them


def test_share_entitlements_value_at_raw_prices_like_a_split_adjusted_series():
    raw = prices("NSE:ACME", [("2025-01-07", 510.0, 1), ("2025-01-08", 104.0, 1)])
    ledger = ledger_from((SEEN, [record(SPLIT, "08-Jan-2025")], ()))
    held = holding_entitlements(ledger.entitlements, {"NSE:ACME": 10})
    assert held.iloc[0][["shares_before", "shares_after", "share_delta"]].tolist() == [10, 50, 40]
    split = adjusted(
        raw,
        factors_for([record(SPLIT, "08-Jan-2025")], convention="split_adjusted"),
        "split_adjusted",
    )
    raw_wealth = [10 * 510.0, 50 * 104.0]
    adjusted_wealth = (50 * split["adj_close"]).tolist()  # constant post-event share count
    assert pd.Series(raw_wealth).pct_change().iloc[1] == pytest.approx(
        pd.Series(adjusted_wealth).pct_change().iloc[1]
    )


def test_fractional_bonus_entitlements_and_unknown_payment_dates_are_reported_not_guessed():
    records = [
        record("Bonus 1:4", "08-Jan-2025"),
        record("Dividend - Rs 2 Per Share", "20-Jan-2025"),
    ]
    ledger = ledger_from((SEEN, records, ()))
    held = holding_entitlements(ledger.entitlements, {"NSE:ACME": 10}).set_index("entitlement_type")
    assert held.loc["bonus", ["shares_after", "fractional_shares", "status_reason"]].tolist() == [
        12.0,
        0.5,
        "fractional_entitlement_cash_unknown",
    ]
    assert held.loc["cash_dividend", ["shares_before", "cash_amount"]].tolist() == [12.0, 24.0]
    assert pd.isna(held.loc["cash_dividend", "payment_date"])
    assert held.loc["cash_dividend", "status_reason"] == "payment_date_unknown"


# ----- Price basis and double adjustment -----


def test_provider_adjusted_prices_get_dividends_only():
    yahoo = prices(
        "NSE:ACME", [("2025-01-07", 100.0, 1), ("2025-01-08", 98.5, 1), ("2025-01-09", 52.0, 2)]
    )
    records = DIVIDEND + [record("Bonus 1:1", "09-Jan-2025")]
    factors = factors_for(records, references=DIVIDEND_REF)
    # The provider already halved prices before the bonus: 200 raw became 100.
    out = adjust_prices(yahoo, factors, price_basis="provider_adjusted", convention="total_return")
    assert out["adj_close"].tolist() == pytest.approx([98.0, 98.5, 52.0])
    assert out.attrs["dsc_adjustment"]["provider_applied_share_events"] == 1


def test_already_adjusted_or_mislabelled_prices_are_rejected():
    raw = prices("NSE:ACME", DIVIDEND_PRICES)
    factors = factors_for(DIVIDEND, references=DIVIDEND_REF)
    once = adjusted(raw, factors)
    with pytest.raises(IncompatibleAdjustmentError, match="already adjusted"):
        adjusted(once, factors)
    yahoo_total = raw.copy()
    yahoo_total.attrs["price_basis"] = "provider_adjusted_yahoo_total_return"
    with pytest.raises(IncompatibleAdjustmentError):
        adjusted(yahoo_total, factors, price_basis="provider_adjusted_yahoo_total_return")
    with pytest.raises(IncompatibleAdjustmentError, match="declare"):
        adjusted(yahoo_total, factors, price_basis="raw")
    with pytest.raises(IncompatibleAdjustmentError, match="different convention"):
        adjusted(raw, factors, "split_adjusted")


def test_equity_factors_are_never_applied_to_derivatives():
    futures = prices("NSE:ACME", DIVIDEND_PRICES).assign(expiry=pd.Timestamp("2025-01-30"))
    with pytest.raises(IncompatibleAdjustmentError, match="futures or options"):
        adjusted(futures, factors_for(DIVIDEND, references=DIVIDEND_REF))


# ----- Rights and demergers need reviewed terms -----

RIGHTS = [record("Rights 1:4 @ Premium Rs 40/-", "08-Jan-2025")]
SHA = "b" * 64


def test_a_rights_issue_without_reviewed_terms_is_unresolved_and_flaggable():
    raw = prices("NSE:ACME", [("2025-01-07", 100.0, 1), ("2025-01-08", 91.0, 1)])
    factors = factors_for(RIGHTS, convention="split_adjusted", references=DIVIDEND_REF)
    assert (factors.iloc[0]["status"], factors.iloc[0]["status_reason"]) == (
        "unresolved",
        "needs_reviewed_terms",
    )
    with pytest.raises(UnresolvedAdjustmentError):
        adjusted(raw, factors, "split_adjusted")
    flagged = adjusted(raw, factors, "split_adjusted", on_unresolved="flag")
    assert flagged["continuity_break"].tolist() == [False, True]
    assert flagged["adj_close"].tolist() == [100.0, 91.0]


def test_reviewed_rights_terms_give_the_theoretical_ex_rights_factor():
    terms = ReviewedTerms(
        "NSE:ACME",
        pd.Timestamp("2025-01-08").date(),
        "rights",
        "Letter of offer p.12",
        "https://example/lof.pdf",
        SHA,
        rights_new=1,
        rights_held=4,
        issue_price=50.0,
    )
    factors = factors_for(
        RIGHTS, convention="split_adjusted", references=DIVIDEND_REF, reviewed_terms=[terms]
    )
    row = factors.iloc[0]
    # TERP = (4 * 100 + 1 * 50) / 5 = 90, so the factor is 90 / 100. The parent share count
    # doesn't change on the ex-date, so volume is not scaled.
    assert (row.status, row.price_factor, row.volume_factor) == (
        "applied",
        pytest.approx(0.9),
        1.0,
    )
    assert "Letter of offer" in row.evidence_ref
    assert row.terms_method == "caller_reviewed"


def test_price_adjustment_terms_need_an_allowed_method_and_methodology_evidence():
    event = (EvidenceRef("Letter of offer p.12", "https://example/lof.pdf", SHA),)
    method = (EvidenceRef("NSE circular on TERP", "https://example/c.pdf", SHA),)
    day = pd.Timestamp("2025-01-08").date()
    terms = PriceAdjustmentTerms(
        "NSE:ACME",
        day,
        "rights",
        "terp",
        event,
        method,
        rights_new=1,
        rights_held=4,
        issue_price=50.0,
    )
    row = factors_for(
        RIGHTS, convention="split_adjusted", references=DIVIDEND_REF, reviewed_terms=[terms]
    ).iloc[0]
    assert (row.status, row.terms_method, row.volume_factor) == ("applied", "terp", 1.0)
    assert "methodology: NSE circular" in row.evidence_ref
    with pytest.raises(ValueError, match="tax allocation"):
        PriceAdjustmentTerms(
            "NSE:ACME",
            day,
            "demerger",
            "issuer_cost_apportionment",
            event,
            method,
            price_factor=0.9,
        )
    with pytest.raises(ValueError, match="methodology"):
        PriceAdjustmentTerms(
            "NSE:ACME",
            day,
            "rights",
            "terp",
            event,
            (),
            rights_new=1,
            rights_held=4,
            issue_price=50.0,
        )
    with pytest.raises(ValueError, match="terp"):
        PriceAdjustmentTerms(
            "NSE:ACME",
            day,
            "rights",
            "exchange_price_discovery",
            event,
            method,
            rights_new=1,
            rights_held=4,
            issue_price=50.0,
        )


def test_caller_terms_that_disagree_with_reviewed_evidence_raise():
    event = (EvidenceRef("Circular", "https://example/c.pdf", SHA),)
    day = pd.Timestamp("2025-01-08").date()
    built = PriceAdjustmentTerms(
        "NSE:ACME",
        day,
        "demerger",
        "exchange_price_discovery",
        event,
        event,
        price_factor=0.9,
        fact_id="demerger_fact",
    )
    same = ReviewedTerms("NSE:ACME", day, "demerger", "ref", "url", SHA, price_factor=0.9)
    other = ReviewedTerms("NSE:ACME", day, "demerger", "ref", "url", SHA, price_factor=0.8)
    assert merge_terms([same], [built]) == [built]
    with pytest.raises(ValueError, match="demerger_fact"):
        merge_terms([other], [built])


def test_a_demerger_reconciles_only_from_a_reviewed_factor():
    records = [record("Demerger", "08-Jan-2025")]
    assert factors_for(records, convention="split_adjusted").iloc[0]["status"] == "unresolved"
    terms = ReviewedTerms(
        "NSE:ACME",
        pd.Timestamp("2025-01-08").date(),
        "demerger",
        "Price discovery circular",
        "https://example/c.pdf",
        SHA,
        price_factor=2580 / 2841.85,
    )
    factors = factors_for(records, convention="split_adjusted", reviewed_terms=[terms])
    raw = prices("NSE:ACME", [("2025-01-07", 2841.85, 1), ("2025-01-08", 2619.85, 1)])
    out = adjusted(raw, factors, "split_adjusted")
    assert out["adj_close"].iloc[0] == pytest.approx(2580.0)
    with pytest.raises(IncompatibleAdjustmentError, match="rights/demergers"):
        adjust_prices(raw, factors, price_basis="provider_adjusted", convention="split_adjusted")


def test_reviewed_terms_must_cite_hashed_evidence():
    with pytest.raises(ValueError, match="SHA-256"):
        ReviewedTerms(
            "NSE:ACME",
            pd.Timestamp("2025-01-08").date(),
            "rights",
            "ref",
            "url",
            "nope",
            price_factor=0.9,
        )
    with pytest.raises(ValueError, match="only for"):
        ReviewedTerms(
            "NSE:ACME",
            pd.Timestamp("2025-01-08").date(),
            "cash_dividend",
            "ref",
            "url",
            SHA,
            price_factor=0.9,
        )


# ----- Identity and provider comparison -----


def test_the_ex_date_bhavcopy_isin_identifies_the_entitled_security_not_todays_listing():
    factors = factors_for(DIVIDEND, references=[("2025-01-08", [("ACME", 100.0, 98.5, OLD_ISIN)])])
    row = factors.iloc[0]
    assert (row["isin"], row["instrument_id"], row["identity_basis"]) == (
        OLD_ISIN,
        security_id(OLD_ISIN),
        "nse_bhavcopy_isin_on_ex_date",
    )
    unverified = factors_for(DIVIDEND, references=DIVIDEND_REF).iloc[0]
    assert (unverified.instrument_id, unverified.identity_basis) == (None, "unverified")


def test_yahoo_style_split_restated_dividends_compare_on_the_raw_basis():
    records = [
        record("Dividend - Rs 10 Per Share", "08-Jan-2025"),
        record("Bonus 1:1", "20-Jan-2025"),
    ]
    ledger = ledger_from((SEEN, records, ()))
    yahoo = pd.DataFrame(
        {
            "symbol": "NSE:ACME",
            "date": pd.to_datetime(["2025-01-08", "2025-01-20", "2025-02-03"]),
            "dividend": [5.0, 0.0, 1.0],  # Yahoo halves the old dividend after the bonus
            "split_ratio": [1.0, 2.0, 1.0],
        }
    )
    result = compare_provider_actions(ledger.entitlements, yahoo).set_index(["kind", "date"])
    assert result.loc[("dividend", pd.Timestamp("2025-01-08")), "status"] == "match"
    assert result.loc[("share_ratio", pd.Timestamp("2025-01-20")), "status"] == "match"
    assert result.loc[("dividend", pd.Timestamp("2025-02-03")), "status"] == "missing_in_ledger"


@pytest.mark.parametrize(("second", "label"), [(40, "zero"), (60, "negative")])
def test_combined_dividends_at_or_above_the_reference_close_are_unresolved(second, label):
    subject = f"Interim Dividend - Rs 60 Per Share/Special Dividend - Rs {second} Per Share"
    refs = [("2025-01-08", [("ACME", 100.0, 5.0, None)])]
    raw = prices("NSE:ACME", [("2025-01-07", 100.0, 1), ("2025-01-08", 5.0, 1)])
    for convention in ("total_return", "special_dividend_adjusted"):
        factors = factors_for(
            [record(subject, "08-Jan-2025")], convention=convention, references=refs
        )
        assert set(factors["status_reason"]) == {"combined_dividends_not_below_reference"}
        assert factors["price_factor"].isna().all()
        with pytest.raises(UnresolvedAdjustmentError):
            adjusted(raw, factors, convention)
        flagged = adjusted(raw, factors, convention, on_unresolved="flag")
        assert (flagged["adj_close"] > 0).all()  # never a zero or negative price


def test_separate_records_on_one_ex_date_are_validated_together():
    records = [
        record("Dividend - Rs 60 Per Share", "08-Jan-2025"),
        record("Special Dividend - Rs 40 Per Share", "08-Jan-2025"),
    ]
    factors = factors_for(records, references=[("2025-01-08", [("ACME", 100.0, 5.0, None)])])
    assert set(factors["status"]) == {"unresolved"}


def test_a_hand_built_non_positive_day_factor_is_refused():
    factors = factors_for(DIVIDEND, references=DIVIDEND_REF)
    factors.loc[0, "price_factor"] = -0.2
    with pytest.raises(ValueError, match="positive"):
        adjusted(prices("NSE:ACME", DIVIDEND_PRICES), factors)


def test_an_unresolved_event_without_an_ex_date_breaks_every_row_when_flagged():
    """It could put any row on the wrong basis, so no row may pass as continuous."""
    factors = factors_for([record("Bonus 1:1", "-", "07-Jan-2025")], convention="split_adjusted")
    assert factors["ex_date"].isna().all() and set(factors["status"]) == {"unresolved"}
    raw = prices("NSE:ACME", [("2025-01-06", 200.0, 1), ("2025-01-08", 100.0, 2)])
    out = adjusted(raw, factors, "split_adjusted", on_unresolved="flag")
    assert out["continuity_break"].all()
    with pytest.raises(UnresolvedAdjustmentError):
        adjusted(raw, factors, "split_adjusted")
