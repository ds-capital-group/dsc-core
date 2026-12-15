"""Reviewed equity evidence: packaged, append-only manifests of documents and facts.

A manifest holds four record lists. None of them is ever edited after it is appended:

- `documents`: one primary document each, with how and when it was retrieved and its SHA-256.
  The bytes live in the evidence archive (`dsc-evidences/` at the repository root), never in
  `tmp/`.
- `facts`: one assertion each, citing documents with an exact excerpt and a locator.
  `state` is `lead` (diagnostic only), `known_gap` (an approved statement of uncertainty that
  blocks coverage) or `fact` (may resolve identity, actions, terms or sessions).
- `approvals`: an owner's approval of one fact, bound to that fact's digest, with the licence
  basis. A fact or known gap without a matching approval is inert.
- `revocations`: an approved withdrawal of one fact. A revoked fact is inert.

The packaged copy lives in `dsc_datalake/evidence/equity/<digest>.json`; `index.json` names
the current digest. Old digests stay, so a pin made under them can still resolve its facts.
The digest is SHA-256 over canonical JSON (sorted keys, UTF-8, no whitespace).
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import date
from importlib.resources import files
from typing import Any
from urllib.parse import urlsplit

import pandas as pd

from dsc_datalake.datasets.corporate_actions import (
    CAPITAL_EVENTS,
    HOLDER_EVENTS,
    PRICE_METHODS,
    REFUSED_PRICE_METHODS,
    SHARE_EVENTS,
    EvidenceRef,
    HolderEvent,
    PortfolioEntitlementTerms,
    PriceAdjustmentTerms,
    fact_symbol,
)
from dsc_datalake.datasets.security_master import clean_isin
from dsc_datalake.temporal import DATE_ONLY_NEXT_DAY, UNKNOWN, latest, next_india_day

SCHEMA_VERSION = 1
STATES = ("lead", "known_gap", "fact")
EFFECTS = ("inert", "known_gap", "fact")
REDISTRIBUTION = ("public", "internal_only", "not_assessed")
STORAGE = ("repo", "private")
"""Where a document's bytes live: `repo` (this repository, LFS) or `private`, a store outside it
for documents that may not be published (`--private`, or DSC_EVIDENCE_PRIVATE); see repo.py."""
PROVIDERS = ("nse", "issuer", "exchange_circular", "depository")
ACTION_FAMILIES = ("cash_dividend", *SHARE_EVENTS, *CAPITAL_EVENTS)
LINEAGE_RELATIONSHIPS = (
    "face_value_split",
    "consolidation",
    "partly_paid_conversion",
    "isin_change",
)
PORTFOLIO_EVENTS = HOLDER_EVENTS
PUBLICATION_RULES = ("next_india_day_after_session",)
KINDS = (
    "identity_alias",
    "security_lineage",
    "session",
    "action",
    "price_adjustment_terms",
    "portfolio_entitlement_terms",
    "tax_basis_allocation",
    "action_coverage",
    "action_census",
    "provider_defect",
    "publication_rule",
    "source_file_gap",
)
GAP_KINDS = ("action", "price_adjustment_terms", "identity_alias", "session", "source_file_gap")
"""Kinds that may be stated as approved uncertainty (state `known_gap`)."""
GAP_ONLY_KINDS = ("source_file_gap",)
"""Kinds that only exist as a known_gap: an open session whose provider file is missing.

A `session` known_gap means the session itself is uncertain and blocks coverage for every
segment; this one names one provider file on a session known to be open (30-Mar-2021: the CM
bhavcopy and F&O settlement prices exist, the F&O bhavcopy is a 404)."""
SOURCE_FILE_GAP_DATASETS = {"nse_fo_session_contracts": "FO"}
"""Datasets a source_file_gap may name, with the segment its key's session belongs to."""


class EvidenceError(ValueError):
    """A manifest is malformed, inconsistent or doesn't match its digest."""


