"""Backfill years of NSE F&O and equity daily files into the lake, with a size estimate.

Run it from the data-lake folder. With the DSC_DATALAKE_AZURE_* settings in `.env` it fills that
container; `--root` fills a local folder instead:

    uv sync --extra azure
    uv run python scripts/backfill_nse_fo.py                    # the last 10 years
    uv run python scripts/backfill_nse_fo.py --estimate-only    # sample, estimate, stop
    uv run python scripts/backfill_nse_fo.py --years 3 --no-cm  # shorter, F&O files only

Everything is stored through the lake's normal `get` (same checks, locks, receipts and
revisions as any read), in this order:

1. `nse_fo_session_contracts`, every FO session: the F&O bhavcopy, every contract of every
   underlying. It backs `get_fo_prices`, `fo_price_coverage`, `find_fo_contracts` and rolls.
2. `nse_fo_contract_master`, from 5-Feb-2024 (the first archived file): lot, tick and
   settlement terms for `with_specs=True` and `get_fo_contract_specs`. `--no-masters` skips it.
3. `nse_cm_bhavcopy`, every session: the equity bhavcopy, which holds the official raw daily bar
   of every NSE stock. It backs `get_equity_prices` and stock underlying IDs for F&O specs.
   `--no-cm` skips it.
4. The corporate-action ledger of every stock in the universe, which adjusted equity prices
   need. A renamed stock's ledger is read under its current symbol when an ISIN-verified rename
   leads there (`nse_symbol_lineage`). `--no-actions` skips it.

NSE publishes 1-3 as one whole-market file per session, so there is no way to download only
some symbols. The universe is every stock that had F&O contracts on any session in the range,
plus `--indices`, read from the stored F&O files themselves.

The run is resumable: files already stored are skipped without being read, and anything that
failed is fetched again by the next run. It starts by fetching one session per year and
dataset, measures what each stores (data, receipt tables and NSE's original file) and prints
the projected size; the estimate is printed again every `--report-every` files.

Run files, in `--out`:

- `fo_sessions_seen.json`: per session, the indices and the stocks (with their F&O turnover in
  INR) its F&O file lists, so a rerun never reads a stored file twice.
- `fo_universe.json`: the indices, and each stock's first and last F&O session, session count,
  F&O turnover and the symbol its corporate actions were read under.
- `fo_backfill_failures.json`: what failed, by dataset and key; removed when nothing did.

Exit status: 0 when every session file in the range is stored or is a reviewed provider gap
(an approved `source_file_gap` fact), 1 when any failed, 130 when stopped with Ctrl+C.

NSE's terms of use restrict automated collection; see docs/catalogue.md#ownership-and-permitted-use.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from collections import Counter, defaultdict
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd

from dsc_datalake import DataLake, FetchFailedError, LocalStorage, WarningSummary
from dsc_datalake.datasets import NSE_CM_BHAVCOPY, NSE_FO_CONTRACT_MASTER, NSE_FO_SESSION_CONTRACTS
from dsc_datalake.sources.nse_bhavcopy import ArchiveMissingError
from dsc_datalake.sources.nse_fo_contracts import MASTER_ARCHIVE_FROM

INDIA = ZoneInfo("Asia/Kolkata")
DEFAULT_INDICES = ("NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY")
INDEX_INSTRUMENTS = ("FUTIDX", "OPTIDX")
STOCK_INSTRUMENTS = ("FUTSTK", "OPTSTK")
TURNOVER_TO_INR = {"legacy": 100_000.0, "udiff": 1.0}  # legacy files publish INR lakh
REVISIONS = "_revisions"
SESSIONS_FILE = "fo_sessions_seen.json"
UNIVERSE_FILE = "fo_universe.json"
FAILURES_FILE = "fo_backfill_failures.json"
WARNING_SUMMARY_FILE = "fo_warning_summary.json"
QUIET_EVENTS = frozenset({"governance_unverified", "data_warning", "calendar_unverified"})
"""Library warnings logged once per file or per process; counted and summarised at the end."""

logger = logging.getLogger("backfill_nse_fo")


def short(error: BaseException) -> str:
    """One line naming the error, short enough for the log and the failures file."""
    text = str(error).splitlines()[0] if str(error) else ""
    return f"{type(error).__name__}: {text}"[:300]


@dataclass
class Target:
    """One whole-market file per session: the lake dataset, its source folder and first day."""

    dataset: str
    source: str
    label: str
    first_day: date = date.min
    revisions_group: str | None = None
    stored: dict[str, int] = field(default_factory=dict)  # key -> bytes in storage
    planned: list[str] = field(default_factory=list)  # every key in the range, newest first
    reviewed_gaps: frozenset[str] = frozenset()  # keys an approved fact says NSE has no file for
    failed: dict[str, str] = field(default_factory=dict)
    gaps: dict[str, str] = field(default_factory=dict)  # reviewed gaps whose file is still missing

    @property
    def todo(self) -> list[str]:
        return [key for key in self.planned if key not in self.stored]

    def plan(self, sessions: list[date]) -> None:
        newest_first = sorted(sessions, reverse=True)
        self.planned = [d.isoformat() for d in newest_first if d >= self.first_day]


def make_targets(*, masters: bool = True, cm: bool = True) -> list[Target]:
    """The datasets to fill, F&O bhavcopies first: the universe is read from them."""
    targets = [Target(NSE_FO_SESSION_CONTRACTS, "nse_fo_session_contracts", "F&O bhavcopy")]
    if masters:
        targets.append(
            Target(
                NSE_FO_CONTRACT_MASTER,
                "nse_fo_contract_master",
                "F&O contract master",
                MASTER_ARCHIVE_FROM,
            )
        )
    if cm:
        targets.append(Target(NSE_CM_BHAVCOPY, "nse_bhavcopy", "Equity bhavcopy"))
    return targets


@dataclass
class Progress:
    targets: list[Target]
    report_every: int
    fetched: int = 0
    reported: int = 0
    started: float = field(default_factory=time.monotonic)


# ----- Storage inventory: what is stored and how many bytes, without reading any file -----


def blob_sizes(storage, folder: str) -> Iterator[tuple[str, int]]:
    """(path inside `folder`, size in bytes) of every file below `folder`, recursively."""
    if isinstance(storage, LocalStorage):
        base = storage.root / folder
        if base.is_dir():
            for path in base.rglob("*"):
                if path.is_file():
                    yield path.relative_to(base).as_posix(), path.stat().st_size
        return
    container = getattr(storage, "container", None)
    if container is None:
        raise TypeError(f"Can't measure {storage!r}: only local and Azure storage are supported")
    start = "/".join(p for p in (storage.prefix, folder) if p) + "/"
    for blob in container.list_blobs(name_starts_with=start):
        yield blob.name[len(start) :], blob.size


def take_inventory(storage, target: Target) -> None:
    """Fill `target.stored` with every key that has a committed version and a data file, and the
    bytes each key uses
    (its data partition plus its revision folder: manifests, receipt tables, original file)."""
    if target.revisions_group is None:
        for group in storage.list_folders(REVISIONS):
            if target.source in storage.list_folders(f"{REVISIONS}/{group}"):
                target.revisions_group = group
                break
    sizes: dict[str, int] = defaultdict(int)
    has_data = set()
    for path, size in blob_sizes(storage, f"{target.dataset}/{target.source}"):
        key, _, name = path.partition("/")
        sizes[key] += size
        if name.startswith("data-") and name.endswith(".parquet"):
            has_data.add(key)
    committed = None
    if target.revisions_group:
        committed = set()
        folder = f"{REVISIONS}/{target.revisions_group}/{target.source}"
        for path, size in blob_sizes(storage, folder):
            key, _, name = path.partition("/")
            sizes[key] += size
            if name == "_head.json":
                committed.add(key)
    # A data file without a committed version is left from a stopped run (Ctrl+C between the
    # write and the commit): fetch that key again.
    stored = has_data if committed is None else has_data & committed
    target.stored = {key: sizes[key] for key in stored}


# ----- Planning -----


def years_before(day: date, years: int) -> date:
    """The same day `years` earlier; 29 February becomes the 28th in a non-leap year."""
    try:
        return day.replace(year=day.year - years)
    except ValueError:
        return day.replace(year=day.year - years, day=28)


def open_fo_sessions(lake: DataLake, first: date, last: date) -> list[date]:
    """FO sessions the calendar shows open. Unknown days (unreviewed weekends before 2019) are
    left out, as the lake's own F&O calls do unless asked to probe them."""
    calendar = lake.get_exchange_calendar(first, last, segments="FO")
    days = calendar.loc[calendar["trading_status"] == "open", "session_date"]
    return sorted(day.date() for day in days)


