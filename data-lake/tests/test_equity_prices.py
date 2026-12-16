"""The canonical NSE equity contract: get_equity_prices and snapshot_adjusted_equity_prices.

Session files and corporate actions are synthetic (see nse_equity_fixtures.py); evidence
facts are made up (see evidence_fixtures.py).
"""

import json
from datetime import UTC, date, datetime

import numpy as np
import pandas as pd
import pytest
from corporate_action_fixtures import FakeHttp, record
from evidence_fixtures import alias, evidence, fact, publication_rule
from nse_equity_fixtures import ACME, BETA, GAMMA, CalendarFiles, bar, equity_lake, serve_session

from dsc_datalake import (
    AmbiguousIdentityError,
    HistoryUnavailableError,
    IncompatibleAdjustmentError,
    PriceQualityError,
    UnknownIdentityError,
    to_wide,
)
from dsc_datalake.datasets import equity_coverage
from dsc_datalake.datasets.corporate_actions import CAPITAL_EVENTS, SHARE_EVENTS, ReviewedTerms
from dsc_datalake.datasets.equity_coverage import ActionCoverageError
from dsc_datalake.datasets.equity_identity import (
    SecurityLineage,
    aliases_on,
    bridging_fact,
    identity_aliases,
    lineage_of,
    lineage_table,
    session_facts,
)
from dsc_datalake.datasets.equity_prices import MigrationError
from dsc_datalake.sources.nse_corporate_actions import ACTIONS_URL, ANNOUNCEMENTS_URL
from dsc_datalake.temporal import SourceAvailabilityUnknownError

WEEK = ["2024-07-03", "2024-07-04", "2024-07-05", "2024-07-08", "2024-07-09"]
SPLIT_FAMILIES = sorted({*SHARE_EVENTS, *CAPITAL_EVENTS})


@pytest.fixture
def http():
    return FakeHttp()


@pytest.fixture
def make(make_lake, clock, http):
    files = CalendarFiles()
    listing = {"ACME": [{"series": "EQ", "isin": ACME}]}
    return lambda *facts: equity_lake(
        make_lake, clock, http, files, listing=listing, equity_evidence=evidence(*facts)
    )


def serve_bonus_week(http):
    """ACME closes 200 until a 1:1 bonus goes ex on 8 Jul, then 100."""
    http.payloads[f"{ACTIONS_URL}?index=equities&symbol=ACME&"] = json.dumps(
        [record("Bonus 1:1", "08-Jul-2024", isin=ACME)]
    ).encode()
    http.payloads[f"{ANNOUNCEMENTS_URL}?index=equities&symbol=ACME&"] = b"[]"
    for day in WEEK:
        close = 200.0 if day < "2024-07-08" else 100.0
        serve_session(http, day, [bar("ACME", close, prev=close)])


def coverage_facts(verified_through="2024-12-31", census_families=SPLIT_FAMILIES):
    census = fact(
        "census",
        "action_census",
        {
            "isin": ACME,
            "sources_searched": ["issuer annual reports"],
            "years_from": 2024,
            "years_to": 2024,
            "families": census_families,
            "issuer_reconciliation": "share capital reconciled",
            "negative_evidence_method": "no other capital change in the annual report",
            "review_cutoff": "2026-10-01",
        },
    )
    window = fact(
        "cover",
        "action_coverage",
        {
            "isin": ACME,
            "verified_from": "2024-01-01",
            "verified_through": verified_through,
            "families": SPLIT_FAMILIES,
            "census": "census",
        },
    )
    return census, window


# ----- Raw rows -----


def test_one_row_per_date_by_series_priority(make, http):
    lake = make()
    serve_session(http, WEEK[0], [bar("ACME", 10.0), bar("ACME", 9.0, series="BE")])
    serve_session(http, WEEK[1], [bar("ACME", 11.0, series="BE")])
    frame = lake.get_equity_prices("ACME", WEEK[0], WEEK[1])
    assert frame["series"].tolist() == ["EQ", "BE"]
    assert frame["series_selected_by"].tolist() == ["series_priority", "only_series"]
    assert frame["lineage_id"].nunique() == 1
    assert frame["pre_event_instrument_id"].equals(frame["instrument_id"])
    assert frame.attrs["dsc_frame"] == "equity_prices"
    assert set(frame.attrs["versions"]) == {"parser", "factors", "coverage", "identity", "lineage"}
    be_first = lake.get_equity_prices("ACME", WEEK[0], WEEK[0], series_priority=("BE", "EQ"))
    assert be_first["close"].tolist() == [9.0]
    assert to_wide(frame, "close")["ACME"].tolist() == [10.0, 11.0]


