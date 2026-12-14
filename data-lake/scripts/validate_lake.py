"""Measure every stored NSE session and write one JSON line per session. Only reads the lake.

uv run python scripts/validate_lake.py measurements.jsonl --workers 4
"""

from __future__ import annotations

import argparse
import json
import logging
import warnings
from concurrent.futures import ProcessPoolExecutor
from datetime import date
from pathlib import Path

CHUNK = 40


def open_lake(root: str | None):
    from dsc_datalake import DataLake

    logging.disable(logging.WARNING)
    warnings.simplefilter("ignore")
    return DataLake(root=root)


def stored_days(lake, dataset: str) -> list[date]:
    summary = lake.summary(dataset)
    return sorted(date.fromisoformat(key) for key in summary["key"])


def measure(job) -> list[dict]:
    from dsc_datalake.validation import validate_sessions

    root, dataset, days, before = job
    return validate_sessions(open_lake(root), dataset, days, before)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("output", type=Path)
    parser.add_argument("--root", help="a local lake folder; default: the configured lake")
    parser.add_argument("--workers", type=int, default=4)
    options = parser.parse_args()

    from dsc_datalake.validation import EQUITY, FO, MASTER

    lake = open_lake(options.root)
    jobs = []
    for dataset in (EQUITY, FO, MASTER):
        days = stored_days(lake, dataset)
        print(f"{dataset}: {len(days)} stored sessions", flush=True)
        for i in range(0, len(days), CHUNK):
            before = days[i - 1] if i and dataset != MASTER else None
            jobs.append((options.root, dataset, days[i : i + CHUNK], before))
    with ProcessPoolExecutor(options.workers) as pool, options.output.open("w") as output:
        for done, rows in enumerate(pool.map(measure, jobs), 1):
            for row in rows:
                output.write(json.dumps(row, default=str) + "\n")
            output.flush()
            print(f"{done}/{len(jobs)} parts", flush=True)


if __name__ == "__main__":
    main()