def samples(target: Target) -> list[str]:
    """The newest unstored key of every year that has nothing stored yet, so the estimate
    rests on at least one real file per year (file sizes grow with the option chains)."""
    years_stored = {key[:4] for key in target.stored}
    picked = {}
    for key in target.todo:
        year = key[:4]
        if year not in years_stored and year not in picked:
            picked[year] = key
    return list(picked.values())


# ----- Estimate -----


def size_text(size: float) -> str:
    return f"{size / 1e9:,.2f} GB" if size >= 1e9 else f"{size / 1e6:,.1f} MB"


def per_year_average(target: Target) -> dict[str, float]:
    totals: dict[str, list[int]] = defaultdict(list)
    for key, size in target.stored.items():
        totals[key[:4]].append(size)
    return {year: sum(sizes) / len(sizes) for year, sizes in totals.items()}


def projected_bytes(target: Target) -> tuple[float, int]:
    """(bytes the unstored keys will add, how many of them had no measured year to go on).

    A year with nothing stored uses the nearest measured year."""
    averages = per_year_average(target)
    if not averages:
        return 0.0, len(target.todo)
    years = sorted(averages)
    total = 0.0
    for key in target.todo:
        year = key[:4]
        if year not in averages:
            year = min(years, key=lambda y: abs(int(y) - int(key[:4])))
        total += averages[year]
    return total, 0