@pytest.mark.parametrize("method", ["get_equity_prices", "get_nse_equity_prices"])
def test_nse_price_quality_preserves_published_values_in_raw_and_pinned_reads(make, http, method):
    first, last = WEEK[:2]
    serve_session(http, first, [bar("ACME", 10, open="", low=0, last=9.8)])
    serve_session(http, last, [bar("ACME", 12, open=8, high=11, low=9, last=10.5)])
    lake = make()
    read = getattr(lake, method)
    raw = read("ACME", first, last)
    pin = lake.snapshot_nse_equity_prices(first, last)
    flagged = read("ACME", first, last, snapshot_id=pin, price_quality="flag")
    assert "published_open" not in raw and "backtest_eligible" not in raw
    pd.testing.assert_frame_equal(raw, flagged[raw.columns])
    assert pd.isna(flagged.loc[0, "published_open"]) and flagged.loc[0, "published_low"] == 0
    assert pd.isna(flagged.loc[0, "low"])
    assert flagged[["published_close", "published_last"]].values.tolist() == [
        [10, 9.8],
        [12, 10.5],
    ]
    assert flagged["price_quality_reasons"].tolist() == [
        "missing:open;nonpositive:low",
        "outside_high_low:open;outside_high_low:close",
    ]
    assert flagged["backtest_eligible"].tolist() == [False, False]
    with pytest.raises(PriceQualityError, match=f"{last} ACME .*outside_high_low:close") as error:
        read("ACME", first, last, cache="offline", price_quality="strict")
    assert (
        error.value.rows["price_quality_reasons"].tolist()
        == flagged["price_quality_reasons"].tolist()
    )


def test_strict_price_quality_checks_the_selected_equity_series(make, http):
    day = WEEK[0]
    serve_session(http, day, [bar("ACME", 10), bar("ACME", 9, series="BE", open=0)])
    lake = make()
    bars = lake.get_equity_prices("ACME", day, day, price_quality="strict")
    assert bars["series"].item() == "EQ" and bars["backtest_eligible"].item()
    with pytest.raises(PriceQualityError, match="nonpositive:open"):
        lake.get_equity_prices(
            "ACME", day, day, series_priority=("BE", "EQ"), price_quality="strict"
        )


def test_skipped_sessions_are_recorded(make, http):
    serve_session(http, WEEK[0], [bar("ACME", 10.0)])
    serve_session(http, WEEK[2], [bar("ACME", 12.0)])
    frame = make().get_equity_prices("ACME", WEEK[0], WEEK[2], on_error="skip")
    assert len(frame) == 2 and frame.attrs["skipped_sessions"] == [WEEK[1]]
    assert "after_unverified_session" in frame["quality_flags"].iloc[1]
    assert "after_unverified_session" not in frame["quality_flags"].iloc[0]


def test_equal_priority_candidates_raise(make, http):
    lake = make()
    serve_session(http, WEEK[0], [bar("ACME", 10.0), bar("ACMEX", 10.0)])
    with pytest.raises(AmbiguousIdentityError, match="one row per date"):
        lake.get_equity_prices(ACME, WEEK[0], WEEK[0], by="isin")


def test_bse_or_mixed_exchanges_raise_a_migration_error(make):
    lake = make()
    for identifiers in ("BSE:ACME", ["NSE:ACME", "BSE:ACME"]):
        with pytest.raises(MigrationError, match="get_yahoo_prices"):
            lake.get_equity_prices(identifiers, WEEK[0], WEEK[0])


