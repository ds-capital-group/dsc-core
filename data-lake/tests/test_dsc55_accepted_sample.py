"""DSC-55: the frozen stock and date sample that quants may use, as a checked, packaged file.

**Proposed, provisional contract**: `dsc_datalake.load_accepted_sample() -> dict`, read from a
JSON file packaged with the library, with the fields of `good_sample()` below. They are the ones
the ticket lists. `label_end` is the last date any return label needs, so it can be after `end`.

`problems(sample, evidence)` is the acceptance gate. It is tested here on made-up samples, so
those tests pass today; the packaged sample must then get through it with no problems.
"""

from copy import deepcopy
from datetime import date, timedelta

import pytest
from evidence_fixtures import evidence, fact, publication_rule
from nse_equity_fixtures import ACME, BETA, GAMMA
from quant_readiness_fixtures import blocked_by

from dsc_datalake import load_equity_evidence
from dsc_datalake.datasets.equity_coverage import NEEDED_FAMILIES, coverage_windows
from dsc_datalake.datasets.equity_identity import lineage_of, lineage_table, security_lineages

not_built = blocked_by(
    "DSC-55", "no accepted sample is packaged", raises=(ImportError, AttributeError)
)

UNIVERSE_BASES = ("index_membership", "survivor_selected")
FIELDS = {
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


def good_evidence():
    families = sorted(NEEDED_FAMILIES["total_return"])
    facts = [publication_rule()]
    for name, isin in (("acme", ACME), ("beta", BETA)):
        facts.append(
            fact(
                f"{name}_census",
                "action_census",
                {
                    "isin": isin,
                    "sources_searched": ["issuer annual reports"],
                    "years_from": 2024,
                    "years_to": 2024,
                    "families": families,
                    "issuer_reconciliation": "share capital reconciled",
                    "negative_evidence_method": "no other change in the annual report",
                    "review_cutoff": "2026-10-01",
                },
            )
        )
        facts.append(
            fact(
                f"{name}_cover",
                "action_coverage",
                {
                    "isin": isin,
                    "verified_from": "2024-01-01",
                    "verified_through": "2024-12-31",
                    "families": families,
                    "census": f"{name}_census",
                },
            )
        )
    return evidence(*facts)


def good_sample() -> dict:
    return {
        "sample_id": "sample-1",
        "accepted_by": "data-lake lead",
        "accepted_at": "2026-12-01T10:00:00+00:00",
        "start": "2024-07-03",
        "end": "2024-07-05",
        "label_end": "2024-07-09",
        "sessions": ["2024-07-03", "2024-07-04", "2024-07-05"],
        "universe": {"basis": "survivor_selected", "selected_on": "2026-12-01"},
        "price_basis": "raw",
        "convention": "total_return",
        "publication_rule": "pub_rule",
        "evidence_digest": good_evidence().digest,
        "snapshot_id": "a" * 32,
        "stocks": [{"symbol": "ACME", "isin": ACME}, {"symbol": "BETA", "isin": BETA}],
        "exclusions": [
            {"symbol": "GAMMA", "status": "unresolved", "reason": "demerger terms missing"},
            {"symbol": "DELTA", "status": "excluded", "reason": "listed after the start"},
        ],
        "counts": {"candidates": 4, "passed": 2, "failed": 0, "excluded": 1, "unresolved": 1},
    }


def problems(sample: dict, found) -> list[str]:
    """Everything that stops `sample` being an accepted sample under the evidence `found`."""
    missing = sorted(f for f in FIELDS if sample.get(f) in (None, "", [], {}) and f != "exclusions")
    if missing or "exclusions" not in sample:
        return [f"missing fields: {missing or ['exclusions']}"]
    out = []
    authority = str(sample["accepted_by"]).lower()
    if "auto" in authority or authority in ("tbd", "unassigned"):
        out.append("accepted_by must be a person, not an automatic sign-off")
    start, end, label_end = (date.fromisoformat(sample[n]) for n in ("start", "end", "label_end"))
    if not start <= end <= label_end:
        out.append("dates must run start <= end <= label_end")
    days = [date.fromisoformat(d) for d in sample["sessions"]]
    if days != sorted(set(days)) or days[0] < start or days[-1] > end:
        out.append("sessions must be unique, in order and within the sample's dates")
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


# ----- The gate, on made-up samples -----


def test_a_complete_sample_passes():
    assert problems(good_sample(), good_evidence()) == []


@pytest.mark.parametrize("name", sorted(FIELDS))
def test_every_field_is_required(name):
    sample = good_sample()
    del sample[name]
    assert problems(sample, good_evidence()) == [f"missing fields: {[name]}"]


BAD = {
    "auto_sign_off": ({"accepted_by": "auto_signoff"}, "automatic sign-off"),
    "dates_reversed": ({"end": "2024-07-01"}, "start <= end"),
    "labels_end_too_early": ({"label_end": "2024-07-04"}, "label_end"),
    "repeated_session": ({"sessions": ["2024-07-03", "2024-07-03"]}, "sessions"),
    "session_outside": ({"sessions": ["2024-07-03", "2024-07-08"]}, "sessions"),
    "unlabelled_universe": ({"universe": {"basis": "nifty50"}}, "universe basis"),
    "membership_claimed_without_data": (
        {"universe": {"basis": "index_membership"}},
        "survivor_selected",
    ),
    "other_evidence": ({"evidence_digest": "0" * 64}, "evidence_digest"),
    "unapproved_publication_rule": ({"publication_rule": "someone_said_so"}, "approved rule"),
    "unknown_convention": ({"convention": "adjusted"}, "convention"),
    "label_after_coverage_ends": ({"label_end": "2025-01-02"}, "ACME has no approved"),
    "stock_without_coverage": (
        {"stocks": [{"symbol": "ACME", "isin": ACME}, {"symbol": "ZED", "isin": GAMMA}]},
        "ZED has no approved",
    ),
    "stock_without_isin": (
        {"stocks": [{"symbol": "ACME", "isin": ACME}, {"symbol": "BETA"}]},
        "BETA has no approved",
    ),
    "listed_twice": ({"stocks": [{"symbol": "ACME", "isin": ACME}] * 2}, "listed twice"),
    "exclusion_without_reason": (
        {"exclusions": [{"symbol": "GAMMA", "status": "failed", "reason": " "}]},
        "needs a reason",
    ),
    "counts_hide_a_failure": (
        {"counts": {"candidates": 4, "passed": 3, "failed": 0, "excluded": 1, "unresolved": 0}},
        "counts",
    ),
}


@pytest.mark.parametrize("case", BAD)
def test_a_bad_sample_is_refused(case):
    change, expected = BAD[case]
    sample = deepcopy(good_sample()) | change
    assert any(expected in p for p in problems(sample, good_evidence()))


# ----- The packaged sample -----


def load_sample() -> dict:
    from dsc_datalake import load_accepted_sample

    return load_accepted_sample()


@not_built
def test_the_packaged_sample_passes_the_gate():
    # Old manifests stay packaged, so adding evidence later doesn't break a frozen sample.
    sample = load_sample()
    assert problems(sample, load_equity_evidence(sample["evidence_digest"])) == []


@not_built
def test_the_packaged_sample_is_big_enough_to_rank():
    """A cross-sectional forecast needs stocks to compare and dates to compare them on."""
    sample = load_sample()
    assert len(sample["stocks"]) >= 2 and len(sample["sessions"]) >= 2


@not_built
def test_the_packaged_sample_uses_finished_dates():
    sample = load_sample()
    accepted = date.fromisoformat(sample["accepted_at"][:10])
    assert date.fromisoformat(sample["label_end"]) <= accepted - timedelta(days=1)


@not_built
def test_loading_returns_a_fresh_copy():
    """One notebook editing its copy must not change the accepted sample for another."""
    first = load_sample()
    first["stocks"].clear()
    assert load_sample()["stocks"]
