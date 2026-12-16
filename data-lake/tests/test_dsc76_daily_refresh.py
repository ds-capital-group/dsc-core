"""DSC-76: the daily refresh, its alerts, and the check that stops a forecast on bad inputs.

The contract, in `dsc_datalake.daily_refresh`:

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
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pandas as pd
import pytest
from corporate_action_fixtures import FakeHttp, record
from evidence_fixtures import evidence, fact
from nse_calendar_fixtures import master_json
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
from quant_readiness_fixtures import ReadOnlyStorage

from dsc_datalake import DataLake, HistoryUnavailableError, SourceError, TemporarySourceError
from dsc_datalake.datasets.corporate_actions import CAPITAL_EVENTS, SHARE_EVENTS
from dsc_datalake.datasets.symbol_lineage import nse_symbol_changes
from dsc_datalake.sources.nse_corporate_actions import ACTIONS_URL, ANNOUNCEMENTS_URL
from dsc_datalake.sources.nse_exchange_calendar import master_url
from dsc_datalake.sources.nse_security_master import NSE_FILES, NseSymbolChangeSource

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

    def __init__(self, make_lake, clock, *, reviewed=True):
        self.http, self.clock, self.alerts = FakeHttp(), clock, []
        self.listing = {
            "ACME": [{"series": "EQ", "isin": ACME}],
            "BETA": [{"series": "EQ", "isin": BETA}],
        }
        facts = [*verified("acme", ACME), *verified("beta", BETA)] if reviewed else []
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


def test_a_good_run_is_ready_and_quiet(job):
    status = job.run(TUE)
    assert status.ready and list(status.problems) == [] and session_of(status) == TUE
    assert job.alerts == [] and not job.blocked()
    job.check()
    assert job.alerts == []


def test_a_ready_run_holds_the_prices_a_forecast_needs(job):
    status = job.run(TUE)
    prices = job.lake().get_equity_prices(
        SYMBOLS, FRI, TUE, adjust="split_adjusted", snapshot_id=status.snapshot_id
    )
    assert sorted(prices["date"].dt.date.astype(str).unique()) == [FRI, MON, TUE]
    assert len(prices) == 6 and set(prices["action_coverage"]) == {"verified"}


def test_a_rerun_downloads_nothing_again(job):
    job.run(TUE)
    calls = list(job.http.calls)
    again = job.run()
    assert again.ready and job.http.calls == calls and job.alerts == []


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


@pytest.mark.parametrize("failure", FAILURES, ids=lambda f: f.__name__)
def test_a_problem_alerts_and_blocks_the_forecast(job, failure):
    assert job.run(MON).ready  # yesterday was fine, so only today's problem can block
    failure(job)
    status = job.run(TUE)
    assert not status.ready and status.problems
    assert any(FAILURES[failure] in a for a in job.alerts), job.alerts
    assert job.blocked()


def test_a_run_that_never_started_alerts_and_blocks(job):
    job.run(MON)
    job.at(TUE)
    job.check()
    assert any(TUE in a for a in job.alerts) and job.blocked()


def test_a_lake_that_was_never_refreshed_blocks(job):
    job.at(TUE)
    job.check()
    assert job.alerts and job.blocked()


def test_a_run_for_other_stocks_does_not_count(job):
    job.at(TUE)
    contract = api()
    contract.refresh_daily(
        job.lake(), ["ACME"], start=FRI, alert=job.alerts.append, retry_wait_seconds=0
    )
    contract.require_ready(job.lake(), ["ACME"])
    with pytest.raises(contract.NotReadyError, match="BETA"):
        contract.require_ready(job.lake(), SYMBOLS)


def test_the_calendar_review_running_out_raises_an_alert(job, monkeypatch):
    """New circulars after the reviewed window can change sessions without the library knowing."""
    from datetime import date

    from dsc_datalake.sources import nse_calendar_evidence

    monkeypatch.setattr(nse_calendar_evidence, "EXCEPTIONS_REVIEWED_THROUGH", date(2025, 2, 26))
    job.run(TUE)
    assert any("review" in a.lower() and HOLIDAY in a for a in job.alerts), job.alerts


# ----- Recovery -----


def test_a_missed_day_is_filled_by_the_next_run(job):
    job.run(FRI)
    status = job.run(TUE)  # Monday's run never happened
    assert status.ready and job.downloads(MON) == 1
    prices = job.lake().get_equity_prices(SYMBOLS, FRI, TUE, cache="offline")
    assert sorted(prices["date"].dt.date.astype(str).unique()) == [FRI, MON, TUE]


def test_a_late_file_is_picked_up_by_a_rerun_and_unblocks(job):
    good = job.http.payloads[url_of(TUE)]
    file_is_late(job)
    assert not job.run(TUE).ready and job.blocked()
    job.http.payloads[url_of(TUE)] = good
    assert job.run(TUE, hour=22).ready and not job.blocked()


def test_an_earlier_gap_blocks_even_when_today_is_fine(job):
    job.run(FRI)
    job.http.payloads[url_of(MON)] = None
    status = job.run(TUE)
    assert not status.ready and any(MON in p for p in status.problems) and job.blocked()


# ----- Keeping and explaining past runs -----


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


def test_every_run_is_recorded(job):
    job.run(MON)
    file_is_late(job)
    job.run(TUE)
    history = api().refresh_history(job.lake())
    assert [str(pd.Timestamp(s).date()) for s in history["session"]] == [MON, TUE]
    assert history["ready"].tolist() == [True, False]
    assert TUE in str(history["problems"].iloc[1])
    assert (history["finished_at"] >= history["started_at"]).all()


def test_runs_at_the_same_time_are_all_recorded(job):
    job.run(MON)  # everything is stored, so the two runs differ only in their records
    with ThreadPoolExecutor(2) as pool:
        runs = [f.result() for f in [pool.submit(job.run) for _ in range(2)]]
    assert all(run.ready for run in runs)
    assert api().refresh_history(job.lake())["ready"].tolist() == [True] * 3


def test_pruning_expires_other_pins_but_not_a_runs_inputs(job):
    """A run's inputs are kept even when someone reclaims space."""
    job.run(FRI)
    lake = job.lake()
    job.at(MON)
    lake.get_corporate_action_ledger("ACME", cache="refresh")
    pin = lake.snapshot("corporate_action_observations", "ACME")
    lake.get_corporate_action_ledger("ACME", snapshot_id=pin)  # readable for now
    for day in (TUE, THU):
        job.at(day)
        lake.get_corporate_action_ledger("ACME", cache="refresh")
    lake.prune("corporate_action_observations", "ACME")
    with pytest.raises(HistoryUnavailableError, match="expired"):
        lake.get_corporate_action_ledger("ACME", snapshot_id=pin)


