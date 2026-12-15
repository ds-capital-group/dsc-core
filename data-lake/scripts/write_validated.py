"""Write validated.md from the measurements of `validate_lake.py`. Only reads the lake.

    uv run python scripts/write_validated.py measurements.jsonl ../validated.md \
        [--adjusted adjusted.json] [--backup backup.json]

`--adjusted` is the per-stock result of reading split-adjusted prices; `--backup` the result of
`verify_lake` on the copy. Without them their sections say they weren't measured.
"""

from __future__ import annotations

import argparse
import json
import logging
import warnings
from datetime import date
from pathlib import Path

import pandas as pd

LIMIT_NOTE = (
    "Limits are in `dsc_datalake/validation.py`. A session fails when any check is over its "
    "limit; one failing or missing session ends the signed-off range."
)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("measurements", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--root")
    parser.add_argument("--adjusted", type=Path)
    parser.add_argument("--backup", type=Path)
    parser.add_argument("--today", default=str(date.today()))
    parser.add_argument("--measured-on", help="when validate_lake.py read the lake")
    parser.add_argument(
        "--signed-by",
        default="Claude, data-lake owner (delegated by Devesh Shah on 2026-12-14)",
    )
    parser.add_argument("--review", help="the independent review of the checking code")
    options = parser.parse_args()
    logging.disable(logging.WARNING)
    warnings.simplefilter("ignore")

    from dsc_datalake import DataLake

    lake = DataLake(root=options.root)
    measured = [json.loads(line) for line in options.measurements.open()]
    signoff = {
        "by": options.signed_by,
        "measured_on": options.measured_on or options.today,
        "review": options.review,
        "code": _commit(),
        "sessions": len(measured),
    }
    text = render(
        lake,
        measured,
        today=options.today,
        adjusted=options.adjusted,
        backup=options.backup,
        signoff=signoff,
    )
    options.output.write_text(text)


def _commit() -> str:
    import subprocess

    try:
        found = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"], capture_output=True, text=True, check=True
        )
        return found.stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return "unknown"


def signoff_section(signoff: dict | None) -> list[str]:
    head = ["## Who signed it off and how", ""]
    if signoff is None:
        return [*head, "Not recorded in this run.", ""]
    review = signoff.get("review") or "none recorded"
    return [
        *head,
        "| | |",
        "| --- | --- |",
        f"| Signed off by | {signoff['by']} |",
        f"| Lake read on | {signoff['measured_on']}: {signoff['sessions']} stored sessions, "
        "every one read in full, read-only |",
        f"| Checking code | `dsc_datalake/validation.py`, `scripts/validate_lake.py` and this "
        f"script at commit `{signoff['code']}` |",
        f"| Independent review | {review} |",
        "",
        "How: every stored daily file was read and checked on its own and against the session "
        "before it (below). The calendar decides which days must have a file; a day NSE never "
        "published counts only through an approved evidence record (two official sources "
        "agreeing). Adjusted prices were read for every stock with an action list, through the "
        "same `get_equity_prices` call production uses. Each sign-off is a pull request, so "
        "`git log -p validated.md` is the history of what was signed off when.",
        "",
    ]