def print_estimate(progress: Progress, title: str) -> None:
    lines = [f"\n=== {title} ==="]
    lines.append(
        f"{'dataset':24s} {'sessions':>8s} {'stored':>7s} {'to fetch':>8s} {'failed':>6s}"
        f" {'stored size':>12s} {'to add (est)':>13s} {'final (est)':>12s}"
    )
    grand_stored = grand_added = 0.0
    unmeasured = remaining = 0
    for t in progress.targets:
        in_range = [k for k in t.planned if k in t.stored]
        stored = sum(t.stored[k] for k in in_range)
        added, blind = projected_bytes(t)
        unmeasured += blind
        remaining += len(t.todo)
        grand_stored += stored
        grand_added += added
        lines.append(
            f"{t.label:24s} {len(t.planned):8d} {len(in_range):7d} {len(t.todo):8d}"
            f" {len(t.failed):6d} {size_text(stored):>12s} {size_text(added):>13s}"
            f" {size_text(stored + added):>12s}"
        )
    lines.append(
        f"{'total':24s} {'':8s} {'':7s} {remaining:8d} {'':6s} {size_text(grand_stored):>12s}"
        f" {size_text(grand_added):>13s} {size_text(grand_stored + grand_added):>12s}"
    )
    for t in progress.targets:
        averages = per_year_average(t)
        if averages:
            by_year = ", ".join(f"{y}: {size_text(averages[y])}" for y in sorted(averages))
            lines.append(f"  {t.label} per session -> {by_year}")
        if t.gaps:
            lines.append(
                f"  {t.label}: {len(t.gaps)} reviewed provider gap(s), not failures: "
                + ", ".join(sorted(t.gaps))
            )
    if unmeasured:
        lines.append(f"  {unmeasured} session(s) have no measured file yet; not in the estimate")
    elapsed = time.monotonic() - progress.started
    if progress.fetched and remaining:
        eta = timedelta(seconds=int(elapsed / progress.fetched * remaining))
        lines.append(
            f"  {progress.fetched} files fetched in {timedelta(seconds=int(elapsed))}; ETA {eta} "
            "for the session files (corporate actions add roughly 5-10 s per stock at the end)"
        )
    lines.append(
        "  Sizes include the lake's receipt copy and NSE's original file; every "
        "version is kept, so each later refresh of a file adds about as much again. "
        "Corporate-action ledgers are small (KBs per stock) and not counted."
    )
    print("\n".join(lines), flush=True)