def test_get_stock_prices_is_a_deprecated_alias_keeping_the_adjusted_meaning(make, http):
    serve_bonus_week(http)
    lake = make(*coverage_facts())
    with pytest.warns(FutureWarning, match="adj_close"):
        frame = lake.get_stock_prices("ACME", WEEK[0], WEEK[-1])
    assert frame.attrs["dsc_frame"] == "equity_prices"
    assert set(frame["convention"]) == {"split_adjusted"}
    assert frame["adj_close"].tolist() == [100.0] * 5
    assert frame["close"].tolist() == [200.0] * 3 + [100.0] * 2
    with pytest.warns(FutureWarning):
        tr = lake.get_stock_prices(
            "ACME", WEEK[0], WEEK[-1], adjust="total_return", on_unverified_coverage="flag"
        )
    assert set(tr["convention"]) == {"total_return"}
    assert set(tr["action_coverage"]) == {"unverified"}  # no dividend census
    with pytest.warns(FutureWarning):
        named = lake.get_stock_prices(
            {"symbol": "ACME"}, WEEK[0], WEEK[-1], adjust="split_adjusted"
        )
    pd.testing.assert_frame_equal(named, frame)


def test_get_stock_prices_refuses_what_only_yahoo_had(make):
    lake = make()
    for call in (
        lambda: lake.get_stock_prices(["ACME", "BSE:ACME"], WEEK[0], WEEK[0]),
        lambda: lake.get_stock_prices("ACME", WEEK[0], WEEK[0], quarantine="keep"),
        lambda: lake.get_stock_prices("ACME", WEEK[0], WEEK[0], as_of="2024-07-04"),
    ):
        with pytest.raises(MigrationError, match="get_yahoo_prices"):
            call()


def test_get_stock_prices_keeps_the_coverage_gate(make, http):
    serve_bonus_week(http)
    lake = make()
    with pytest.warns(FutureWarning), pytest.raises(ActionCoverageError):
        lake.get_stock_prices("ACME", WEEK[0], WEEK[-1], on_unverified_coverage="raise")


def test_publication_time_comes_from_the_approved_rule_never_the_lake(make, http, clock):
    serve_session(http, WEEK[0], [bar("ACME", 10.0)])
    unknown = make().get_equity_prices("ACME", WEEK[0], WEEK[0])
    assert pd.isna(unknown["source_available_at"].item())
    assert unknown["source_availability_basis"].item() == "unknown"
    assert unknown["lake_committed_at"].notna().all()
    with pytest.raises(SourceAvailabilityUnknownError):
        make().get_equity_prices(
            "ACME",
            WEEK[0],
            WEEK[0],
            known_at="2025-01-01T00:00:00Z",
            replay="assume_original",
        )
    flagged = make().get_equity_prices(
        "ACME",
        WEEK[0],
        WEEK[0],
        known_at="2025-01-01T00:00:00Z",
        replay="assume_original",
        on_unresolved="flag",
    )
    assert flagged["known_at_status"].item() == "source_availability_unknown"
    lake = make(publication_rule())
    known = lake.get_equity_prices("ACME", WEEK[0], WEEK[0])
    assert known["source_available_at"].item() == pd.Timestamp("2024-07-03 18:30", tz=UTC)
    assert known.attrs["evidence_facts"].keys() == {"pub_rule"}
    early = lake.get_equity_prices(
        "ACME",
        WEEK[0],
        WEEK[0],
        known_at="2024-07-03T18:00:00Z",
        replay="assume_original",
    )
    assert early.empty


def test_pre_2011_rows_resolve_through_an_approved_alias(make, http):
    serve_session(http, "2010-06-01", [bar("ACME", 100.0, isin=None)], with_isin=False)
    with pytest.raises(UnknownIdentityError, match="on_unresolved='flag'") as refused:
        make().get_equity_prices("ACME", "2010-06-01", "2010-06-01")
    assert "identity=" not in str(refused.value)
    lake = make(alias("acme_eq", ACME, "ACME", "EQ", "2005-01-01", "2011-06-21"))
    row = lake.get_equity_prices("ACME", "2010-06-01", "2010-06-01").iloc[0]
    assert row["isin"] == ACME and row["identity_basis"] == "approved_alias"
    assert row["identity_fact_id"] == "acme_eq"
    by_isin = lake.get_equity_prices(ACME, "2010-06-01", "2010-06-01", by="isin")
    assert by_isin["close"].tolist() == [100.0]


