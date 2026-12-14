"""DSC-55: the frozen stock and date sample that quants may use, as a checked, packaged file.

`dsc_datalake.load_accepted_sample() -> dict` reads a JSON file packaged with the library, with the
fields of `good_sample()` below. `sample_problems` is the acceptance gate, tested here on made-up
samples. Nobody has accepted a real sample yet, so the tests of the packaged one stay blocked.
"""

import json
from copy import deepcopy
from datetime import date, timedelta

import pytest
from evidence_fixtures import evidence, fact, publication_rule
from nse_equity_fixtures import ACME, BETA, GAMMA
from quant_readiness_fixtures import blocked_by

from dsc_datalake import load_accepted_sample, load_equity_evidence
from dsc_datalake.datasets.accepted_sample import (
    REQUIRED_FIELDS,
    InvalidSampleError,
    NoAcceptedSampleError,
    sample_problems,
)
from dsc_datalake.datasets.equity_coverage import NEEDED_FAMILIES

not_accepted = blocked_by("DSC-55", "no accepted sample is packaged", raises=NoAcceptedSampleError)


def good_evidence(through="2024-12-31"):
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
                    "verified_through": through,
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


# ----- The gate, on made-up samples -----


def test_a_complete_sample_passes():
    assert sample_problems(good_sample(), good_evidence()) == []


@pytest.mark.parametrize("name", sorted(REQUIRED_FIELDS))
def test_every_field_is_required(name):
    sample = good_sample()
    del sample[name]
    assert sample_problems(sample, good_evidence()) == [f"missing fields: {[name]}"]


BAD = {
    "accepted_by_a_program": ({"accepted_by": "Claude"}, "must be a person"),
    "made_up_snapshot": ({"snapshot_id": "latest"}, "snapshot_id"),
    "sessions_left_out": (
        {"start": "2024-06-03", "sessions": ["2024-06-03", "2024-07-05"]},
        "days without one",
    ),
    # The stocks' coverage ends on 31-Dec, inside the sample's own dates it is complete.
    "only_the_label_is_uncovered": (
        {
            "start": "2024-12-30",
            "end": "2024-12-31",
            "sessions": ["2024-12-30", "2024-12-31"],
            "label_end": "2025-01-01",
        },
        "has no approved",
    ),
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
    assert any(expected in p for p in sample_problems(sample, good_evidence()))


def test_the_loader_applies_the_gate(tmp_path):
    file = tmp_path / "sample.json"
    file.write_text(json.dumps(good_sample()))
    assert load_accepted_sample(file, evidence=good_evidence()) == good_sample()
    file.write_text(json.dumps(good_sample() | {"accepted_by": "auto_signoff"}))
    with pytest.raises(InvalidSampleError, match="automatic sign-off"):
        load_accepted_sample(file, evidence=good_evidence())


# ----- The packaged sample -----


@not_accepted
def test_the_packaged_sample_passes_the_gate():
    # Old manifests stay packaged, so adding evidence later doesn't break a frozen sample.
    sample = load_accepted_sample()
    assert sample_problems(sample, load_equity_evidence(sample["evidence_digest"])) == []


@not_accepted
def test_the_packaged_sample_is_big_enough_to_rank():
    """A cross-sectional forecast needs stocks to compare and dates to compare them on."""
    sample = load_accepted_sample()
    assert len(sample["stocks"]) >= 2 and len(sample["sessions"]) >= 2


@not_accepted
def test_the_packaged_sample_uses_finished_dates():
    sample = load_accepted_sample()
    accepted = date.fromisoformat(sample["accepted_at"][:10])
    assert date.fromisoformat(sample["label_end"]) <= accepted - timedelta(days=1)


@not_accepted
def test_loading_returns_a_fresh_copy():
    """One notebook editing its copy must not change the accepted sample for another."""
    first = load_accepted_sample()
    first["stocks"].clear()
    assert load_accepted_sample()["stocks"]


def test_coverage_must_reach_the_last_label_date():
    """The sample's own dates are covered; only the date its last label needs isn't."""
    short = good_evidence(through="2024-07-08")
    sample = good_sample() | {"evidence_digest": short.digest}
    assert sample_problems(sample | {"label_end": "2024-07-08"}, short) == []
    assert any("ACME has no approved" in p for p in sample_problems(sample, short))
