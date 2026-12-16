"""DSC-69: the default adjusted call must be usable before a stock is reviewed.

The library takes the second option. The first test passes under either:
- keep raising, with approved coverage packaged for a first set of stocks; or
- return rows labelled `exchange_ledger_only`, with a warning.
Whatever is chosen, an unresolved corporate action must still raise.
"""

import json

import pandas as pd
import pytest
from corporate_action_fixtures import FakeHttp, record
from evidence_fixtures import evidence, fact
from nse_calendar_fixtures import master_json
from nse_equity_fixtures import ACME, CalendarFiles, bar, equity_lake, serve_session
from quant_readiness_fixtures import signals_of

from dsc_datalake import (
    ActionCoverageError,
    ActionCoverageWarning,
    SourceError,
    UnresolvedAdjustmentError,
    load_equity_evidence,
)
from dsc_datalake.datasets.equity_coverage import (
    NEEDED_FAMILIES,
    coverage_windows,
    weekends_closed_by_price,
)
from dsc_datalake.datasets.equity_identity import lineage_table, security_lineages
from dsc_datalake.sources.nse_corporate_actions import ACTIONS_URL, ANNOUNCEMENTS_URL
from dsc_datalake.sources.nse_exchange_calendar import master_url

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


# ----- The default: label and warn -----


def read(lake, **options):
    return lake.get_equity_prices("ACME", WEEK[0], WEEK[-1], adjust="split_adjusted", **options)


def test_the_default_warns_and_names_the_stock(make):
    with pytest.warns(ActionCoverageWarning, match="No complete reviewed coverage for ACME"):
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


# ----- Reads that couldn't be adjusted, and weekends nobody reviewed -----


@pytest.mark.parametrize("convention", CONVENTIONS)
def test_prices_without_an_action_list_are_never_called_adjusted(make, convention):
    """`on_error="skip"` skips the missing list, which leaves the bonus in the prices."""
    lake = make(BONUS)
    lake.get_equity_prices("ACME", WEEK[0], WEEK[-1])  # prices only, so the list isn't stored
    options = {"adjust": convention, "cache": "offline", "on_error": "skip"}
    options["on_unresolved"] = "flag"  # the fixture's prices also restate the previous close
    with pytest.raises(ActionCoverageError, match="action_list_unavailable"):
        lake.get_equity_prices("ACME", WEEK[0], WEEK[-1], **options)
    frame = lake.get_equity_prices(
        "ACME", WEEK[0], WEEK[-1], on_unverified_coverage="flag", **options
    )
    assert set(frame["action_coverage"]) == {"unverified"}
    assert set(frame["coverage_reason"]) == {"action_list_unavailable"}


AFTER_REVIEW = ["2026-12-10", "2026-12-11", "2026-12-14", "2026-12-15"]  # Thu to Tue


def pin_old_calendar_review(monkeypatch):
    """Keep the calendar review at 2026-10-19 so these late-2026 dates stay unreviewed."""
    from datetime import date

    from dsc_datalake import data_lake
    from dsc_datalake.sources import nse_calendar_evidence

    for module in (nse_calendar_evidence, data_lake):
        monkeypatch.setattr(module, "EXCEPTIONS_REVIEWED_THROUGH", date(2026, 10, 19))


@pytest.fixture
def unreviewed_weekend(make_lake, clock, monkeypatch):
    pin_old_calendar_review(monkeypatch)

    def build(*facts, monday_prev=100.0):
        clock.set_india_time(2026, 12, 15, 20)
        http, files = FakeHttp(), CalendarFiles()
        for kind in ("trading", "clearing"):
            files.payloads[master_url(kind, 2026)] = master_json([("25-Dec-2026", "Christmas")])
        http.payloads[f"{ACTIONS_URL}?index=equities&symbol=ACME&"] = b"[]"
        http.payloads[f"{ANNOUNCEMENTS_URL}?index=equities&symbol=ACME&"] = b"[]"
        for day in AFTER_REVIEW:
            previous = monday_prev if day == "2026-12-14" else 100.0
            serve_session(http, day, [bar("ACME", 100.0, prev=previous)])
        return equity_lake(
            make_lake,
            clock,
            http,
            files,
            listing={"ACME": [{"series": "EQ", "isin": ACME}]},
            equity_evidence=evidence(*facts),
        )

    return build


def read_weekend(lake, **options):
    return lake.get_equity_prices(
        "ACME", AFTER_REVIEW[0], AFTER_REVIEW[-1], adjust="split_adjusted", **options
    )


def test_a_weekend_the_prices_show_closed_warns_instead_of_raising(unreviewed_weekend):
    with pytest.warns(ActionCoverageWarning, match="ACME"):
        frame = read_weekend(unreviewed_weekend())
    assert set(frame["action_coverage"]) == {"exchange_ledger_only"}


def test_a_weekend_the_prices_show_trading_on_still_raises(unreviewed_weekend):
    """Monday's previous close isn't Friday's close, so a weekend session may be missing."""
    with pytest.raises(ActionCoverageError, match="unverified_session"):
        read_weekend(unreviewed_weekend(monday_prev=103.0))


def test_an_unreviewed_weekend_is_never_verified(unreviewed_weekend):
    census, window = coverage("split_adjusted")
    for found in (census, window):
        for name, value in found["payload"].items():
            if isinstance(value, str) and value.startswith("2024-"):
                found["payload"][name] = value.replace("2024-", "2026-")
            elif value == 2024:
                found["payload"][name] = 2026
    frame = read_weekend(unreviewed_weekend(census, window), on_unverified_coverage="flag")
    assert frame["action_coverage"].tolist() == ["exchange_ledger_only"] * 2 + ["verified"] * 2
    assert frame["coverage_reason"].iloc[0] == "unreviewed_weekend:2026-12-12"
    with pytest.raises(ActionCoverageError):
        read_weekend(unreviewed_weekend(census, window), on_unverified_coverage="raise")


def test_a_failed_action_list_download_is_not_called_adjusted(make):
    lake = make(BONUS)
    source = lake._find("corporate_action_observations")[1]
    source.fetch = lambda request: (_ for _ in ()).throw(SourceError("NSE HTTP 403"))
    with pytest.raises(ActionCoverageError, match="action_list_unavailable"):
        lake.get_equity_prices(
            "ACME",
            WEEK[0],
            WEEK[-1],
            adjust="split_adjusted",
            on_error="skip",
            on_unresolved="flag",
        )


def test_only_unproven_weekends_are_settled_by_prices():
    """A weekday without a file and a file NSE lost are missing sessions, whatever prices say."""
    bars = pd.DataFrame(
        {
            "date": pd.to_datetime(["2024-07-04", "2024-07-09"]),
            "close": [100.0, 101.0],
            "prev_close": [99.0, 100.0],
        }
    )
    days = ["2024-07-05", "2024-07-06", "2024-07-07"]  # Friday to Sunday
    status = ["archive_missing_calendar_unknown", "calendar_unknown_not_stored"]
    sessions = pd.DataFrame(
        {"date": pd.to_datetime(days), "file_status": [*status, "provider_gap_reviewed"]}
    )
    assert weekends_closed_by_price(bars, sessions) == {pd.Timestamp("2024-07-06")}