# ----- Which underlyings each F&O session lists -----


class SessionsSeen:
    """session -> {"indices": [...], "stocks": {symbol: F&O turnover in INR}}, kept in a local
    JSON file so the universe never needs a stored session file read twice."""

    def __init__(self, path: Path):
        self.path = path
        self.sessions: dict[str, dict] = json.loads(path.read_text()) if path.exists() else {}
        self.unsaved = 0

    def add(self, frame: pd.DataFrame) -> None:
        if frame.empty:
            return
        for stamp, rows in frame.groupby("session"):
            session = pd.Timestamp(stamp).date().isoformat()
            indices = rows.loc[rows["instrument"].isin(INDEX_INSTRUMENTS), "underlying_symbol"]
            stocks = rows[rows["instrument"].isin(STOCK_INSTRUMENTS)]
            inr = stocks["turnover"] * stocks["file_format"].map(TURNOVER_TO_INR).fillna(1.0)
            turnover = inr.groupby(stocks["underlying_symbol"]).sum()
            self.sessions[session] = {
                "indices": sorted(set(indices)),
                "stocks": {s: round(float(v)) for s, v in turnover.items()},
            }
            self.unsaved += 1

    def save(self) -> None:
        if self.unsaved:
            self.path.write_text(json.dumps(self.sessions, separators=(",", ":")))
            self.unsaved = 0


