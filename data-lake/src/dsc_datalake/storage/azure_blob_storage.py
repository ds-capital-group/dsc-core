"""AzureBlobStorage: keeps the lake's files in an Azure Blob Storage container.

Needs the `azure` extra (`uv sync --extra azure`). Each lake file is one blob named
`<prefix>/<path>`. A blob upload is all-or-nothing, so readers see either the old file or the new
one, as with LocalStorage's write-then-rename. Locks are blob leases on `_locks/<name>.lock`,
renewed in the background while held, so a crashed holder's lock frees itself within a minute.

Azure errors are raised as the errors LocalStorage raises, because the cache relies on them:
a missing blob is FileNotFoundError, anything else is AzureStorageError (an OSError).
"""

from __future__ import annotations

import io
import json
import logging
import random
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from urllib.parse import urlsplit

import pyarrow as pa
import pyarrow.parquet as pq
from azure.core.credentials import AzureNamedKeyCredential, AzureSasCredential
from azure.core.exceptions import (
    AzureError,
    ClientAuthenticationError,
    HttpResponseError,
    ResourceExistsError,
    ResourceNotFoundError,
)
from azure.storage.blob import BlobPrefix, ContainerClient, ExponentialRetry
from filelock import Timeout

from dsc_datalake.settings import AzureSettings, StorageConfigError
from dsc_datalake.storage.local_storage import LOCKS_FOLDER
from dsc_datalake.storage.storage import Storage

logger = logging.getLogger("dsc_datalake")
# The SDK logs every HTTP request at INFO, which buries the lake's own INFO events. Callers who
# set this logger's level themselves keep their choice.
_http_logger = logging.getLogger("azure.core.pipeline.policies.http_logging_policy")
if _http_logger.level == logging.NOTSET:
    _http_logger.setLevel(logging.WARNING)

LEASE_SECONDS = 60  # Azure allows 15 to 60 seconds, or infinite; infinite never frees on a crash
_RETRY = dict(initial_backoff=1, increment_base=2, retry_total=4)


class AzureStorageError(OSError):
    """Azure Blob Storage refused or failed a request (other than "not found")."""


class AzurePermissionError(AzureStorageError, PermissionError):
    """The credential is valid but isn't allowed to do this, e.g. a write with a read-only SAS."""


class LockLostError(AzureStorageError):
    """A held lock's lease couldn't be renewed, so another process may have taken the lock."""


