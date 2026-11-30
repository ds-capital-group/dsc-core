"""Local append-only staging for monetary-policy source editions."""

from __future__ import annotations

import argparse
import json
import os
import tempfile
from dataclasses import asdict
from datetime import UTC, date, datetime
from pathlib import Path
from urllib.parse import urlsplit

import pyarrow as pa
import pyarrow.parquet as pq

from dsc_datalake.source_vintages import Vintage, evidence_digest, utc

POLICY_SCHEMA = pa.schema(
    [
        ("series", pa.string()),
        ("key", pa.string()),
        ("revision", pa.int64()),
        ("value", pa.string()),
        ("evidence_sha256", pa.string()),
        ("published_at", pa.timestamp("us", tz="UTC")),
        ("basis", pa.string()),
        ("first_seen_at", pa.timestamp("us", tz="UTC")),
        ("ready_at", pa.timestamp("us", tz="UTC")),
        ("recorded_at", pa.timestamp("us", tz="UTC")),
        ("effective_at", pa.timestamp("us", tz="UTC")),
        ("effective_date", pa.date32()),
        ("withdrawn", pa.bool_()),
        ("source_url", pa.string()),
        ("stated_release_bound", pa.timestamp("us", tz="UTC")),
        ("stance_state", pa.string()),
    ]
)


def _publish(path: Path, write) -> bool:
    """Publish an immutable file atomically, without replacing an existing edition."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        write(tmp)
        with tmp.open("rb+") as handle:
            os.fsync(handle.fileno())
        try:
            if os.name == "nt":
                tmp.rename(path)  # Windows fails rather than replacing an existing path.
            else:
                os.link(tmp, path)
        except FileExistsError:
            return False
        return True
    finally:
        tmp.unlink(missing_ok=True)


def stage_policy(
    root: Path,
    record: Vintage,
    source_url: str,
    payload: bytes,
    *,
    stated_release_bound: datetime | None = None,
    stance_state: str | None = None,
) -> bool:
    url = urlsplit(source_url)
    allowed = ("rbi.org.in", "federalreserve.gov", "stlouisfed.org", "newyorkfed.org")
    host = url.hostname or ""
    if (
        url.scheme != "https"
        or url.username
        or url.password
        or not any(host == suffix or host.endswith(f".{suffix}") for suffix in allowed)
    ):
        raise ValueError("only approved official HTTPS source URLs are accepted")
    if not payload or evidence_digest(payload) != record.evidence_sha256:
        raise ValueError("source bytes do not match the asserted SHA-256")
    raw = root / "evidence" / f"{record.evidence_sha256}.bin"
    _publish(raw, lambda path: path.write_bytes(payload))
    if evidence_digest(raw.read_bytes()) != record.evidence_sha256:
        raise ValueError("stored evidence is corrupt")
    identity = json.dumps([record.series, record.key, record.revision]).encode("utf-8")
    fact = root / "policy_facts" / f"{evidence_digest(identity)}.parquet"
    values = {
        **asdict(record),
        "source_url": source_url,
        "stated_release_bound": utc(stated_release_bound) if stated_release_bound else None,
        "stance_state": stance_state,
    }
    if _publish(
        fact,
        lambda path: pq.write_table(pa.Table.from_pylist([values], schema=POLICY_SCHEMA), path),
    ):
        return True
    old = pq.ParquetFile(fact).read().to_pylist()[0]
    clocks = {"first_seen_at", "ready_at", "recorded_at"}
    if {k: v for k, v in old.items() if k not in clocks} != {
        k: v for k, v in values.items() if k not in clocks
    }:
        raise ValueError(f"conflicting immutable policy edition: {identity.decode()}")
    return False


def read_policy(root: Path):
    for fact in sorted((root / "policy_facts").glob("*.parquet")):
        row = pq.ParquetFile(fact).read().to_pylist()[0]
        row.pop("source_url")
        row.pop("stated_release_bound")
        row.pop("stance_state")
        raw = root / "evidence" / f"{row['evidence_sha256']}.bin"
        if evidence_digest(raw.read_bytes()) != row["evidence_sha256"]:
            raise ValueError("stored evidence is corrupt")
        yield Vintage(**row)


def _instant(value: str | None) -> datetime | None:
    return None if value is None else utc(datetime.fromisoformat(value))


def stage_manifest(manifest: Path, evidence: Path, output: Path) -> tuple[int, int]:
    created = unchanged = 0
    with manifest.open(encoding="utf-8-sig") as handle:
        for line in handle:
            if not line.strip():
                continue
            row = json.loads(line)
            digest = row["sha256"]
            if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
                raise ValueError("invalid evidence hash")
            source = (evidence / f"{digest}.bin").read_bytes()
            now = datetime.now(UTC)
            effective = row.get("effective_date")
            value = row["value"]
            record = Vintage(
                series=row["series"],
                key=row["key"],
                revision=row["revision"],
                value=value
                if isinstance(value, str) or value is None
                else json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False),
                evidence_sha256=digest,
                published_at=_instant(row.get("published_at")),
                basis=row["timestamp_basis"],
                first_seen_at=now,
                ready_at=now,
                recorded_at=now,
                effective_at=_instant(row.get("effective_at")),
                effective_date=date.fromisoformat(effective) if effective else None,
                withdrawn=row.get("withdrawn", False),
            )
            if stage_policy(
                output,
                record,
                row["source_url"],
                source,
                stated_release_bound=_instant(row.get("stated_release_bound")),
                stance_state=row.get("stance_state"),
            ):
                created += 1
            else:
                unchanged += 1
    return created, unchanged


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("evidence_dir", type=Path)
    parser.add_argument("output_dir", type=Path)
    args = parser.parse_args()
    created, unchanged = stage_manifest(args.manifest, args.evidence_dir, args.output_dir)
    print(f"Appended {created} policy facts, {unchanged} identical editions skipped.")


if __name__ == "__main__":
    main()
