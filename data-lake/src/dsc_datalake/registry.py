"""Versioned onboarding metadata, separate from runtime cache coverage."""

from __future__ import annotations

import json
from dataclasses import dataclass
from importlib.resources import files
from pathlib import Path
from typing import Any

STATES = ("Proposed", "Evaluating", "Sampled", "Validated", "Ready", "Limited")
READY_EVIDENCE = (
    "owner",
    "rights",
    "coverage",
    "reconciliation",
    "quality_checks",
    "snapshot_reproduction",
    "as_of_query",
)


@dataclass(frozen=True)
class RegistryEntry:
    """One dataset's specification and explicit acceptance evidence.

    Evidence values are references to reviewable reports, never inferred from cache hits.
    Loading metadata does not register a source or start ingestion.
    """

    dataset_id: str
    title: str
    issue: str
    status: str
    metadata: dict[str, Any]
    acceptance: list[str]
    evidence: dict[str, str]
    prohibited_uses: list[str]

    def __post_init__(self) -> None:
        from dsc_datalake.dataset import NAME_PATTERN

        if not isinstance(self.dataset_id, str) or not NAME_PATTERN.fullmatch(self.dataset_id):
            raise ValueError("Invalid dataset_id")
        if self.status not in STATES:
            raise ValueError(f"{self.dataset_id}: invalid registry status {self.status!r}")
        for name in ("title", "issue"):
            if not isinstance(getattr(self, name), str) or not getattr(self, name).strip():
                raise ValueError(f"{self.dataset_id}: {name} is required")
        required = (
            "owner",
            "kind",
            "source",
            "source_capabilities",
            "market",
            "calendar",
            "schema",
            "schema_version",
            "keys",
            "units",
            "coverage",
            "frequency",
            "latency",
            "effective_at",
            "available_at",
            "fetched_at",
            "revision",
            "snapshot",
            "lineage",
            "license",
            "cost",
            "quality_status",
            "storage",
            "consumer_api",
            "price_basis",
            "missing_data_policy",
            "fetch_policy",
        )
        if not isinstance(self.metadata, dict) or any(k not in self.metadata for k in required):
            raise ValueError(f"{self.dataset_id}: missing catalogue metadata")
        if self.metadata["fetch_policy"] != "on_demand":
            raise ValueError(f"{self.dataset_id}: fetch_policy must be on_demand")
        if not isinstance(self.evidence, dict) or any(
            not isinstance(k, str) or not isinstance(v, str) or not v.strip()
            for k, v in self.evidence.items()
        ):
            raise ValueError(f"{self.dataset_id}: evidence must contain nonempty references")
        for name in ("acceptance", "prohibited_uses"):
            value = getattr(self, name)
            if not isinstance(value, list) or any(
                not isinstance(item, str) or not item.strip() for item in value
            ):
                raise ValueError(f"{self.dataset_id}: {name} must be a list of text")
        if not self.acceptance:
            raise ValueError(f"{self.dataset_id}: acceptance checks are required")
        if self.status == "Limited" and not self.prohibited_uses:
            raise ValueError(f"{self.dataset_id}: Limited requires prohibited uses")
        if self.status == "Ready":
            missing = [key for key in READY_EVIDENCE if key not in self.evidence]
            unknown = [
                key
                for key in required
                if self.metadata[key] is None
                or self.metadata[key] == ""
                or self.metadata[key] == []
                or self.metadata[key] == {}
            ]
            if missing or unknown:
                raise ValueError(
                    f"{self.dataset_id}: Ready needs evidence {missing} and resolved metadata {unknown}"
                )


GOVERNANCE_FIELDS = ("owner", "license")
"""Metadata that must be resolved before ownership and permitted use count as verified."""


def unresolved_governance(entry: RegistryEntry | None) -> list[str]:
    """What stops ownership/permitted use being verified; empty only for a resolved Ready entry."""
    if entry is None:
        return ["registry_entry"]
    missing = [name for name in GOVERNANCE_FIELDS if not entry.metadata.get(name)]
    if "rights" not in entry.evidence:
        missing.append("rights_evidence")
    if entry.status != "Ready":
        missing.append(f"status={entry.status}")
    return missing


def load_registry(path: str | Path | None = None) -> dict[str, RegistryEntry]:
    """Load packaged catalogue, or a custom JSON catalogue. Unknowns are JSON null.

    Raises ValueError for unsupported formats, duplicate IDs or failed acceptance gates.
    Ready evidence references still require human review; this is a structural gate.
    """
    text = (
        Path(path).read_text()
        if path is not None
        else (files("dsc_datalake").joinpath("catalogue.json").read_text())
    )
    document = json.loads(text)
    if not isinstance(document, dict) or document.get("format_version") != 1:
        raise ValueError("Unsupported registry format")
    if not isinstance(document.get("datasets"), list):
        raise ValueError("Registry datasets must be a list")
    entries = {}
    for data in document["datasets"]:
        try:
            entry = RegistryEntry(**data)
        except TypeError as error:
            raise ValueError("Malformed registry entry") from error
        if entry.dataset_id in entries:
            raise ValueError(f"Duplicate dataset_id: {entry.dataset_id}")
        entries[entry.dataset_id] = entry
    return entries
