"""The daily production refresh: fill the lake, check it, and say whether forecasts may run.

This module only does the work when called. It schedules nothing, and NSE's terms restrict
automated collection, so don't put it on a schedule before DSC-75 settles the usage rights.

- `refresh_daily` fetches what's missing up to the latest finished session, checks it, keeps
  the inputs and records the run. Data problems are returned and alerted, never raised.
- `require_ready` is what a forecast calls first; it raises `NotReadyError` unless the newest
  run for the latest finished session was ready. Anything it can't establish blocks.
- `check_refresh_ran` is called by something other than the job, because a job that never
  started can't report itself.

Runs are `_daily_refresh/<number>.json`, written under one lock and never changed.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field, fields
from datetime import date, datetime, timedelta

import pandas as pd

from dsc_datalake.cache import CacheMissError, FetchFailedError
from dsc_datalake.data_lake import DataLake, _session_final
from dsc_datalake.datasets.corporate_actions import (
    CORPORATE_ACTION_OBSERVATION_LOG,
    CORPORATE_ACTION_OBSERVATIONS,
)
from dsc_datalake.datasets.exchange_calendar import EXCHANGE_CALENDAR
from dsc_datalake.datasets.indian_stocks import clean_symbol
from dsc_datalake.datasets.nse_bhavcopy import NSE_CM_BHAVCOPY
from dsc_datalake.datasets.price_jumps import POSSIBLE_MISSED_ACTION
from dsc_datalake.date_ranges import to_date
from dsc_datalake.revisions import HistoryUnavailableError
from dsc_datalake.sources import nse_calendar_evidence
from dsc_datalake.sources.nse_bhavcopy import PUBLICATION_LAG, PUBLISHED_AFTER
from dsc_datalake.sources.source import TemporarySourceError

logger = logging.getLogger("dsc_datalake")

RUNS_FOLDER = "_daily_refresh"
LOOK_BACK = timedelta(days=14)
"""How far back the latest finished session is looked for; longer than any NSE closure."""
ATTEMPTS = 3
"""Tries per session file after a temporary failure, on top of the source's own retries."""
ROW_COUNT_RANGE = (0.7, 1.3)
"""A session file is unusual when its rows, over the median of the sessions before it, fall
outside this. Wide on purpose: it catches truncated or doubled files, not listings."""
ROW_COUNT_SESSIONS = 20
"""How many of the newest sessions the row-count check reads."""
REVIEW_WARNING = timedelta(days=14)
"""Warn this long before the reviewed NSE circular window ends."""
BLOCKING_REASONS = (
    "action_list_unavailable",
    "unresolved_factor",
    "unexplained_price_jump",
    "unverified_session",
    "identity_unresolved",
)
"""Coverage reasons that name a known problem. Merely unreviewed coverage is reported in
`unreviewed_symbols` and doesn't block."""


NOTED_FLAGS = {
    POSSIBLE_MISSED_ACTION: "large overnight move with no listed corporate action",
    "after_absence": "first session after one or more without a trade",
}
"""Price `quality_flags` that go into a run's `warnings`."""


class NotReadyError(RuntimeError):
    """The latest finished session has no ready refresh, so a forecast must not run."""


@dataclass(frozen=True)
class RefreshStatus:
    """One recorded run."""

    session: str | None
    """The latest finished session, or None when the calendar couldn't be read."""
    ready: bool
    problems: list[str]
    warnings: list[str]
    """Things to look at that don't block: large moves with no listed corporate action, days a
    stock didn't trade, and stocks whose rows begin after the first session. Those on the latest session are alerted too."""
    snapshot_id: str | None
    """Pin of the inputs of a ready run, for `get_equity_prices(..., snapshot_id=...)` with
    `adjust=convention`. Unlike other pins, its data is kept after newer versions arrive. Read
    a run with `read_ready_prices`: by symbol, stocks in `isins` come back short."""
    symbols: list[str]
    unreviewed_symbols: list[str]
    """Stocks whose corporate actions rest on NSE's list alone (no approved coverage)."""
    start: str
    convention: str
    started_at: str
    finished_at: str
    excluded: dict[str, str] = field(default_factory=dict)
    """Stocks left out of a ready run, and why. The snapshot doesn't hold them."""
    isins: dict[str, str] = field(default_factory=dict)
    """Stocks whose history since `start` is partly under an earlier symbol, so were checked by
    their ISIN, which stays the same through a rename: {stock: ISIN}. Read them with
    `by="isin"` and `isin_snapshot_id`; `read_ready_prices` does both."""
    isin_snapshot_id: str | None = None
    """Pin of the inputs of the stocks in `isins`, read by ISIN."""

    @property
    def usable_symbols(self) -> list[str]:
        """The stocks a forecast may use: those `snapshot_id` holds, and those in `isins`, which
        `isin_snapshot_id` holds."""
        return [s for s in self.symbols if s not in self.excluded]


