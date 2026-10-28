"""Live check against the real Azure container in `.env` (or the environment): `pytest -m live`.

Everything is written under `<prefix>/_dsc_test/<random>/` and deleted afterwards, so it never
touches the lake itself. Skipped when no Azure settings are configured.
"""

import time
import uuid
from dataclasses import asdict, replace

import pytest
from fake_source import ALL_TEST_DATASETS, FakeSource
from storage_backends import REAL_STORAGE_SETTINGS, hold_lock_in_child

from dsc_datalake import DataLake, Settings
from dsc_datalake.storage.azure_blob_storage import AzureBlobStorage

pytestmark = pytest.mark.live


@pytest.fixture
def storage(monkeypatch):
    for name, value in REAL_STORAGE_SETTINGS["environment"].items():
        monkeypatch.setenv(name, value)
    settings = Settings.from_environment(REAL_STORAGE_SETTINGS["env_files"])
    if settings.azure is None:
        pytest.skip("No DSC_DATALAKE_AZURE_* settings in .env or the environment")
    prefix = "/".join(p for p in (settings.azure.prefix, "_dsc_test", uuid.uuid4().hex[:12]) if p)
    azure = replace(settings.azure, prefix=prefix)
    storage = AzureBlobStorage.from_settings(azure)
    yield storage, azure
    storage.delete_folder("")
    parent = prefix.rsplit("/", 1)[0]
    try:  # an empty folder marker with a hierarchical namespace; refused while others use it
        storage.container.delete_blob(parent)
    except Exception:
        pass


def test_a_lake_on_the_real_container_round_trips(storage, clock):
    storage, azure = storage
    source = FakeSource()
    lake = DataLake(storage=storage, clock=clock, add_built_in_datasets=False)
    for dataset in ALL_TEST_DATASETS:
        lake.add_dataset(dataset, source)
    started = time.monotonic()
    first = lake.get("daily_values", keys="apple", start="2025-01-01", end="2025-01-31")
    filled = time.monotonic() - started
    started = time.monotonic()
    again = lake.get("daily_values", keys="apple", start="2025-01-01", end="2025-01-31")
    cached = time.monotonic() - started
    assert again.equals(first) and len(source.calls) == 1
    print(f"\n{storage!r}: first fill {filled:.2f}s, cached read {cached:.2f}s")


def test_the_real_container_locks_across_processes(storage):
    storage, azure = storage
    spec = {"kind": "azure-settings", "settings": asdict(azure)}
    child = hold_lock_in_child(spec, name="source/KEY", hold=2)
    started = time.monotonic()
    with storage.lock("source/KEY"):
        waited = time.monotonic() - started
    child.wait(timeout=60)
    assert waited > 0.5
