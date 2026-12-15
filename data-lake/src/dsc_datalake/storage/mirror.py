"""Keep a second copy of a lake somewhere else, and prove that a copy is whole.

`mirror_storage` brings a backup up to date, or fills a new home for the lake when the provider
changes. `verify_lake` reads every committed file and compares it with the SHA-256 its manifest
recorded, so "the copy is complete" is measured and not assumed. Neither needs the network
sources, and both work between any two `Storage` backends.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

from dsc_datalake.storage.copy import HEAD, _lake_files
from dsc_datalake.storage.restricted import is_kalshi_restricted
from dsc_datalake.storage.storage import RUN_INPUTS, Storage

logger = logging.getLogger("dsc_datalake")
_WRITE_ONCE = re.compile(
    r"(?:^|/)(?:data-[^/]*[0-9a-f]{32}\.parquet|[0-9a-f]{32}\.json|receipts/[0-9a-f]{32}/[^/]+)$"
)
"""Files named by a random ID. They never change, so a copy that exists is the right one."""
_REVISION = re.compile(r"^[0-9a-f]{32}\.json$")


@dataclass
class MirrorResult:
    copied: int = 0
    unchanged: int = 0
    restricted: int = 0
    """Files in the restricted Kalshi subtree, which is never copied."""


@dataclass
class LakeVerification:
    versions: int = 0
    """Committed versions whose files were read."""
    files: int = 0
    bytes: int = 0
    unhashed: int = 0
    """Files whose manifest recorded no hash; only their presence was checked."""
    problems: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        """False when anything is wrong, and also when there was nothing to check."""
        return self.files > 0 and not self.problems


def mirror_storage(source: Storage, target: Storage, *, workers: int = 16) -> MirrorResult:
    """Copy what `target` is missing from `source`, and bring its version pointers up to date.

    Safe to rerun and to interrupt. The pointers (`_head.json`) are read before anything else
    and written after everything else, so `target` always names versions it holds, even when
    `source` is written to meanwhile. Nothing is ever deleted from `target`: a deletion in the
    lake, by mistake or by retention, doesn't reach the backup.

    `target` must be a backup of the same lake and have no writer of its own; its pointers follow
    the source's, except that a backup never forgets history it already holds: when the lake
    has pruned (or an old writer has dropped `oldest`), the backup keeps pointing at its older
    versions. Run `verify_lake(target, against=source)` afterwards.
    """
    result = MirrorResult()
    paths = []
    for path in _lake_files(source):
        if is_kalshi_restricted(path):
            result.restricted += 1
        else:
            paths.append(path)
    heads = [path for path in paths if path.rsplit("/", 1)[-1] == HEAD]
    rest = [path for path in paths if path.rsplit("/", 1)[-1] != HEAD]
    present = set(target.walk_files())

    def copy(path: str) -> bool:
        if path in present and _WRITE_ONCE.search(path):
            return False
        data = source.read_bytes(path)
        if path in present and target.read_bytes(path) == data:
            return False
        target.write_bytes(path, data)
        return True

    with ThreadPoolExecutor(max_workers=workers) as pool:
        pointers = dict(zip(heads, pool.map(source.read_bytes, heads), strict=True))
        # A version committed after the listing has files the listing doesn't show.
        late = {
            f"{head.rsplit('/', 1)[0]}/{revision}.json"
            for head, data in pointers.items()
            for revision in _revisions_of(data)
        } - set(rest)
        if late:
            raise RuntimeError(
                f"The lake was written to while it was being listed ({len(late)} new versions); "
                "run the mirror again"
            )
        for copied in pool.map(copy, rest):
            result.copied += copied
            result.unchanged += not copied

        def point(head: str) -> bool:
            data = pointers[head]
            if head in present:
                old = target.read_bytes(head)
                kept = _keep_older_history(target, head, json.loads(old), json.loads(data))
                if kept is not None:
                    data = (json.dumps(kept, indent=2) + "\n").encode()
                if old == data:
                    return False
            target.write_bytes(head, data)
            return True

        for copied in pool.map(point, heads):
            result.copied += copied
            result.unchanged += not copied
    logger.info(
        "storage_mirrored: %s copied, %s unchanged, from %r to %r",
        result.copied,
        result.unchanged,
        source,
        target,
        extra={"event": "storage_mirrored", "copied": result.copied},
    )
    return result


def verify_lake(
    storage: Storage, *, against: Storage | None = None, workers: int = 16
) -> LakeVerification:
    """Read every file that a kept version (not only the current one) or a kept production run
    names, and check its hash. With `against` (the lake it copies), also check that the copy
    has every item the lake has, so a copy cut short can't pass.

    Reports every problem instead of stopping at the first. Only reads. The restricted Kalshi
    subtree is left out, and so are files that no kept version names.
    """
    result = LakeVerification()
    if against is not None:
        mine = set(storage.walk_files())
        for path in _lake_files(against):
            if path.rsplit("/", 1)[-1] == HEAD and not is_kalshi_restricted(path):
                if path not in mine:
                    result.problems.append(f"{path}: in the lake but not in the copy")
    wanted: dict[str, str | None] = {}
    manifests = []
    for path in _lake_files(storage):
        folder, _, name = path.rpartition("/")
        if is_kalshi_restricted(path):
            continue
        if name == HEAD:
            manifests.append((folder, None))
        elif path.startswith(f"{RUN_INPUTS}/_revisions/") and _REVISION.match(name):
            manifests.append((folder, name))

    def read(item):
        folder, name = item
        if name is not None:
            return [(f"{folder}/{name}", storage.read_json(f"{folder}/{name}"), f"{RUN_INPUTS}/")]
        head = storage.read_json(f"{folder}/{HEAD}")
        oldest = head.get("oldest") or head.get("previous") or head["current"]
        found, revision = [], head["current"]
        while revision:
            path = f"{folder}/{revision}.json"
            document = storage.read_json(path)
            found.append((path, document, ""))
            if document is None or revision == oldest:
                break
            revision = document["parent"]
        return found

    def check(item):
        path, expected = item
        try:
            data = storage.read_bytes(path)
        except OSError as error:
            return 0, f"{path}: can't be read ({type(error).__name__})"
        if expected is not None and hashlib.sha256(data).hexdigest() != expected:
            return len(data), f"{path}: content doesn't match its recorded hash"
        return len(data), None

    with ThreadPoolExecutor(max_workers=workers) as pool:
        for found in pool.map(read, manifests):
            for path, document, prefix in found:
                if document is None:
                    result.problems.append(f"{path}: committed version is missing")
                    continue
                result.versions += 1
                for entry in document["entries"].values():
                    for name in entry["files"]:
                        file = f"{prefix}{entry['storage_folder']}/{name}"
                        wanted[file] = entry.get("file_hashes", {}).get(name)
        for size, problem in pool.map(check, wanted.items()):
            result.files += 1
            result.bytes += size
            if problem:
                result.problems.append(problem)
    result.unhashed = sum(expected is None for expected in wanted.values())
    return result


def _keep_older_history(target: Storage, head: str, old: dict, new: dict) -> dict | None:
    """`new` with the backup's older `oldest`, if the source moved it forward; else None."""
    folder = head.rsplit("/", 1)[0]
    mine = old.get("oldest") or old.get("previous") or old["current"]
    theirs = new.get("oldest") or new.get("previous") or new["current"]
    chain, revision = [], new["current"]
    while revision and revision not in chain:
        chain.append(revision)
        document = target.read_json(f"{folder}/{revision}.json")
        revision = document.get("parent") if document else None
    if mine in chain and theirs in chain and chain.index(mine) > chain.index(theirs):
        return {**new, "oldest": mine}
    return None


def _revisions_of(head: bytes) -> list[str]:
    document = json.loads(head)
    return [revision for revision in (document["current"], document.get("previous")) if revision]
