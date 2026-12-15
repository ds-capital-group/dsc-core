"""The scheduled job around the daily refresh: when it alerts, how often, and the watch."""

import json

import pytest
from test_dsc76_daily_refresh import (
    FRI,
    MON,
    SYMBOLS,
    TUE,
    Job,
    file_is_late,
    unresolved_action,
)

from dsc_datalake import daily_job


@pytest.fixture
def job(make_lake, clock):
    return Job(make_lake, clock)


@pytest.fixture
def setup(job, tmp_path):
    config = tmp_path / "job.json"
    config.write_text(json.dumps({"symbols": SYMBOLS, "start": FRI, "max_excluded": 1}))
    sent: list[str] = []

    def run(command):
        return daily_job.main(
            [command, "--config", str(config), "--state", str(tmp_path / "state")],
            lake=job.lake(),
            sinks=[sent.append],
        )

    return run, sent


def test_a_ready_session_sends_one_line_and_reruns_are_silent(job, setup):
    run, sent = setup
    job.at(TUE, 20)
    assert run("refresh") == 0
    assert sent == [f"Data lake ready for {TUE}: 2 stocks"]
    job.at(TUE, 20, 30)
    assert run("refresh") == 0 and len(sent) == 1


def test_a_late_file_waits_quietly_until_the_deadline(job, setup):
    run, sent = setup
    file_is_late(job)
    job.at(TUE, 20)
    assert run("refresh") == 1 and sent == []  # NSE may still publish it tonight
    job.at("2025-02-26", 7, 30)
    assert run("refresh") == 1
    assert len(sent) == 1 and sent[0].startswith(f"NOT READY for {TUE}: forecasts are blocked")
    assert "session file unavailable" in sent[0]
    count = len(sent)
    job.at("2025-02-26", 7, 45)
    run("refresh")
    assert len(sent) == count  # each line once


def test_a_data_problem_alerts_at_once(job, setup):
    run, sent = setup
    unresolved_action(job)
    job.at(TUE, 20)
    assert run("refresh") == 0  # ACME is left out (max_excluded=1), BETA is ready
    assert any("ACME" in line and "left out" in line for line in sent)
    assert sent[-1] == f"Data lake ready for {TUE}: 1 stocks; left out ACME"


def test_the_watch_alerts_when_nothing_ran_by_the_deadline(job, setup):
    run, sent = setup
    job.run(MON)  # the job ran for Monday, then the machine died
    job.at(TUE, 22)
    assert run("watch") == 0 and sent == []  # still within the retry window
    job.at("2025-02-26", 7, 45)
    assert run("watch") == 1
    assert len(sent) == 1 and sent[0].startswith(f"Watch: NOT READY for {TUE}")
    assert run("watch") == 1 and len(sent) == 1


def test_the_watch_is_quiet_when_the_session_is_ready(job, setup):
    run, sent = setup
    job.at(TUE, 20)
    run("refresh")
    sent.clear()
    job.at("2025-02-26", 7, 45)
    assert run("watch") == 0 and sent == []


def test_a_broken_setup_alerts_and_exits_2(job, tmp_path):
    sent = []
    code = daily_job.main(
        ["refresh", "--config", str(tmp_path / "missing.json"), "--state", str(tmp_path)],
        lake=job.lake(),
        sinks=[sent.append],
    )
    assert code == 2 and sent[0].startswith("Daily job refresh failed: FileNotFoundError")


def test_slack_gets_the_line_and_the_url_never_shows(tmp_path):
    posts = []
    hook = daily_job.SlackWebhook(
        "https://hooks.example/T0/abc123", post=lambda u, b: posts.append(b)
    )
    hook("hello")
    assert json.loads(posts[0]) == {"text": "hello"} and "abc123" not in repr(hook)


def test_one_failing_sink_doesnt_stop_the_others(tmp_path, clock):
    got = []

    def broken(line):
        raise OSError("down")

    alerts = daily_job.Alerts([broken, got.append], tmp_path, clock=clock)
    with pytest.raises(OSError):
        alerts.send(["one"])
    assert got == ["one"]


def test_unknown_settings_are_refused(tmp_path):
    path = tmp_path / "job.json"
    path.write_text(json.dumps({"symbols": ["ACME"], "start": FRI, "symbol": "x"}))
    with pytest.raises(ValueError, match="unknown settings"):
        daily_job.JobConfig.load(path)