def canonical_json(value: Any) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode("utf-8")


def digest_of(value: Any) -> str:
    return hashlib.sha256(canonical_json(value)).hexdigest()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class Document:
    document_id: str
    title: str
    publisher: str
    url: str
    retrieved_at: pd.Timestamp
    http_status: int
    content_type: str
    byte_size: int
    sha256: str
    published_on: date | None
    published_at: pd.Timestamp | None
    published_basis: str
    archive_path: str
    redistribution: str
    storage: str = "repo"

    @property
    def source_available_at(self) -> pd.Timestamp | None:
        if self.published_at is not None:
            return self.published_at
        if self.published_on is not None:
            return next_india_day(self.published_on)
        return None


@dataclass(frozen=True)
class Citation:
    document_id: str
    locator: str
    excerpt: str | None
    excerpt_sha256: str


@dataclass(frozen=True)
class Approval:
    approval_id: str
    fact_id: str
    fact_digest: str
    owner: str
    approved_by: str
    approved_at: pd.Timestamp
    license_basis: str


@dataclass(frozen=True)
class Fact:
    fact_id: str
    kind: str
    state: str
    payload: Mapping[str, Any]
    citations: tuple[Citation, ...]
    reviewed_by: str
    reviewed_at: pd.Timestamp
    review_method: str
    redistribution: str
    digest: str
    approval: Approval | None = None
    revoked_by: str | None = None
    source_available_at: pd.Timestamp | None = None
    source_availability_basis: str = UNKNOWN

    @property
    def effect(self) -> str:
        """'fact' and 'known_gap' only when approved and not revoked; leads are always inert."""
        if self.state == "lead" or self.approval is None or self.revoked_by is not None:
            return "inert"
        return self.state

    @property
    def inert_reason(self) -> str | None:
        if self.revoked_by is not None:
            return f"revoked_by:{self.revoked_by}"
        if self.state == "lead":
            return "lead"
        if self.approval is None:
            return "pending_approval"
        return None

    def get(self, name: str, default=None):
        return self.payload.get(name, default)


