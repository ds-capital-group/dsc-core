"""Immutable group commits. Every version is kept, so a past moment can be read again.

`_head.json` names the current version, the previous one and the `oldest` whose data is kept;
each manifest names its parent. Heads written before 0.5.0 have no `oldest`: those lakes had
dropped everything but the current and previous versions.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit, urlunsplit

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

from dsc_datalake.cache_entry import CacheEntry
from dsc_datalake.dataset import Dataset
from dsc_datalake.sources.source import FetchRequest, FetchResult, Source
from dsc_datalake.storage.folder_names import key_to_folder_name
from dsc_datalake.storage.storage import RUN_INPUTS, Storage

logger = logging.getLogger("dsc_datalake")
ID = re.compile(r"^[0-9a-f]{32}$")


class HistoryUnavailableError(Exception):
    """A pinned or historical version is absent or expired under two-version retention."""


class DataIntegrityError(Exception):
    """Stored bytes no longer match their committed content hash."""


class IncompatibleVersionError(ValueError):
    """A retained revision was stored under another `Dataset.version` and can't be read as it.

    A ValueError for existing callers; query layers that promise reproducible history report it
    as unavailable history instead.
    """


def timestamp(value: str | datetime) -> datetime:
    moment = datetime.fromisoformat(value) if isinstance(value, str) else value
    if not isinstance(moment, datetime) or moment.tzinfo is None or moment.utcoffset() is None:
        raise ValueError("as_of must be a timezone-aware timestamp")
    return moment.astimezone(UTC)


def item_folder(dataset: Dataset, source: Source, key: dict[str, str]) -> str:
    return f"{dataset.name}/{source.name}/{key_to_folder_name(key, dataset.key_columns)}"


def revision_folder(dataset: Dataset, source: Source, key: dict[str, str] | None = None) -> str:
    group = sorted(set([dataset.name, *dataset.fetched_with]))
    group_id = hashlib.sha256(json.dumps(group).encode()).hexdigest()[:20]
    root = f"_revisions/{group_id}/{source.name}"
    return root if key is None else f"{root}/{key_to_folder_name(key, dataset.key_columns)}"


class RevisionStore:
    def __init__(self, storage: Storage, clock: Callable[[], datetime]):
        self.storage = storage
        self.clock = clock

    def head(self, folder: str) -> dict | None:
        return self.storage.read_json(f"{folder}/_head.json")

    def retained(self, folder: str) -> list[dict]:
        """Every version whose data is kept, newest first."""
        head = self.head(folder)
        if head is None:
            return []
        oldest = head.get("oldest") or head.get("previous") or head["current"]
        documents, revision_id = [], head["current"]
        while revision_id:
            documents.append(self._manifest(folder, revision_id))
            if revision_id == oldest:
                break
            revision_id = documents[-1]["parent"]
        return documents

    def _manifest(self, folder: str, revision_id: str) -> dict:
        document = self.storage.read_json(f"{folder}/{revision_id}.json")
        if document is None:
            raise DataIntegrityError(f"Missing committed manifest {revision_id}")
        if document.get("format_version") != 1:
            raise ValueError("Unsupported group manifest format")
        return document

    def resolve(self, folder: str, *, revision_id=None, as_of=None) -> dict | None:
        if revision_id is None and as_of is None:
            head = self.head(folder)
            return None if head is None else self._manifest(folder, head["current"])
        for document in self.retained(folder):
            if revision_id is not None and document["revision_id"] != revision_id:
                continue
            if as_of is not None and timestamp(document["published_at"]) > as_of:
                continue
            return document
        if revision_id is not None and as_of is None:
            document = self.storage.read_json(f"{RUN_INPUTS}/{folder}/{revision_id}.json")
            if document is not None:
                return document
        if revision_id is not None or as_of is not None:
            raise HistoryUnavailableError(
                "Requested version is unavailable or expired: nothing kept is that version or that old"
            )
        return None

    def archive(self, folder: str, revision_id: str) -> None:
        """Keep one revision's data for good, for a production run (see daily_refresh.py).

        Copies it under `RUN_INPUTS`, outside the two-version retention, which stays as it is
        for everything else. Files never change, so runs that used the same revision share one
        copy. The manifest goes last: an interrupted copy is not an archive, and is redone.
        """
        target = f"{RUN_INPUTS}/{folder}/{revision_id}.json"
        if self.storage.read_json(target) is not None:
            return
        document = self.resolve(folder, revision_id=revision_id)
        for data in document["entries"].values():
            item = data["storage_folder"]
            kept = set(self.storage.list_files(f"{RUN_INPUTS}/{item}"))
            for name in data["files"]:
                if name not in kept:
                    self.storage.write_bytes(
                        f"{RUN_INPUTS}/{item}/{name}", self.storage.read_bytes(f"{item}/{name}")
                    )
        self.storage.write_json(target, document)

    def _read_data(self, path: str) -> bytes:
        try:
            return self.storage.read_bytes(path)
        except FileNotFoundError:
            try:
                return self.storage.read_bytes(f"{RUN_INPUTS}/{path}")
            except FileNotFoundError:
                pass
            raise

    def read_retained[T](self, folder: str, load: Callable[[dict], T], **selector) -> T:
        """`load(document)` for one retained revision, without a lock.

        Committed files never change, so the only race is two newer commits expiring the
        revision mid-read. Resolving again then raises HistoryUnavailableError. A file missing
        while its revision is still retained, or is resolved again from a production run's
        archive, is damage, not a race.
        """
        failed = None
        while True:
            document = self.resolve(folder, **selector)
            try:
                return load(document)
            except FileNotFoundError as error:
                retained = {d["revision_id"] for d in self.retained(folder)}
                if document["revision_id"] in {*retained, failed}:
                    raise DataIntegrityError("A retained version is missing a data file") from error
                failed = document["revision_id"]

    def publish(
        self,
        folder: str,
        entries: dict[str, CacheEntry],
        *,
        receipts=(),
        reason="ingestion",
    ) -> dict:
        previous, head = self.resolve(folder), self.head(folder)
        now = timestamp(self.clock())
        if previous is not None:
            now = max(now, timestamp(previous["published_at"]) + timedelta(microseconds=1))
        for receipt_id in receipts:
            receipt = self.storage.read_json(f"{folder}/receipts/{receipt_id}/receipt.json")
            now = max(now, timestamp(receipt["received_at"]))
            if receipt["published_at"] is not None:
                now = max(now, timestamp(receipt["published_at"]))
        revision_id = uuid.uuid4().hex
        document = {
            "format_version": 1,
            "revision_id": revision_id,
            "published_at": now.isoformat(),
            "parent": previous["revision_id"] if previous else None,
            "reason": reason,
            "entries": {name: entry.to_json() for name, entry in entries.items()},
            "receipts": list(receipts),
        }
        # Neither staging files nor an orphan manifest publishes data. This pointer is the commit.
        self.storage.write_json(f"{folder}/{revision_id}.json", document)
        self.storage.write_json(
            f"{folder}/_head.json",
            {
                "current": revision_id,
                "previous": document["parent"],
                "oldest": revision_id
                if head is None
                else head.get("oldest") or head.get("previous") or head["current"],
            },
        )
        return document

    def stage(
        self,
        dataset: Dataset,
        source: Source,
        key: dict[str, str],
        rows: pd.DataFrame,
        *,
        stored_ranges=(),
        snapshot_fetched_at=None,
        old: CacheEntry | None = None,
        changed=None,
    ) -> CacheEntry:
        folder = item_folder(dataset, source, key)
        self.storage.write_json(f"{folder}/_key.json", {"key": key})
        periods = (
            rows[dataset.date_column].dt.strftime("%Y-%m")
            if dataset.date_column
            else pd.Series("snapshot", index=rows.index)
        )
        reusable = (
            old is not None and set(old.files) == set(old.file_periods) and changed is not None
        )
        affected = (
            set(pd.period_range(changed.start, changed.end, freq="M").astype(str))
            if reusable
            else set(periods)
        )
        files, file_periods, hashes = [], {}, {}
        if reusable:
            for name in old.files:
                if old.file_periods[name] not in affected:
                    files.append(name)
                    file_periods[name] = old.file_periods[name]
                    hashes[name] = old.file_hashes[name]
        for period in sorted(set(periods)):
            if reusable and period not in affected:
                continue
            name = f"data-{period}-{uuid.uuid4().hex}.parquet"
            self.storage.write_table(
                f"{folder}/{name}", dataset.to_table(rows.loc[periods == period])
            )
            files.append(name)
            file_periods[name] = period
            hashes[name] = hashlib.sha256(self.storage.read_bytes(f"{folder}/{name}")).hexdigest()
        return CacheEntry(
            dataset=dataset.name,
            dataset_version=dataset.version,
            source=source.name,
            source_settings=source.settings(),
            key=dict(key),
            files=files,
            row_count=len(rows),
            updated_at=timestamp(self.clock()),
            stored_ranges=list(stored_ranges),
            snapshot_fetched_at=snapshot_fetched_at,
            storage_folder=folder,
            file_periods=file_periods,
            file_hashes=hashes,
        )

    def read(self, dataset: Dataset, entry: CacheEntry) -> pd.DataFrame:
        if entry.dataset_version != dataset.version:
            raise IncompatibleVersionError(
                f"{dataset.name}: historical schema version differs from current Dataset.version "
                f"(stored under dataset version {entry.dataset_version}; this library reads "
                f"version {dataset.version})"
            )
        folder = (
            f"{entry.dataset}/{entry.source}/{key_to_folder_name(entry.key, dataset.key_columns)}"
        )
        tables = []
        for name in entry.files:
            path = f"{folder}/{name}"
            expected = entry.file_hashes.get(name)
            if expected is None:
                tables.append(pq.read_table(pa.BufferReader(self._read_data(path))))
                continue
            # One read serves the hash check and the table, so remote storage downloads once.
            data = self._read_data(path)
            if hashlib.sha256(data).hexdigest() != expected:
                raise DataIntegrityError(f"Content hash mismatch: {path}")
            tables.append(pq.read_table(pa.BufferReader(data)))
        table = pa.concat_tables(tables) if tables else dataset.stored_schema.empty_table()
        return dataset.to_frame(table)

    def receipt(
        self, dataset: Dataset, source: Source, request: FetchRequest, result: FetchResult
    ) -> dict:
        receipt_id = uuid.uuid4().hex
        group_folder = revision_folder(dataset, source, request.key)
        folder = f"{group_folder}/receipts/{receipt_id}"
        payloads = []
        if result.raw_payload is not None:
            self.storage.write_bytes(f"{folder}/original.bin", result.raw_payload)
            payloads.append(
                {
                    "file": "original.bin",
                    "sha256": hashlib.sha256(result.raw_payload).hexdigest(),
                    "media_type": result.raw_media_type,
                    "representation": "adapter_payload",
                }
            )
        # This is the exact tabular adapter response before normalization/checks, not HTTP bytes.
        for name, rows in result.tables.items():
            if name not in request.datasets:
                continue
            file = f"{name}.parquet"
            self.storage.write_table(
                f"{folder}/{file}", pa.Table.from_pandas(rows, preserve_index=True)
            )
            payloads.append(
                {
                    "file": file,
                    "sha256": hashlib.sha256(
                        self.storage.read_bytes(f"{folder}/{file}")
                    ).hexdigest(),
                    "media_type": "application/vnd.apache.parquet",
                    "representation": "adapter_table",
                }
            )
        uri = None
        if result.source_uri:
            parsed = urlsplit(result.source_uri)
            # Never retain URL credentials, query tokens or fragments.
            uri = urlunsplit((parsed.scheme, parsed.hostname or "", parsed.path, "", ""))
        received_at = timestamp(self.clock()).isoformat()
        published_at = timestamp(result.published_at).isoformat() if result.published_at else None
        receipt = {
            "receipt_id": receipt_id,
            "received_at": received_at,
            "published_at": published_at,
            "source": source.name,
            "source_uri": uri,
            "source_settings": source.settings(),
            "parser_version": source.parser_version,
            "request": {
                "datasets": list(request.datasets),
                "key": request.key,
                "start": request.start.isoformat() if request.start else None,
                "end": request.end.isoformat() if request.end else None,
            },
            "row_counts": {name: len(frame) for name, frame in result.tables.items()},
            "claimed_complete": result.complete,
            "completeness_evidence": result.completeness_evidence,
            "payloads": payloads,
        }
        self.storage.write_json(f"{folder}/receipt.json", receipt)
        return receipt

    def prune(self, folder: str) -> None:
        """Delete every version but the current and previous one, for good.

        Nothing calls this by itself: reads of a past moment need the older versions. The
        pointer moves first, so an interrupted cleanup never leaves it naming deleted data.
        """
        head = self.head(folder)
        retained = self.retained(folder)[:2]
        if head is not None:
            self.storage.write_json(
                f"{folder}/_head.json", {**head, "oldest": retained[-1]["revision_id"]}
            )
        self.sweep(folder)

    def sweep(self, folder: str) -> None:
        """Delete data and payloads no kept version names, e.g. those of a failed response."""
        retained = self.retained(folder)
        keep_files: dict[str, set[str]] = {}
        keep_receipts = set()
        for document in retained:
            keep_receipts.update(document["receipts"])
            for data in document["entries"].values():
                # entry folders can be derived without the caller's current schema.
                item = data["storage_folder"]
                keep_files.setdefault(item, set()).update(data["files"])
        # Include earlier manifests to find all data folders, including deleted groups.
        for file in self.storage.list_files(folder):
            if not file.endswith(".json") or file == "_head.json":
                continue
            document = self.storage.read_json(f"{folder}/{file}")
            for data in document["entries"].values():
                item = data["storage_folder"]
                keep_files.setdefault(item, set())
        for item, keep in keep_files.items():
            for name in self.storage.list_files(item):
                if name.endswith(".parquet") and name not in keep:
                    self.storage.delete_file(f"{item}/{name}")
        for receipt_id in self.storage.list_folders(f"{folder}/receipts"):
            if receipt_id not in keep_receipts:
                for name in self.storage.list_files(f"{folder}/receipts/{receipt_id}"):
                    if name != "receipt.json":
                        self.storage.delete_file(f"{folder}/receipts/{receipt_id}/{name}")