def read_ready_prices(
    lake: DataLake, run: RefreshStatus, *, on_unverified_coverage: str = "flag"
) -> pd.DataFrame:
    """The adjusted prices of `run.usable_symbols` from `run.start` to `run.session`, as pinned.

    Stocks in `run.isins` are read by ISIN, so their rows under an earlier symbol are included;
    their `query` is still the stock's current symbol.
    """
    by_symbol = [s for s in run.usable_symbols if s not in run.isins]
    by_isin = [s for s in run.usable_symbols if s in run.isins]
    frames = []
    for names, by, pin in (
        (by_symbol, "symbol", run.snapshot_id),
        (by_isin, "isin", run.isin_snapshot_id),
    ):
        if not names:
            continue
        ids = names if by == "symbol" else [run.isins[s] for s in names]
        frame = lake.get_equity_prices(
            ids,
            run.start,
            run.session,
            adjust=run.convention,
            by=by,
            snapshot_id=pin,
            on_unverified_coverage=on_unverified_coverage,
        )
        if by == "isin":
            frame["query"] = frame["query"].map({run.isins[s]: s for s in names})
        frames.append(frame)
    if not frames:
        raise ValueError("The run has no usable stocks")
    out = pd.concat(frames, ignore_index=True) if len(frames) > 1 else frames[0]
    return out.sort_values(["query", "date"], kind="stable").reset_index(drop=True)