def test_unreviewed_coverage_is_reported_but_does_not_block(make_lake, clock):
    """DSC-69 is open: no stock has approved coverage yet, so blocking would stop every run."""
    job = Job(make_lake, clock, reviewed=False)
    status = job.run(TUE)
    assert status.ready and status.unreviewed_symbols == SYMBOLS and job.alerts == []


def test_one_failing_alert_does_not_hide_the_others(job):
    serve_actions(job.http, "ACME", record("Demerger", "25-Feb-2025", isin=ACME))
    action_list_is_stale(job)
    job.at(TUE)
    sent = []

    def broken(line):
        sent.append(line)
        raise ConnectionError("no network")

    with pytest.raises(ConnectionError):
        api().refresh_daily(job.lake(), SYMBOLS, start=FRI, alert=broken, retry_wait_seconds=0)
    assert any("ACME" in a for a in sent) and any("BETA" in a for a in sent)
    assert job.blocked()  # the run was recorded before the alerts went out


def test_a_damaged_archive_fails_instead_of_hanging(job, make_lake):
    """An expired revision whose archived file is gone can't be retried into existence."""
    from dsc_datalake import DataIntegrityError

    first = job.run(FRI)
    for day in (MON, TUE, THU):
        job.run(day)
    for symbol in SYMBOLS:
        job.lake().prune("corporate_action_observations", symbol)
    storage = job.lake()._cache.storage

    def delete_data(folder):
        for name in storage.list_files(folder):
            if name.endswith(".parquet"):
                storage.delete_file(f"{folder}/{name}")
        for name in storage.list_folders(folder):
            delete_data(f"{folder}/{name}")

    delete_data("_run_inputs")
    with pytest.raises(DataIntegrityError):
        job.lake().get_equity_prices(
            SYMBOLS, FRI, FRI, adjust="split_adjusted", snapshot_id=first.snapshot_id
        )


