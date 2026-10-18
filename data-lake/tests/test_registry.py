"""Onboarding inventory and structural acceptance gate, without provider calls."""

import json
from dataclasses import asdict, replace

import pytest

from dsc_datalake import DataLake, load_registry
from dsc_datalake.registry import READY_EVIDENCE, STATES


def test_inventory_covers_every_onboarding_ticket():
    entries = load_registry()
    assert {e.issue for e in entries.values()} == {f"DSC-{n}" for n in range(27, 42)}
    assert len(entries) == 15
    assert {e.metadata["fetch_policy"] for e in entries.values()} == {"on_demand"}
    assert not any(e.status == "Ready" for e in entries.values())


def test_runtime_catalogue_ids_match_builtins(tmp_path):
    entries = load_registry()
    for name in DataLake(root=tmp_path).list_datasets().dataset:
        assert entries[name].status == "Limited"


def test_ready_requires_evidence_and_resolved_metadata():
    entry = load_registry()["stock_daily_prices"]
    with pytest.raises(ValueError, match="Ready needs evidence"):
        replace(entry, status="Ready")
    evidence = {key: f"reports/{key}.json" for key in READY_EVIDENCE}
    with pytest.raises(ValueError, match="resolved metadata"):
        replace(entry, status="Ready", evidence=evidence)
    metadata = {
        k: v if v is not None else "documented in report" for k, v in entry.metadata.items()
    }
    assert replace(entry, status="Ready", evidence=evidence, metadata=metadata).status == "Ready"


@pytest.mark.parametrize("status", STATES)
def test_all_registry_states_are_supported(status):
    entry = load_registry()["stock_daily_prices"]
    if status != "Ready":
        assert replace(entry, status=status).status == status


def test_limited_requires_restrictions():
    with pytest.raises(ValueError, match="Limited requires"):
        replace(load_registry()["stock_daily_prices"], prohibited_uses=[])


def test_unknown_states_and_scheduled_fetch_policy_are_rejected():
    entry = load_registry()["stock_daily_prices"]
    with pytest.raises(ValueError, match="invalid registry status"):
        replace(entry, status="Done")
    with pytest.raises(ValueError, match="on_demand"):
        replace(entry, metadata={**entry.metadata, "fetch_policy": "daily"})


@pytest.mark.parametrize("mutation", ["duplicate", "format", "metadata", "evidence"])
def test_malformed_catalogues_are_rejected(tmp_path, mutation):
    entry = asdict(load_registry()["stock_daily_prices"])
    document = {"format_version": 1, "datasets": [entry]}
    if mutation == "duplicate":
        document["datasets"].append(entry)
    elif mutation == "format":
        document["format_version"] = 2
    elif mutation == "metadata":
        del entry["metadata"]["coverage"]
    else:
        entry["evidence"] = {"reconciliation": ""}
    path = tmp_path / "registry.json"
    path.write_text(json.dumps(document))
    with pytest.raises(ValueError):
        load_registry(path)
