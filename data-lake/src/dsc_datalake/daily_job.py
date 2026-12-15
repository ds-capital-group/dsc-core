"""What a scheduler runs for the daily refresh, and where its alerts go.

    python -m dsc_datalake.daily_job refresh --config job.json --state <folder>
    python -m dsc_datalake.daily_job watch --config job.json --state <folder>

- `refresh` runs on the machine that holds the write credential, every 30 minutes from 18:30 to
  07:30 India time. Each call brings the lake up to date with `refresh_daily` and returns quickly
  once the latest session is ready. A file NSE hasn't published yet is retried quietly until the
  deadline (07:30 the morning after the session); a data problem alerts at once, because waiting
  won't fix it. A ready session sends one line, so silence means something is wrong.
- `watch` runs somewhere else, with a read-only credential, a little after the deadline. It
  alerts when the latest session isn't ready, which also catches a job or machine that died.

Each alert line is sent once: `--state` holds what was sent, so a rerun doesn't repeat it. Alerts
go to every sink configured: a Slack incoming webhook (`DSC_ALERT_WEBHOOK`), a file, and stderr.
The exit status is 0 when ready, 1 when not, 2 when the command itself failed.

Nothing here schedules itself; NSE's terms restrict automated collection until DSC-75 is settled.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import sys
import urllib.request
from collections.abc import Callable, Iterable
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from pathlib import Path

from dsc_datalake import daily_refresh
from dsc_datalake.temporal import INDIA

DEADLINE = time(7, 30)
"""Last retry, the morning after the session (docs/ownership-plan.md)."""
LATE_FILE = "session file unavailable"
NOT_YET = ("No NSE bhavcopy for", "TemporarySourceError", "IncompleteDownloadError", "not final")
"""A session file problem with one of these may fix itself when NSE publishes, so it waits for
the deadline. Any other (a bad or changed file) alerts at once."""


@dataclass(frozen=True)
class JobConfig:
    symbols: list[str]
    start: str
    convention: str = "split_adjusted"
    max_excluded: int = 0

    @classmethod
    def load(cls, path: Path) -> JobConfig:
        found = json.loads(Path(path).read_text())
        unknown = set(found) - set(cls.__dataclass_fields__)
        if unknown:
            raise ValueError(f"{path}: unknown settings {sorted(unknown)}")
        return cls(**found)


# ----- Alerts -----


class SlackWebhook:
    """A Slack incoming webhook. The URL is a secret: it comes from the environment only."""

    def __init__(self, url: str, *, post: Callable[[str, bytes], object] | None = None):
        self._url = url
        self._post = post or _post_json

    def __repr__(self) -> str:
        return "SlackWebhook(<secret url>)"

    def __call__(self, line: str) -> None:
        self._post(self._url, json.dumps({"text": line}).encode())


def _post_json(url: str, body: bytes) -> None:
    request = urllib.request.Request(
        url, data=body, headers={"Content-Type": "application/json"}, method="POST"
    )
    with urllib.request.urlopen(request, timeout=20) as response:
        if response.status >= 300:
            raise OSError(f"alert webhook answered {response.status}")


class FileSink:
    def __init__(self, path: Path):
        self._path = Path(path)

    def __call__(self, line: str) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with self._path.open("a", encoding="utf-8") as file:
            file.write(line + "\n")


def stderr_sink(line: str) -> None:
    print(line, file=sys.stderr)


REPEAT_AFTER = timedelta(hours=12)
"""A line already sent is sent again only after this long: a lasting outage reminds twice a day,
and one that comes back next week alerts again."""
_VOLATILE = re.compile(
    r"RequestId:\S+|Time:\S+|\b[0-9a-f]{8}-[0-9a-f-]{27,}\b|\b[0-9a-f]{16,}\b"
    r"|\d{4}-\d\d-\d\dT[\d:.]+(?:Z|[+-]\d\d:?\d\d)?"
)
"""Request IDs, hashes and timestamps, which change on every run of the same error."""


def alert_key(line: str) -> str:
    return " ".join(_VOLATILE.sub("~", line).split())


class Alerts:
    """Sends each line to every sink, then not again for `REPEAT_AFTER` (per `state` folder).

    One failing sink doesn't stop the others; a line that any sink failed to take is sent again
    next run, and the first failure is raised after all were tried. The state file is replaced
    atomically under a lock; if it is unreadable anyway, it is set aside and alerts still go out.
    """

    def __init__(self, sinks: Iterable[Callable[[str], object]], state: Path, *, clock):
        self._sinks = list(sinks)
        self._state = Path(state)
        self._path = self._state / "sent.json"
        self._clock = clock

    def _sent(self) -> dict[str, str]:
        if not self._path.exists():
            return {}
        try:
            found = json.loads(self._path.read_text())
            if isinstance(found, dict):
                return found
        except (ValueError, OSError):
            pass
        self._path.replace(self._path.with_suffix(f".bad-{os.getpid()}"))
        return {}

    def send(self, lines: Iterable[str]) -> list[str]:
        self._state.mkdir(parents=True, exist_ok=True)
        with _locked(self._state / "sent.lock"):
            sent, now = self._sent(), self._clock()
            due, new = (now - REPEAT_AFTER).isoformat(), []
            for line in lines:
                key = alert_key(line)
                if sent.get(key, "") <= due and key not in {alert_key(n) for n in new}:
                    new.append(line)
            failure = None
            for line in new:
                delivered = True
                for sink in self._sinks:
                    try:
                        sink(line)
                    except Exception as error:
                        failure, delivered = failure or error, False
                if delivered:
                    sent[alert_key(line)] = now.isoformat()
            cutoff = (now - timedelta(days=30)).isoformat()
            sent = {key: when for key, when in sent.items() if when >= cutoff}
            temporary = self._path.with_suffix(f".tmp-{os.getpid()}")
            temporary.write_text(json.dumps(sent, indent=1))
            temporary.replace(self._path)
        if failure is not None:
            raise failure
        return new


@contextmanager
def _locked(path: Path, *, wait: bool = True):
    """An exclusive lock between processes on this machine. With `wait=False`, raises
    BlockingIOError when it is held."""
    with path.open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def sinks_from_environment(state: Path) -> list[Callable[[str], object]]:
    sinks: list[Callable[[str], object]] = [stderr_sink, FileSink(Path(state) / "alerts.log")]
    url = os.environ.get("DSC_ALERT_WEBHOOK")
    if url:
        sinks.append(SlackWebhook(url))
    return sinks


# ----- The two commands -----


def deadline_of(session: date) -> datetime:
    return datetime.combine(session + timedelta(days=1), DEADLINE, tzinfo=INDIA)


def run_refresh(lake, config: JobConfig, alerts: Alerts) -> int:
    """One attempt. Alerts as the module says; 0 when the latest session is ready."""
    try:
        daily_refresh.require_ready(lake, config.symbols, allow_excluded=True)
        return 0  # already done; reruns until 07:30 cost nothing
    except daily_refresh.NotReadyError:
        pass
    lines: list[str] = []
    status = daily_refresh.refresh_daily(
        lake,
        config.symbols,
        start=config.start,
        alert=lines.append,
        convention=config.convention,
        max_excluded=config.max_excluded,
    )
    now = lake._clock().astimezone(INDIA)
    session = date.fromisoformat(status.session) if status.session else None
    if status.ready:
        left_out = f"; left out {', '.join(sorted(status.excluded))}" if status.excluded else ""
        summary = (
            f"Data lake ready for {status.session}: "
            f"{len(status.symbols) - len(status.excluded)} stocks{left_out}"
        )
        alerts.send([*lines, summary])
        return 0
    late = [line for line in lines if LATE_FILE in line and any(t in line for t in NOT_YET)]
    if session is not None and now < deadline_of(session):
        alerts.send([line for line in lines if line not in late])
    else:
        why = "; ".join(status.problems) or "no reason recorded"
        others = [line for line in lines if line not in late]
        alerts.send([*others, f"NOT READY for {status.session}: forecasts are blocked. {why}"])
    return 1


def run_watch(lake, config: JobConfig, alerts: Alerts) -> int:
    """From another machine: alert unless the latest session is ready by its deadline."""
    now = lake._clock().astimezone(INDIA)
    try:
        session = daily_refresh._latest_session(lake)
    except Exception as error:
        alerts.send([f"Watch: the latest session can't be established: {_line(error)}"])
        return 1
    if now < deadline_of(session):
        return 0  # still within the job's retry window
    try:
        daily_refresh.require_ready(lake, config.symbols, allow_excluded=True)
    except daily_refresh.NotReadyError as error:
        alerts.send([f"Watch: NOT READY for {session} at {now:%H:%M}: {error}"])
        return 1
    return 0


def _line(error: Exception) -> str:
    return redact(f"{type(error).__name__}: {' '.join(str(error).split())}")


def redact(text: str) -> str:
    """Never let the webhook URL (a secret) reach a log or an alert."""
    secret = os.environ.get("DSC_ALERT_WEBHOOK", "").strip().strip("\"'")
    if secret:
        text = text.replace(secret, "<webhook>")
    return re.sub(r"(hooks\.slack\.com|/services)/\S+", r"\1/<secret>", text)


def main(argv: list[str] | None = None, *, lake=None, sinks=None) -> int:
    parser = argparse.ArgumentParser(description="Daily refresh job and its watch")
    parser.add_argument("command", choices=["refresh", "watch"])
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--state", type=Path, required=True)
    options = parser.parse_args(argv)
    sinks = sinks if sinks is not None else sinks_from_environment(options.state)
    options.state.mkdir(parents=True, exist_ok=True)
    try:
        # Overlapping runs from one schedule: the later one leaves it to the first.
        run_lock = _locked(options.state / f"{options.command}.lock", wait=False)
        run_lock.__enter__()
    except BlockingIOError:
        return 0
    alerts = None
    try:
        if lake is None:
            from dsc_datalake import DataLake

            lake = DataLake()
        alerts = Alerts(sinks, options.state, clock=lake._clock)
        config = JobConfig.load(options.config)
        command = run_refresh if options.command == "refresh" else run_watch
        return command(lake, config, alerts)
    except Exception as error:
        line = f"Daily job {options.command} failed: {_line(error)}"
        try:
            if alerts is None:
                raise RuntimeError("no state")
            alerts.send([line])
        except Exception:
            for sink in sinks:  # the alert state itself is broken: say so, every time
                try:
                    sink(line)
                except Exception:
                    pass
        return 2
    finally:
        run_lock.__exit__(None, None, None)


if __name__ == "__main__":
    sys.exit(main())
