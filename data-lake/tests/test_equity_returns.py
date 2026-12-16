"""Cash-accounting total returns, on numbers checkable by hand.

total_return(t) = P_t / (P_{t-1} * F_t) - 1 + sum(D_t) / P_ref. See datasets/equity_returns.py.
"""

import numpy as np
import pandas as pd
import pytest
from corporate_action_fixtures import bhav, india, ledger_from, prices, record

from dsc_datalake import ReviewedTerms, adjust_prices, event_factors, reference_prices
from dsc_datalake.datasets.equity_returns import cash_total_returns

SEEN = india(2025, 1, 10, 9)
SPLIT = "Face Value Split (Sub-Division) - From Rs 10/- Per Share To Rs 2/- Per Share"


def returns(raw, records, references=(), **options):
    """Both conventions' adjusted rows for `raw`, then the cash-accounting returns."""
    ledger = ledger_from((SEEN, records, ()))
    files = {day: bhav(day, *rows) for day, rows in references}
    reference = reference_prices(ledger.entitlements, files)
    on_unresolved = options.pop("on_unresolved", "raise")
    frames = {}
    for convention in ("total_return", "split_adjusted"):
        factors = event_factors(ledger.entitlements, reference, convention=convention, **options)
        frames[convention] = adjust_prices(
            raw, factors, convention=convention, price_basis="raw", on_unresolved=on_unresolved
        )
    out = cash_total_returns(frames["total_return"], frames["split_adjusted"], by="symbol")
    return out, frames


def test_a_dividend_day_counts_the_cash_at_its_amount():
    # Close 100, then Rs 5 goes ex and the stock closes at 90.
    raw = prices("NSE:ACME", [("2025-01-07", 100.0, 1), ("2025-01-08", 90.0, 1)])
    out, frames = returns(
        raw,
        [record("Dividend - Rs 5 Per Share", "08-Jan-2025")],
        [("2025-01-08", [("ACME", 100.0, 90.0, None)])],
    )
    day = out.iloc[1]
    assert day.price_return == pytest.approx(-0.10)
    assert day.dividend_yield == pytest.approx(0.05)
    assert day.total_return == pytest.approx(-0.05)  # (90 + 5) / 100 - 1
    # The back-adjusted series reinvests at P - D = 95: 90 / 95 - 1.
    tr = frames["total_return"]["adj_close"]
    assert tr.iloc[1] / tr.iloc[0] - 1 == pytest.approx(90 / 95 - 1)
    assert np.isnan(out.iloc[0].total_return)


def test_a_split_day_return_is_on_the_old_share_basis():
    raw = prices("NSE:ACME", [("2025-01-07", 500.0, 1), ("2025-01-08", 101.0, 5)])
    out, _ = returns(raw, [record(SPLIT, "08-Jan-2025")])
    day = out.iloc[1]
    assert day.total_return == pytest.approx(5 * 101 / 500 - 1)  # +1%, not -80%
    assert day.dividend_yield == 0.0


def test_a_bonus_day_return_is_on_the_old_share_basis():
    raw = prices("NSE:ACME", [("2025-01-07", 200.0, 1), ("2025-01-08", 99.0, 2)])
    out, _ = returns(raw, [record("Bonus 1:1", "08-Jan-2025")])
    assert out.iloc[1].total_return == pytest.approx(2 * 99 / 200 - 1)


def test_two_dividends_on_one_day_add_up():
    raw = prices("NSE:ACME", [("2025-01-07", 100.0, 1), ("2025-01-08", 97.0, 1)])
    subject = "Interim Dividend - Rs 2 Per Share/Special Dividend - Rs 1 Per Share"
    out, _ = returns(
        raw,
        [record(subject, "08-Jan-2025")],
        [("2025-01-08", [("ACME", 100.0, 97.0, None)])],
    )
    day = out.iloc[1]
    assert day.dividend_yield == pytest.approx(0.03)
    assert day.total_return == pytest.approx((97 + 3) / 100 - 1)


def test_a_reviewed_rights_issue_counts_the_value_of_the_right():
    terms = ReviewedTerms(
        "NSE:ACME",
        pd.Timestamp("2025-01-08").date(),
        "rights",
        "Letter of offer p.12",
        "https://example/lof.pdf",
        "b" * 64,
        rights_new=1,
        rights_held=4,
        issue_price=50.0,
    )
    raw = prices("NSE:ACME", [("2025-01-07", 100.0, 1), ("2025-01-08", 91.0, 1)])
    out, _ = returns(
        raw,
        [record("Rights 1:4 @ Premium Rs 40/-", "08-Jan-2025")],
        [("2025-01-08", [("ACME", 100.0, 91.0, None)])],
        reviewed_terms=[terms],
    )
    # TERP = (4 * 100 + 50) / 5 = 90; the right is worth 10, so 91 is a 91/90 - 1 return.
    assert out.iloc[1].total_return == pytest.approx(91 / 90 - 1)
    assert out.iloc[1].dividend_yield == 0.0