@dataclass(frozen=True)
class EquityEvidence:
    """Parsed, validated evidence. Use `facts(kind)` for facts that may take effect."""

    digest: str
    schema_version: int
    documents: Mapping[str, Document]
    all_facts: Mapping[str, Fact]
    source_manifest_digest: str | None = None
    _by_kind: Mapping[str, tuple[Fact, ...]] = field(default_factory=dict, repr=False)

    @classmethod
    def empty(cls) -> EquityEvidence:
        return parse_manifest(empty_manifest())

    def facts(self, kind: str) -> tuple[Fact, ...]:
        """Approved, unrevoked `fact` records of one kind."""
        return tuple(f for f in self._by_kind.get(kind, ()) if f.effect == "fact")

    def gaps(self, kind: str | None = None) -> tuple[Fact, ...]:
        """Approved, unrevoked known gaps (of one kind, or all)."""
        kinds = [kind] if kind else list(self._by_kind)
        return tuple(f for k in kinds for f in self._by_kind.get(k, ()) if f.effect == "known_gap")

    def source_file_gaps(self, dataset: str) -> dict[str, Fact]:
        """Approved gaps in one dataset's provider files, by key (an ISO date)."""
        return {
            str(f.get("key")): f
            for f in self.gaps("source_file_gap")
            if f.get("dataset") == dataset
        }

    def known_by(self, moment: pd.Timestamp) -> EquityEvidence:
        """Only the facts public by `moment`, for reads without lookahead.

        A fact that changes values (an action, terms, an alias) is dropped unless its documents
        were public by then; one with no known publication time is dropped too. Known gaps
        and publication rules stay: they only say when or whether NSE published a file.
        """
        kept = {
            kind: tuple(
                f
                for f in facts
                if f.effect != "fact"
                or kind == "publication_rule"
                or (f.source_available_at is not None and f.source_available_at <= moment)
            )
            for kind, facts in self._by_kind.items()
        }
        return replace(self, _by_kind=kept)

    def inert(self) -> tuple[Fact, ...]:
        """Leads, unapproved and revoked records: reported, never applied."""
        return tuple(f for f in self.all_facts.values() if f.effect == "inert")

    def price_terms(self) -> list[PriceAdjustmentTerms]:
        """Approved price-adjustment facts as terms the factor layer applies."""
        found = []
        for fact in self.facts("price_adjustment_terms"):
            payload = fact.payload
            found.append(
                PriceAdjustmentTerms(
                    symbol=fact_symbol(fact),
                    ex_date=date.fromisoformat(payload["ex_date"]),
                    entitlement_type=payload["entitlement_type"],
                    method=payload["method"],
                    evidence=self._refs(fact.citations),
                    methodology=self._refs(
                        _parse_citations(
                            {"citations": payload["methodology_citations"]},
                            self.documents,
                            fact.fact_id,
                        )
                    ),
                    price_factor=payload.get("price_factor"),
                    rights_new=payload.get("rights_new"),
                    rights_held=payload.get("rights_held"),
                    issue_price=payload.get("issue_price"),
                    fact_id=fact.fact_id,
                    source_available_at=fact.source_available_at,
                )
            )
        return found

    def portfolio_terms(self) -> list[PortfolioEntitlementTerms]:
        """Approved holder-event facts for `holding_entitlements(..., terms=...)`."""
        return [
            _portfolio_terms(
                fact.payload, fact_symbol(fact), self._refs(fact.citations), fact.fact_id
            )
            for fact in self.facts("portfolio_entitlement_terms")
        ]

    def _refs(self, citations: Iterable[Citation]) -> tuple[EvidenceRef, ...]:
        return tuple(
            EvidenceRef(
                f"{self.documents[c.document_id].title}, {c.locator}",
                self.documents[c.document_id].url,
                self.documents[c.document_id].sha256,
            )
            for c in citations
        )

    def used(self, fact_ids: Iterable[str]) -> dict[str, str]:
        """{fact_id: digest} for the given IDs, for pins."""
        return {i: self.all_facts[i].digest for i in sorted(set(fact_ids)) if i in self.all_facts}

    def publication_time(
        self, dataset: str, session: date
    ) -> tuple[pd.Timestamp | None, str, str | None]:
        """(source_available_at, basis, fact_id) for one session file under an approved rule.

        Outside every approved rule's window the time is unknown: the lake's download time is
        never substituted for NSE's publication time.
        """
        for rule in self.facts("publication_rule"):
            if rule.get("dataset") != dataset:
                continue
            start = date.fromisoformat(rule.get("valid_from"))
            end = date.fromisoformat(rule.get("valid_to"))
            if start <= session <= end and rule.get("rule") == "next_india_day_after_session":
                return next_india_day(session), f"publication_rule:{rule.fact_id}", rule.fact_id
        return None, UNKNOWN, None


def _portfolio_terms(
    payload: Mapping, symbol: str, evidence: tuple[EvidenceRef, ...], fact_id: str | None
) -> PortfolioEntitlementTerms:
    events = tuple(
        HolderEvent(
            kind=e["kind"],
            on=date.fromisoformat(e["date"]),
            instrument_isin=e.get("instrument_isin"),
            new=e.get("new"),
            held=e.get("held"),
            amount=e.get("amount"),
            converts_to=e.get("converts_to"),
        )
        for e in payload["events"]
    )
    return PortfolioEntitlementTerms(
        symbol=symbol,
        isin=payload["isin"],
        ex_date=date.fromisoformat(payload["ex_date"]),
        entitlement_type=payload["entitlement_type"],
        events=events,
        evidence=evidence,
        fact_id=fact_id,
    )