def refresh_daily(
    lake: DataLake,
    symbols: str | Iterable[str],
    *,
    start: str | date,
    alert: Callable[[str], object],
    convention: str = "split_adjusted",
    retry_wait_seconds: float = 30,
    row_count_range: tuple[float, float] = ROW_COUNT_RANGE,
    max_excluded: int = 0,
) -> RefreshStatus:
    """Bring `start` to the latest finished session up to date for `symbols`, and record it.

    `alert` gets one line of text per problem. Rerunning is safe: stored files aren't fetched
    again. `max_excluded` is how many stocks may be left out, by name, when only they have a
    problem; with more, or when nothing remains, the run isn't ready. Market-wide problems (the
    calendar, a session file) always block every stock. Runs take turns on a lock. Only a storage failure, which leaves nothing to record
    the run in, is raised, after an alert.
    """
    tickers, first = _tickers(symbols), to_date(start)
    if convention == "none":
        raise ValueError("convention must be an adjusted one; raw prices need no readiness run")
    storage = lake._cache.storage
    try:
        with storage.lock(RUNS_FOLDER):
            started = lake._clock().isoformat()
            session, problems, notes, unreviewed, pin, isin_pin = None, [], [], [], None, None
            excluded: dict[str, str] = {}
            isins: dict[str, str] = {}
            try:
                sessions = _finished_sessions(lake, first, cache="normal")
                if not sessions:
                    raise LookupError(f"no finished session since {first}")
                session = sessions[-1]
            except Exception as error:
                problems.append(f"calendar: {_line(error)}")
            else:
                problems += _fill_sessions(lake, sessions, retry_wait_seconds)
                problems += _unusual_row_counts(lake, sessions, row_count_range)
                if not problems:
                    bad, notes, unreviewed, isins = _check_prices(
                        lake, tickers, sessions, convention
                    )
                    systemic = any(why.startswith(SYSTEMIC) for why in bad.values())
                    if not systemic and len(bad) <= max_excluded and len(bad) < len(tickers):
                        excluded = bad
                    else:
                        problems += [f"{ticker}: {why}" for ticker, why in bad.items()]
                if not problems:
                    usable = [ticker for ticker in tickers if ticker not in excluded]
                    isins = {t: isins[t] for t in usable if t in isins}
                    try:
                        # Every stock, so the pin is never missing; read the renamed ones from
                        # `isin_snapshot_id`, as `read_ready_prices` does.
                        pin = _keep_inputs(lake, usable, first, session, convention)
                        if isins:
                            isin_pin = _keep_inputs(
                                lake, list(isins.values()), first, session, convention, by="isin"
                            )
                    except Exception as error:
                        problems.append(f"{session}: inputs couldn't be kept: {_line(error)}")
            status = RefreshStatus(
                session=str(session) if session else None,
                ready=not problems,
                problems=problems,
                warnings=notes,
                snapshot_id=pin,
                symbols=tickers,
                unreviewed_symbols=unreviewed,
                start=str(first),
                convention=convention,
                started_at=started,
                finished_at=lake._clock().isoformat(),
                excluded=excluded if not problems else {},
                isins=isins if not problems else {},
                isin_snapshot_id=isin_pin,
            )
            number = max(_run_numbers(storage), default=0) + 1
            storage.write_json(_run_path(number), asdict(status))
    except Exception as error:
        alert(f"Daily refresh failed before it could be recorded: {_line(error)}")
        raise
    fresh = [n for n in notes if f" on {session}" in n]
    left_out = [f"{ticker} left out on {session}: {why}" for ticker, why in excluded.items()]
    lines = [f"Daily refresh: {p}" for p in [*problems, *left_out, *fresh]]
    _send(alert, [*lines, *_review_warning(lake)])
    return status


def require_ready(
    lake: DataLake, symbols: str | Iterable[str], *, allow_excluded: bool = False
) -> RefreshStatus:
    """The ready run a forecast of `symbols` may use now, else NotReadyError.

    A run that left out any of `symbols` is refused, unless `allow_excluded`: the caller then
    forecasts `usable_symbols` only.

    It is the newest run for the latest session that had all of `symbols`. A later run for any
    of them that wasn't ready blocks, until all of `symbols` are refreshed together again.
    """
    tickers = _tickers(symbols)
    try:
        session = _latest_session(lake)
    except Exception as error:
        raise NotReadyError(f"The latest session can't be established: {_line(error)}") from error
    run = _newest_run(lake, session, tickers)
    if run is None:
        raise NotReadyError(f"No refresh of {', '.join(tickers)} is recorded for {session}")
    if not run.ready:
        raise NotReadyError(f"The refresh for {session} isn't ready: {'; '.join(run.problems)}")
    missing = [ticker for ticker in tickers if ticker in run.excluded]
    if not set(tickers) <= set(run.symbols):
        # A newer run of some of them left one out; an older run of all of them doesn't count.
        why = "; ".join(f"{ticker}: {run.excluded[ticker]}" for ticker in missing)
        raise NotReadyError(f"A later refresh for {session} left out {why}")
    if missing and (not allow_excluded or len(missing) == len(tickers)):
        why = "; ".join(f"{ticker}: {run.excluded[ticker]}" for ticker in missing)
        raise NotReadyError(f"The refresh for {session} left out {why}")
    return run


def check_refresh_ran(
    lake: DataLake, symbols: str | Iterable[str], *, alert: Callable[[str], object]
) -> None:
    """Alert when no run is recorded for the latest finished session. Call it after the run
    is due. A run that failed has already alerted."""
    tickers = _tickers(symbols)
    try:
        session = _latest_session(lake)
    except Exception as error:
        alert(f"Daily refresh check: the latest session can't be established: {_line(error)}")
        return
    if _newest_run(lake, session, tickers, partial_failures=False) is None:
        alert(f"Daily refresh: no run of {', '.join(tickers)} is recorded for {session}")