# ----- Ready only when every stock's newest facts are good -----


def refresh(job, symbols, **options):
    return api().refresh_daily(
        job.lake(), symbols, alert=job.alerts.append, retry_wait_seconds=0, start=FRI, **options
    )


def test_a_later_failed_run_for_one_stock_blocks_the_group(job):
    assert job.run(TUE).ready
    serve_actions(job.http, "ACME", record("Demerger", "25-Feb-2025", isin=ACME))
    job.at(HOLIDAY, 9)  # a new day, so the list is read again
    assert not refresh(job, ["ACME"]).ready
    assert job.blocked()
    api().require_ready(job.lake(), ["BETA"])  # the failure says nothing about BETA


def test_a_later_good_run_for_one_stock_does_not_block_the_group(job):
    job.run(TUE)
    assert refresh(job, ["ACME"]).ready and not job.blocked()


ONE_STOCK = [unresolved_action, isin_changed, symbol_renamed]
WHOLE_MARKET = [fail_download, file_is_late, short_file]


@pytest.mark.parametrize("failure", [*ONE_STOCK, action_list_is_stale], ids=lambda f: f.__name__)
def test_one_bad_stock_is_left_out_by_name_when_allowed(job, failure):
    name = FAILURES[failure]
    (good,) = set(SYMBOLS) - {name}
    failure(job)
    job.at(TUE)
    status = refresh(job, SYMBOLS, max_excluded=1)
    assert status.ready and list(status.excluded) == [name] and status.usable_symbols == [good]
    assert any(name in a and "left out" in a for a in job.alerts)
    contract = api()
    with pytest.raises(contract.NotReadyError, match=f"left out {name}"):
        contract.require_ready(job.lake(), SYMBOLS)
    run = contract.require_ready(job.lake(), SYMBOLS, allow_excluded=True)
    bars = job.lake().get_equity_prices(
        run.usable_symbols,
        run.start,
        run.session,
        adjust=run.convention,
        snapshot_id=run.snapshot_id,
        on_unverified_coverage="flag",
    )
    assert set(bars["query"]) == {good}
    contract.require_ready(job.lake(), [good])
    with pytest.raises(contract.NotReadyError):
        contract.require_ready(job.lake(), [name], allow_excluded=True)


@pytest.mark.parametrize("failure", WHOLE_MARKET, ids=lambda f: f.__name__)
def test_a_market_wide_problem_blocks_whatever_is_allowed(job, failure):
    failure(job)
    job.at(TUE)
    status = refresh(job, SYMBOLS, max_excluded=1)
    assert not status.ready and status.excluded == {} and job.blocked()


def test_a_later_run_that_left_a_stock_out_outranks_an_earlier_pass(job):
    assert job.run(TUE).ready
    serve_actions(job.http, "ACME", record("Demerger", "25-Feb-2025", isin=ACME))
    job.at(HOLIDAY, 9)
    job.listing[FILLERS[0][0]] = [{"series": "EQ", "isin": FILLERS[0][1]}]
    serve_actions(job.http, FILLERS[0][0])
    later = refresh(job, ["ACME", FILLERS[0][0]], max_excluded=1)
    assert later.ready and list(later.excluded) == ["ACME"]
    contract = api()
    for allow in (False, True):
        with pytest.raises(contract.NotReadyError, match="left out ACME"):
            contract.require_ready(job.lake(), SYMBOLS, allow_excluded=allow)
    contract.require_ready(job.lake(), ["BETA"])