def empty_manifest() -> dict:
    return {
        "schema_version": SCHEMA_VERSION,
        "documents": [],
        "facts": [],
        "approvals": [],
        "revocations": [],
    }


def _text(record: Mapping, name: str, where: str) -> str:
    value = record.get(name)
    if not isinstance(value, str) or not value.strip():
        raise EvidenceError(f"{where}: {name} is required")
    return value


def _timestamp(value, where: str, name: str) -> pd.Timestamp:
    try:
        moment = pd.Timestamp(value)
    except (TypeError, ValueError) as error:
        raise EvidenceError(f"{where}: {name} must be an ISO timestamp") from error
    if pd.isna(moment) or moment.tzinfo is None:
        raise EvidenceError(f"{where}: {name} must be a timezone-aware ISO timestamp")
    return moment.tz_convert("UTC")


def _date(value, where: str, name: str) -> date:
    try:
        return date.fromisoformat(str(value))
    except ValueError as error:
        raise EvidenceError(f"{where}: {name} must be an ISO date") from error


def _hex64(value, where: str, name: str) -> str:
    text = str(value or "")
    if len(text) != 64 or any(c not in "0123456789abcdef" for c in text):
        raise EvidenceError(f"{where}: {name} must be a lowercase SHA-256")
    return text


def _isin(value, where: str) -> str:
    try:
        return clean_isin(str(value))
    except ValueError as error:
        raise EvidenceError(f"{where}: {error}") from error


def _parse_document(record: Mapping) -> Document:
    where = f"document {record.get('document_id')!r}"
    published_on = record.get("published_on")
    published_at = record.get("published_at")
    redistribution = record.get("redistribution")
    if redistribution not in REDISTRIBUTION:
        raise EvidenceError(f"{where}: redistribution must be one of {REDISTRIBUTION}")
    storage = record.get("storage", "repo")
    if storage not in STORAGE:
        raise EvidenceError(f"{where}: storage must be one of {STORAGE}")
    if storage == "private" and redistribution == "public":
        raise EvidenceError(f"{where}: a privately stored document can't be public")
    sha = _hex64(record.get("sha256"), where, "sha256")
    archive_path = _text(record, "archive_path", where)
    if archive_path != f"documents/{sha}":
        raise EvidenceError(f"{where}: archive_path must be documents/<sha256>")
    size = record.get("byte_size")
    status = record.get("http_status")
    if not isinstance(size, int) or size <= 0 or not isinstance(status, int):
        raise EvidenceError(f"{where}: byte_size and http_status must be integers")
    url = _text(record, "url", where)
    parts = urlsplit(url)
    if (
        parts.scheme not in ("http", "https")
        or parts.query
        or parts.fragment
        or "@" in parts.netloc
    ):
        raise EvidenceError(f"{where}: url must be http(s) without credentials, query or fragment")
    return Document(
        document_id=_text(record, "document_id", where),
        title=_text(record, "title", where),
        publisher=_text(record, "publisher", where),
        url=url,
        retrieved_at=_timestamp(record.get("retrieved_at"), where, "retrieved_at"),
        http_status=status,
        content_type=_text(record, "content_type", where),
        byte_size=size,
        sha256=sha,
        published_on=_date(published_on, where, "published_on") if published_on else None,
        published_at=(_timestamp(published_at, where, "published_at") if published_at else None),
        published_basis=_text(record, "published_basis", where),
        archive_path=archive_path,
        redistribution=redistribution,
        storage=storage,
    )


