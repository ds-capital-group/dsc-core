"""DSC-69: the default adjusted call must be usable before a stock is reviewed.

The library currently takes the second option, provisionally. The first test passes under either:
- keep raising, with approved coverage packaged for a first set of stocks; or
- return rows labelled `exchange_ledger_only`, with a warning.
Whatever is chosen, an unresolved corporate action must still raise.
"""

import json

import pandas as pd
import pytest
from corporate_action_fixtures import FakeHttp, record
from evidence_fixtures import evidence, fact
from nse_equity_fixtures import ACME, CalendarFiles, bar, equity_lake, serve_session
from quant_readiness_fixtures import signals_of

from dsc_datalake import (
    ActionCoverageError,
    ActionCoverageWarning,
    UnresolvedAdjustmentError,
    load_equity_evidence,
)
from dsc_datalake.datasets.equity_coverage import NEEDED_FAMILIES, coverage_windows
from dsc_datalake.datasets.equity_identity import lineage_table, security_lineages
from dsc_datalake.sources.nse_corporate_actions import ACTIONS_URL, ANNOUNCEMENTS_URL

WEEK = ["2024-07-03", "2024-07-04", "2024-07-05", "2024-07-08", "2024-07-09"]
CONVENTIONS = sorted(NEEDED_FAMILIES)
BONUS = record("Bonus 1:1", "08-Jul-2024", isin=ACME)
RIGHTS = record("Rights 1:4 @ Premium Rs 90/-", "08-Jul-2024", isin=ACME)


@pytest.fixture
def make(make_lake, clock):
    def build(action, *facts, found=None):
        http = FakeHttp()
        http.payloads[f"{ACTIONS_URL}?index=equities&symbol=ACME&"] = json.dumps([action]).encode()
        http.payloads[f"{ANNOUNCEMENTS_URL}?index=equities&symbol=ACME&"] = b"[]"
        for day in WEEK:
            serve_session(http, day, [bar("ACME", 200.0 if day < "2024-07-08" else 100.0)])
        return equity_lake(
            make_lake,
            clock,
            http,
            CalendarFiles(),
            listing={"ACME": [{"series": "EQ", "isin": ACME}]},
            equity_evidence=found or evidence(*facts),
        )

    return build


def coverage(convention):
    """Approved coverage of ACME in 2024 for every event family the convention needs."""
    families = sorted(NEEDED_FAMILIES[convention])
    census = {
        "isin": ACME,
        "sources_searched": ["issuer annual reports"],
        "years_from": 2024,
        "years_to": 2024,
        "families": families,
        "issuer_reconciliation": "share capital reconciled",
        "negative_evidence_method": "no other event in the annual report",
        "review_cutoff": "2026-10-01",
    }
    window = {
        "isin": ACME,
        "verified_from": "2024-01-01",
        "verified_through": "2024-12-31",
        "families": families,
        "census": "census",
    }
    return fact("census", "action_census", census), fact("cover", "action_coverage", window)


def approved_set(found, convention) -> list:
    """Packaged coverage that can really make rows `verified`: families, census and years."""
    needed = set(NEEDED_FAMILIES[convention])
    return [
        w
        for w in coverage_windows(found, lineage_table(security_lineages(found)))
        if needed <= w.families
        and needed <= w.census_families
        and w.census_years is not None
        and w.census_years[0] <= w.verified_from.year
        and w.verified_through.year <= w.census_years[1]
    ]


@pytest.mark.parametrize("convention", CONVENTIONS)
def test_the_default_adjusted_call_is_usable(make, convention):
    packaged = load_equity_evidence()
    if approved_set(packaged, convention):
        return  # decision 1: keep raising, with a first approved set
    lake = make(BONUS, found=packaged)
    found = signals_of(lambda: lake.get_equity_prices("ACME", WEEK[0], WEEK[-1], adjust=convention))
    assert found.error is None, f"the default call raised: {found.error}"
    assert set(found.result["action_coverage"]) == {"exchange_ledger_only"}
    assert found.result["adj_close"].round(6).tolist() == [100.0] * 5
    assert found.mentioning("coverage"), "unreviewed rows came back without a warning"


# ----- These pass today and must survive either decision -----


@pytest.mark.parametrize("convention", CONVENTIONS)
def test_approved_coverage_makes_the_default_call_work(make, convention):
    lake = make(BONUS, *coverage(convention))
    frame = lake.get_equity_prices("ACME", WEEK[0], WEEK[-1], adjust=convention)
    assert set(frame["action_coverage"]) == {"verified"}
    assert frame["adj_close"].round(6).tolist() == [100.0] * 5


@pytest.mark.parametrize("covered", [True, False], ids=["approved_coverage", "ledger_only"])
@pytest.mark.parametrize("convention", CONVENTIONS)
def test_an_unresolved_event_still_raises_by_default(make, convention, covered):
    lake = make(RIGHTS, *(coverage(convention) if covered else ()))
    with pytest.raises((UnresolvedAdjustmentError, ActionCoverageError)):
        lake.get_equity_prices("ACME", WEEK[0], WEEK[-1], adjust=convention)


def test_accepting_unreviewed_coverage_does_not_accept_an_unresolved_event(make):
    with pytest.raises(UnresolvedAdjustmentError):
        make(RIGHTS).get_equity_prices(
            "ACME", WEEK[0], WEEK[-1], adjust="split_adjusted", on_unverified_coverage="flag"
        )


def test_raw_prices_need_no_coverage(make):
    found = signals_of(lambda: make(BONUS).get_equity_prices("ACME", WEEK[0], WEEK[-1]))
    assert found.error is None and not found.mentioning("coverage")
    assert pd.Series(found.result["close"]).tolist() == [200.0] * 3 + [100.0] * 2


# ----- The provisional default: label and warn -----


def read(lake, **options):
    return lake.get_equity_prices("ACME", WEEK[0], WEEK[-1], adjust="split_adjusted", **options)


def test_the_default_warns_and_names_the_stock(make):
    with pytest.warns(ActionCoverageWarning, match="No reviewed action coverage for ACME"):
        read(make(BONUS))


def test_strict_and_silent_modes_stay_available(make):
    lake = make(BONUS)
    with pytest.raises(ActionCoverageError, match="exchange_ledger_only"):
        read(lake, on_unverified_coverage="raise")
    found = signals_of(lambda: read(lake, on_unverified_coverage="flag"))
    assert found.error is None and not found.mentioning("coverage")
    with pytest.raises(ValueError, match="on_unverified_coverage"):
        read(lake, on_unverified_coverage="ignore")


def test_reviewed_coverage_that_stops_short_still_raises_by_default(make):
    census, window = coverage("split_adjusted")
    window["payload"]["verified_through"] = "2024-07-05"
    with pytest.raises(ActionCoverageError, match="anchor_after_verified_through"):
        read(make(BONUS, census, window))


def test_verified_rows_give_no_warning(make):
    found = signals_of(lambda: read(make(BONUS, *coverage("split_adjusted"))))
    assert found.error is None and not found.mentioning("coverage")