def test_a_series_move_needs_its_own_alias(make, http):
    serve_session(http, "2010-06-01", [bar("ACME", 100.0, isin=None)], with_isin=False)
    serve_session(http, "2010-06-02", [bar("ACME", 101.0, series="BE", isin=None)], with_isin=False)
    eq_only = make(alias("acme_eq", ACME, "ACME", "EQ", "2005-01-01", "2010-06-01"))
    with pytest.raises(UnknownIdentityError):
        eq_only.get_equity_prices(ACME, "2010-06-01", "2010-06-02", by="isin")
    lake = make(
        alias("acme_eq", ACME, "ACME", "EQ", "2005-01-01", "2010-06-01"),
        alias("acme_be", ACME, "ACME", "BE", "2010-06-02", "2011-06-21"),
    )
    frame = lake.get_equity_prices(ACME, "2010-06-01", "2010-06-02", by="isin")
    assert frame["series"].tolist() == ["EQ", "BE"]
    assert frame["identity_fact_id"].tolist() == ["acme_eq", "acme_be"]


def test_a_reviewed_closed_session_is_not_fetched(make, http):
    serve_session(http, "2010-06-01", [bar("ACME", 100.0, isin=None)], with_isin=False)
    closed = fact("s_0602", "session", {"segment": "CM", "date": "2010-06-02", "status": "closed"})
    lake = make(alias("acme_eq", ACME, "ACME", "EQ", "2005-01-01", "2011-06-21"), closed)
    frame = lake.get_equity_prices("ACME", "2010-06-01", "2010-06-02")
    assert len(frame) == 1
    assert not any("02062010" in url.upper() or "02JUN2010" in url.upper() for url in http.calls)
    assert "s_0602" in frame.attrs["evidence_facts"]


# ----- Adjustment and coverage -----


def test_strict_adjusted_rows_without_coverage_raise_unless_flagged(make, http):
    serve_bonus_week(http)
    lake = make()
    with pytest.raises(ActionCoverageError, match="exchange_ledger_only"):
        lake.get_equity_prices(
            "ACME", WEEK[0], WEEK[-1], adjust="split_adjusted", on_unverified_coverage="raise"
        )
    frame = lake.get_equity_prices(
        "ACME", WEEK[0], WEEK[-1], adjust="split_adjusted", on_unverified_coverage="flag"
    )
    assert frame["adj_close"].tolist() == [100.0] * 5
    assert frame["close"].tolist() == [200.0] * 3 + [100.0] * 2
    assert set(frame["action_coverage"]) == {"exchange_ledger_only"}
    assert frame.attrs["ledger_symbols"] == ["ACME"]
    with pytest.raises(IncompatibleAdjustmentError, match="adjust="):
        lake.get_adjusted_prices("NSE:ACME", WEEK[0], WEEK[-1], prices=frame, price_basis="raw")


def test_several_symbols_are_adjusted_each_on_its_own_ledger(make, http, make_lake, clock):
    serve_bonus_week(http)
    for day in WEEK:
        serve_session(
            http,
            day,
            [bar("ACME", 200.0 if day < "2024-07-08" else 100.0), bar("BETA", 50.0, isin=BETA)],
        )
    http.payloads[f"{ACTIONS_URL}?index=equities&symbol=BETA&"] = b"[]"
    http.payloads[f"{ANNOUNCEMENTS_URL}?index=equities&symbol=BETA&"] = b"[]"
    lake = equity_lake(
        make_lake,
        clock,
        http,
        CalendarFiles(),
        listing={
            "ACME": [{"series": "EQ", "isin": ACME}],
            "BETA": [{"series": "EQ", "isin": BETA}],
        },
        equity_evidence=evidence(),
    )
    frame = lake.get_equity_prices(
        ["ACME", "BETA"],
        WEEK[0],
        WEEK[-1],
        adjust="split_adjusted",
        on_unverified_coverage="flag",
    )
    wide = to_wide(frame, "adj_close")
    assert wide["ACME"].tolist() == [100.0] * 5 and wide["BETA"].tolist() == [50.0] * 5
    assert frame.attrs["ledger_symbols"] == ["ACME", "BETA"]