def refresh_history(lake: DataLake) -> pd.DataFrame:
    """One row per recorded run, oldest first."""
    storage = lake._cache.storage
    runs = [storage.read_json(_run_path(number)) for number in _run_numbers(storage)]
    frame = pd.DataFrame(runs, columns=list(RefreshStatus.__dataclass_fields__))
    frame["session"] = pd.to_datetime(frame["session"])
    for column in ("started_at", "finished_at"):
        frame[column] = pd.to_datetime(frame[column], utc=True, format="ISO8601")
    return frame


# ----- Sessions -----


def _finished_sessions(
    lake: DataLake, first: date, *, cache: str, last: date | None = None
) -> list[date]:
    """Sessions from `first` whose file is final now. A weekday the calendar can't vouch for
    counts as a session, so it is looked for rather than skipped."""
    dataset, _ = lake._find(NSE_CM_BHAVCOPY)
    now = lake._clock()
    today = now.astimezone(dataset.timezone).date()
    if first > today:
        return []
    calendar = lake.get_exchange_calendar(first, last or today, segments="CM", cache=cache)
    found = []
    for row in calendar.itertuples():
        day, status = row.session_date.date(), row.trading_status
        if status == "closed" or (status != "open" and day.weekday() >= 5):
            continue
        if day < today or _session_final(now, status, row.close_utc):
            found.append(day)
    return sorted(found)


def _stored_sessions(lake: DataLake, first: date) -> list[date]:
    """`_finished_sessions` for a lake that can't be written, whose calendar ends at the last run.

    A weekday after that end can't be shown closed, so it counts as a session once its file would
    be final, and then no run matches it. A weekend counts when a reviewed circular announced a
    session on it; one announced after the review isn't known here, nor to the calendar.
    """
    dataset, _ = lake._find(NSE_CM_BHAVCOPY)
    now = lake._clock().astimezone(dataset.timezone)
    stored = lake.summary(EXCHANGE_CALENDAR)
    end = to_date(stored["stored_to"].iloc[0])
    last = min(end, now.date())
    found = _finished_sessions(lake, first, cache="offline", last=last)
    special = {s.day: s for s in nse_calendar_evidence.SPECIAL_SESSIONS if s.segment == "CM"}
    for moment in pd.date_range(last + timedelta(days=1), now.date()):
        day = moment.date()
        if day.weekday() < 5:
            final = day < now.date() or now.time() >= PUBLISHED_AFTER
        elif day in special:
            close = pd.Timestamp(datetime.combine(day, special[day].close, dataset.timezone))
            final = day < now.date() or _session_final(now, "open", close)
        else:
            continue
        if final:
            found.append(day)
    return found


def _latest_session(lake: DataLake) -> date:
    """Read from what's stored, so a forecast that can only read the lake can ask."""
    dataset, _ = lake._find(NSE_CM_BHAVCOPY)
    first = lake._clock().astimezone(dataset.timezone).date() - LOOK_BACK
    try:
        sessions = _finished_sessions(lake, first, cache="offline")
    except CacheMissError:
        try:
            sessions = _finished_sessions(lake, first, cache="normal")
        except PermissionError:
            sessions = _stored_sessions(lake, first)
    if not sessions:
        raise LookupError(f"the calendar shows no finished session since {first}")
    return sessions[-1]


# ----- Filling and checking -----


def _fill_sessions(lake: DataLake, sessions: list[date], wait: float) -> list[str]:
    stored = set(lake._stored_keys(NSE_CM_BHAVCOPY, sessions[0], sessions[-1]))
    problems = []
    for day in sessions:
        if day.isoformat() in stored:
            continue
        for attempt in range(1, ATTEMPTS + 1):
            try:
                lake.get_bhavcopy(day)
                break
            except Exception as error:
                if attempt < ATTEMPTS and _is_temporary(error):
                    time.sleep(wait)
                    continue
                problems.append(f"{day}: session file unavailable: {_line(error)}")
                break
    return problems


def _is_temporary(error: Exception) -> bool:
    causes = error.failures.values() if isinstance(error, FetchFailedError) else [error]
    return all(isinstance(cause, TemporarySourceError) for cause in causes)


