"""DSC-76: the daily refresh, its alerts, and the check that stops a forecast on bad inputs.

**Proposed, provisional contract** (nothing below exists yet), in `dsc_datalake.daily_refresh`:

- `refresh_daily(lake, symbols, *, start, alert, retry_wait_seconds=...) -> status` fetches
  everything missing from `start` to the latest finished session: prices, calendar and corporate
  actions. Problems are returned and alerted, never raised, so one bad stock can't stop the job.
- `status` has `session` (the latest finished session), `ready`, `problems` (a list of text)
  and `snapshot_id`, which `get_equity_prices(..., adjust="split_adjusted")` can read.
- `require_ready(lake, symbols) -> status` is what a forecast calls first. It raises
  `NotReadyError` unless a ready run is stored for the latest finished session.
- `check_refresh_ran(lake, symbols, *, alert)` runs separately and alerts when there is no run
  for that session, which the job itself can't do if it never started.
- `refresh_history(lake) -> DataFrame`: one row per run, with `session`, `ready`, `problems`,
  `started_at` and `finished_at`.

`alert` is called with one line of text. Where alerts go and where the job runs are still open
decisions, so they aren't tested.

The fixture week, all in 2025: Fri 21 Feb, a weekend, Mon 24, Tue 25, Wed 26 (NSE holiday),
Thu 27, Fri 28.
"""

import json
from types import SimpleNamespace

import pandas as pd
import pytest
from corporate_action_fixtures import FakeHttp, record
from evidence_fixtures import evidence, fact
from nse_equity_fixtures import (
    ACME,
    BETA,
    GAMMA,
    CalendarFiles,
    bar,
    equity_lake,
    make_isin,
    serve_session,
    url_of,
)
from quant_readiness_fixtures import blocked_by

from dsc_datalake import SourceError, TemporarySourceError
from dsc_datalake.datasets.corporate_actions import CAPITAL_EVENTS, SHARE_EVENTS
from dsc_datalake.sources.nse_corporate_actions import ACTIONS_URL, ANNOUNCEMENTS_URL

not_built = blocked_by("DSC-76", "there is no daily refresh", raises=(ImportError, AttributeError))

FRI, MON, TUE, HOLIDAY, THU, NEXT_FRI = (f"2025-02-{d}" for d in (21, 24, 25, 26, 27, 28))
SESSIONS = [FRI, MON, TUE, THU, NEXT_FRI]
SYMBOLS = ["ACME", "BETA"]
FILLERS = [(f"FILL{n:02d}", make_isin(f"INE{n:03d}Z0101")) for n in range(40)]
FAMILIES = sorted({*SHARE_EVENTS, *CAPITAL_EVENTS})


def api() -> SimpleNamespace:
    from dsc_datalake import daily_refresh as module

    names = ("refresh_daily", "require_ready", "check_refresh_ran", "refresh_history")
    return SimpleNamespace(**{n: getattr(module, n) for n in (*names, "NotReadyError")})


def serve(http, day, *, acme=("ACME", ACME), fillers=FILLERS):
    """A normal-sized session file: the two forecast stocks and 40 others."""
    rows = [bar(acme[0], 100.0, isin=acme[1]), bar("BETA", 50.0, isin=BETA)]
    serve_session(http, day, rows + [bar(s, 10.0, isin=i) for s, i in fillers])


def serve_actions(http, symbol, *records):
    http.payloads[f"{ACTIONS_URL}?index=equities&symbol={symbol}&"] = json.dumps(
        list(records)
    ).encode()
    http.payloads[f"{ANNOUNCEMENTS_URL}?index=equities&symbol={symbol}&"] = b"[]"


def verified(symbol, isin):
    """Approved action coverage for 2025, so only the problem under test can block a run."""
    census = {
        "isin": isin,
        "sources_searched": ["issuer annual reports"],
        "years_from": 2025,
        "years_to": 2025,
        "families": FAMILIES,
        "issuer_reconciliation": "share capital reconciled",
        "negative_evidence_method": "no other change in the annual report",
        "review_cutoff": "2026-10-01",
    }
    window = {
        "isin": isin,
        "verified_from": "2025-01-01",
        "verified_through": "2025-12-31",
        "families": FAMILIES,
        "census": f"{symbol}_census",
    }
    return [
        fact(f"{symbol}_census", "action_census", census),
        fact(f"{symbol}_cover", "action_coverage", window),
    ]