def test_approved_coverage_with_its_census_makes_rows_verified(make, http):
    serve_bonus_week(http)
    lake = make(*coverage_facts())
    frame = lake.get_equity_prices("ACME", WEEK[0], WEEK[-1], adjust="split_adjusted")
    assert set(frame["action_coverage"]) == {"verified"}
    assert set(frame["coverage_fact_ids"]) == {"cover;census"}
    assert {"cover", "census"} <= set(frame.attrs["evidence_facts"])


@pytest.mark.parametrize(
    ("options", "anchor", "reason"),
    [
        ({"verified_through": "2024-07-05"}, None, "anchor_after_verified_through"),
        ({"census_families": ["split"]}, None, "census_families_missing"),
        ({"verified_through": "2025-12-31"}, "2025-02-03", "census_years_missing"),
    ],
)
def test_coverage_that_does_not_reach_the_horizon_is_unverified(
    make, http, options, anchor, reason
):
    serve_bonus_week(http)
    if anchor:
        serve_session(http, anchor, [bar("ACME", 100.0)])
    lake = make(*coverage_facts(**options))
    frame = lake.get_equity_prices(
        "ACME",
        WEEK[0],
        WEEK[-1],
        adjust="split_adjusted",
        anchor=anchor,
        on_unverified_coverage="flag",
    )
    assert set(frame["action_coverage"]) == {"unverified"}
    assert all(r.startswith(reason) for r in frame["coverage_reason"])


def test_an_unresolved_factor_blocks_coverage_before_its_ex_date(make, http):
    http.payloads[f"{ACTIONS_URL}?index=equities&symbol=ACME&"] = json.dumps(
        [record("Rights 1:4 @ Premium Rs 90/-", "08-Jul-2024", isin=ACME)]
    ).encode()
    http.payloads[f"{ANNOUNCEMENTS_URL}?index=equities&symbol=ACME&"] = b"[]"
    for day in WEEK:
        serve_session(http, day, [bar("ACME", 200.0)])
    lake = make(*coverage_facts())
    frame = lake.get_equity_prices(
        "ACME",
        WEEK[0],
        WEEK[-1],
        adjust="split_adjusted",
        on_unresolved="flag",
        on_unverified_coverage="flag",
    )
    status = frame.set_index("date")["action_coverage"]
    assert frame["continuity_break"].tolist() == [False, False, False, True, False]
    assert status[:"2024-07-05"].eq("unverified").all()
    assert status["2024-07-08":].eq("verified").all()
    early = lake.get_equity_prices(
        "ACME",
        WEEK[0],
        WEEK[-1],
        adjust="split_adjusted",
        anchor=WEEK[0],
        on_unresolved="flag",
        on_unverified_coverage="flag",
    ).set_index("date")
    assert early.loc[WEEK[0], "action_coverage"] == "verified"
    assert early.loc["2024-07-08":, "action_coverage"].eq("unverified").all()
    assert early.loc["2024-07-08":, "coverage_reason"].eq("unresolved_factor:2024-07-08").all()


def test_rows_after_an_early_anchor_need_coverage_up_to_the_row(make, http):
    serve_bonus_week(http)
    lake = make(*coverage_facts(verified_through="2024-07-05"))
    frame = lake.get_equity_prices(
        "ACME",
        WEEK[0],
        WEEK[-1],
        adjust="split_adjusted",
        anchor=WEEK[0],
        on_unverified_coverage="flag",
    ).set_index("date")
    assert frame.loc[:"2024-07-05", "action_coverage"].eq("verified").all()
    assert frame.loc["2024-07-08":, "action_coverage"].eq("unverified").all()
    assert frame.loc["2024-07-08":, "coverage_reason"].eq("row_after_verified_through").all()
    assert frame.loc["2024-07-08":, "adj_close"].eq(200.0).all()  # rescaled to the anchor