def _parse_citations(record: Mapping, documents: Mapping[str, Document], where: str):
    raw = record.get("citations")
    if not isinstance(raw, list) or not raw:
        raise EvidenceError(f"{where}: at least one citation is required")
    citations = []
    for item in raw:
        document_id = _text(item, "document_id", where)
        if document_id not in documents:
            raise EvidenceError(f"{where}: cites unknown document {document_id!r}")
        excerpt = item.get("excerpt")
        excerpt_sha = _hex64(item.get("excerpt_sha256"), where, "excerpt_sha256")
        if excerpt is not None:
            if not isinstance(excerpt, str) or not excerpt.strip():
                raise EvidenceError(f"{where}: excerpt must be non-empty text")
            if sha256_text(excerpt) != excerpt_sha:
                raise EvidenceError(f"{where}: excerpt_sha256 does not match the excerpt")
        citations.append(Citation(document_id, _text(item, "locator", where), excerpt, excerpt_sha))
    return tuple(citations)


def _check_payload(kind: str, state: str, payload: Mapping, where: str) -> None:
    def need(*names):
        for name in names:
            if payload.get(name) in (None, ""):
                raise EvidenceError(f"{where}: {kind} needs {name}")

    if kind == "identity_alias":
        need("isin", "symbol", "series", "valid_from", "valid_to")
        _isin(payload["isin"], where)
        if _date(payload["valid_from"], where, "valid_from") > _date(
            payload["valid_to"], where, "valid_to"
        ):
            raise EvidenceError(f"{where}: valid_from is after valid_to")
    elif kind == "security_lineage":
        need("pre_isin", "post_isin", "effective_at", "relationship")
        _isin(payload["pre_isin"], where)
        _isin(payload["post_isin"], where)
        _date(payload["effective_at"], where, "effective_at")
        if payload["relationship"] not in LINEAGE_RELATIONSHIPS:
            raise EvidenceError(f"{where}: relationship must be one of {LINEAGE_RELATIONSHIPS}")
    elif kind == "session":
        need("segment", "date")
        _date(payload["date"], where, "date")
        if state == "fact" and payload.get("status") not in ("open", "closed"):
            raise EvidenceError(f"{where}: session status must be open or closed")
    elif kind == "action":
        need("provider", "symbol", "series", "family")
        if payload["provider"] not in PROVIDERS:
            raise EvidenceError(f"{where}: provider must be one of {PROVIDERS}")
        if payload["family"] not in ACTION_FAMILIES:
            raise EvidenceError(f"{where}: family must be one of {ACTION_FAMILIES}")
        if payload.get("isin"):
            _isin(payload["isin"], where)
        if state == "known_gap":
            need("window_from", "window_to")
            _date(payload["window_from"], where, "window_from")
            _date(payload["window_to"], where, "window_to")
        else:
            need("ex_date")
            _date(payload["ex_date"], where, "ex_date")
            if payload["family"] == "cash_dividend":
                need("cash_amount")
            if payload["family"] in SHARE_EVENTS:
                need("old_shares", "new_shares")
        for name in ("corroborates", "contradicts"):
            if not isinstance(payload.get(name, []), list):
                raise EvidenceError(f"{where}: {name} must be a list")
    elif kind == "price_adjustment_terms":
        need("symbol", "ex_date", "entitlement_type")
        _date(payload["ex_date"], where, "ex_date")
        if payload["entitlement_type"] not in CAPITAL_EVENTS:
            raise EvidenceError(f"{where}: entitlement_type must be one of {CAPITAL_EVENTS}")
        if state == "fact":
            method = payload.get("method")
            if method in REFUSED_PRICE_METHODS:
                raise EvidenceError(
                    f"{where}: {method} is a tax allocation, not a price method; "
                    "record it as tax_basis_allocation"
                )
            if method not in PRICE_METHODS:
                raise EvidenceError(f"{where}: method must be one of {PRICE_METHODS}")
            if not payload.get("methodology_citations"):
                raise EvidenceError(f"{where}: a price method needs methodology evidence")
            explicit = payload.get("price_factor") is not None
            rights = all(payload.get(n) for n in ("rights_new", "rights_held", "issue_price"))
            if explicit == rights:
                raise EvidenceError(
                    f"{where}: give either price_factor or rights_new/rights_held/issue_price"
                )
            if explicit and not 0 < float(payload["price_factor"]) <= 1:
                raise EvidenceError(f"{where}: price_factor must be in (0, 1]")
            if rights and method != "terp":
                raise EvidenceError(f"{where}: rights terms use method terp")
    elif kind == "portfolio_entitlement_terms":
        need("symbol", "isin", "ex_date", "entitlement_type", "events")
        _isin(payload["isin"], where)
        for event in payload["events"]:
            if event.get("kind") not in PORTFOLIO_EVENTS:
                raise EvidenceError(f"{where}: event kind must be one of {PORTFOLIO_EVENTS}")
            _date(event.get("date"), where, "event date")
            if event.get("instrument_isin"):
                _isin(event["instrument_isin"], where)
        try:
            # Citations are checked with the record; this checks the events' structure.
            cited = (EvidenceRef("structure check", "about:blank", "0" * 64),)
            _portfolio_terms(payload, "NSE:X", cited, None)
        except (TypeError, ValueError) as error:
            raise EvidenceError(f"{where}: {error}") from error
    elif kind == "tax_basis_allocation":
        need("symbol", "ex_date", "allocations")
        total = sum(float(v) for v in payload["allocations"].values())
        if abs(total - 1.0) > 1e-6:
            raise EvidenceError(f"{where}: allocations must sum to 1")
    elif kind == "action_coverage":
        need("isin", "verified_from", "verified_through", "families", "census")
        _isin(payload["isin"], where)
        if _date(payload["verified_from"], where, "verified_from") > _date(
            payload["verified_through"], where, "verified_through"
        ):
            raise EvidenceError(f"{where}: verified_from is after verified_through")
        if not set(payload["families"]) <= set(ACTION_FAMILIES):
            raise EvidenceError(f"{where}: unknown families {payload['families']}")
    elif kind == "action_census":
        need(
            "isin",
            "sources_searched",
            "years_from",
            "years_to",
            "families",
            "issuer_reconciliation",
            "negative_evidence_method",
            "review_cutoff",
        )
        _isin(payload["isin"], where)
        _date(payload["review_cutoff"], where, "review_cutoff")
    elif kind == "provider_defect":
        need("source", "symbol", "date", "fingerprint", "payload_sha256", "resolution")
        _date(payload["date"], where, "date")
        _hex64(payload["payload_sha256"], where, "payload_sha256")
        if payload.get("alternative_evidence_sha256"):
            _hex64(payload["alternative_evidence_sha256"], where, "alternative_evidence_sha256")
        if payload["resolution"] not in ("open", "resolved"):
            raise EvidenceError(f"{where}: resolution must be open or resolved")
        if not isinstance(payload["fingerprint"], dict) or not payload["fingerprint"]:
            raise EvidenceError(f"{where}: fingerprint must list the expected bad values")
    elif kind == "source_file_gap":
        need("provider", "dataset", "key", "segment", "probed")
        if payload["provider"] not in PROVIDERS:
            raise EvidenceError(f"{where}: provider must be one of {PROVIDERS}")
        segment = SOURCE_FILE_GAP_DATASETS.get(payload["dataset"])
        if segment is None:
            raise EvidenceError(
                f"{where}: dataset must be one of {sorted(SOURCE_FILE_GAP_DATASETS)}"
            )
        if payload["segment"] != segment:
            raise EvidenceError(f"{where}: {payload['dataset']} files are segment {segment}")
        _date(payload["key"], where, "key")
        probed = payload["probed"]
        if not isinstance(probed, list) or not probed:
            raise EvidenceError(f"{where}: probed must list the URLs that were tried")
        for item in probed:
            url = item.get("url") if isinstance(item, dict) else None
            if not isinstance(url, str) or not url.startswith("https://"):
                raise EvidenceError(f"{where}: each probed item needs an https url")
            if item.get("status") != 404:
                raise EvidenceError(f"{where}: a source file gap is a 404 on every probed URL")
    elif kind == "publication_rule":
        need("dataset", "rule", "valid_from", "valid_to")
        if payload["rule"] not in PUBLICATION_RULES:
            raise EvidenceError(f"{where}: rule must be one of {PUBLICATION_RULES}")
        _date(payload["valid_from"], where, "valid_from")
        _date(payload["valid_to"], where, "valid_to")