def test_a_storage_or_connection_fault_is_never_blamed_on_one_stock():
    from dsc_datalake import daily_refresh as module
    from dsc_datalake.cache import FetchFailedError
    from dsc_datalake.sources.source import TemporarySourceError

    for error in (
        OSError("connection reset"),
        FetchFailedError("x", {"NSE:ACME": TemporarySourceError("NSE answered 429")}),
    ):
        assert module._reason(error).startswith(module.SYSTEMIC)
    assert not module._reason(ValueError("demerger")).startswith(module.SYSTEMIC)


def test_too_many_bad_stocks_block_the_run(job):
    demerger = {
        s: record("Demerger", "25-Feb-2025", isin=i) for s, i in [("ACME", ACME), ("BETA", BETA)]
    }
    for symbol, action in demerger.items():
        serve_actions(job.http, symbol, {**action, "symbol": symbol})
    job.at(TUE)
    status = refresh(job, SYMBOLS, max_excluded=5)  # nothing would remain
    assert not status.ready and len(status.problems) == 2


def test_a_run_recorded_before_stocks_could_be_left_out_still_reads(job):
    job.run(TUE)
    storage = job.lake().storage
    document = storage.read_json("_daily_refresh/00000001.json")
    del document["excluded"]
    storage.write_json("_daily_refresh/00000001.json", document)
    assert not job.blocked() and len(api().refresh_history(job.lake())) == 1


def test_an_action_list_read_before_the_session_ended_is_read_again(job):
    job.at(TUE, 9)
    job.lake().get_corporate_action_ledger(SYMBOLS)
    serve_actions(job.http, "ACME", record("Demerger", "25-Feb-2025", isin=ACME))
    status = job.run(TUE)
    assert not status.ready
    assert any("ACME" in p and "unresolved_factor:2025-02-25" in p for p in status.problems)


def renamed_from_oldacme(job):
    """ACME traded as OLDACME until 25 Feb 2025, under the same ISIN."""
    for day in (FRI, MON):
        serve(job.http, day, acme=("OLDACME", ACME))
    changes = (
        b"NAME OF THE COMPANY,OLD SYMBOL,NEW SYMBOL,EFFECTIVE DATE\n"
        b"Acme Limited,OLDACME,ACME,25-FEB-2025\n"
    )
    names = b"SYMBOL,OLD NAME OF THE COMPANY,NEW NAME OF THE COMPANY,EFFECTIVE DATE\n"
    plain = job.lake

    def with_renames():
        lake = plain()
        source = NseSymbolChangeSource(clock=job.clock, first_retry_wait_seconds=0)
        source._download = {
            NSE_FILES["symbol_changes"]: changes,
            NSE_FILES["name_changes"]: names,
        }.__getitem__
        lake.add_dataset(nse_symbol_changes, source)
        return lake

    job.lake = with_renames


def test_history_under_an_old_symbol_is_checked_by_isin(job):
    renamed_from_oldacme(job)
    status = job.run(TUE)
    assert status.ready and status.problems == [] and status.excluded == {}, status.problems
    assert status.isins == {"ACME": ACME} and status.isin_snapshot_id
    assert status.usable_symbols == SYMBOLS and not job.blocked()

    from dsc_datalake.daily_refresh import read_ready_prices

    prices = read_ready_prices(job.lake(), status)
    acme = prices[prices["query"] == "ACME"]
    assert acme["date"].dt.date.astype(str).tolist() == [FRI, MON, TUE]
    assert acme["symbol"].tolist() == ["OLDACME", "OLDACME", "ACME"]
    assert prices["query"].value_counts().to_dict() == {"ACME": 3, "BETA": 3}


def test_a_stock_read_by_isin_is_pinned_like_the_others(job):
    renamed_from_oldacme(job)
    status = job.run(TUE)
    before = read_ready_prices_of(job, status)
    serve_actions(job.http, "ACME", record("Bonus 1:1", "24-Feb-2025", isin=ACME))
    job.at(THU)
    job.lake().get_corporate_action_ledger(["NSE:ACME"], cache="refresh")
    pd.testing.assert_frame_equal(read_ready_prices_of(job, status), before)