def test_factor_availability_spans_the_row_and_anchor_either_way():
    public = pd.Timestamp("2024-07-01T12:00:00Z")
    factors = pd.DataFrame(
        {
            "ex_date": [pd.Timestamp("2024-07-08")],
            "status": ["applied"],
            "in_convention": [True],
            "factor_available_at": [public],
        }
    )
    dates = pd.to_datetime(WEEK)
    late = equity_coverage.factor_availability(dates, pd.Timestamp(WEEK[-1]), factors)
    early = equity_coverage.factor_availability(dates, pd.Timestamp(WEEK[0]), factors)
    assert [pd.notna(t) for t in late] == [True, True, True, False, False]
    assert [pd.notna(t) for t in early] == [False, False, False, True, True]


def test_an_isin_change_needs_an_approved_lineage_to_adjust_across(make, http):
    for day in WEEK:
        isin = BETA if day < "2024-07-08" else GAMMA
        serve_session(http, day, [bar("ACME", 50.0, isin=isin)])
    http.payloads[f"{ACTIONS_URL}?index=equities&symbol=ACME&"] = b"[]"
    http.payloads[f"{ANNOUNCEMENTS_URL}?index=equities&symbol=ACME&"] = b"[]"
    with pytest.raises(AmbiguousIdentityError, match="several ISINs.*on_unresolved='flag'"):
        make().get_equity_prices("ACME", WEEK[0], WEEK[-1])
    link = fact(
        "lin",
        "security_lineage",
        {
            "pre_isin": BETA,
            "post_isin": GAMMA,
            "effective_at": "2024-07-08",
            "relationship": "isin_change",
        },
    )
    lake = make(link)
    raw = lake.get_equity_prices(GAMMA, WEEK[0], WEEK[-1], by="isin")
    assert len(raw) == 2
    both = lake.get_equity_prices(
        "ACME",
        WEEK[0],
        WEEK[-1],
        adjust="split_adjusted",
        on_unresolved="flag",
        on_unverified_coverage="flag",
    )
    assert both["lineage_id"].nunique() == 1
    assert both["adj_close"].notna().all()


# ----- Identity helpers -----


def test_lineage_ids_join_chains_and_stay_stable():
    links = [
        SecurityLineage(BETA, GAMMA, date(2010, 1, 1), "face_value_split", "l1"),
        SecurityLineage(GAMMA, ACME, date(2015, 1, 1), "isin_change", "l2"),
    ]
    table = lineage_table(links)
    assert len(set(table.values())) == 1 and table == lineage_table(links[::-1])
    assert lineage_of("INE999Z01011", table) != table[ACME]
    assert bridging_fact(links, BETA, GAMMA, date(2012, 1, 1)).fact_id == "l1"
    assert bridging_fact(links, BETA, GAMMA, date(2009, 1, 1)) is None


def test_two_aliases_claiming_one_isin_on_one_day_raise():
    found = evidence(
        alias("a1", ACME, "ACME", "EQ", "2005-01-01", "2006-12-31"),
        alias("a2", ACME, "ACME", "BE", "2006-06-01", "2007-12-31"),
    )
    aliases = identity_aliases(found)
    assert [a.fact_id for a in aliases_on(aliases, date(2005, 6, 1))] == ["a1"]
    with pytest.raises(AmbiguousIdentityError, match="both claim"):
        aliases_on(aliases, date(2006, 7, 1))


def test_disagreeing_session_facts_raise():
    found = evidence(
        fact("s1", "session", {"segment": "CM", "date": "2005-01-26", "status": "closed"}),
        fact("s2", "session", {"segment": "CM", "date": "2005-01-26", "status": "open"}),
    )
    with pytest.raises(AmbiguousIdentityError, match="disagree"):
        session_facts(found)


# ----- Pins -----