class AzureBlobStorage(Storage):
    """Stores files as blobs in one container, optionally under a folder prefix."""

    def __init__(
        self,
        container: ContainerClient,
        *,
        prefix: str = "",
        lock_timeout_seconds: float = 600.0,
        lease_seconds: int = LEASE_SECONDS,
        lock_poll_seconds: float = 0.5,
    ):
        if not 15 <= lease_seconds <= 60:
            raise ValueError("lease_seconds must be between 15 and 60")
        self.container = container
        self.prefix = prefix.strip("/")
        self.lock_timeout_seconds = lock_timeout_seconds
        self.lease_seconds = lease_seconds
        self.lock_poll_seconds = lock_poll_seconds

    @classmethod
    def from_settings(
        cls, azure: AzureSettings, *, lock_timeout_seconds: float = 600.0
    ) -> AzureBlobStorage:
        """Connect with the given settings and check the container can be listed.

        Raises StorageConfigError when the account can't be reached, refuses the credentials or
        has no such container. A missing container is never created: a typo would otherwise
        start a second, empty lake.
        """
        options = dict(retry_policy=ExponentialRetry(**_RETRY), connection_timeout=20)
        if azure.connection_string:
            try:
                container = ContainerClient.from_connection_string(
                    azure.connection_string, azure.container, **options
                )
            except ValueError as error:  # the SDK's message never names the setting
                raise StorageConfigError(
                    "DSC_DATALAKE_AZURE_CONNECTION_STRING isn't a valid connection string: it "
                    "needs AccountName and AccountKey (or a SAS) plus an endpoint, as copied from "
                    "the storage account's Access keys page"
                ) from error
        else:
            if azure.account_key:
                credential = AzureNamedKeyCredential(
                    _account_name(azure.account_url), azure.account_key
                )
            else:
                credential = AzureSasCredential(azure.sas_token.lstrip("?"))
            try:
                container = ContainerClient(
                    azure.account_url, azure.container, credential=credential, **options
                )
            except ValueError as error:
                raise StorageConfigError(
                    f"DSC_DATALAKE_AZURE_ACCOUNT_URL={azure.account_url!r} isn't a valid "
                    "account URL (https://<account>.blob.core.windows.net)"
                ) from error
        storage = cls(container, prefix=azure.prefix, lock_timeout_seconds=lock_timeout_seconds)
        storage.check()
        return storage

    def __repr__(self) -> str:
        where = f"{self.container.account_name}/{self.container.container_name}"
        return f"AzureBlobStorage({where + ('/' + self.prefix if self.prefix else '')!r})"

    def check(self) -> None:
        """List one blob, so wrong settings fail here rather than half-way through a fetch."""
        try:
            next(iter(self.container.list_blobs(name_starts_with=self._folder(""))), None)
        except ResourceNotFoundError as error:
            raise StorageConfigError(
                f"The Azure container {self.container.container_name!r} doesn't exist in "
                f"account {self.container.account_name!r}; create it first"
            ) from error
        except ClientAuthenticationError as error:
            raise StorageConfigError(
                f"Azure refused the credentials for {self!r}: check the key or SAS token "
                "(and that the SAS hasn't expired)"
            ) from error
        except HttpResponseError as error:
            if error.status_code is None:  # the connection broke before Azure answered
                raise AzureStorageError(f"Couldn't reach Azure for {self!r}: {error}") from error
            code = getattr(error, "error_code", None)
            raise StorageConfigError(
                f"Azure refused to list {self!r} ({error.status_code} {code}); "
                "the credentials need at least read and list permissions (plus add, create, "
                "write and delete to fill the lake)"
            ) from error
        except AzureError as error:
            raise StorageConfigError(f"Couldn't reach Azure for {self!r}: {error}") from error
        except ValueError as error:  # e.g. an account key that isn't base64, found when signing
            raise StorageConfigError(
                f"The Azure credentials for {self!r} are malformed: {error}"
            ) from error

    def read_bytes(self, path: str) -> bytes:
        with _azure_errors(path):
            return self.container.download_blob(self._blob(path)).readall()

    def write_bytes(self, path: str, data: bytes) -> None:
        with _azure_errors(path):
            self.container.upload_blob(self._blob(path), data, overwrite=True)

    def read_table(self, path: str) -> pa.Table:
        return pq.read_table(pa.BufferReader(self.read_bytes(path)))

    def write_table(self, path: str, table: pa.Table) -> None:
        buffer = io.BytesIO()
        pq.write_table(table, buffer)
        self.write_bytes(path, buffer.getvalue())

    def read_json(self, path: str) -> dict[str, Any] | None:
        try:
            data = self.read_bytes(path)
        except FileNotFoundError:
            return None
        return json.loads(data.decode("utf-8"))

    def write_json(self, path: str, data: dict[str, Any]) -> None:
        text = json.dumps(data, indent=2, sort_keys=True)
        self.write_bytes(path, text.encode("utf-8"))

    def list_files(self, folder: str) -> list[str]:
        return sorted(name for name, is_folder in self._children(folder) if not is_folder)

    def list_folders(self, folder: str) -> list[str]:
        return sorted(name for name, is_folder in self._children(folder) if is_folder)

    def walk_files(self, folder: str = "") -> Iterator[str]:
        start = self._folder(folder)
        skip = len(f"{self.prefix}/") if self.prefix else 0
        with _azure_errors(folder):
            for blob in self.container.list_blobs(name_starts_with=start, include=["metadata"]):
                if not _marks_folder(blob.metadata):
                    yield blob.name[skip:]

    def delete_file(self, path: str) -> None:
        try:
            with _azure_errors(path):
                self.container.delete_blob(self._blob(path))
        except FileNotFoundError:
            pass

    def delete_folder(self, folder: str) -> None:
        start = self._folder(folder)
        with _azure_errors(folder):
            names = [blob.name for blob in self.container.list_blobs(name_starts_with=start)]
            if start and self._is_folder_marker(start.rstrip("/")):
                names.append(start.rstrip("/"))
        # Deepest first: with a hierarchical namespace a folder can't go before its contents.
        for name in sorted(names, key=lambda name: (name.count("/"), name), reverse=True):
            try:
                with _azure_errors(name):
                    self.container.delete_blob(name)
            except FileNotFoundError:
                pass

    def lock(self, name: str) -> _LeaseLock:
        """A lease on `_locks/<name>.lock`, shared by every process using this container."""
        return _LeaseLock(self, self._blob(f"{LOCKS_FOLDER}/{name}.lock"))

    def _children(self, folder: str) -> Iterator[tuple[str, bool]]:
        start = self._folder(folder)
        seen = set()
        with _azure_errors(folder):
            items = self.container.walk_blobs(
                name_starts_with=start, delimiter="/", include=["metadata"]
            )
            for item in items:
                name = item.name[len(start) :].rstrip("/")
                is_folder = isinstance(item, BlobPrefix) or _marks_folder(item.metadata)
                if (name, is_folder) not in seen:
                    seen.add((name, is_folder))
                    yield name, is_folder

    def _is_folder_marker(self, name: str) -> bool:
        try:
            return _marks_folder(
                self.container.get_blob_client(name).get_blob_properties().metadata
            )
        except ResourceNotFoundError:
            return False

    def _blob(self, path: str) -> str:
        parts = _parts(path)
        if not parts:
            raise ValueError(f"Path {path!r} doesn't name a file")
        return "/".join([self.prefix, *parts] if self.prefix else parts)

    def _folder(self, folder: str) -> str:
        """The blob-name prefix of everything inside `folder`, ending in "/" (or empty)."""
        parts = ([self.prefix] if self.prefix else []) + _parts(folder)
        return "/".join(parts) + "/" if parts else ""