OLD_ACME = make_isin("INE777Z0101")


@pytest.mark.parametrize("linked", [False, True], ids=["unlinked", "linked"])
def test_a_rename_with_an_isin_change_is_still_left_out(make_lake, clock, linked):
    """OLDACME (its own ISIN) became ACME on Tue. A read by ACME's ISIN starts on Tue, so it
    doesn't complete ACME's history, whether or not the ISIN change is approved."""
    job = Job(make_lake, clock)
    facts = [*verified("acme", ACME), *verified("beta", BETA), *verified("old", OLD_ACME)]
    if linked:
        link = {
            "pre_isin": OLD_ACME,
            "post_isin": ACME,
            "effective_at": TUE,
            "relationship": "isin_change",
        }
        facts.append(fact("acme_link", "security_lineage", link))
    job.lake = lambda: equity_lake(
        make_lake,
        clock,
        job.http,
        CalendarFiles(),
        listing=job.listing,
        equity_evidence=evidence(*facts),
    )
    renamed_from_oldacme(job)
    for day in (FRI, MON):
        serve(job.http, day, acme=("OLDACME", OLD_ACME))
    status = job.run(TUE)
    assert not status.ready and status.isins == {}
    assert any("ACME" in p and "incomplete" in p for p in status.problems), status.problems


def test_a_failed_read_by_isin_blocks_the_whole_run(job, monkeypatch):
    renamed_from_oldacme(job)
    job.at(TUE)
    real = DataLake.get_equity_prices

    def failing(self, identifiers, *args, **kwargs):
        if kwargs.get("by") == "isin":
            raise TemporarySourceError("storage timed out")
        return real(self, identifiers, *args, **kwargs)

    monkeypatch.setattr(DataLake, "get_equity_prices", failing)
    status = refresh(job, SYMBOLS, max_excluded=1)
    assert not status.ready and status.excluded == {}
    assert any("ACME" in p and "not this stock's fault" in p for p in status.problems), (
        status.problems
    )


def test_a_run_with_stocks_read_by_isin_still_has_a_pin_for_every_stock(job):
    renamed_from_oldacme(job)
    job.at(TUE)
    status = refresh(job, ["ACME"])
    assert status.ready and status.isins == {"ACME": ACME}
    assert status.snapshot_id and status.isin_snapshot_id


def test_a_run_recorded_by_newer_code_still_loads(job):
    from dsc_datalake.daily_refresh import RUNS_FOLDER

    job.run(TUE)
    storage = job.lake()._cache.storage
    (name,) = storage.list_files(RUNS_FOLDER)
    path = f"{RUNS_FOLDER}/{name}"
    storage.write_json(path, {**storage.read_json(path), "added_later": 1})
    assert not job.blocked()


def read_ready_prices_of(job, status):
    from dsc_datalake.daily_refresh import read_ready_prices

    return read_ready_prices(job.lake(), status)


def test_a_stock_renamed_away_is_not_read_under_its_new_symbol(job):
    serve(job.http, TUE, acme=("NEWCO", ACME))
    status = job.run(TUE)
    assert not status.ready and status.isins == {}
    assert any("ACME" in p for p in status.problems), status.problems


def without_acme(job, day):
    rows = [bar("BETA", 50.0, isin=BETA), *(bar(s, 10.0, isin=i) for s, i in FILLERS)]
    serve_session(job.http, day, rows)


def test_days_without_a_trade_are_recorded_but_do_not_block(job):
    without_acme(job, MON)
    status = job.run(TUE)
    assert status.ready and any("ACME" in w and TUE in w for w in status.warnings)
    assert any("ACME" in a for a in job.alerts)
    later = job.run(THU)
    assert later.warnings and len(job.alerts) == 1  # recorded again, alerted once


