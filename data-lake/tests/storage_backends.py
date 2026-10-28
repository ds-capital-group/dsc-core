"""Storage backends for tests: LocalStorage in a temporary folder, or AzureBlobStorage on Azurite.

Azure tests run only when DSC_DATALAKE_TEST_AZURITE is set: to `1` for Azurite's default local
address, or to an Azurite connection string. Start Azurite with
`npx azurite-blob --inMemoryPersistence --skipApiVersionCheck` (or the Docker image).
Each test gets its own container, deleted afterwards.
"""

import json
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest

AZURITE_VARIABLE = "DSC_DATALAKE_TEST_AZURITE"
# The developer's real Azure variables and `.env` files, saved by conftest.pytest_configure
# before it hides them; only test_azure_live.py may use them.
REAL_STORAGE_SETTINGS: dict = {"environment": {}, "env_files": []}
# Azurite's published development account; it is not a secret.
AZURITE = (
    "DefaultEndpointsProtocol=http;AccountName=devstoreaccount1;"
    "AccountKey=Eby8vdM02xNOcqFlqUwJPLlmEtlCDXJ1OUzFT50uSRZ6IFsuFq2UVErCz4I6tq/K1SZFPTOtr/KBHBeksoGMGw==;"
    "BlobEndpoint=http://127.0.0.1:10000/devstoreaccount1;"
)
AZURITE_KEY = AZURITE.split("AccountKey=")[1].split(";")[0]
AZURITE_URL = "http://127.0.0.1:10000/devstoreaccount1"


def azurite_connection_string() -> str:
    value = os.environ.get(AZURITE_VARIABLE)
    if not value:
        pytest.skip(f"Azurite not configured: set {AZURITE_VARIABLE}=1 with Azurite running")
    return AZURITE if value == "1" else value


def account_of(connection_string: str) -> tuple[str, str, str]:
    """(account name, blob account URL, account key) of a connection string, Azurite's or real."""
    parts = dict(
        part.split("=", 1) for part in connection_string.strip(";").split(";") if "=" in part
    )
    name, key = parts["AccountName"], parts["AccountKey"]
    url = parts.get("BlobEndpoint") or (
        f"{parts.get('DefaultEndpointsProtocol', 'https')}://{name}.blob."
        f"{parts.get('EndpointSuffix', 'core.windows.net')}"
    )
    return name, url.rstrip("/"), key


def new_container(connection_string: str):
    """A fresh, uniquely named container (a ContainerClient). The caller deletes it."""
    from azure.storage.blob import BlobServiceClient

    service = BlobServiceClient.from_connection_string(connection_string)
    return service.create_container(f"t{uuid.uuid4().hex[:24]}")


def azure_storage(connection_string: str, container_name: str, **options):
    from azure.storage.blob import ContainerClient

    from dsc_datalake.storage.azure_blob_storage import AzureBlobStorage

    client = ContainerClient.from_connection_string(connection_string, container_name)
    return AzureBlobStorage(client, **options)


# A child process that takes a lock, says so, holds it, then releases it, or dies holding it.
_CHILD = """
import json, os, sys, time
sys.path.insert(0, {tests!r})
from storage_backends import storage_from_spec
spec = json.loads(os.environ["DSC_TEST_LOCK_SPEC"])
storage = storage_from_spec(spec)
lock = storage.lock(spec["lock"])
lock.__enter__()
print("locked", flush=True)
time.sleep(spec["hold"])
if spec["crash"]:
    os._exit(1)
lock.__exit__(None, None, None)
"""


def storage_from_spec(spec: dict):
    if spec["kind"] == "local":
        from dsc_datalake.storage.local_storage import LocalStorage

        return LocalStorage(spec["root"])
    if spec["kind"] == "azure-settings":
        from dsc_datalake import AzureSettings
        from dsc_datalake.storage.azure_blob_storage import AzureBlobStorage

        return AzureBlobStorage.from_settings(AzureSettings(**spec["settings"]))
    return azure_storage(spec["connection_string"], spec["container"], **spec.get("options", {}))


def hold_lock_in_child(spec: dict, *, name: str, hold: float, crash: bool = False):
    """Start a process holding lock `name` for `hold` seconds; return once it has the lock."""
    tests = str(Path(__file__).parent)
    child_spec = {**spec, "lock": name, "hold": hold, "crash": crash}
    process = subprocess.Popen(
        [sys.executable, "-c", _CHILD.format(tests=tests)],
        stdout=subprocess.PIPE,
        text=True,
        env={**os.environ, "DSC_TEST_LOCK_SPEC": json.dumps(child_spec)},  # not argv: secrets
    )
    started = time.monotonic()
    line = process.stdout.readline()
    assert line.strip() == "locked", f"child failed to lock (after {time.monotonic() - started}s)"
    return process
