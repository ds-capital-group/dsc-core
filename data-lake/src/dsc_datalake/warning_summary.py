"""Count `data_warning` log events over a long call, by dataset, warning and day (DSC-50).

A backfill or a long read can log thousands of `data_warning` lines. Read one by one they hide
the day or check that stands out, and that day is how a changed file layout shows up before it
causes a rejection. `collect_data_warnings()` counts them instead; `WarningSummary.summary()`
gives the totals, the worst days and the days far above a warning's usual level.

Counting never changes stored data: warnings are only logged, and the rows are kept as they are.
"""

from __future__ import annotations

import logging
import statistics
from collections import Counter, defaultdict
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date

EVENT = "data_warning"
UNKNOWN_DAY = "unknown"


def _day_of(key: str) -> str:
    """The key when it is an ISO date (a whole-market session file), else `unknown`."""
    try:
        return date.fromisoformat(key).isoformat()
    except (TypeError, ValueError):
        return UNKNOWN_DAY


class WarningSummary:
    """Counts `data_warning` records. Feed it with `add`, or let `collect_data_warnings` do it.

    A record counts once as a message, and its bad rows count as rows on each day they fall on.
    A record without rows by day (a bad row with no date column) counts under the key's date,
    or `unknown`.
    """

    def __init__(self) -> None:
        self.messages: Counter[tuple[str, str]] = Counter()  # (dataset, warning) -> records
        self.rows: defaultdict[tuple[str, str], Counter[str]] = defaultdict(Counter)  # -> day

    def add(self, record: logging.LogRecord) -> bool:
        """Count `record` if it is a `data_warning`; return whether it was one."""
        if getattr(record, "event", None) != EVENT:
            return False
        dataset = str(getattr(record, "dataset", "") or "unknown")
        warning = str(getattr(record, "warning", "") or "unknown")
        by_day = getattr(record, "rows_by_day", None)
        if not by_day:
            rows = getattr(record, "rows", None)
            by_day = {_day_of(getattr(record, "key", "")): rows if isinstance(rows, int) else 1}
        self.messages[dataset, warning] += 1
        for day, count in by_day.items():
            self.rows[dataset, warning][str(day)] += int(count)
        return True

    def __bool__(self) -> bool:
        return bool(self.messages)

    def summary(self, *, top: int = 10, factor: float = 5.0, min_rows: int = 20) -> dict:
        """Totals, the `top` worst days, and unusual days.

        A day is unusual for one warning when its rows are at least `factor` times that
        warning's median rows per day (over the days it fired) and at least `min_rows`. A
        warning that fired on fewer than three days has no usual level, so it flags nothing.
        """
        by_dataset: Counter[str] = Counter()
        by_day: Counter[str] = Counter()
        warnings = []
        unusual = []
        for (dataset, warning), days in sorted(self.rows.items()):
            total = sum(days.values())
            by_dataset[dataset] += total
            by_day.update(days)
            warnings.append(
                {
                    "dataset": dataset,
                    "warning": warning,
                    "messages": self.messages[dataset, warning],
                    "rows": total,
                    "days": len(days),
                }
            )
            dated = {day: n for day, n in days.items() if day != UNKNOWN_DAY}
            if len(dated) < 3:
                continue
            usual = statistics.median(dated.values())
            for day, n in sorted(dated.items()):
                if n >= max(factor * usual, min_rows):
                    unusual.append(
                        {
                            "dataset": dataset,
                            "warning": warning,
                            "day": day,
                            "rows": n,
                            "usual_rows": usual,
                        }
                    )
        warnings.sort(key=lambda w: (-w["rows"], w["dataset"], w["warning"]))
        unusual.sort(key=lambda u: (-u["rows"] / max(u["usual_rows"], 1), u["day"]))
        worst = sorted(by_day.items(), key=lambda item: (-item[1], item[0]))[:top]
        return {
            "messages": sum(self.messages.values()),
            "rows": sum(by_dataset.values()),
            "by_dataset": dict(sorted(by_dataset.items())),
            "by_warning": warnings,
            "by_day": dict(sorted(by_day.items())),
            "worst_days": [{"day": day, "rows": n} for day, n in worst],
            "unusual_days": unusual,
            "unusual_rule": {"factor": factor, "min_rows": min_rows},
        }

    def lines(self, *, top: int = 5, **options) -> list[str]:
        """A few printable lines: totals, the biggest warnings, the worst and unusual days."""
        s = self.summary(top=top, **options)
        if not s["messages"]:
            return ["Data warnings: none"]
        out = [f"Data warnings: {s['messages']} message(s), {s['rows']} row(s)"]
        for w in s["by_warning"][:top]:
            out.append(
                f"  {w['dataset']}: {w['warning']}: {w['rows']} row(s) on {w['days']} day(s)"
            )
        if s["worst_days"]:
            days = ", ".join(f"{d['day']} ({d['rows']})" for d in s["worst_days"])
            out.append(f"  Worst days: {days}")
        for u in s["unusual_days"][:top]:
            out.append(
                f"  Unusual: {u['day']} {u['dataset']}: {u['warning']}: {u['rows']} row(s), "
                f"usually {u['usual_rows']:g}"
            )
        return out


class _Collector(logging.Handler):
    def __init__(self, summary: WarningSummary):
        super().__init__(logging.WARNING)
        self.summary = summary

    def emit(self, record: logging.LogRecord) -> None:
        self.summary.add(record)


@contextmanager
def collect_data_warnings(logger_name: str = "dsc_datalake") -> Iterator[WarningSummary]:
    """Count every `data_warning` the library logs inside the block.

    The records are still logged as usual. The logger must let WARNING through (the default).
    """
    summary = WarningSummary()
    handler = _Collector(summary)
    target = logging.getLogger(logger_name)
    target.addHandler(handler)
    try:
        yield summary
    finally:
        target.removeHandler(handler)