def test_days_without_events_return_exactly_the_raw_change():
    closes = [100.0, 101.0, 99.5, 102.25]
    raw = prices("NSE:ACME", [(f"2025-01-0{i + 6}", c, 1) for i, c in enumerate(closes)])
    out, _ = returns(raw, [])
    expected = pd.Series(closes).pct_change().to_numpy()
    assert np.allclose(out["total_return"].to_numpy()[1:], expected[1:], rtol=0, atol=1e-15)


def test_returns_compound_to_the_wealth_of_a_holder_who_reinvests_at_the_close():
    rng = np.random.default_rng(7)
    days = pd.bdate_range("2025-01-06", periods=40)
    close = 100 * np.cumprod(1 + rng.normal(0, 0.02, len(days)))
    # A 1:2 split on day 10 and Rs 3 / Rs 1.5 dividends on days 20 and 30.
    close[10:] /= 2
    events = {10: ("split", 2.0), 20: ("cash", 3.0), 30: ("cash", 1.5)}
    for day, (kind, amount) in events.items():
        if kind == "cash":
            close[day:] -= amount * close[day:] / close[day - 1]
    raw = prices(
        "NSE:ACME",
        [(d.strftime("%Y-%m-%d"), float(c), 1) for d, c in zip(days, close, strict=True)],
    )
    stamp = {i: days[i].strftime("%d-%b-%Y") for i in events}
    records = [
        record(
            "Face Value Split (Sub-Division) - From Rs 2/- Per Share To Rs 1/- Per Share", stamp[10]
        ),
        record("Dividend - Rs 3 Per Share", stamp[20]),
        record("Dividend - Rs 1.5 Per Share", stamp[30]),
    ]
    refs = [
        (days[i].strftime("%Y-%m-%d"), [("ACME", float(close[i - 1]), float(close[i]), None)])
        for i in (20, 30)
    ]
    out, _ = returns(raw, records, refs)
    # The holder: 1 share; on a split day shares double; on a dividend day the cash buys
    # more shares at that day's close.
    shares = 1.0
    for i in range(1, len(days)):
        kind, amount = events.get(i, (None, 0.0))
        if kind == "split":
            shares *= amount
        elif kind == "cash":
            shares += shares * amount / close[i]
    wealth = shares * close[-1] / close[0]
    assert np.prod(1 + out["total_return"].to_numpy()[1:]) == pytest.approx(wealth, rel=1e-12)


def test_a_return_does_not_change_when_later_events_arrive():
    raw = prices(
        "NSE:ACME",
        [("2025-01-06", 100.0, 1), ("2025-01-07", 102.0, 1), ("2025-01-08", 20.8, 5)],
    )
    before, _ = returns(raw.iloc[:2], [])
    after, _ = returns(raw, [record(SPLIT, "08-Jan-2025")])
    assert after.iloc[1].total_return == before.iloc[1].total_return == pytest.approx(0.02)


def test_no_return_across_an_unresolved_event():
    raw = prices("NSE:ACME", [("2025-01-07", 100.0, 1), ("2025-01-08", 91.0, 1)])
    out, _ = returns(
        raw,
        [record("Rights 1:4 @ Premium Rs 40/-", "08-Jan-2025")],
        [("2025-01-08", [("ACME", 100.0, 91.0, None)])],
        on_unresolved="flag",
    )
    assert np.isnan(out.iloc[1].total_return)


def test_the_two_reads_must_hold_the_same_bars():
    raw = prices("NSE:ACME", [("2025-01-07", 100.0, 1), ("2025-01-08", 101.0, 1)])
    _, frames = returns(raw, [])
    with pytest.raises(ValueError, match="same bars"):
        cash_total_returns(frames["total_return"], frames["split_adjusted"].iloc[:1], by="symbol")


def test_inputs_with_different_share_factors_are_refused():
    raw = prices("NSE:ACME", [("2025-01-07", 200.0, 1), ("2025-01-08", 99.0, 2)])
    _, with_bonus = returns(raw, [record("Bonus 1:1", "08-Jan-2025")])
    _, without = returns(raw, [])
    with pytest.raises(ValueError, match="outside"):
        cash_total_returns(without["total_return"], with_bonus["split_adjusted"], by="symbol")
