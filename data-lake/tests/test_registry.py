"""Onboarding inventory and structural acceptance gate, without provider calls."""

import json
from dataclasses import asdict, replace

import pytest

from dsc_datalake import DataLake, load_registry
from dsc_datalake.registry import READY_EVIDENCE, STATES, unresolved_governance


def test_inventory_covers_every_onboarding_ticket():
    entries = load_registry()
    assert {e.issue for e in entries.values()} == {f"DSC-{n}" for n in range(27, 42)} | {
        "DSC-47",
        "Kalshi minute-data design",
        "Crypto exchange onboarding",
    }
    assert len(entries) == 30
    assert {e.metadata["fetch_policy"] for e in entries.values()} == {"on_demand"}
    assert not any(e.status == "Ready" for e in entries.values())


def test_official_nse_bars_stay_limited_with_reviewable_evidence():
    from pathlib import Path

    entry = load_registry()["nse_equity_daily_prices"]
    assert entry.status == "Limited" and entry.metadata["license"] is None
    assert entry.metadata["price_basis"].startswith("raw")
    root = Path(__file__).parent.parent
    for reference in entry.evidence.values():
        assert (root / reference.split("::")[0]).is_file(), reference
    assert "raw" not in load_registry()["stock_daily_prices"].metadata["price_basis"].split()[0]


def test_fo_contract_entries_stay_limited_with_reviewable_evidence():
    from pathlib import Path

    root = Path(__file__).parent.parent
    entries = load_registry()
    for name in [
        "nse_fo_contract_master",
        "nse_fo_session_contracts",
        "futures_specifications",
        "options_specifications",
    ]:
        entry = entries[name]
        assert entry.issue == "DSC-32" and entry.status == "Limited"
        assert entry.metadata["license"] is None and entry.prohibited_uses
        for reference in entry.evidence.values():
            assert (root / reference).is_file(), reference


def test_fo_price_entries_stay_limited_with_reviewable_evidence():
    from pathlib import Path

    root = Path(__file__).parent.parent
    entries = load_registry()
    for name in ["futures_prices", "options_prices"]:
        entry = entries[name]
        assert entry.issue == "DSC-33" and entry.status == "Limited"
        assert entry.metadata["license"] is None and entry.prohibited_uses
        assert entry.metadata["price_basis"].startswith("raw")
        assert "get_fo_prices" in entry.metadata["consumer_api"]
        assert set(entry.metadata["keys"]) == {"contract_id", "session_date"}
        for reference in entry.evidence.values():
            assert (root / reference).is_file(), reference
    assert "futures_roll_mappings" in entries["futures_prices"].prohibited_uses[0]
    session = entries["nse_fo_session_contracts"].metadata
    assert session["schema_version"] == 2 and "settlement_price" in session["schema"]
    assert "Not a price dataset" not in session["price_basis"]


def test_futures_roll_mappings_stay_limited_and_not_executable():
    from pathlib import Path

    from dsc_datalake.datasets.fo_rolls import ROLL_MAP_COLUMNS

    root = Path(__file__).parent.parent
    entry = load_registry()["futures_roll_mappings"]
    assert entry.issue == "DSC-33" and entry.status == "Limited"
    assert entry.metadata["kind"] == "derived" and entry.metadata["license"] is None
    assert entry.metadata["schema"] == ROLL_MAP_COLUMNS
    assert "get_fo_roll_map" in entry.metadata["consumer_api"]
    assert "get_continuous_futures" in entry.metadata["consumer_api"]
    assert any("Not executable" in use for use in entry.prohibited_uses)
    assert any("DSC-43" in use for use in entry.prohibited_uses)
    capabilities = entry.metadata["source_capabilities"]
    assert "as_of is refused" in capabilities and "snapshot_id and as_of" not in capabilities
    for reference in entry.evidence.values():
        assert (root / reference).is_file(), reference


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


def test_unresolved_ownership_and_permitted_use_are_listed():
    entries = load_registry()
    assert unresolved_governance(entries["exchange_calendar"]) == [
        "owner",
        "license",
        "rights_evidence",
        "status=Limited",
    ]
    assert unresolved_governance(None) == ["registry_entry"]


def test_registering_an_unverified_dataset_warns_once_per_process(tmp_path, monkeypatch, caplog):
    import dsc_datalake.data_lake as module

    monkeypatch.setattr(module, "_GOVERNANCE_WARNED", set())
    with caplog.at_level("WARNING", logger="dsc_datalake"):
        DataLake(root=tmp_path)
        DataLake(root=tmp_path / "second")
    warned = [r for r in caplog.records if getattr(r, "event", "") == "governance_unverified"]
    assert sorted(r.dataset for r in warned) == sorted(
        [
            "stock_daily_prices",
            "stock_corporate_actions",
            "security_master",
            "nse_symbol_changes",
            "exchange_calendar",
            "corporate_action_observations",
            "corporate_action_notices",
            "corporate_action_observation_log",
            "nse_cm_bhavcopy",
            "nse_fo_contract_master",
            "nse_fo_session_contracts",
        ]
    )
    assert "owner" in warned[0].missing


def test_custom_dataset_without_a_registry_entry_is_unverified(make_lake, monkeypatch, caplog):
    from fake_source import DAILY_VALUES, FakeSource

    import dsc_datalake.data_lake as module

    monkeypatch.setattr(module, "_GOVERNANCE_WARNED", set())
    with caplog.at_level("WARNING", logger="dsc_datalake"):
        make_lake().add_dataset(DAILY_VALUES, FakeSource())
    assert "registry_entry" in caplog.text and "daily_values" in caplog.text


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


def test_crypto_entries_stay_limited_and_match_opt_in_datasets():
    from dsc_datalake.datasets.crypto import crypto_15m_candles, crypto_perpetual_funding

    entries = load_registry()
    for dataset in (crypto_15m_candles, crypto_perpetual_funding):
        entry = entries[dataset.name]
        assert entry.status == "Limited"
        assert entry.evidence["quality_checks"] == "tests/test_crypto_lake.py"
        assert entry.metadata["schema"] == dataset.stored_schema.names
        assert entry.metadata["keys"] == dataset.unique_columns
        assert entry.metadata["coverage"] is None
        assert entry.prohibited_uses
