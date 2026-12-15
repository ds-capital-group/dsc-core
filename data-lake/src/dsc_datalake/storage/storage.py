"""Storage: what every place that holds the lake's files must be able to do.

The lake only talks to storage through this interface. LocalStorage and AzureBlobStorage
implement it; another backend (S3, say) is one new class with atomic JSON, binary and table
writes plus shared locks, checked by tests/test_storage_contract.py. Missing files raise
FileNotFoundError and other failures OSError, because the cache relies on both.

Paths are relative to the storage's root and always use "/" between parts, for example
"stock_daily_prices/yahoo_finance/NSE%3ARELIANCE/_cache_entry.json".
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Iterator
from contextlib import AbstractContextManager
from typing import Any

import pyarrow as pa

RUN_INPUTS = "_run_inputs"
"""Folder of the revisions production runs used, kept after normal retention expires them."""


class Storage(ABC):
    """A place that stores the lake's files."""

    @abstractmethod
    def read_bytes(self, path: str) -> bytes:
        """Read an immutable payload or data file for hash verification."""

    @abstractmethod
    def write_bytes(self, path: str, data: bytes) -> None:
        """Write raw bytes atomically."""

    @abstractmethod
    def read_table(self, path: str) -> pa.Table:
        """Read a Parquet file."""

    @abstractmethod
    def write_table(self, path: str, table: pa.Table) -> None:
        """Write a Parquet file. Readers must never see a half-written file."""

    @abstractmethod
    def read_json(self, path: str) -> dict[str, Any] | None:
        """Read a JSON file, or return None if it doesn't exist."""

    @abstractmethod
    def write_json(self, path: str, data: dict[str, Any]) -> None:
        """Write a JSON file, replacing any old one in a single step."""

    @abstractmethod
    def list_files(self, folder: str) -> list[str]:
        """Names of the files directly inside `folder` (empty if the folder doesn't exist)."""

    @abstractmethod
    def list_folders(self, folder: str) -> list[str]:
        """Names of the folders directly inside `folder` (empty if the folder doesn't exist)."""

    def walk_files(self, folder: str = "") -> Iterator[str]:
        """Every file path under `folder`, at any depth. Object stores can list this in one go,
        so AzureBlobStorage replaces this folder-by-folder walk."""
        for name in self.list_files(folder):
            yield f"{folder}/{name}" if folder else name
        for name in self.list_folders(folder):
            yield from self.walk_files(f"{folder}/{name}" if folder else name)

    @abstractmethod
    def delete_file(self, path: str) -> None:
        """Delete a file. Does nothing if it doesn't exist."""

    @abstractmethod
    def delete_folder(self, folder: str) -> None:
        """Delete a folder and everything in it. Does nothing if it doesn't exist."""

    @abstractmethod
    def lock(self, name: str) -> AbstractContextManager[Any]:
        """A lock shared by every process using this storage. Use it as `with storage.lock(name):`."""