class _LeaseLock:
    """Holds a blob lease while inside `with`, renewing it in a background thread."""

    def __init__(self, storage: AzureBlobStorage, blob_name: str):
        self.storage = storage
        self.blob = storage.container.get_blob_client(blob_name)
        self.lease = None
        self._stop = threading.Event()
        self._renewer: threading.Thread | None = None
        self._lost: str | None = None

    def __enter__(self) -> _LeaseLock:
        deadline = time.monotonic() + self.storage.lock_timeout_seconds
        while True:
            try:
                self.lease = self.blob.acquire_lease(lease_duration=self.storage.lease_seconds)
                break
            except ResourceNotFoundError:
                self._create_lock_blob()
                continue
            except HttpResponseError as error:
                if error.status_code != 409:
                    raise _storage_error(f"Couldn't lock {self.blob.blob_name}", error) from error
            except AzureError as error:
                raise AzureStorageError(f"Couldn't lock {self.blob.blob_name}: {error}") from error
            if time.monotonic() >= deadline:
                raise Timeout(f"azure:{self.blob.blob_name}")
            time.sleep(self.storage.lock_poll_seconds * random.uniform(0.5, 1.5))
        self._renewer = threading.Thread(target=self._renew, daemon=True, name="lake-lease")
        self._renewer.start()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self._stop.set()
        if self._renewer is not None:
            self._renewer.join()
        try:
            self.lease.release()
        except AzureError:
            pass  # the lease expires by itself within lease_seconds
        if self._lost and exc_type is None:
            raise LockLostError(self._lost)

    def _create_lock_blob(self) -> None:
        try:
            self.blob.upload_blob(b"", overwrite=False)
        except ResourceExistsError:
            pass
        except HttpResponseError as error:
            if (
                error.status_code in (409, 412)
                and getattr(error, "error_code", None) == "LeaseIdMissing"
            ):
                # A concurrent worker created and leased the blob after our acquire got
                # a 404. It exists; retry acquisition and wait for that holder normally.
                return
            raise _storage_error(f"Couldn't create {self.blob.blob_name}", error) from error
        except AzureError as error:
            raise AzureStorageError(f"Couldn't create {self.blob.blob_name}: {error}") from error

    def _renew(self) -> None:
        every = self.storage.lease_seconds / 3
        renewed = time.monotonic()
        while not self._stop.wait(every):
            try:
                self.lease.renew()
                renewed = time.monotonic()
            except AzureError as error:
                gone = isinstance(error, HttpResponseError) and error.status_code in (404, 409, 412)
                if not gone and time.monotonic() - renewed < self.storage.lease_seconds - every:
                    continue  # a passing network error; the lease is still ours, try again
                self._lost = (
                    f"Lost the lock {self.blob.blob_name}: its lease couldn't be renewed "
                    f"({error}), so another process may have written at the same time"
                )
                logger.error(
                    "storage_lock_lost: %s",
                    self._lost,
                    extra={"event": "storage_lock_lost", "lock": self.blob.blob_name},
                )
                return


@contextmanager
def _azure_errors(path: str) -> Iterator[None]:
    try:
        yield
    except ResourceNotFoundError as error:
        raise FileNotFoundError(f"No such file in Azure storage: {path}") from error
    except AzureError as error:
        raise _storage_error(f"Azure storage failed for {path}", error) from error


_NOT_PERMITTED = frozenset({"AuthorizationPermissionMismatch", "InsufficientAccountPermissions"})
"""403 codes that mean "this credential may not do that". Other 403s (an expired SAS, a wrong
signature, a firewall) are ordinary failures and must not look like read-only access."""


def _storage_error(what: str, error: AzureError) -> AzureStorageError:
    refused = getattr(error, "status_code", None) == 403
    code = getattr(error, "error_code", None)
    kind = (
        AzurePermissionError
        if refused and str(getattr(code, "value", code)) in _NOT_PERMITTED
        else AzureStorageError
    )
    return kind(f"{what}: {error}")


def _marks_folder(metadata) -> bool:
    """With a hierarchical namespace (Data Lake Storage Gen2), a folder is itself a blob,
    marked by this metadata. It stays after its files are deleted, like an empty folder on disk."""
    return (metadata or {}).get("hdi_isfolder") == "true"


def _parts(path: str) -> list[str]:
    parts = [part for part in path.replace("\\", "/").split("/") if part not in ("", ".")]
    if ".." in parts or path.startswith(("/", "\\")):
        raise ValueError(f"Path {path!r} points outside the storage folder")
    return parts


def _account_name(account_url: str) -> str:
    """The account in https://<account>.blob.core.windows.net, or in an emulator's
    http://127.0.0.1:10000/<account> URL."""
    url = urlsplit(account_url)
    host = url.hostname or ""
    if host in ("localhost", "127.0.0.1") or host.replace(".", "").isdigit():
        return url.path.strip("/").split("/")[0]
    return host.split(".")[0]