def scan_stored(lake: DataLake, target: Target, seen: SessionsSeen, batch: int) -> None:
    """Read the stored F&O files of the range that `seen` doesn't cover yet (e.g. from a run
    that stopped, or a batch that partly failed), offline."""
    missing = [key for key in target.planned if key in target.stored and key not in seen.sessions]
    if not missing:
        return
    print(f"Reading {len(missing)} stored F&O file(s) for their underlyings", flush=True)
    for i in range(0, len(missing), batch):
        chunk = missing[i : i + batch]
        try:
            seen.add(lake.get(target.dataset, keys=chunk, cache="offline"))
        except Exception as error:  # one unreadable file mustn't stop the run
            logger.warning("couldn't read stored %s: %s", ", ".join(chunk), short(error))
        if (i // batch) % 25 == 0:
            print(f"  read {min(i + batch, len(missing))}/{len(missing)}", flush=True)
            seen.save()
    seen.save()


def build_universe(seen: SessionsSeen, planned: list[str], indices: list[str]) -> dict:
    """Every stock with F&O contracts on any session of the range, plus the indices asked for."""
    covered = sorted(key for key in planned if key in seen.sessions)
    stocks: dict[str, dict] = {}
    listed_indices: set[str] = set()
    for session in covered:
        entry = seen.sessions[session]
        listed_indices.update(entry["indices"])
        for symbol, turnover in entry["stocks"].items():
            info = stocks.setdefault(
                symbol, {"first_session": session, "sessions": 0, "turnover_inr": 0}
            )
            info["last_session"] = session
            info["sessions"] += 1
            info["turnover_inr"] += turnover
    latest = covered[-1] if covered else None
    current = seen.sessions[latest]["stocks"] if latest else {}
    missing = [s for s in indices if s not in listed_indices]
    if missing:
        logger.warning("indices never listed in the range: %s", ", ".join(missing))
    return {
        "sessions_in_range": len(planned),
        "sessions_read": len(covered),
        "complete": len(covered) == len(planned),
        "latest_session": latest,
        "indices": [s for s in indices if s in listed_indices],
        "all_index_symbols_seen": sorted(listed_indices),
        "stocks_ever_in_fo": len(stocks),
        "stocks_in_fo_on_latest_session": len(current),
        "current_stocks_by_turnover": sorted(current, key=current.get, reverse=True),
        "stocks": dict(sorted(stocks.items(), key=lambda kv: -kv[1]["turnover_inr"])),
    }


def write_universe(universe: dict, out: Path) -> None:
    (out / UNIVERSE_FILE).write_text(json.dumps(universe, indent=2) + "\n")


# ----- Fetching -----


def fetch(lake: DataLake, target: Target, keys: list[str], seen: SessionsSeen | None) -> None:
    """Fetch and store `keys`, recording what failed and clearing what now worked."""
    failed: dict[str, BaseException]
    try:
        frame = lake.get(target.dataset, keys=keys)
    except FetchFailedError as error:  # the keys that worked are stored anyway
        failed = {str(key): err for key, err in error.failures.items()}
    except Exception as error:  # storage or network trouble: these keys are retried next run
        failed = dict.fromkeys(keys, error)
    else:
        failed = {}
        if seen is not None:
            seen.add(frame)
    for key in keys:  # FetchFailedError names a one-column key by its value
        error = failed.get(key)
        if error is None:
            target.failed.pop(key, None)
            target.gaps.pop(key, None)
        elif key in target.reviewed_gaps and isinstance(error, ArchiveMissingError):
            target.gaps[key] = short(error)  # a bad or cut-off file there is still a failure
        else:
            target.failed[key] = short(error)
            logger.warning("failed %s %s: %s", target.dataset, key, target.failed[key])


def run_target(
    lake: DataLake,
    target: Target,
    keys: list[str],
    progress: Progress,
    *,
    batch: int,
    seen: SessionsSeen | None = None,
    report: bool = True,
) -> None:
    for i in range(0, len(keys), batch):
        chunk = keys[i : i + batch]
        fetch(lake, target, chunk, seen)
        progress.fetched += len(chunk)
        done = min(i + batch, len(keys))
        print(f"{target.label}: {done}/{len(keys)} (through {chunk[-1]})", flush=True)
        if report and progress.fetched - progress.reported >= progress.report_every:
            take_inventory(lake.storage, target)
            if seen is not None:
                seen.save()
            progress.reported = progress.fetched
            print_estimate(progress, "Progress")
    take_inventory(lake.storage, target)
    if seen is not None:
        seen.save()


def ledger_symbols(lake: DataLake, stocks: dict[str, dict]) -> dict[str, dict]:
    """symbol -> {"ledger_symbol", "rename_status"}: where NSE serves each stock's actions.

    Each stock is looked up as of its last F&O session in the range, the last day its ticker
    was used for it, as `get_equity_prices` does; a ticker NSE reused later can't lead to
    another company. A failed lookup keeps the published symbol.
    """
    by_day: dict[str, list[str]] = defaultdict(list)
    for symbol, info in stocks.items():
        by_day[info["last_session"]].append(symbol)
    found: dict[str, dict] = {}
    for day, symbols in sorted(by_day.items()):
        try:
            lineage = lake.nse_symbol_lineage(symbols, on=day)
        except Exception as error:  # keep the published symbols; the actions still get fetched
            logger.warning("rename lookup failed for %s: %s", ", ".join(symbols), short(error))
            lineage = pd.DataFrame(columns=["requested_symbol", "status", "ledger_symbol"])
        asked = {f"NSE:{symbol}": symbol for symbol in symbols}
        for requested, rows in lineage.groupby("requested_symbol", sort=False):
            if requested in asked:
                last = rows.iloc[-1]  # the hop the chain stopped at, or the only row
                found[asked[requested]] = {
                    "ledger_symbol": last["ledger_symbol"].split(":", 1)[1],
                    "rename_status": last["status"],
                }
        for symbol in symbols:
            found.setdefault(symbol, {"ledger_symbol": symbol, "rename_status": "lookup_failed"})
    return found


def fetch_actions(
    lake: DataLake, ledgers: dict[str, dict], start: date, end: date
) -> dict[str, str]:
    """Observe each ledger symbol's NSE corporate-action list once; failures by stock.

    Ending the window before today means a symbol already observed today isn't asked for
    again by a rerun."""
    by_ledger: dict[str, list[str]] = defaultdict(list)
    for symbol, info in ledgers.items():
        by_ledger[info["ledger_symbol"]].append(symbol)
    failed = {}
    for n, (ledger, symbols) in enumerate(sorted(by_ledger.items()), 1):
        try:
            count = len(lake.get_corporate_action_ledger(ledger, start, end).actions)
        except Exception as error:  # one symbol mustn't stop the rest
            cause = (
                next(iter(error.failures.values()))
                if isinstance(error, FetchFailedError) and error.failures
                else error
            )
            for symbol in symbols:
                failed[symbol] = f"[{ledgers[symbol]['rename_status']}] {short(cause)}"
            count = "failed"
        if n % 25 == 0 or n == len(by_ledger) or count == "failed":
            names = ledger if symbols == [ledger] else f"{ledger} for {', '.join(sorted(symbols))}"
            print(f"Corporate actions: {n}/{len(by_ledger)} ({names}: {count})", flush=True)
    return failed


def check_reads(lake: DataLake, universe: dict, start: date, last: str, *, equity: bool) -> None:
    """Read the range's last week back offline, so a broken store shows up tonight."""
    first = max(start, date.fromisoformat(last) - timedelta(days=7)).isoformat()
    stocks = universe["current_stocks_by_turnover"][:3]
    checks = [
        (
            "F&O bars",
            lambda: lake.get_fo_prices(universe["indices"][:2], first, last, cache="offline"),
        )
    ]
    if equity and stocks:
        checks.append(
            ("equity bars", lambda: lake.get_equity_prices(stocks, first, last, cache="offline"))
        )
    for name, call in checks:
        try:
            frame = call()
            print(f"Check: {name} for {first}..{last} read back offline: {len(frame)} rows")
        except Exception as error:  # a report, not a gate
            print(f"Check: {name} could not be read back offline: {short(error)}")


# ----- Main -----


class QuietEvents(logging.Filter):
    """Drops the library's per-file and per-process notices and counts them instead."""

    def __init__(self):
        super().__init__()
        self.counts: Counter[str] = Counter()
        self.warnings = WarningSummary()  # data_warning by dataset, warning and day (DSC-50)

    def filter(self, record: logging.LogRecord) -> bool:
        event = getattr(record, "event", "")
        if event in QUIET_EVENTS:
            self.counts[event] += 1
            self.warnings.add(record)
            return False
        return True


def write_warning_summary(out: Path, warnings: WarningSummary) -> None:
    """Write the run's data warnings next to its other files and print the top lines."""
    out.mkdir(parents=True, exist_ok=True)
    (out / WARNING_SUMMARY_FILE).write_text(json.dumps(warnings.summary(), indent=2) + "\n")
    print("\n".join(warnings.lines()), flush=True)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--years", type=int, default=10, help="how far back from --end (10)")
    parser.add_argument("--start", type=date.fromisoformat, help="first day; overrides --years")
    parser.add_argument("--end", type=date.fromisoformat, help="last day (default: yesterday)")
    parser.add_argument("--indices", default=",".join(DEFAULT_INDICES), help="comma-separated")
    parser.add_argument("--no-masters", action="store_true", help="skip F&O contract masters")
    parser.add_argument("--no-cm", action="store_true", help="skip equity bhavcopies")
    parser.add_argument("--no-actions", action="store_true", help="skip corporate actions")
    parser.add_argument("--root", help="a local folder instead of the .env storage (Azure)")
    parser.add_argument("--batch", type=int, default=8, help="sessions per lake.get (8)")
    parser.add_argument("--report-every", type=int, default=100, help="files between estimates")
    parser.add_argument("--estimate-only", action="store_true", help="sample, estimate, stop")
    parser.add_argument("--out", default="backfill-output", help="folder for the run's files")
    args = parser.parse_args(argv)
    if args.years < 1 or args.batch < 1 or args.report_every < 1:
        parser.error("--years, --batch and --report-every must be at least 1")
    if args.start and args.end and args.start > args.end:
        parser.error("--start is after --end")
    return args


def run(lake: DataLake, args: argparse.Namespace, *, today: date) -> int:
    """The backfill itself, for a lake already made; returns the exit status."""
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    end = args.end or today - timedelta(days=1)
    start = args.start or years_before(end, args.years) + timedelta(days=1)
    targets = make_targets(masters=not args.no_masters, cm=not args.no_cm)
    fo = targets[0]
    indices = [s.strip().upper() for s in args.indices.split(",") if s.strip()]
    print(f"Storage: {lake.storage}\nRange: {start} to {end}\nRun files: {out}", flush=True)

    sessions = open_fo_sessions(lake, start, end)
    if not sessions:
        print("No open FO sessions in the range")
        return 1
    for target in targets:
        target.plan(sessions)
        target.reviewed_gaps = frozenset(lake.equity_evidence.source_file_gaps(target.dataset))
        take_inventory(lake.storage, target)
    seen = SessionsSeen(out / SESSIONS_FILE)
    progress = Progress(targets, args.report_every)
    print(f"{len(sessions)} open FO sessions, {sessions[0]} to {sessions[-1]}", flush=True)
    print_estimate(progress, "Before sampling (what is already stored)")

    def universe_now() -> dict:
        built = build_universe(seen, fo.planned, indices)
        write_universe(built, out)
        print(
            f"Universe ({built['sessions_read']}/{built['sessions_in_range']} sessions read): "
            f"{', '.join(built['indices'])}, {built['stocks_ever_in_fo']} stocks ever in F&O, "
            f"{built['stocks_in_fo_on_latest_session']} on {built['latest_session']}; "
            f"written to {out / UNIVERSE_FILE}",
            flush=True,
        )
        return built

    universe = None
    action_failures: dict[str, str] = {}
    stopped = False
    try:
        for target in targets:
            picked = samples(target)
            if picked:
                print(f"Sampling {len(picked)} {target.label} file(s): {', '.join(picked)}")
                seen_here = seen if target is fo else None
                run_target(
                    lake, target, picked, progress, batch=args.batch, seen=seen_here, report=False
                )
        if progress.fetched:
            print_estimate(progress, "Estimate at start of run")
        if args.estimate_only:
            universe_now()
            print("Estimate only: the universe above covers just the sessions read so far")
            return 0

        run_target(lake, fo, fo.todo, progress, batch=args.batch, seen=seen)
        scan_stored(lake, fo, seen, args.batch)
        universe = universe_now()
        for target in targets[1:]:
            run_target(lake, target, target.todo, progress, batch=args.batch)
        if not args.no_actions and universe["stocks"]:
            print(f"Renames and corporate actions for {universe['stocks_ever_in_fo']} stocks")
            ledgers = ledger_symbols(lake, universe["stocks"])
            for symbol, info in ledgers.items():
                universe["stocks"][symbol].update(info)
            write_universe(universe, out)
            renamed = sum(i["ledger_symbol"] != s for s, i in ledgers.items())
            print(f"{renamed} renamed stock(s) read under their current symbol", flush=True)
            action_failures = fetch_actions(lake, ledgers, start, end)
    except KeyboardInterrupt:
        stopped = True
        print("\nStopped. Everything stored so far is kept; run again to continue.", flush=True)
    finally:
        seen.save()

    for target in targets:
        take_inventory(lake.storage, target)
    print_estimate(progress, "Final")
    if universe is not None:
        check_reads(lake, universe, start, fo.planned[0], equity=not args.no_cm)
    failures: dict[str, dict[str, str]] = {t.dataset: t.failed for t in targets if t.failed}
    if action_failures:
        failures["corporate_actions"] = action_failures
        print(
            f"{len(action_failures)} stock(s) had no corporate-action list. Usually a delisted "
            "symbol, or a rename that couldn't be ISIN-verified (its status is in brackets)."
        )
    report = out / FAILURES_FILE
    if failures:
        report.write_text(json.dumps(failures, indent=2) + "\n")
        print(f"{sum(map(len, failures.values()))} failure(s) in {report}; run again to retry")
    else:
        report.unlink(missing_ok=True)
    if stopped:
        return 130
    return 1 if any(t.failed for t in targets) else 0


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    quiet = QuietEvents()
    library = logging.getLogger("dsc_datalake")
    library.setLevel(logging.WARNING)  # cache_miss/cache_saved per file would drown progress
    library.addFilter(quiet)
    status = run(DataLake(root=args.root), args, today=datetime.now(INDIA).date())
    if quiet.counts:
        print("Suppressed library warnings:", dict(quiet.counts))
    write_warning_summary(Path(args.out), quiet.warnings)
    return status


if __name__ == "__main__":
    sys.exit(main())