def parse_manifest(manifest: Mapping, *, digest: str | None = None) -> EquityEvidence:
    """Validate a manifest and resolve approvals and revocations. Raises EvidenceError."""
    if manifest.get("schema_version") != SCHEMA_VERSION:
        raise EvidenceError(f"Unsupported evidence schema_version {manifest.get('schema_version')}")
    actual = digest_of(manifest)
    if digest is not None and digest != actual:
        raise EvidenceError(f"Manifest content digest {actual} does not match {digest}")
    documents: dict[str, Document] = {}
    for record in manifest.get("documents", []):
        document = _parse_document(record)
        if document.document_id in documents:
            raise EvidenceError(f"Duplicate document {document.document_id}")
        documents[document.document_id] = document

    raw_facts: dict[str, dict] = {}
    for record in manifest.get("facts", []):
        where = f"fact {record.get('fact_id')!r}"
        fact_id = _text(record, "fact_id", where)
        if fact_id in raw_facts:
            raise EvidenceError(f"Duplicate fact {fact_id}")
        kind, state = record.get("kind"), record.get("state")
        if kind not in KINDS:
            raise EvidenceError(f"{where}: kind must be one of {KINDS}")
        if state not in STATES:
            raise EvidenceError(f"{where}: state must be one of {STATES}")
        if state == "known_gap" and kind not in GAP_KINDS:
            raise EvidenceError(f"{where}: {kind} can't be a known_gap")
        if kind in GAP_ONLY_KINDS and state == "fact":
            raise EvidenceError(f"{where}: {kind} is recorded as a known_gap or a lead")
        if record.get("redistribution") not in REDISTRIBUTION:
            raise EvidenceError(f"{where}: redistribution must be one of {REDISTRIBUTION}")
        payload = record.get("payload")
        if not isinstance(payload, dict):
            raise EvidenceError(f"{where}: payload must be an object")
        _check_payload(kind, state, payload, where)
        raw_facts[fact_id] = record

    approvals: dict[str, Approval] = {}
    for record in manifest.get("approvals", []):
        where = f"approval {record.get('approval_id')!r}"
        fact_id = _text(record, "fact_id", where)
        if fact_id not in raw_facts:
            raise EvidenceError(f"{where}: approves unknown fact {fact_id}")
        approval = Approval(
            approval_id=_text(record, "approval_id", where),
            fact_id=fact_id,
            fact_digest=_hex64(record.get("fact_digest"), where, "fact_digest"),
            owner=_text(record, "owner", where),
            approved_by=_text(record, "approved_by", where),
            approved_at=_timestamp(record.get("approved_at"), where, "approved_at"),
            license_basis=_text(record, "license_basis", where),
        )
        if approval.fact_digest != digest_of(raw_facts[fact_id]):
            raise EvidenceError(f"{where}: fact_digest does not match fact {fact_id}")
        approvals[fact_id] = approval

    revoked: dict[str, str] = {}
    for record in manifest.get("revocations", []):
        where = f"revocation {record.get('revocation_id')!r}"
        target = _text(record, "revokes", where)
        if target not in raw_facts:
            raise EvidenceError(f"{where}: revokes unknown fact {target}")
        _text(record, "reason", where)
        _text(record, "approved_by", where)
        _timestamp(record.get("approved_at"), where, "approved_at")
        revoked[target] = _text(record, "revocation_id", where)

    facts: dict[str, Fact] = {}
    for fact_id, record in raw_facts.items():
        where = f"fact {fact_id!r}"
        citations = _parse_citations(record, documents, where)
        if record.get("redistribution") == "public":
            cited = [c.document_id for c in citations] + [
                c["document_id"] for c in record["payload"].get("methodology_citations", [])
            ]
            hidden = sorted({d for d in cited if documents[d].redistribution != "public"})
            if hidden:
                raise EvidenceError(f"{where}: a public fact cites non-public documents {hidden}")
        payload = record["payload"]
        for name in ("methodology_citations",):
            if payload.get(name):
                _parse_citations({"citations": payload[name]}, documents, f"{where} {name}")
        reviewed_at = _timestamp(record.get("reviewed_at"), where, "reviewed_at")
        approval = approvals.get(fact_id)
        if approval is not None and approval.approved_at < reviewed_at:
            raise EvidenceError(f"{where}: approved before it was reviewed")
        if "source_available_at" in payload:
            available = _timestamp(payload["source_available_at"], where, "source_available_at")
            basis = _text(payload, "source_availability_basis", where)
        else:
            available = latest(documents[c.document_id].source_available_at for c in citations)
            basis = UNKNOWN if available is None else DATE_ONLY_NEXT_DAY
            if available is not None and any(
                documents[c.document_id].published_at is not None for c in citations
            ):
                basis = "document_published_at"
        facts[fact_id] = Fact(
            fact_id=fact_id,
            kind=record["kind"],
            state=record["state"],
            payload=payload,
            citations=citations,
            reviewed_by=_text(record, "reviewed_by", where),
            reviewed_at=reviewed_at,
            review_method=_text(record, "review_method", where),
            redistribution=record["redistribution"],
            digest=digest_of(record),
            approval=approval,
            revoked_by=revoked.get(fact_id),
            source_available_at=available,
            source_availability_basis=basis,
        )
    by_kind: dict[str, list[Fact]] = {}
    for fact in facts.values():
        by_kind.setdefault(fact.kind, []).append(fact)
    _check_overlapping_aliases([f for f in by_kind.get("identity_alias", []) if f.effect == "fact"])
    return EquityEvidence(
        digest=actual,
        schema_version=SCHEMA_VERSION,
        documents=documents,
        all_facts=facts,
        source_manifest_digest=manifest.get("source_manifest_digest"),
        _by_kind={k: tuple(v) for k, v in by_kind.items()},
    )


