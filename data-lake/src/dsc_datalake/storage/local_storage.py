"""LocalStorage: keeps the lake's files in a folder on this computer."""

from __future__ import annotations

import json
import os
import shutil
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import IO, Any

import pyarrow as pa
import pyarrow.parquet as pq
from filelock import FileLock

from dsc_datalake.storage.storage import Storage

LOCKS_FOLDER = "_locks"


class LocalStorage(Storage):
    """Stores files under a root folder, e.g. ~/lake-data."""

    def __init__(self, root: str | Path, *, lock_timeout_seconds: float = 600.0):
        self.root = Path(root).expanduser().resolve()
        self.lock_timeout_seconds = lock_timeout_seconds

    def __repr__(self) -> str:
        return f"LocalStorage({str(self.root)!r})"

    def read_bytes(self, path: str) -> bytes:
        return self._full_path(path).read_bytes()

    def write_bytes(self, path: str, data: bytes) -> None:
        self._write_safely(path, lambda file: file.write(data))

    def read_table(self, path: str) -> pa.Table:
        with self._full_path(path).open("rb") as file:
            return pq.read_table(file)

    def write_table(self, path: str, table: pa.Table) -> None:
        self._write_safely(path, lambda file: pq.write_table(table, file))

    def read_json(self, path: str) -> dict[str, Any] | None:
        full_path = self._full_path(path)
        if not full_path.exists():
            return None
        return json.loads(full_path.read_text(encoding="utf-8"))

    def write_json(self, path: str, data: dict[str, Any]) -> None:
        text = json.dumps(data, indent=2, sort_keys=True)
        self._write_safely(path, lambda file: file.write(text.encode("utf-8")))

    def list_files(self, folder: str) -> list[str]:
        full_path = self._full_path(folder)
        if not full_path.is_dir():
            return []
        return sorted(item.name for item in full_path.iterdir() if item.is_file())

    def list_folders(self, folder: str) -> list[str]:
        full_path = self._full_path(folder)
        if not full_path.is_dir():
            return []
        return sorted(item.name for item in full_path.iterdir() if item.is_dir())

    def delete_file(self, path: str) -> None:
        self._full_path(path).unlink(missing_ok=True)

    def delete_folder(self, folder: str) -> None:
        full_path = self._full_path(folder)
        if full_path.is_dir():
            shutil.rmtree(full_path)

    def lock(self, name: str) -> FileLock:
        """A lock file under `_locks/`. It works across processes, and across threads in one process."""
        lock_path = self._full_path(f"{LOCKS_FOLDER}/{name}.lock")
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        return FileLock(lock_path, timeout=self.lock_timeout_seconds)

    def _full_path(self, path: str) -> Path:
        full_path = (self.root / path).resolve()
        # Windows resolve() can add its extended namespace after an ancestor is created
        # by another worker. Compare resolved paths in the same namespace, while keeping
        # symlink/junction resolution (a lexical prefix check would allow an escape).
        checked_path, checked_root = full_path, self.root
        if os.name == "nt":
            checked_path = _without_windows_namespace(full_path)
            checked_root = _without_windows_namespace(self.root)
        if not checked_path.is_relative_to(checked_root):
            raise ValueError(f"Path {path!r} points outside the storage folder")
        if os.name == "nt":
            # Revisions and atomic temporary files can exceed legacy MAX_PATH.
            # Add the namespace only after resolving and checking containment.
            backslash = chr(92)
            prefix = backslash * 2 + "?" + backslash
            native = str(full_path)
            if native.startswith(prefix):
                return full_path
            if native.startswith(backslash * 2):
                return Path(prefix + "UNC" + backslash + native[2:])
            return Path(prefix + native)
        return full_path

    def _write_safely(self, path: str, write: Callable[[IO[bytes]], Any]) -> None:
        """Write to a temporary file first, then move it into place in one step.

        If the program crashes part-way, a stray temporary file may be left behind, but the real
        file is never half-written: it is either the old version or the new one.
        """
        target = self._full_path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
        try:
            with open(temporary, "wb") as file:
                write(file)
                file.flush()
                os.fsync(file.fileno())
            _replace_file(temporary, target)
        finally:
            temporary.unlink(missing_ok=True)


def _without_windows_namespace(path: Path) -> Path:
    native = str(path)
    if native.startswith("\\\\?\\UNC\\"):
        return Path("\\\\" + native[8:])
    if native.startswith("\\\\?\\"):
        return Path(native[4:])
    return path


def _replace_file(source: Path, target: Path, attempts: int = 5) -> None:
    """Move `source` over `target` in one step.

    On Windows this fails for a moment if another program (an antivirus scanner, say) has the
    target open, so it tries a few times before giving up.
    """
    for attempt in range(1, attempts + 1):
        try:
            os.replace(source, target)
            return
        except PermissionError:
            if attempt == attempts:
                raise
            time.sleep(0.1 * attempt)