def _unusual_row_counts(
    lake: DataLake, sessions: list[date], allowed: tuple[float, float]
) -> list[str]:
    """Compare the newest session with the ones before it."""
    counts = []
    for day in sessions[-ROW_COUNT_SESSIONS - 1 :]:
        try:
            counts.append(len(lake.get_bhavcopy(day, cache="offline")))
        except CacheMissError:
            continue  # already reported as unavailable
        except Exception as error:
            return [f"{day}: stored session file can't be read: {_line(error)}"]
    if len(counts) < 2:
        return []
    usual = pd.Series(counts[:-1]).median()
    if allowed[0] * usual <= counts[-1] <= allowed[1] * usual:
        return []
    return [f"{sessions[-1]}: unusual row count {counts[-1]}; recent sessions have {usual:g}"]


SYSTEMIC = "not this stock's fault: "
"""Prefix of a problem with the storage or the connection, which blocks the whole run: leaving
the stock out would hide a fault that may hit every stock tomorrow."""


def _reason(error: Exception) -> str:
    causes = [error]
    if isinstance(error, FetchFailedError):
        causes += list(error.failures.values())
    if any(isinstance(c, (OSError, TemporarySourceError, TimeoutError)) for c in causes):
        return SYSTEMIC + _line(error)
    return _line(error)