def _check_overlapping_aliases(aliases: list[Fact]) -> None:
    """Two approved aliases may not give one (symbol, series) two ISINs on the same day."""
    spans = sorted(
        (
            (a.get("symbol"), a.get("series")),
            date.fromisoformat(a.get("valid_from")),
            date.fromisoformat(a.get("valid_to")),
            a,
        )
        for a in aliases
    )
    for (key, _, end, fact), (key2, start2, _, fact2) in zip(spans, spans[1:], strict=False):
        if key == key2 and start2 <= end and fact.get("isin") != fact2.get("isin"):
            raise EvidenceError(
                f"Approved aliases {fact.fact_id} and {fact2.fact_id} give {key} two ISINs "
                f"from {start2} to {end}"
            )


INDEX = "index.json"


def _package_root():
    return files("dsc_datalake.evidence").joinpath("equity")


def packaged_digests() -> list[str]:
    root = _package_root()
    return sorted(
        p.name[:-5] for p in root.iterdir() if p.name.endswith(".json") and p.name != INDEX
    )


def load_equity_evidence(digest: str | None = None) -> EquityEvidence:
    """The packaged evidence: the current manifest, or an older one by digest for pins."""
    root = _package_root()
    if digest is None:
        digest = json.loads(root.joinpath(INDEX).read_text(encoding="utf-8"))["current"]
    path = root.joinpath(f"{digest}.json")
    if not path.is_file():
        raise EvidenceError(f"No packaged evidence manifest {digest}")
    manifest = json.loads(path.read_text(encoding="utf-8"))
    return parse_manifest(manifest, digest=digest)