class Job:
    """One scheduled job: every run starts from a new lake object, like a new process."""

    def __init__(self, make_lake, clock):
        self.http, self.clock, self.alerts = FakeHttp(), clock, []
        self.listing = {
            "ACME": [{"series": "EQ", "isin": ACME}],
            "BETA": [{"series": "EQ", "isin": BETA}],
        }
        facts = [*verified("acme", ACME), *verified("beta", BETA)]
        self.lake = lambda: equity_lake(
            make_lake,
            clock,
            self.http,
            CalendarFiles(),
            listing=self.listing,
            equity_evidence=evidence(*facts),
        )
        for day in SESSIONS:
            serve(self.http, day)
        for symbol in SYMBOLS:
            serve_actions(self.http, symbol)

    def at(self, day, hour=20, minute=0):
        self.clock.set_india_time(*map(int, day.split("-")), hour, minute)

    def run(self, day=None, *, hour=20):
        if day:
            self.at(day, hour)
        return api().refresh_daily(
            self.lake(), SYMBOLS, start=FRI, alert=self.alerts.append, retry_wait_seconds=0
        )

    def check(self):
        api().check_refresh_ran(self.lake(), SYMBOLS, alert=self.alerts.append)

    def blocked(self) -> bool:
        contract, lake = api(), self.lake()
        try:
            contract.require_ready(lake, SYMBOLS)
        except contract.NotReadyError:
            return True
        return False

    def downloads(self, day) -> int:
        return self.http.count(url_of(day))


@pytest.fixture
def job(make_lake, clock):
    return Job(make_lake, clock)


def session_of(status) -> str:
    return str(pd.Timestamp(status.session).date())


# ----- Good runs -----


@not_built
def test_a_good_run_is_ready_and_quiet(job):
    status = job.run(TUE)
    assert status.ready and list(status.problems) == [] and session_of(status) == TUE
    assert job.alerts == [] and not job.blocked()
    job.check()
    assert job.alerts == []


@not_built
def test_a_ready_run_holds_the_prices_a_forecast_needs(job):
    status = job.run(TUE)
    prices = job.lake().get_equity_prices(
        SYMBOLS, FRI, TUE, adjust="split_adjusted", snapshot_id=status.snapshot_id
    )
    assert sorted(prices["date"].dt.date.astype(str).unique()) == [FRI, MON, TUE]
    assert len(prices) == 6 and set(prices["action_coverage"]) == {"verified"}


@not_built
def test_a_rerun_downloads_nothing_again(job):
    job.run(TUE)
    calls = list(job.http.calls)
    again = job.run()
    assert again.ready and job.http.calls == calls and job.alerts == []


@not_built
def test_a_temporary_failure_is_retried(job):
    good, attempts = job.http.payloads[url_of(TUE)], []

    def flaky():
        attempts.append(1)
        if len(attempts) == 1:
            raise TemporarySourceError("NSE HTTP 503")
        return good

    job.http.payloads[url_of(TUE)] = flaky
    assert job.run(TUE).ready and job.alerts == []
    assert len(attempts) == 2


# ----- Days without a session -----


@not_built
@pytest.mark.parametrize(
    ("today", "latest"),
    [(HOLIDAY, TUE), ("2025-02-22", FRI), ("2025-02-23", FRI)],
    ids=["holiday", "saturday", "sunday"],
)
def test_a_closed_day_raises_no_false_alert(job, today, latest):
    job.run(latest)
    job.at(today)
    job.check()
    assert job.alerts == [] and not job.blocked()
    status = job.run(today)
    assert status.ready and session_of(status) == latest and job.alerts == []


@not_built
def test_today_is_not_expected_before_its_file_is_final(job):
    job.run(MON)
    job.at(TUE, 18, 29)
    job.check()
    status = job.run()
    assert status.ready and session_of(status) == MON
    assert job.alerts == [] and job.downloads(TUE) == 0 and not job.blocked()
    # One minute later Monday's data is no longer enough.
    job.at(TUE, 18, 30)
    assert job.blocked()


# ----- Failures: each one must alert and block -----


def fail_download(job):
    job.http.payloads[url_of(TUE)] = SourceError("NSE HTTP 403")


def file_is_late(job):
    job.http.payloads[url_of(TUE)] = None  # a 404


def action_list_is_stale(job):
    job.http.payloads[f"{ACTIONS_URL}?index=equities&symbol=BETA&"] = SourceError("NSE HTTP 403")


def short_file(job):
    serve(job.http, TUE, fillers=FILLERS[:3])


def unresolved_action(job):
    demerger = record("Demerger", "25-Feb-2025", isin=ACME)
    serve_actions(job.http, "ACME", demerger)