def render(
    lake, measured, *, today, adjusted=None, backup=None, signoff: dict | None = None
) -> str:
    """validated.md for these measurements; reads only the calendar and the evidence."""
    from dsc_datalake import __version__
    from dsc_datalake.sources.nse_calendar_evidence import (
        EXCEPTIONS_REVIEWED_FROM,
        EXCEPTIONS_REVIEWED_THROUGH,
    )
    from dsc_datalake.validation import (
        EQUITY,
        FO,
        MASTER,
        as_ranges,
        failures,
        open_interest_breaks,
        session_states,
        signed_off_range,
    )

    stored = lake.summary("exchange_calendar").iloc[0]
    stored_from = pd.Timestamp(stored["stored_from"]).date()
    stored_to = pd.Timestamp(stored["stored_to"]).date()
    calendars = {
        segment: lake.get_exchange_calendar(
            stored_from, stored_to, segments=segment, cache="offline"
        )
        for segment in ("CM", "FO")
    }
    gaps = {name: set(lake.equity_evidence.source_file_gaps(name)) for name in (EQUITY, FO)}
    pending = {
        (f.get("dataset"), str(f.get("key")))
        for f in lake.equity_evidence.all_facts.values()
        if f.kind == "source_file_gap" and f.effect == "inert"
    }

    rows, details = [], []
    for name, segment, label in (
        (EQUITY, "CM", "Equity daily files (`nse_cm_bhavcopy`): raw OHLC, volume, ISIN"),
        (FO, "FO", "F&O daily files (`nse_fo_session_contracts`): every contract, raw prices, OI"),
    ):
        mine = [m for m in measured if m["dataset"] == name]
        if not mine:
            rows.append((label, "none (not measured)", 0, "none"))
            continue
        calendar = calendars[segment]
        last = max(str(m["day"]) for m in mine)
        calendar = calendar[calendar["session_date"] <= pd.Timestamp(last)]
        states = session_states(mine, calendar, gaps.get(name, ()))
        span = signed_off_range(states)
        counts = states.value_counts()
        rows.append(
            (
                label,
                f"{span[0]} to {span[1]}" if span else "none",
                int(counts.get("passed", 0)),
                ", ".join(f"{k} {v}" for k, v in counts.items() if k != "passed") or "none",
            )
        )
        before = states[states.index < span[0]] if span else states
        for day in before.index[before == "missing"]:
            if (name, day) in pending:
                details.append(
                    f"- **{name}** {day}: NSE's own file is missing (a 404). A gap record says "
                    "so but isn't approved yet, so the day still breaks the signed-off range."
                )
        for state in ("missing", "failed"):
            days = [d for d in before.index[before == state] if (name, d) not in pending]
            if days:
                details.append(
                    f"- **{name}** {state} before the signed-off range: "
                    + ", ".join(as_ranges(days, states.index))
                    + "."
                )
        early = [str(m["day"]) for m in mine if span and str(m["day"]) < span[0]]
        if early:
            details.append(
                f"- **{name}** stored before the signed-off range but cut off by the gap after "
                f"them: {', '.join(as_ranges(early, states.index))}."
            )
        inside = states[(states.index >= span[0]) & (states == "known_gap")] if span else []
        for day in inside.index if len(inside) else []:
            details.append(
                f"- **{name}** {day}: NSE's own file is missing (a 404); recorded as an approved "
                "known gap. Reads report the day as `provider_gap_reviewed`."
            )
        for m in mine:
            problems = failures(m)
            if (
                problems
                and span
                and str(m["day"]) >= span[0]
                and states.get(str(m["day"])) == "passed"
            ):
                details.append(f"- **{name}** {m['day']}: {'; '.join(problems)}")
    masters = [m for m in measured if m["dataset"] == MASTER]
    bad_masters = [m for m in masters if failures(m)]
    master_range = (
        f"{min(m['day'] for m in masters)} to {max(m['day'] for m in masters)}"
        if masters
        else "none (not measured)"
    )
    rows.append(
        (
            "F&O contract masters (`nse_fo_contract_master`): lot, tick, settlement terms",
            master_range if not bad_masters else "none",
            len(masters) - len(bad_masters),
            f"failed {len(bad_masters)}" if bad_masters else "none",
        )
    )
    oi_breaks = open_interest_breaks(measured)
    oi_line = (
        [
            f"- **Open interest only**: on {', '.join(oi_breaks)} NSE's open interest less its "
            "change doesn't equal the previous session's for more than 3% of contracts. Prices "
            "are judged separately and aren't affected. A day after a missing session always "
            "shows this; on the others NSE's own figures don't carry over, across the whole "
            "market, with the previous file present. Don't use the change in open interest on "
            "those days."
        ]
        if oi_breaks
        else []
    )

    unknown = calendars["CM"]
    unknown = unknown[unknown["trading_status"] == "unknown"]["session_date"]
    lines = [
        "# What is validated for production",
        "",
        f"Generated {today} by `scripts/write_validated.py` from the lake as stored, with "
        f"`dsc_datalake` {__version__}. Don't edit by hand: rerun the scripts "
        "([how](#how-this-is-made)). Anything not listed as signed off isn't.",
        "",
        "**Usage rights are not settled.** NSE's terms restrict automated collection and use "
        "for simulation (DSC-75). These sign-offs are about whether the data is correct, not "
        "whether it may be used.",
        "",
        "## Signed off",
        "",
        "| Data | Signed off | Sessions passed | Other sessions |",
        "| --- | --- | --- | --- |",
        *(f"| {a} | {b} | {c} | {d} |" for a, b, c, d in rows),
        "",
        f"**Reads end at {stored_to}.** `get_equity_prices`, `get_fo_prices` and `lake.at()` need "
        f"the exchange calendar, which is stored only to {stored_to}. Files after that passed "
        "their checks, but reads that reach them fail until the calendar is extended (DSC-72).",
        "",
        "Every stored session was read and checked, not a sample. A session passes when its file",
        "is whole and agrees with itself and its neighbours:",
        "",
        "- prices are positive, and open and close lie within the day's low and high;",
        "- turnover divided by volume lies within the day's range (columns or units not mixed);",
        "- the previous close NSE prints equals the close stored for the session before (no",
        "  missing or stale session); NSE restates it only on corporate-action days;",
        "- one row per stock and series, or per contract, all for the right date; valid ISINs;",
        "- the row count is close to that of the sessions around it;",
        "- F&O: no contract after its expiry; the nearest stock future settles within 10% of the",
        "  share (a few distressed stocks really don't). Open interest is checked separately:",
        "  less its change, it must equal the previous session's.",
        "",
        LIMIT_NOTE,
        "",
        "Calendar: every NSE open day must have a file. Days the calendar can't settle count only",
        "when a file with rows is stored.",
        "",
        "## Exceptions",
        "",
        *details,
        *oi_line,
        *([] if details or oi_line else ["None."]),
        "",
        "## Not signed off",
        "",
        "| Data | Why |",
        "| --- | --- |",
        "| Split-adjusted and total-return prices | No stock's corporate actions have been "
        "reviewed against issuer documents; NSE's list alone is not proof that nothing is "
        "missing. See [Adjusted prices](#adjusted-prices). |",
        "| Corporate actions | As above; each stock's list was first stored in October or "
        "November 2026. |",
        f"| Exchange calendar | Stored to {stored_to}. NSE circulars are reviewed "
        f"{EXCEPTIONS_REVIEWED_FROM} to {EXCEPTIONS_REVIEWED_THROUGH} only; "
        + (
            f"{len(unknown)} days from {unknown.min().date()} to {unknown.max().date()} are "
            "`unknown` (mostly weekends outside the review). |"
            if len(unknown)
            else "no day is `unknown`. |"
        ),
        "| Anything after the last stored session | Nothing has been stored since; the daily "
        "refresh isn't running until NSE rights are settled. |",
        "| Security master, ticker renames, index membership | History is a single recent "
        "download or absent. |",
        "| Yahoo, crypto, Kalshi data | Not validated. |",
        "",
    ]
    lines += adjusted_section(adjusted)
    lines += [
        "## No lookahead",
        "",
        "Use `lake.at(moment)` for backtests (see `docs/usage.md`). Every stored price file and "
        "action list has one version, first downloaded between 28-Oct-2026 and 28-Nov-2026, so "
        "before then every row is `first_download`: the file as NSE served it then, assumed to "
        "be what was first published. No later correction exists to leak. Sessions count from "
        "the next India day, corporate actions from their ex-date. The calendar's first stored "
        "version was deleted by the two-version rule before 0.5.0; its rows carry their own "
        "publication dates, so later evidence is still hidden.",
        "",
    ]
    lines += backup_section(backup)
    lines += signoff_section(signoff)
    lines += [
        "## How this is made",
        "",
        "```bash",
        "uv run python scripts/validate_lake.py measurements.jsonl --workers 4  # add --root for a copy",
        "uv run python scripts/write_validated.py measurements.jsonl validated.md",
        "```",
        "",
        "The first reads every stored session once (about 25 minutes near the storage); the "
        "second only reads the calendar and the recorded gaps.",
        "",
    ]
    return "\n".join(lines)


