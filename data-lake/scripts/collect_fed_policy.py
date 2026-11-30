"""Stage official FOMC archive editions without claiming historical release evidence."""

from __future__ import annotations

import argparse
import json
import subprocess
import time
from datetime import date
from pathlib import Path

from dsc_datalake.macro_staging import stage_manifest
from dsc_datalake.sources.monetary_policy import (
    Evidence,
    fed_calendar_links,
    fed_implementation,
    fed_statement,
)

CALENDAR = "https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm"


def fetch(url: str) -> bytes:
    # Do not follow redirects: the official URL must return the HTML itself.
    result = subprocess.run(
        ["curl", "--fail", "--silent", "--show-error", "--max-time", "20", url],
        capture_output=True,
        check=True,
    )
    if not result.stdout:
        raise ValueError("empty official response")
    return result.stdout


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start", required=True, type=date.fromisoformat)
    parser.add_argument("--end", required=True, type=date.fromisoformat)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    if args.start > args.end:
        parser.error("start must not follow end")
    evidence = args.out / "evidence"
    evidence.mkdir(parents=True, exist_ok=True)
    links = fed_calendar_links(fetch(CALENDAR), start=args.start, end=args.end)
    if not links:
        raise ValueError("no matching official Fed archive links")
    accepted, failures, excluded = [], [], []
    for link in links:
        kind, url = link["kind"], link["url"]
        try:
            document = Evidence(url, fetch(url))
            evidence_path = evidence / f"{document.sha}.bin"
            try:
                with evidence_path.open("xb") as file:
                    file.write(document.raw)
            except FileExistsError:
                if evidence_path.read_bytes() != document.raw:
                    raise ValueError("conflicting evidence bytes") from None
            if (
                url.endswith("/monetary20250822a.htm")
                and "Longer-Run Goals and Monetary Policy Strategy" in document.text
            ):
                excluded.append({"url": url, "reason": "policy framework, not a rate decision"})
                continue
            parse = fed_statement if kind == "fed-statement" else fed_implementation
            accepted.append(parse(document))
        except (subprocess.CalledProcessError, ValueError) as error:
            failures.append({"url": url, "kind": kind, "error": str(error)})
        time.sleep(0.65)
    manifest = args.out / "decisions.jsonl"
    manifest.write_text("".join(json.dumps(row) + "\n" for row in accepted), encoding="utf-8")
    created, unchanged = stage_manifest(manifest, evidence, args.out / "staging")
    report = {
        "links": len(links),
        "parsed": len(accepted),
        "created": created,
        "unchanged": unchanged,
        "by_series": {
            series: sum(row["series"] == series for row in accepted)
            for series in sorted({row["series"] for row in accepted})
        },
        "public_vintages_verified": 0,
        "excluded": excluded,
        "failures": failures,
    }
    (args.out / "coverage.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps(report, indent=2))
    if failures:
        raise SystemExit(2)


if __name__ == "__main__":
    main()