def _check_prices(
    lake: DataLake, tickers: list[str], sessions: list[date], convention: str
) -> tuple[dict[str, str], list[str], list[str], dict[str, str]]:
    """({stock: problem}, warnings, stocks with unreviewed coverage, {stock: ISIN} for stocks
    checked by ISIN), observing each action list."""
    first, session = sessions[0], sessions[-1]
    bad: dict[str, str] = {}
    isins: dict[str, str] = {}

    def read(names, by="symbol"):
        # Flag, not raise: one stock's unresolved event or identity would fail the read for
        # all. Flagged rows carry a blocking coverage_reason or continuity_break, checked below.
        return lake.get_equity_prices(
            names,
            first,
            session,
            adjust=convention,
            by=by,
            on_unverified_coverage="flag",
            on_unresolved="flag",
        )

    def read_stock(ticker):
        if ticker in isins:
            return read([isins[ticker]], by="isin").assign(query=ticker)
        return read([ticker])

    def by_isin(ticker: str, short: pd.DataFrame) -> pd.DataFrame | None:
        """`ticker`'s rows by its current ISIN, when they make its history complete.

        A rename leaves the earlier rows under the old symbol; the ISIN stays the same. The
        ISIN's rows must begin on the first session (a read by ISIN doesn't flag an ISIN change
        or a late start), and its newest row must still be under `ticker`, or the stock was
        renamed away. A systemic failure of the read is recorded against the stock as such.
        """
        mine = short[short["query"] == ticker].sort_values("date")
        known = mine["isin"].dropna() if "isin" in mine else pd.Series(dtype=object)
        if known.empty:
            return None
        isin = str(known.iloc[-1])
        try:
            frame = read([isin], by="isin")
        except Exception as error:
            reason = _reason(error)
            if reason.startswith(SYSTEMIC):
                bad[ticker] = reason
            return None
        if frame.attrs["incomplete"] or frame.empty or frame["date"].min().date() != first:
            return None
        if frame.sort_values("date")["symbol"].iloc[-1] != ticker:
            return None
        isins[ticker] = isin
        return frame.assign(query=ticker)

    def read_all() -> dict[str, pd.DataFrame]:
        """Read every stock not yet bad, naming each one that fails or falls short.

        Each read loads every session file, so a read per stock costs as much as one per stock
        times the number of stocks. One read covers them all; if it fails, the stocks are split
        in half and each half read again, down to the stocks that fail on their own. Stocks a
        read names as falling short are read alone, so each gets its own message.
        """
        frames: dict[str, pd.DataFrame] = {}

        def settle(group: list[str]) -> None:
            try:
                joint = read(group)
            except Exception as error:
                if len(group) == 1:
                    bad[group[0]] = _reason(error)
                    return
                logger.warning(
                    "price check of %d stocks failed, splitting: %s", len(group), _line(error)
                )
                half = len(group) // 2
                settle(group[:half])
                settle(group[half:])
                return
            incomplete = joint.attrs["incomplete"]
            if len(group) == 1:
                if not incomplete:
                    frames[group[0]] = joint
                elif (renamed := by_isin(group[0], joint)) is not None:
                    frames[group[0]] = renamed
                elif group[0] not in bad:
                    # Missing history isn't an error for a price read, but a forecast would
                    # train on the rest.
                    bad[group[0]] = f"history is incomplete: {'; '.join(incomplete)}"
                return
            short = set(joint.attrs.get("incomplete_queries", ()))
            if incomplete and not short:  # can't tell whose: split
                half = len(group) // 2
                settle(group[:half])
                settle(group[half:])
                return
            for ticker in group:
                if ticker in short:
                    settle([ticker])
                else:
                    frames[ticker] = joint

        names = [ticker for ticker in tickers if ticker not in bad]
        if names:
            settle(names)
        return frames

    frames = read_all()
    listed = {s for f in frames.values() for s in f.attrs["ledger_symbols"]} | set(bad)
    old = _lists_read_too_early(lake, sorted(listed), session)
    if old:
        stale = {}
        for symbol in old:
            try:
                lake.get_corporate_action_ledger([f"NSE:{symbol}"], cache="refresh")
            except Exception as error:
                reason = _reason(error)
                stale[symbol] = (
                    reason
                    if reason.startswith(SYSTEMIC)
                    else f"action list can't be read again: {reason}"
                )
        bad.clear()
        isins.clear()
        frames = read_all()
        if stale:
            # A list can belong to a stock's earlier symbol, so ask which lists each one uses.
            for ticker in list(frames):
                used = {ticker, *read_stock(ticker).attrs["ledger_symbols"]} & set(stale)
                if used:
                    bad[ticker] = "; ".join(stale[symbol] for symbol in sorted(used))
    notes, unreviewed = [], []
    for ticker, frame in frames.items():
        if ticker in bad:
            continue
        mine = frame[frame["query"] == ticker]
        if mine.empty or mine["date"].max().date() != session:
            bad[ticker] = f"no row on {session} (renamed, suspended or untraded)"
            continue
        reasons = mine["coverage_reason"].dropna().astype(str)
        known = reasons[reasons.str.startswith(BLOCKING_REASONS)]
        if mine["continuity_break"].any() or not known.empty:
            why = known.iloc[0] if not known.empty else "continuity_break"
            bad[ticker] = f"adjusted prices can't be trusted ({why})"
            continue
        if mine["action_coverage"].ne("verified").any():
            unreviewed.append(ticker)
        began = mine["date"].min().date()
        if began > first:
            notes.append(f"{ticker} on {began}: first row; nothing earlier since {first}")
        flags = mine["quality_flags"].fillna("").str.split(";")
        for flag, text in NOTED_FLAGS.items():
            days = mine.loc[[flag in f for f in flags], "date"]
            notes += [f"{ticker} on {day.date()}: {text}" for day in days]
    for ticker in list(isins):
        if ticker in bad:
            del isins[ticker]
    return bad, notes, unreviewed, isins


def _lists_read_too_early(lake: DataLake, symbols: list[str], session: date) -> list[str]:
    """Stocks whose newest action list was read before `session`'s file was final.

    The lake reads a list at most once a day, so one read in the morning would otherwise hide an
    event that NSE listed later that day.
    """
    dataset, source = lake._find(CORPORATE_ACTION_OBSERVATIONS)
    group = lake._group(dataset, source)
    final = pd.Timestamp(datetime.combine(session, PUBLISHED_AFTER, dataset.timezone))
    calendar = lake.get_exchange_calendar(session, session, segments="CM", cache="offline")
    closes = calendar["close_utc"].dropna()
    if not closes.empty:
        final = max(final, closes.iloc[0] + PUBLICATION_LAG)
    found = []
    for symbol in symbols:
        key = lake._make_keys(dataset, f"NSE:{symbol}")[0]
        log = lake._cache.read_stored(group, source, key)[CORPORATE_ACTION_OBSERVATION_LOG]
        if not log.empty and pd.to_datetime(log["observed_at"], utc=True).max() < final:
            found.append(symbol)
    return found


