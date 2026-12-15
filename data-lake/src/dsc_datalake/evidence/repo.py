"""Tools for the evidence archive (`dsc-evidences/` in this repository): ingest, verify, check
and package.

Document bytes live in Git LFS under `documents/<sha256>`; `manifests/equity.json` holds the
records. CI runs `python -m dsc_datalake.evidence.repo check-append-only <base> <head>` so
existing records can never be edited or removed, and `verify` so every document's bytes match
their hash.

`package` writes the manifest into this library as `evidence/equity/<digest>.json`. Excerpts
of facts that are not `public` are replaced by their hash, so the shipped copy never carries
text the licence doesn't allow; runtime needs only the records, never the bytes.

    python -m dsc_datalake.evidence.repo ingest <archive> <file> --url ... --title ...
    python -m dsc_datalake.evidence.repo check-append-only <old.json> <new.json>
    python -m dsc_datalake.evidence.repo verify <archive>
    python -m dsc_datalake.evidence.repo package <archive> <library evidence/equity folder>
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from dsc_datalake.evidence.manifest import (
    INDEX,
    EvidenceError,
    digest_of,
    empty_manifest,
    parse_manifest,
)

MANIFEST = "manifests/equity.json"
RECORD_LISTS = {
    "documents": "document_id",
    "facts": "fact_id",
    "approvals": "approval_id",
    "revocations": "revocation_id",
}


def clean_url(url: str) -> str:
    """Strip credentials, query and fragment, as receipts do."""
    parts = urlsplit(url)
    host = parts.hostname or ""
    if parts.port:
        host = f"{host}:{parts.port}"
    return urlunsplit((parts.scheme, host, parts.path, "", ""))


def check_append_only(previous: Mapping, current: Mapping) -> list[str]:
    """Problems if any existing record changed or disappeared. Appending is always allowed."""
    problems = []
    if previous.get("schema_version") != current.get("schema_version"):
        problems.append("schema_version changed; a new schema needs a new manifest file")
    for name, id_field in RECORD_LISTS.items():
        old = {r[id_field]: r for r in previous.get(name, [])}
        new = {r[id_field]: r for r in current.get(name, [])}
        for record_id, record in old.items():
            if record_id not in new:
                problems.append(f"{name}: {record_id} was removed (revoke it instead)")
            elif digest_of(new[record_id]) != digest_of(record):
                problems.append(f"{name}: {record_id} was edited (append a new record instead)")
    return problems


def ingest_document(
    archive: Path,
    data: bytes,
    *,
    document_id: str,
    url: str,
    title: str,
    publisher: str,
    content_type: str,
    http_status: int = 200,
    retrieved_at: datetime | None = None,
    published_on: str | None = None,
    published_basis: str = "unknown",
    redistribution: str = "not_assessed",
    private: Path | None = None,
) -> dict:
    """Store bytes once under documents/<sha256> and return the document record to append.

    With `private`, the bytes go to that store instead of the archive, and the record says
    `storage: private`: use it for documents that may not be published in this repository.
    """
    sha = hashlib.sha256(data).hexdigest()
    target = (private if private is not None else archive) / "documents" / sha
    if target.exists():
        if hashlib.sha256(target.read_bytes()).hexdigest() != sha:
            raise EvidenceError(f"Archived bytes at {target} don't match their name")
    else:
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_suffix(".partial")
        temporary.write_bytes(data)
        temporary.replace(target)
    return {
        "document_id": document_id,
        "title": title,
        "publisher": publisher,
        "url": clean_url(url),
        "retrieved_at": (retrieved_at or datetime.now(UTC)).isoformat(),
        "http_status": http_status,
        "content_type": content_type,
        "byte_size": len(data),
        "sha256": sha,
        "published_on": published_on,
        "published_basis": published_basis,
        "archive_path": f"documents/{sha}",
        "redistribution": redistribution,
        **({"storage": "private"} if private is not None else {}),
    }


def read_manifest(archive: Path) -> dict:
    path = archive / MANIFEST
    if not path.exists():
        return empty_manifest()
    return json.loads(path.read_text(encoding="utf-8"))


def write_manifest(archive: Path, manifest: Mapping) -> None:
    parse_manifest(manifest)
    path = archive / MANIFEST
    path.parent.mkdir(parents=True, exist_ok=True)
    previous = read_manifest(archive)
    problems = check_append_only(previous, manifest)
    if problems:
        raise EvidenceError("; ".join(problems))
    path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def private_store(given: Path | None = None) -> Path | None:
    """The private document store: `given`, else $DSC_EVIDENCE_PRIVATE, else none."""
    if given is not None:
        return given
    configured = os.environ.get("DSC_EVIDENCE_PRIVATE")
    return Path(configured) if configured else None


def verify_archive(
    archive: Path, pending: list[str] | None = None, *, private: Path | None = None
) -> list[str]:
    """Problems with the manifest or with any document's archived bytes.

    A `storage: private` document is checked in the private store when one is given. Without
    one (public CI) it is listed in `pending` as not checked here, never as a problem: its
    approver verified it against the store before approving. So that CI always checks
    something, every fact that takes effect must also cite a document stored here.

    A missing document is a problem when an approved fact or known gap cites it. Cited only
    by inert records (leads, unapproved, revoked) it is listed in `pending` instead: those
    records change nothing, and they can't be approved until the bytes are archived.
    Present bytes that don't match, or an unfetched LFS pointer, are always problems.
    """
    manifest = read_manifest(archive)
    try:
        evidence = parse_manifest(manifest)
    except EvidenceError as error:
        return [str(error)]
    effective = {
        document_id
        for fact in evidence.all_facts.values()
        if fact.effect != "inert"
        for document_id in [
            *(c.document_id for c in fact.citations),
            *(c["document_id"] for c in fact.payload.get("methodology_citations", [])),
        ]
    }
    problems = [
        f"{fact.fact_id}: takes effect but cites no document stored in this repository"
        for fact in evidence.all_facts.values()
        if fact.effect != "inert"
        and all(evidence.documents[c.document_id].storage == "private" for c in fact.citations)
    ]
    for document in evidence.documents.values():
        root = archive
        if document.storage == "private":
            if private is None:
                if pending is not None:
                    pending.append(f"{document.document_id}: private, not checked here")
                continue
            root = private
        path = root / document.archive_path
        if not path.exists():
            message = f"{document.document_id}: {document.archive_path} is missing"
            if document.document_id in effective:
                problems.append(message)
            elif pending is not None:
                pending.append(f"{message} (cited only by inert records; archive before approval)")
            continue
        data = path.read_bytes()
        if data[:40].startswith(b"version https://git-lfs"):
            problems.append(f"{document.document_id}: only an LFS pointer is checked out")
        elif hashlib.sha256(data).hexdigest() != document.sha256 or len(data) != document.byte_size:
            problems.append(f"{document.document_id}: bytes don't match the recorded hash/size")
    return problems


def redact(manifest: Mapping) -> dict:
    """The shippable copy: excerpts of non-public facts are replaced by their hash only.

    Facts are bound to approvals by digest, so the approval digest is re-pointed at the
    redacted fact; `source_manifest_digest` keeps the link to the archive's own record.
    """
    shipped = json.loads(json.dumps(manifest))
    renamed = {}
    for fact in shipped["facts"]:
        before = digest_of(fact)
        if fact["redistribution"] != "public":
            for citation in fact["citations"] + fact["payload"].get("methodology_citations", []):
                citation["excerpt"] = None
        renamed[before] = digest_of(fact)
    for approval in shipped["approvals"]:
        approval["fact_digest"] = renamed.get(approval["fact_digest"], approval["fact_digest"])
    shipped["source_manifest_digest"] = digest_of(manifest)
    return shipped


def package(archive: Path, destination: Path) -> str:
    """Write the redacted manifest as <digest>.json and point index.json at it."""
    shipped = redact(read_manifest(archive))
    evidence = parse_manifest(shipped)
    destination.mkdir(parents=True, exist_ok=True)
    target = destination / f"{evidence.digest}.json"
    if not target.exists():
        target.write_text(json.dumps(shipped, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    (destination / INDEX).write_text(
        json.dumps({"current": evidence.digest}, indent=2) + "\n", encoding="utf-8"
    )
    return evidence.digest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m dsc_datalake.evidence.repo")
    commands = parser.add_subparsers(dest="command", required=True)
    check = commands.add_parser("check-append-only")
    check.add_argument("previous", type=Path)
    check.add_argument("current", type=Path)
    verify = commands.add_parser("verify")
    verify.add_argument("archive", type=Path)
    verify.add_argument("--private", type=Path, help="private store (or DSC_EVIDENCE_PRIVATE)")
    pack = commands.add_parser("package")
    pack.add_argument("archive", type=Path)
    pack.add_argument("destination", type=Path)
    ingest = commands.add_parser("ingest")
    ingest.add_argument("archive", type=Path)
    ingest.add_argument("file", type=Path)
    for name in ("document-id", "url", "title", "publisher", "content-type"):
        ingest.add_argument(f"--{name}", required=True)
    ingest.add_argument("--published-on")
    ingest.add_argument("--published-basis", default="unknown")
    ingest.add_argument("--redistribution", default="not_assessed")
    ingest.add_argument("--retrieved-at")
    ingest.add_argument("--private", type=Path, help="store the bytes here, not in the archive")
    args = parser.parse_args(argv)

    if args.command == "check-append-only":
        previous = json.loads(args.previous.read_text(encoding="utf-8"))
        current = json.loads(args.current.read_text(encoding="utf-8"))
        problems = check_append_only(previous, current)
        try:
            parse_manifest(current)
        except EvidenceError as error:
            problems.append(str(error))
    elif args.command == "verify":
        pending: list[str] = []
        problems = verify_archive(args.archive, pending, private=private_store(args.private))
        for line in pending:
            print(f"pending: {line}", file=sys.stderr)
    elif args.command == "package":
        print(package(args.archive, args.destination))
        return 0
    else:
        record = ingest_document(
            args.archive,
            args.file.read_bytes(),
            document_id=args.document_id,
            url=args.url,
            title=args.title,
            publisher=args.publisher,
            content_type=args.content_type,
            retrieved_at=datetime.fromisoformat(args.retrieved_at) if args.retrieved_at else None,
            published_on=args.published_on,
            published_basis=args.published_basis,
            redistribution=args.redistribution,
            private=args.private,
        )
        manifest = read_manifest(args.archive)
        manifest["documents"].append(record)
        write_manifest(args.archive, manifest)
        print(json.dumps(record, indent=2))
        return 0
    for problem in problems:
        print(problem, file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
