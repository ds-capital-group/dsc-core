"""Provider-neutral storage namespace protected from generic whole-lake migration."""

from __future__ import annotations

from contextlib import AbstractContextManager
from typing import Any

import pyarrow as pa

from dsc_datalake.storage.storage import Storage

KALSHI_RESTRICTED_PREFIX = "_restricted_kalshi"


def is_kalshi_restricted(path: str) -> bool:
    return KALSHI_RESTRICTED_PREFIX in path.replace("\\", "/").split("/")


class KalshiScopedStorage(Storage):
    """Keep data, raw receipts and pins in one subtree; prefix logical lock names."""

    prefix = KALSHI_RESTRICTED_PREFIX

    def __init__(self, backend: Storage):
        self._backend = backend

    def __repr__(self) -> str:
        # Do not expose account, endpoint, credentials or location.
        return f"KalshiScopedStorage({type(self._backend).__name__})"

    def _path(self, path: str) -> str:
        if path and ("\\" in path or any(part in ("", ".", "..") for part in path.split("/"))):
            raise ValueError("Kalshi storage paths must remain within their dataset namespace")
        return f"{self.prefix}/{path}" if path else self.prefix

    def read_bytes(self, path: str) -> bytes:
        return self._backend.read_bytes(self._path(path))

    def write_bytes(self, path: str, data: bytes) -> None:
        self._backend.write_bytes(self._path(path), data)

    def read_table(self, path: str) -> pa.Table:
        return self._backend.read_table(self._path(path))

    def write_table(self, path: str, table: pa.Table) -> None:
        self._backend.write_table(self._path(path), table)

    def read_json(self, path: str) -> dict[str, Any] | None:
        return self._backend.read_json(self._path(path))

    def write_json(self, path: str, data: dict[str, Any]) -> None:
        self._backend.write_json(self._path(path), data)

    def list_files(self, folder: str) -> list[str]:
        return self._backend.list_files(self._path(folder))

    def list_folders(self, folder: str) -> list[str]:
        return self._backend.list_folders(self._path(folder))

    def delete_file(self, path: str) -> None:
        self._backend.delete_file(self._path(path))

    def delete_folder(self, folder: str) -> None:
        self._backend.delete_folder(self._path(folder))

    def lock(self, name: str) -> AbstractContextManager[Any]:
        return self._backend.lock(self._path(name))