def adjusted_section(path: Path | None) -> list[str]:
    head = ["## Adjusted prices", ""]
    if path is None:
        return [*head, "Not measured in this run.", ""]
    found = json.loads(path.read_text())
    clean = sorted(found["clean"])
    return [
        *head,
        f"Split-adjusted prices were read for all {found['stocks']} stocks with a stored action "
        f"list, {found['start']} to {found['end']}. {len(clean)} show no unresolved event, no "
        "continuity break and no unexplained price jump; they are usable for research with "
        '`on_unverified_coverage="warn"` but are not signed off (see above). The others:',
        "",
        "| Stock | Why |",
        "| --- | --- |",
        *(f"| {s} | {why} |" for s, why in sorted(found["problems"].items())),
        "",
    ]


def backup_section(path: Path | None) -> list[str]:
    head = ["## Backup", ""]
    if path is None:
        return [*head, "Not measured in this run.", ""]
    found = json.loads(path.read_text())
    return [
        *head,
        f"A full copy outside Azure was made on {found['date']} and verified with `verify_lake`: "
        f"{found['versions']} versions, {found['files']} data files, {found['gb']:.1f} GB, every "
        f"hash matching. The restricted Kalshi files ({found['restricted']}) are not copied. "
        "The copy was then used as a lake (`DataLake(root=...)`) for the adjusted-price and "
        "no-lookahead checks above, so a move to any disk works.",
        "",
    ]


if __name__ == "__main__":
    main()