def test_a_possible_missed_bonus_is_alerted(make_lake, clock):
    job = Job(make_lake, clock, reviewed=False)
    rows = [bar("ACME", 50.0, prev=100.0), bar("BETA", 50.0, isin=BETA)]
    serve_session(job.http, TUE, rows + [bar(s, 10.0, isin=i) for s, i in FILLERS])
    status = job.run(TUE)
    assert status.ready and any("ACME" in w for w in status.warnings)
    assert any("ACME" in a and "corporate action" in a for a in job.alerts)


def test_known_coverage_problems_block(job, monkeypatch):
    """Nothing reads `flag`ged rows but the refresh, so it must look at their reasons itself."""
    from dsc_datalake.daily_refresh import BLOCKING_REASONS

    plain = job.lake
    for reason in BLOCKING_REASONS:

        def flagged(reason=reason):
            lake = plain()
            read = lake.get_equity_prices

            def prices(*args, **options):
                frame = read(*args, **options)
                if options.get("on_unverified_coverage") == "flag":
                    frame[["action_coverage", "coverage_reason"]] = ["unverified", f"{reason}:x"]
                return frame

            monkeypatch.setattr(lake, "get_equity_prices", prices)
            return lake

        job.lake = flagged
        status = job.run(TUE)
        assert not status.ready and any(reason in p for p in status.problems)


# ----- A forecast that can only read the lake -----


def make_read_only(job):
    plain = job.lake

    def read_only():
        lake = plain()
        lake._cache.storage = ReadOnlyStorage(lake._cache.storage)
        lake._cache.revisions.storage = lake._cache.storage
        return lake

    job.lake = read_only


@pytest.mark.parametrize(
    ("day", "hour", "blocked"),
    [
        ("2025-02-01", 12, False),  # the session is still on
        ("2025-02-01", 20, True),
        ("2025-02-03", 8, True),  # Monday morning: Saturday's Budget session is missing
    ],
)
def test_a_read_only_forecast_expects_an_announced_weekend_session(job, day, hour, blocked):
    friday = "2025-01-31"
    serve(job.http, friday)
    job.at(friday)
    assert (
        api()
        .refresh_daily(
            job.lake(), SYMBOLS, start=friday, alert=job.alerts.append, retry_wait_seconds=0
        )
        .ready
    )
    job.at(day, hour)
    make_read_only(job)
    assert job.blocked() is blocked
    job.check()
    assert bool(job.alerts) is blocked


def test_an_ordinary_weekend_does_not_block_a_read_only_forecast(job):
    job.run(FRI)
    job.at(MON, 8)
    make_read_only(job)
    assert not job.blocked()


# ----- What a run must not hide -----


def test_a_failed_partial_run_does_not_count_as_the_daily_run(job):
    serve_actions(job.http, "ACME", record("Demerger", "25-Feb-2025", isin=ACME))
    job.at(TUE)
    refresh(job, ["ACME"])
    job.alerts.clear()
    job.check()
    assert any("BETA" in a for a in job.alerts)


def test_an_action_list_that_cannot_be_read_again_blocks(job):
    job.at(TUE, 9)
    job.lake().get_corporate_action_ledger(SYMBOLS)
    action_list_is_stale(job)
    status = job.run(TUE)
    assert not status.ready and any("can't be read again" in p for p in status.problems)


def test_a_late_session_makes_an_evening_action_list_too_early(job):
    """Muhurat trading on 1-Nov-2024 closed at 19:00, so its file was final at 22:00."""
    from datetime import date

    from dsc_datalake.daily_refresh import _lists_read_too_early

    muhurat = date(2024, 11, 1)
    for hour, early in ((20, ["ACME"]), (22, [])):
        job.at(str(muhurat), hour, 30)
        lake = job.lake()
        lake.get_exchange_calendar(muhurat, muhurat)
        lake.get_corporate_action_ledger("ACME", cache="refresh")
        assert _lists_read_too_early(lake, ["ACME"], muhurat) == early


def test_rows_that_begin_late_are_recorded(job):
    """A rename NSE's list doesn't have looks like a new listing, so a person has to look."""
    without_acme(job, FRI)
    status = job.run(TUE)
    assert status.ready and any("ACME" in w and MON in w for w in status.warnings)