def test_an_adjusted_pin_reproduces_and_names_what_no_longer_matches(make, http, monkeypatch):
    serve_bonus_week(http)
    lake = make(*coverage_facts())
    first = lake.get_equity_prices("ACME", WEEK[0], WEEK[-1], adjust="split_adjusted")
    pin = lake.snapshot_adjusted_equity_prices(
        "ACME", WEEK[0], WEEK[-1], convention="split_adjusted"
    )
    http.payloads.clear()
    again = lake.get_equity_prices(
        "ACME", WEEK[0], WEEK[-1], adjust="split_adjusted", snapshot_id=pin
    )
    pd.testing.assert_frame_equal(
        first.drop(columns=["lake_committed_at"]), again.drop(columns=["lake_committed_at"])
    )
    with pytest.raises(HistoryUnavailableError, match="adjust="):
        lake.get_equity_prices("ACME", WEEK[0], WEEK[-1], adjust="total_return", snapshot_id=pin)
    with pytest.raises(HistoryUnavailableError, match="anchor"):
        lake.get_equity_prices(
            "ACME",
            WEEK[0],
            WEEK[-1],
            adjust="split_adjusted",
            anchor=WEEK[2],
            snapshot_id=pin,
        )
    terms = ReviewedTerms(
        "NSE:ACME", pd.Timestamp("2024-07-08").date(), "rights", "r", "u", "a" * 64, 0.9
    )
    with pytest.raises(HistoryUnavailableError, match="reviewed_terms"):
        lake.get_equity_prices(
            "ACME",
            WEEK[0],
            WEEK[-1],
            adjust="split_adjusted",
            reviewed_terms=[terms],
            snapshot_id=pin,
        )
    monkeypatch.setattr(equity_coverage, "COVERAGE_VERSION", "coverage-x")
    import dsc_datalake.data_lake as module

    monkeypatch.setattr(module, "COVERAGE_VERSION", "coverage-x")
    with pytest.raises(HistoryUnavailableError, match="coverage version"):
        lake.get_equity_prices("ACME", WEEK[0], WEEK[-1], adjust="split_adjusted", snapshot_id=pin)


def test_a_pin_whose_evidence_fact_changed_is_refused(make, http, make_lake, clock):
    serve_bonus_week(http)
    census, window = coverage_facts()
    lake = make(census, window)
    lake.get_equity_prices("ACME", WEEK[0], WEEK[-1], adjust="split_adjusted")
    pin = lake.snapshot_adjusted_equity_prices(
        "ACME", WEEK[0], WEEK[-1], convention="split_adjusted"
    )
    _, shorter = coverage_facts(verified_through="2024-07-05")
    changed = make(census, shorter)
    with pytest.raises(HistoryUnavailableError, match="evidence manifest"):
        changed.get_equity_prices(
            "ACME", WEEK[0], WEEK[-1], adjust="split_adjusted", snapshot_id=pin
        )


def test_a_raw_pin_reads_raw_only(make, http):
    serve_bonus_week(http)
    lake = make()
    lake.get_equity_prices("ACME", WEEK[0], WEEK[-1])
    raw_pin = lake.snapshot_nse_equity_prices(WEEK[0], WEEK[-1])
    assert len(lake.get_equity_prices("ACME", WEEK[0], WEEK[-1], snapshot_id=raw_pin)) == 5
    with pytest.raises(ValueError, match="snapshot_adjusted_equity_prices"):
        lake.get_equity_prices(
            "ACME", WEEK[0], WEEK[-1], adjust="split_adjusted", snapshot_id=raw_pin
        )
    none_pin = lake.snapshot_adjusted_equity_prices("ACME", WEEK[0], WEEK[-1], convention="none")
    assert lake.snapshot_info(none_pin)["components"]["corporate_action_observations"] is None


def test_known_at_drops_factors_whose_inputs_were_not_public(make, http):
    serve_bonus_week(http)
    lake = make(publication_rule())
    moment = datetime(2024, 7, 5, 12, tzinfo=UTC)
    frame = lake.get_equity_prices(
        "ACME",
        WEEK[0],
        WEEK[2],
        adjust="split_adjusted",
        anchor=WEEK[2],
        known_at=moment,
        replay="assume_original",
        on_unresolved="flag",
        on_unverified_coverage="flag",
    )
    assert frame["date"].max() <= pd.Timestamp(WEEK[1])
    assert frame["adj_close"].tolist() == frame["close"].tolist()


