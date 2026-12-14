"""The accepted sample: the frozen stocks and dates that forecast research may rely on.

The sample is one reviewed JSON file packaged with the library (`accepted_sample.json`). It names
who accepted it, its universe, conventions, evidence and snapshot, and every candidate that was
left out and why. `sample_problems` is the acceptance gate; `load_accepted_sample` applies it on
every load, so a file that doesn't pass can't be used. No sample has been accepted yet (DSC-55).

`label_end` is the last date any return label needs, so it can be after `end`.
"""

from __future__ import annotations

import json
import re
from datetime import date, timedelta
from importlib.resources import files
from pathlib import Path

from dsc_datalake.datasets.equity_coverage import NEEDED_FAMILIES, coverage_windows
from dsc_datalake.datasets.equity_identity import lineage_of, lineage_table, security_lineages
from dsc_datalake.evidence import EquityEvidence, load_equity_evidence

SAMPLE_FILE = "accepted_sample.json"
UNIVERSE_BASES = ("index_membership", "survivor_selected")
NOT_A_PERSON = {"ai", "agent", "bot", "claude", "gpt", "model", "tbd", "unassigned", "unknown"}
"""Words that show `accepted_by` isn't a person's name."""
MAX_CLOSURE = timedelta(days=7)
"""Longer than any closure of NSE, so a longer gap means sessions were left out."""
REQUIRED_FIELDS = {
    "sample_id",
    "accepted_by",
    "accepted_at",
    "start",
    "end",
    "label_end",
    "sessions",
    "universe",
    "price_basis",
    "convention",
    "publication_rule",
    "evidence_digest",
    "snapshot_id",
    "stocks",
    "exclusions",
    "counts",
}


class NoAcceptedSampleError(LookupError):
    """No sample has been accepted, so there is nothing a forecast may rely on."""


class InvalidSampleError(ValueError):
    """The sample file doesn't pass the acceptance gate."""


def load_accepted_sample(
    path: str | Path | None = None, *, evidence: EquityEvidence | None = None
) -> dict:
    """The packaged accepted sample (or the one at `path`), checked by the acceptance gate.

    It is checked against the evidence version it names, or `evidence` when given. Raises
    NoAcceptedSampleError when none is packaged and InvalidSampleError when it fails the gate.
    """
    file = Path(path) if path is not None else files("dsc_datalake").joinpath(SAMPLE_FILE)
    if path is None and not file.is_file():
        raise NoAcceptedSampleError(
            "No stock and date sample has been accepted for forecast research yet (DSC-55)"
        )
    sample = json.loads(file.read_text(encoding="utf-8"))
    digest = sample.get("evidence_digest")
    if evidence is None and digest:
        evidence = load_equity_evidence(digest)
    found = sample_problems(sample, evidence)
    if found:
        raise InvalidSampleError("The sample isn't acceptable: " + "; ".join(found))
    return sample


def sample_problems(sample: dict, found: EquityEvidence) -> list[str]:
    """Everything that stops `sample` being an accepted sample under the evidence `found`."""
    missing = sorted(
        f for f in REQUIRED_FIELDS if sample.get(f) in (None, "", [], {}) and f != "exclusions"
    )
    if missing or "exclusions" not in sample:
        return [f"missing fields: {missing or ['exclusions']}"]
    out = []
    authority = str(sample["accepted_by"]).lower()
    words = set(re.findall(r"[a-z]+", authority))
    if "auto" in authority or not words or words & NOT_A_PERSON:
        out.append("accepted_by must be a person, not an automatic sign-off")
    start, end, label_end = (date.fromisoformat(sample[n]) for n in ("start", "end", "label_end"))
    if not start <= end <= label_end:
        out.append("dates must run start <= end <= label_end")
    days = [date.fromisoformat(d) for d in sample["sessions"]]
    if days != sorted(set(days)) or days[0] < start or days[-1] > end:
        out.append("sessions must be unique, in order and within the sample's dates")
    else:
        edges = [start, *days, end]
        if any(b - a > MAX_CLOSURE for a, b in zip(edges, edges[1:], strict=False)):
            out.append(f"sessions leave more than {MAX_CLOSURE.days} days without one")
    if not re.fullmatch(r"[0-9a-f]{32}", str(sample["snapshot_id"])):
        out.append("snapshot_id isn't a data-lake pin")
    universe = sample["universe"]
    if universe.get("basis") not in UNIVERSE_BASES:
        out.append(f"universe basis must be one of {UNIVERSE_BASES}")
    elif universe["basis"] == "index_membership" and not universe.get("membership_snapshot_id"):
        out.append("without dated membership the universe must be labelled survivor_selected")

    if sample["evidence_digest"] != found.digest:
        out.append("evidence_digest isn't the evidence the sample was checked with")
    rules = {f.fact_id: f for f in found.facts("publication_rule")}
    rule = rules.get(sample["publication_rule"])
    if rule is None or not (rule.get("valid_from") <= sample["start"] <= sample["end"]):
        out.append("publication_rule must be an approved rule")
    elif rule.get("valid_to") < sample["end"]:
        out.append("publication_rule ends before the sample")

    if sample["convention"] not in NEEDED_FAMILIES:
        out.append("convention isn't one the library adjusts with")
    else:
        out += _uncovered(sample, found, start, label_end)

    names = [s["symbol"] for s in [*sample["stocks"], *sample["exclusions"]]]
    isins = [s.get("isin") for s in sample["stocks"]]
    if len(names) != len(set(names)) or len(isins) != len(set(isins)):
        out.append("a stock is listed twice")
    if any(not str(x.get("reason") or "").strip() for x in sample["exclusions"]):
        out.append("every exclusion needs a reason")
    statuses = [x.get("status") for x in sample["exclusions"]]
    expected = {
        "candidates": len(names),
        "passed": len(sample["stocks"]),
        **{s: statuses.count(s) for s in ("failed", "excluded", "unresolved")},
    }
    if sample["counts"] != expected:
        out.append(f"counts {sample['counts']} don't match the lists {expected}")
    return out


def _uncovered(sample, found, start: date, label_end: date) -> list[str]:
    """Stocks whose corporate actions aren't approved for every date a label needs."""
    table = lineage_table(security_lineages(found))
    needed = set(NEEDED_FAMILIES[sample["convention"]])
    windows = coverage_windows(found, table)
    out = []
    for stock in sample["stocks"]:
        lineage = lineage_of(stock.get("isin"), table)
        covered = lineage is not None and any(
            w.lineage_id == lineage
            and w.verified_from <= start
            and w.verified_through >= label_end
            and needed <= w.families
            and needed <= w.census_families
            and w.census_years is not None
            and w.census_years[0] <= start.year
            and label_end.year <= w.census_years[1]
            for w in windows
        )
        if not covered:
            out.append(f"{stock['symbol']} has no approved action coverage for the sample")
    return out