def _keep_inputs(
    lake: DataLake,
    tickers: list[str],
    first: date,
    session: date,
    convention: str,
    *,
    by: str = "symbol",
) -> str:
    """Pin what the run used and copy it out of reach of `prune`."""
    pin = lake.snapshot_adjusted_equity_prices(
        tickers, first, session, convention=convention, by=by
    )
    parts, waiting = {}, [pin]
    while waiting:
        document = lake._cache.snapshot_info(waiting.pop())
        waiting += [p for p in document.get("components", {}).values() if p]
        for part in document["selection"]:
            parts[part["folder"], part["revision_id"]] = None
    if not parts:
        raise HistoryUnavailableError(f"Pin {pin} names no stored data")
    with ThreadPoolExecutor(max_workers=lake.settings.max_parallel_fetches) as pool:
        list(pool.map(lambda part: lake._cache.revisions.archive(*part), parts))
    return pin


# ----- Run records and alerts -----


def _run_numbers(storage) -> list[int]:
    names = (name.removesuffix(".json") for name in storage.list_files(RUNS_FOLDER))
    return sorted(int(name) for name in names if name.isdigit())


def _run_path(number: int) -> str:
    return f"{RUNS_FOLDER}/{number:08d}.json"


def _newest_run(
    lake: DataLake, session: date, tickers: list[str], *, partial_failures: bool = True
) -> RefreshStatus | None:
    """The newest run for `session` that had all of `tickers`, or, with `partial_failures`, a
    later one for some of them that wasn't ready."""
    storage = lake._cache.storage
    for number in reversed(_run_numbers(storage)):
        run = _load_run(storage.read_json(_run_path(number)))
        if run.session is None:
            continue
        if run.session < str(session):
            return None  # runs are in time order
        if run.session != str(session):
            continue
        shared = set(tickers) & set(run.symbols)
        left_out = shared & set(run.excluded)
        # A later run that rejected one of these stocks outranks an earlier one that passed it.
        if shared == set(tickers) or (partial_failures and shared and (not run.ready or left_out)):
            return run
    return None


def _load_run(record: dict) -> RefreshStatus:
    """A recorded run, ignoring fields a newer version of this code added."""
    known = {f.name for f in fields(RefreshStatus)}
    return RefreshStatus(**{k: v for k, v in record.items() if k in known})


def _review_warning(lake: DataLake) -> list[str]:
    dataset, _ = lake._find(NSE_CM_BHAVCOPY)
    today = lake._clock().astimezone(dataset.timezone).date()
    through = nse_calendar_evidence.EXCEPTIONS_REVIEWED_THROUGH
    if today + REVIEW_WARNING < through:
        return []
    return [
        f"Daily refresh: the calendar review covers NSE circulars only through {through}; later "
        "special sessions or late holidays may be missing until it is reviewed again"
    ]


def _send(alert: Callable[[str], object], lines: list[str]) -> None:
    """Try every alert even if one fails, then raise the first failure."""
    failure = None
    for line in lines:
        try:
            alert(line)
        except Exception as error:
            logger.error("alert_failed: %s (%s)", line, error, extra={"event": "alert_failed"})
            failure = failure or error
    if failure is not None:
        raise failure


def _tickers(symbols: str | Iterable[str]) -> list[str]:
    names = [symbols] if isinstance(symbols, str) else list(symbols)
    found = []
    for name in names:
        exchange, ticker = clean_symbol(str(name)).split(":", 1)
        if exchange != "NSE":
            raise ValueError(f"{name}: the daily refresh covers NSE stocks only")
        if ticker not in found:
            found.append(ticker)
    if not found:
        raise ValueError("Name at least one symbol")
    return found


def _line(error: Exception) -> str:
    return f"{type(error).__name__}: {' '.join(str(error).split())}"