def isin_changed(job):
    serve(job.http, TUE, acme=("ACME", GAMMA))


def symbol_renamed(job):
    serve(job.http, TUE, acme=("NEWCO", ACME))


FAILURES = {
    fail_download: TUE,
    file_is_late: TUE,
    action_list_is_stale: "BETA",
    short_file: TUE,
    unresolved_action: "ACME",
    isin_changed: "ACME",
    symbol_renamed: "ACME",
}


@not_built
@pytest.mark.parametrize("failure", FAILURES, ids=lambda f: f.__name__)
def test_a_problem_alerts_and_blocks_the_forecast(job, failure):
    assert job.run(MON).ready  # yesterday was fine, so only today's problem can block
    failure(job)
    status = job.run(TUE)
    assert not status.ready and status.problems
    assert any(FAILURES[failure] in a for a in job.alerts), job.alerts
    assert job.blocked()


@not_built
def test_a_run_that_never_started_alerts_and_blocks(job):
    job.run(MON)
    job.at(TUE)
    job.check()
    assert any(TUE in a for a in job.alerts) and job.blocked()


@not_built
def test_a_lake_that_was_never_refreshed_blocks(job):
    job.at(TUE)
    job.check()
    assert job.alerts and job.blocked()


@not_built
def test_a_run_for_other_stocks_does_not_count(job):
    job.at(TUE)
    contract = api()
    contract.refresh_daily(
        job.lake(), ["ACME"], start=FRI, alert=job.alerts.append, retry_wait_seconds=0
    )
    contract.require_ready(job.lake(), ["ACME"])
    with pytest.raises(contract.NotReadyError, match="BETA"):
        contract.require_ready(job.lake(), SYMBOLS)


@not_built
def test_the_calendar_review_running_out_raises_an_alert(job, monkeypatch):
    """New circulars after the reviewed window can change sessions without the library knowing."""
    from datetime import date

    from dsc_datalake.sources import nse_calendar_evidence

    monkeypatch.setattr(nse_calendar_evidence, "EXCEPTIONS_REVIEWED_THROUGH", date(2025, 2, 26))
    job.run(TUE)
    assert any("review" in a.lower() and HOLIDAY in a for a in job.alerts), job.alerts


# ----- Recovery -----


@not_built
def test_a_missed_day_is_filled_by_the_next_run(job):
    job.run(FRI)
    status = job.run(TUE)  # Monday's run never happened
    assert status.ready and job.downloads(MON) == 1
    prices = job.lake().get_equity_prices(SYMBOLS, FRI, TUE, cache="offline")
    assert sorted(prices["date"].dt.date.astype(str).unique()) == [FRI, MON, TUE]


@not_built
def test_a_late_file_is_picked_up_by_a_rerun_and_unblocks(job):
    good = job.http.payloads[url_of(TUE)]
    file_is_late(job)
    assert not job.run(TUE).ready and job.blocked()
    job.http.payloads[url_of(TUE)] = good
    assert job.run(TUE, hour=22).ready and not job.blocked()


@not_built
def test_an_earlier_gap_blocks_even_when_today_is_fine(job):
    job.run(FRI)
    job.http.payloads[url_of(MON)] = None
    status = job.run(TUE)
    assert not status.ready and any(MON in p for p in status.problems) and job.blocked()


# ----- Keeping and explaining past runs -----


@not_built
def test_a_past_runs_inputs_survive_later_refreshes(job):
    """Each refresh stores a new action list, and the lake keeps only two versions of it."""

    def inputs(status):
        frame = job.lake().get_equity_prices(
            SYMBOLS, FRI, FRI, adjust="split_adjusted", snapshot_id=status.snapshot_id
        )
        return frame.drop(columns=["lake_committed_at"])

    first = job.run(FRI)
    before = inputs(first)
    # A split announced later would change Friday's adjusted prices if today's list were used.
    split = record("Bonus 1:1", "27-Feb-2025", isin=ACME)
    for day in (MON, TUE, THU, NEXT_FRI):
        if day == THU:
            serve_actions(job.http, "ACME", split)
        job.run(day)
    pd.testing.assert_frame_equal(inputs(first), before)


@not_built
def test_every_run_is_recorded(job):
    job.run(MON)
    file_is_late(job)
    job.run(TUE)
    history = api().refresh_history(job.lake())
    assert [str(pd.Timestamp(s).date()) for s in history["session"]] == [MON, TUE]
    assert history["ready"].tolist() == [True, False]
    assert TUE in str(history["problems"].iloc[1])
    assert (history["finished_at"] >= history["started_at"]).all()
