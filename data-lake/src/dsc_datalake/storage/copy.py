"""copy_storage: copy a whole lake from one storage to another, e.g. ~/lake-data into Azure."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor

from dsc_datalake.storage.local_storage import LOCKS_FOLDER
from dsc_datalake.storage.restricted import is_kalshi_restricted
from dsc_datalake.storage.storage import Storage

logger = logging.getLogger("dsc_datalake")
HEAD = "_head.json"


def copy_storage(
    source: Storage, target: Storage, *, overwrite: bool = False, workers: int = 8
) -> int:
    """Copy every file of the lake in `source` into `target` and return how many were copied.

    Stop other writers to `source` first. Lock files and leftover temporary files are skipped.
    Group head pointers (`_head.json`) are written last, so a reader of `target` never sees a
    head whose manifest or data files haven't arrived yet. Reads from `target` verify every data
    file's SHA-256 against its manifest, so an offline read afterwards is the check that the
    copy is complete.

    A target that already holds lake files raises FileExistsError: copying would replace its
    head pointers with the source's, silently rolling back anything newer stored there.
    `overwrite=True` copies anyway, replacing every file with the same path.
    """
    if any(
        is_kalshi_restricted(str(getattr(backend, attribute, "")))
        for backend in (source, target)
        for attribute in ("prefix", "root")
    ):
        raise PermissionError("copy_storage cannot copy to or from the restricted Kalshi subtree")
    files = list(_lake_files(source))
    if any(is_kalshi_restricted(path) for path in files):
        raise PermissionError("Source contains restricted Kalshi data; no files have been copied")
    if not overwrite:
        existing = next(_lake_files(target), None)
        if existing is not None:
            raise FileExistsError(
                f"{target!r} already holds lake files (e.g. {existing}); copying would replace "
                "its versions with the source's, even newer ones. Copy into an empty storage, "
                "or pass overwrite=True to replace files with the same path"
            )
    heads = [path for path in files if path.rsplit("/", 1)[-1] == HEAD]
    rest = [path for path in files if path.rsplit("/", 1)[-1] != HEAD]

    def copy(path: str) -> None:
        target.write_bytes(path, source.read_bytes(path))

    with ThreadPoolExecutor(max_workers=workers) as pool:
        for batch in (rest, heads):
            list(pool.map(copy, batch))
    logger.info(
        "storage_copied: %s files from %r to %r",
        len(files),
        source,
        target,
        extra={"event": "storage_copied", "files": len(files)},
    )
    return len(files)


def walk_files(storage: Storage, folder: str = "") -> Iterator[str]:
    """Every file path under `folder`, depth first, in sorted order."""
    for name in storage.list_files(folder):
        yield f"{folder}/{name}" if folder else name
    for name in storage.list_folders(folder):
        yield from walk_files(storage, f"{folder}/{name}" if folder else name)


def _lake_files(storage: Storage) -> Iterator[str]:
    return (path for path in walk_files(storage) if not _skipped(path))


def _skipped(path: str) -> bool:
    name = path.rsplit("/", 1)[-1]
    return path.split("/", 1)[0] == LOCKS_FOLDER or (name.startswith(".") and name.endswith(".tmp"))