def test_known_at_uses_the_archive_vintage_committed_by_cutoff(make, http, clock):
    day = WEEK[0]
    lake = make(publication_rule())
    serve_session(http, day, [bar("ACME", 10.0)])
    lake.get_equity_prices("ACME", day, day)
    before_correction = clock()
    clock.advance(days=10)
    serve_session(http, day, [bar("ACME", 12.0)])
    assert lake.get_equity_prices("ACME", day, day, cache="refresh")["close"].item() == 12.0
    earlier = lake.get_equity_prices("ACME", day, day, known_at=before_correction)
    assert earlier["close"].item() == 10.0
    assert earlier["known_at_status"].item() == "observed"
    assert earlier["replay_available_at"].item() <= before_correction
    assert earlier["source_available_at"].isna().all()
    later = lake.get_equity_prices("ACME", day, day, known_at=clock())
    assert later["close"].item() == 12.0


def test_known_at_cannot_invent_a_pre_capture_archive(make, http):
    day = WEEK[0]
    lake = make(publication_rule())
    serve_session(http, day, [bar("ACME", 12.0)])
    lake.get_equity_prices("ACME", day, day)
    cutoff = "2024-07-04T12:00:00Z"
    with pytest.raises(HistoryUnavailableError):
        lake.get_equity_prices("ACME", day, day, known_at=cutoff)


def test_cash_accounting_returns_through_the_lake(make, http):
    """A Rs 2 dividend on 5 Jul and a 1:1 bonus on 8 Jul, read as returns a holder earned."""
    http.payloads[f"{ACTIONS_URL}?index=equities&symbol=ACME&"] = json.dumps(
        [
            record("Dividend - Rs 2 Per Share", "05-Jul-2024", isin=ACME),
            record("Bonus 1:1", "08-Jul-2024", isin=ACME),
        ]
    ).encode()
    http.payloads[f"{ANNOUNCEMENTS_URL}?index=equities&symbol=ACME&"] = b"[]"
    closes = dict(zip(WEEK, [200.0, 204.0, 200.0, 101.0, 102.0], strict=True))
    previous = dict(zip(WEEK, [200.0, 200.0, 204.0, 200.0, 101.0], strict=True))
    for day in WEEK:
        serve_session(http, day, [bar("ACME", closes[day], prev=previous[day])])
    lake = make()
    out = lake.get_equity_returns("ACME", WEEK[0], WEEK[-1], on_unverified_coverage="flag")
    assert out["date"].dt.strftime("%Y-%m-%d").tolist() == WEEK
    assert np.isnan(out["total_return"].iloc[0])
    assert out["total_return"].iloc[1:].tolist() == pytest.approx(
        [204 / 200 - 1, (200 + 2) / 204 - 1, 2 * 101 / 200 - 1, 102 / 101 - 1]
    )
    assert out["dividend_yield"].iloc[1:].tolist() == pytest.approx([0, 2 / 204, 0, 0])
    assert {"continuity_break", "action_coverage", "coverage_reason"} <= set(out.columns)


def test_cash_accounting_returns_take_both_conventions_from_one_read(make, http, monkeypatch):
    serve_bonus_week(http)
    lake = make(publication_rule())
    calls = []
    original = type(lake).get_equity_prices

    def counted(self, *args, **kwargs):
        calls.append(kwargs.get("adjust"))
        return original(self, *args, **kwargs)

    monkeypatch.setattr(type(lake), "get_equity_prices", counted)
    out = lake.get_equity_returns("ACME", WEEK[0], WEEK[-1], on_unverified_coverage="flag")
    assert calls == ["total_return"]  # one ledger read, so a split can't become a dividend
    assert out["total_return"].iloc[1:].tolist() == pytest.approx([0, 0, 0, 0])
    assert out.attrs["dsc_frame"] == "equity_returns"
    assert not {"split_price_factor", "split_continuity_break", "factor_available_at"} & set(
        out.columns
    )
    replay = lake.get_equity_returns(
        "ACME",
        WEEK[0],
        WEEK[-1],
        known_at="2024-07-12T00:00:00Z",
        replay="assume_original",
        on_unresolved="flag",
        on_unverified_coverage="flag",
    )
    # The fixture can't prove when the bonus became public, so under known_at it is a break:
    # no return on its ex-date rather than a guessed one.
    got = replay["total_return"].tolist()
    assert got[1:3] == pytest.approx([0, 0]) and np.isnan(got[3]) and got[4] == pytest.approx(0)
