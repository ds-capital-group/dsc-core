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
    url_of,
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


def test_the_same_error_with_new_request_ids_is_one_alert_until_twelve_hours_pass(tmp_path, clock):
    got = []
    alerts = daily_job.Alerts([got.append], tmp_path, clock=clock)
    line = "Daily job refresh failed: AzureStorageError: RequestId:{} Time:2025-02-25T{}Z"
    alerts.send([line.format("1a2b3c4d-1111-2222-3333-444455556666", "13:00:01.1")])
    alerts.send([line.format("9f8e7d6c-1111-2222-3333-444455556666", "13:30:02.7")])
    assert len(got) == 1
    clock.advance(hours=12)
    alerts.send([line.format("0000aaaa-1111-2222-3333-444455556666", "01:30:00.0")])
    assert len(got) == 2  # a lasting or recurring problem is not silenced for long


def test_a_line_a_sink_missed_is_sent_again(tmp_path, clock):
    got, down = [], [True]

    def flaky(line):
        if down[0]:
            raise OSError("webhook 503")
        got.append(line)

    alerts = daily_job.Alerts([flaky], tmp_path, clock=clock)
    with pytest.raises(OSError):
        alerts.send(["NOT READY"])
    down[0] = False
    alerts.send(["NOT READY"])
    assert got == ["NOT READY"]


def test_a_damaged_state_file_never_stops_alerts(tmp_path, clock):
    (tmp_path / "sent.json").write_text('{"half a fi')
    got = []
    daily_job.Alerts([got.append], tmp_path, clock=clock).send(["still delivered"])
    assert got == ["still delivered"] and list(tmp_path.glob("sent.bad-*"))


def test_a_changed_file_format_alerts_at_once(job, setup):
    run, sent = setup
    job.http.payloads[url_of(TUE)] = b"not a zip"
    job.at(TUE, 20)
    assert run("refresh") == 1
    assert any("session file unavailable" in line for line in sent)


def test_an_overlapping_run_leaves_it_to_the_first(job, setup, tmp_path):
    run, sent = setup
    state = tmp_path / "state"
    state.mkdir()
    with daily_job._locked(state / "refresh.lock"):
        job.at(TUE, 20)
        assert run("refresh") == 0 and sent == []


def test_the_webhook_url_never_reaches_a_log(monkeypatch):
    monkeypatch.setenv("DSC_ALERT_WEBHOOK", "hooks.example.invalid/services/T0/B0/abc123")
    error = ValueError("unknown url type: 'hooks.example.invalid/services/T0/B0/abc123'")
    assert "abc123" not in daily_job._line(error)
