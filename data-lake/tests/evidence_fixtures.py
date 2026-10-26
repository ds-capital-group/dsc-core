"""Builders for evidence manifests in tests. Documents and facts here are made up."""

from __future__ import annotations

import hashlib

from dsc_datalake.evidence.manifest import digest_of, empty_manifest, parse_manifest, sha256_text

REVIEWED = "2026-10-26T10:00:00+00:00"
APPROVED = "2026-10-26T12:00:00+00:00"


def document(document_id="doc", *, published_on="2020-01-01", published_at=None, **extra):
    sha = hashlib.sha256(document_id.encode()).hexdigest()
    record = {
        "document_id": document_id,
        "title": f"{document_id} title",
        "publisher": "Test Exchange",
        "url": f"https://example.com/{document_id}.pdf",
        "retrieved_at": "2026-10-26T05:00:00+00:00",
        "http_status": 200,
        "content_type": "application/pdf",
        "byte_size": 10,
        "sha256": sha,
        "published_on": published_on,
        "published_basis": "stated_on_document",
        "archive_path": f"documents/{sha}",
        "redistribution": "public",
    }
    if published_at:
        record["published_at"] = published_at
    record.update(extra)
    return record


def citation(document_id="doc", excerpt="quoted text", locator="p. 1"):
    return {
        "document_id": document_id,
        "locator": locator,
        "excerpt": excerpt,
        "excerpt_sha256": sha256_text(excerpt),
    }


def fact(fact_id, kind, payload, *, state="fact", documents=("doc",), **extra):
    record = {
        "fact_id": fact_id,
        "kind": kind,
        "state": state,
        "payload": payload,
        "citations": [citation(d) for d in documents],
        "reviewed_by": "reviewer",
        "reviewed_at": REVIEWED,
        "review_method": "read the cited page",
        "redistribution": "public",
    }
    record.update(extra)
    return record


def approval(fact_record, *, approved_at=APPROVED):
    return {
        "approval_id": f"appr_{fact_record['fact_id']}",
        "fact_id": fact_record["fact_id"],
        "fact_digest": digest_of(fact_record),
        "owner": "evidence-owner",
        "approved_by": "evidence-approver",
        "approved_at": approved_at,
        "license_basis": "public exchange document",
    }


def manifest(*facts, documents=None, approve=True, approvals=None, revocations=()):
    """A manifest with the given facts; every fact is approved unless `approve=False`."""
    data = empty_manifest()
    names = {c["document_id"] for f in facts for c in f["citations"]}
    for f in facts:
        for c in f["payload"].get("methodology_citations", []):
            names.add(c["document_id"])
    data["documents"] = documents if documents is not None else [document(n) for n in sorted(names)]
    data["facts"] = list(facts)
    if approvals is not None:
        data["approvals"] = list(approvals)
    elif approve:
        data["approvals"] = [approval(f) for f in facts]
    data["revocations"] = list(revocations)
    return data


def evidence(*facts, **options):
    return parse_manifest(manifest(*facts, **options))


def alias(fact_id, isin, symbol, series, valid_from, valid_to, **extra):
    return fact(
        fact_id,
        "identity_alias",
        {
            "isin": isin,
            "symbol": symbol,
            "series": series,
            "valid_from": valid_from,
            "valid_to": valid_to,
        },
        **extra,
    )


def publication_rule(valid_from="2000-01-01", valid_to="2030-12-31", fact_id="pub_rule"):
    return fact(
        fact_id,
        "publication_rule",
        {
            "dataset": "nse_cm_bhavcopy",
            "rule": "next_india_day_after_session",
            "valid_from": valid_from,
            "valid_to": valid_to,
        },
    )