@pytest.mark.parametrize(
    ("day", "hour", "blocked"),
    [
        (TUE, 23, False),
        (HOLIDAY, 8, False),  # the morning after, before any new run
        (HOLIDAY, 20, True),  # nothing stored shows that it was a holiday
        (THU, 8, True),
    ],
)
def test_a_read_only_forecast_is_ready_until_a_new_session_could_have_ended(
    job, day, hour, blocked
):
    job.run(TUE)
    job.at(day, hour)
    make_read_only(job)
    assert job.blocked() is blocked


@pytest.mark.parametrize("reviewed", [True, False])
def test_dates_after_the_calendar_review_can_be_ready(make_lake, clock, reviewed):
    job = Job(make_lake, clock, reviewed=reviewed)
    files = CalendarFiles()
    for kind in ("trading", "clearing"):
        files.payloads[master_url(kind, 2026)] = master_json([("25-Dec-2026", "Christmas")])
    job.lake = lambda: equity_lake(
        make_lake, clock, job.http, files, listing=job.listing, equity_evidence=evidence()
    )
    for day in ("2026-12-11", "2026-12-14"):
        serve(job.http, day)
    job.at("2026-12-14")
    status = api().refresh_daily(
        job.lake(), SYMBOLS, start="2026-12-11", alert=job.alerts.append, retry_wait_seconds=0
    )
    assert status.ready, status.problems


def test_only_a_stock_whose_history_falls_short_is_read_again_alone(job, monkeypatch):
    """Reading one by one re-reads every session file per stock: keep it to the short ones."""
    job.at(TUE)
    reads = []
    original = DataLake.get_equity_prices

    def counted(self, identifiers, *args, **kwargs):
        out = original(self, identifiers, *args, **kwargs)
        reads.append((sorted(identifiers), out.attrs.get("incomplete_queries")))
        return out

    monkeypatch.setattr(DataLake, "get_equity_prices", counted)
    status = refresh(job, [*SYMBOLS, "DELISTED"], max_excluded=1)  # DELISTED never trades
    assert reads[0] == (sorted([*SYMBOLS, "DELISTED"]), ["DELISTED"])  # named by the joint read
    assert reads[1] == (["DELISTED"], ["DELISTED"])  # and only it is read again
    assert all(names not in (["ACME"], ["BETA"]) for names, _ in reads[1:])
    assert list(status.excluded) == ["DELISTED"] and status.usable_symbols == SYMBOLS


def test_a_stock_whose_read_fails_is_found_by_halving_not_one_by_one(job, monkeypatch):
    """A failing joint read is split in half until the failing stock is alone."""
    job.at(TUE)
    many = [*SYMBOLS, *(symbol for symbol, _ in FILLERS[:14])]  # 16 stocks that all trade
    for symbol, isin in FILLERS[:14]:
        job.listing[symbol] = [{"series": "EQ", "isin": isin}]
        serve_actions(job.http, symbol)
    reads = []
    original = DataLake.get_equity_prices

    def failing(self, identifiers, *args, **kwargs):
        names = sorted(identifiers)
        reads.append(names)
        if "BETA" in names:
            raise ValueError("BETA can't be read")
        return original(self, identifiers, *args, **kwargs)

    monkeypatch.setattr(DataLake, "get_equity_prices", failing)
    status = refresh(job, many, max_excluded=len(many))
    assert list(status.excluded) == ["BETA"] and "BETA can't be read" in status.excluded["BETA"]
    singles = [names for names in reads if len(names) == 1]
    assert singles == [["ACME"], ["BETA"]]  # only the last split; one by one would be 16


def test_an_unresolved_action_without_an_ex_date_blocks_the_stock(job):
    """NSE can list an action with a record date but no ex-date: its basis is unknown."""
    serve_actions(job.http, "ACME", record("Bonus 1:1", "-", "24-Feb-2025", isin=ACME))
    status = job.run(TUE)
    assert not status.ready
    assert any("ACME" in p and "unknown_ex_date" in p for p in status.problems), status.problems
