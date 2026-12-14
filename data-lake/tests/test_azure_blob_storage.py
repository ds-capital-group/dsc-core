"""AzureBlobStorage on Azurite: settings and checks, leases, prefixes, and whole lakes on Blob.

Skipped unless DSC_DATALAKE_TEST_AZURITE is set (see storage_backends.py).
"""

import logging
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import pandas as pd
import pytest
from fake_source import ALL_TEST_DATASETS, FakeSource
from storage_backends import (
    AZURITE,
    AZURITE_KEY,
    account_of,
    azure_storage,
    azurite_connection_string,
    hold_lock_in_child,
    new_container,
)

from dsc_datalake import AzureSettings, DataLake, Settings, StorageConfigError, copy_storage
from dsc_datalake.storage import azure_blob_storage
from dsc_datalake.storage.azure_blob_storage import AzureBlobStorage, LockLostError, _account_name
from dsc_datalake.storage.local_storage import LocalStorage


def test_account_names_come_from_the_url():
    assert _account_name("https://dsclake.blob.core.windows.net") == "dsclake"
    assert _account_name("https://dsclake.blob.core.windows.net/") == "dsclake"
    assert _account_name("http://127.0.0.1:10000/devstoreaccount1") == "devstoreaccount1"


@pytest.fixture
def connection_string():
    return azurite_connection_string()


@pytest.fixture
def container(connection_string):
    container = new_container(connection_string)
    yield container
    container.delete_container()


@pytest.fixture
def storage(connection_string, container):
    return azure_storage(connection_string, container.container_name)


def settings_for(container, **values) -> Settings:
    return Settings(azure=AzureSettings(container=container.container_name, **values))


# ----- Settings, sign-in and checks -----


def test_every_way_of_signing_in_works(connection_string, container):
    from azure.storage.blob import ContainerSasPermissions, generate_container_sas

    name, url, key = account_of(connection_string)
    sas = generate_container_sas(
        name,
        container.container_name,
        account_key=key,
        permission=ContainerSasPermissions(
            read=True, add=True, create=True, write=True, delete=True, list=True
        ),
        expiry=datetime.now(UTC) + timedelta(hours=1),
    )
    lowercase_names = ";".join(
        f"{n.lower()}={v}" for n, v in (p.split("=", 1) for p in connection_string.split(";") if p)
    )
    for values in (
        {"connection_string": connection_string},
        {"connection_string": lowercase_names},
        {"account_url": url, "account_key": key},
        {"account_url": url, "sas_token": "?" + sas},
    ):
        storage = AzureBlobStorage.from_settings(settings_for(container, **values).azure)
        storage.write_json("probe/_entry.json", {"ok": True})
        assert storage.read_json("probe/_entry.json") == {"ok": True}
        with storage.lock("probe"):
            pass


def test_the_development_storage_shortcut_reaches_azurite(connection_string, container):
    if connection_string != AZURITE:
        pytest.skip("UseDevelopmentStorage=true means Azurite on its default address")
    azure = AzureSettings(
        container=container.container_name, connection_string="UseDevelopmentStorage=true"
    )
    storage = AzureBlobStorage.from_settings(azure)
    storage.write_json("probe/_entry.json", {"ok": True})
    assert storage.read_json("probe/_entry.json") == {"ok": True}


def test_a_missing_container_is_an_error_and_is_never_created(connection_string, container):
    from azure.storage.blob import BlobServiceClient

    missing = AzureSettings(container="no-such-lake", connection_string=connection_string)
    with pytest.raises(StorageConfigError, match="doesn't exist"):
        AzureBlobStorage.from_settings(missing)
    service = BlobServiceClient.from_connection_string(connection_string)
    assert not service.get_container_client("no-such-lake").exists()


def test_a_wrong_key_is_an_error(connection_string, container):
    _, url, key = account_of(connection_string)
    wrong = "A" * (len(key) - 2) + "=="
    settings = settings_for(container, account_url=url, account_key=wrong)
    with pytest.raises(StorageConfigError, match="credentials|refused"):
        AzureBlobStorage.from_settings(settings.azure)


def test_copy_refuses_a_target_that_already_holds_a_lake(tmp_path, storage, clock):
    local = LocalStorage(tmp_path / "old")
    old = apples(lake_on(local, FakeSource(), clock))
    newer_source = FakeSource()
    newer_source.multiplier = 3
    clock.advance(hours=1)
    newer = apples(lake_on(storage, newer_source, clock))
    with pytest.raises(FileExistsError, match="already holds lake files"):
        copy_storage(local, storage)
    kept = apples(lake_on(storage, FakeSource(), clock), cache="offline")
    assert kept["value"].tolist() == newer["value"].tolist() != old["value"].tolist()
    copy_storage(local, storage, overwrite=True)
    replaced = apples(lake_on(storage, FakeSource(), clock), cache="offline")
    assert replaced["value"].tolist() == old["value"].tolist()


def test_an_unreachable_account_is_an_error_and_nothing_goes_to_disk(monkeypatch, tmp_path):
    monkeypatch.setattr(azure_blob_storage, "_RETRY", dict(retry_total=0))
    settings = Settings(
        root=tmp_path / "lake",
        azure=AzureSettings(
            container="lake", account_url="http://127.0.0.1:9/acct", account_key=AZURITE_KEY
        ),
    )
    with pytest.raises(StorageConfigError, match="Couldn't reach"):
        DataLake(settings=settings, add_built_in_datasets=False)
    assert not (tmp_path / "lake").exists()


def test_repr_names_the_container_but_never_the_secret(storage, connection_string):
    assert storage.container.container_name in repr(storage)
    assert AZURITE_KEY not in repr(storage)
    settings = AzureSettings(container="lake", connection_string=connection_string)
    assert AZURITE_KEY not in repr(Settings(azure=settings))


def test_prefixes_keep_lakes_in_one_container_apart(connection_string, container):
    first = azure_storage(connection_string, container.container_name, prefix="team/one")
    second = azure_storage(connection_string, container.container_name, prefix="team/two")
    first.write_json("dataset/_entry.json", {"lake": 1})
    second.write_json("dataset/_entry.json", {"lake": 2})
    assert first.read_json("dataset/_entry.json") == {"lake": 1}
    assert second.list_folders("") == ["dataset"]
    first.delete_folder("")
    assert second.read_json("dataset/_entry.json") == {"lake": 2}
    blobs = container.list_blobs(include=["metadata"])
    files = [b.name for b in blobs if (b.metadata or {}).get("hdi_isfolder") != "true"]
    assert files == ["team/two/dataset/_entry.json"]


# ----- Leases -----


def test_lock_creation_race_with_an_active_holder_keeps_the_lease(storage):
    # Another worker can acquire a just-created blob after our acquire got a 404,
    # but before our create. Azure then reports LeaseIdMissing, not BlobAlreadyExists.
    with storage.lock("source/KEY") as holder:
        contender = storage.lock("source/KEY")
        contender._create_lock_blob()
        holder.lease.renew()  # Creation never overwrites or breaks the existing lease.


@pytest.mark.parametrize(
    "status, code",
    [(403, "AuthorizationPermissionMismatch"), (412, "ConditionNotMet"), (403, "LeaseIdMissing")],
)
def test_lock_creation_does_not_swallow_other_service_errors(storage, monkeypatch, status, code):
    from azure.core.exceptions import HttpResponseError

    from dsc_datalake.storage.azure_blob_storage import AzureStorageError

    contender = storage.lock("source/KEY")
    error = HttpResponseError(message="refused")
    error.status_code, error.error_code = status, code

    def refused(*args, **kwargs):
        raise error

    monkeypatch.setattr(contender.blob, "upload_blob", refused)
    with pytest.raises(AzureStorageError, match="Couldn't create"):
        contender._create_lock_blob()


def test_a_crashed_holder_frees_the_lock_when_its_lease_expires(connection_string, container):
    spec = {
        "kind": "azure",
        "connection_string": connection_string,
        "container": container.container_name,
        "options": {"lease_seconds": 15},
    }
    child = hold_lock_in_child(spec, name="source/KEY", hold=0, crash=True)
    child.wait(timeout=30)
    started = time.monotonic()
    storage = azure_storage(connection_string, container.container_name, lock_timeout_seconds=40)
    with storage.lock("source/KEY"):
        waited = time.monotonic() - started
    assert 5 < waited < 25


def test_a_held_lock_outlives_its_lease_because_it_is_renewed(connection_string, container):
    holder = azure_storage(connection_string, container.container_name, lease_seconds=15)
    other = azure_storage(connection_string, container.container_name, lock_timeout_seconds=1)
    with holder.lock("source/KEY"):
        time.sleep(20)
        with pytest.raises(Exception, match="azure:"):
            with other.lock("source/KEY"):
                pass


def test_a_lost_lease_is_reported_when_the_lock_is_released(connection_string, container, caplog):
    from azure.storage.blob import BlobLeaseClient

    storage = azure_storage(connection_string, container.container_name, lease_seconds=15)
    with pytest.raises(LockLostError):
        with storage.lock("source/KEY"):
            blob = container.get_blob_client("_locks/source/KEY.lock")
            BlobLeaseClient(blob).break_lease(lease_break_period=0)
            time.sleep(7)  # one renewal (every 5 s) finds the lease gone
    assert any(getattr(r, "event", "") == "storage_lock_lost" for r in caplog.records)


# ----- Whole lakes on Blob -----


def lake_on(storage, source, clock):
    lake = DataLake(storage=storage, clock=clock, add_built_in_datasets=False)
    for dataset in ALL_TEST_DATASETS:
        lake.add_dataset(dataset, source)
    return lake


def apples(lake, **options):
    return lake.get("daily_values", keys="apple", start="2025-01-01", end="2025-01-05", **options)


def test_a_lake_on_blob_fills_reads_refreshes_and_pins(storage, clock):
    source = FakeSource()
    lake = lake_on(storage, source, clock)
    first = apples(lake)
    assert len(first) == 5 and len(source.calls) == 1
    pin = lake.snapshot("daily_values", keys="apple")
    assert apples(lake).equals(first) and len(source.calls) == 1
    source.multiplier = 2
    clock.advance(hours=1)
    refreshed = apples(lake, cache="refresh")
    assert refreshed["value"].tolist() == [v * 2 for v in first["value"]]
    assert apples(lake, snapshot_id=pin)["value"].tolist() == first["value"].tolist()
    restarted = lake_on(storage, FakeSource(), clock)
    assert apples(restarted, cache="offline")["value"].tolist() == refreshed["value"].tolist()
    assert len(lake.history("daily_values", keys="apple")) == 2


def test_two_lakes_asking_at_once_cause_one_fetch(connection_string, container, clock):
    source = FakeSource()
    source.delay_seconds = 0.5
    lakes = [
        lake_on(azure_storage(connection_string, container.container_name), source, clock)
        for _ in range(3)
    ]
    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(apples, lakes))
    assert len(results) == 3 and len(source.calls) == 1
    assert all(r.equals(results[0]) for r in results)


def test_default_lake_uses_azure_settings_from_the_environment(
    monkeypatch, connection_string, container, caplog
):
    monkeypatch.setenv("DSC_DATALAKE_AZURE_CONNECTION_STRING", connection_string)
    monkeypatch.setenv("DSC_DATALAKE_AZURE_CONTAINER", container.container_name)
    monkeypatch.setenv("DSC_DATALAKE_AZURE_PREFIX", "lake")
    with caplog.at_level(logging.INFO, logger="dsc_datalake"):
        lake = DataLake(add_built_in_datasets=False)
    assert isinstance(lake.storage, AzureBlobStorage) and lake.storage.prefix == "lake"
    selected = [r for r in caplog.records if getattr(r, "event", "") == "storage_selected"]
    assert selected[0].reason == "Azure settings"


def test_copy_moves_a_local_lake_to_blob_with_heads_last(tmp_path, storage, clock):
    local = LocalStorage(tmp_path / "lake")
    source = FakeSource()
    local_lake = lake_on(local, source, clock)
    expected = apples(local_lake)
    with local.lock("held"):  # lock files are not copied
        pass
    written = []
    write = storage.write_bytes

    def recording(path, data):
        written.append(path)
        write(path, data)

    storage.write_bytes = recording
    copied = copy_storage(local, storage)
    assert copied == len(written) > 0
    assert not any(path.startswith("_locks/") for path in written)
    heads = [i for i, path in enumerate(written) if path.endswith("/_head.json")]
    assert heads and min(heads) > max(
        i for i, path in enumerate(written) if not path.endswith("/_head.json")
    )
    on_blob = lake_on(storage, FakeSource(), clock)
    pd.testing.assert_frame_equal(apples(on_blob, cache="offline"), expected)


def test_nse_fo_prices_on_blob_match_the_local_lake(make_lake, clock, storage):
    from corporate_action_fixtures import FakeHttp
    from nse_fo_fixtures import fo_lake, future, option, serve_fo_session

    week = ["2024-10-25", "2024-10-28", "2024-10-29", "2024-10-30", "2024-10-31"]
    market = [
        future("NIFTY", "2024-10-31", token=35382, lot=25, start="2024-07-26"),
        option("NIFTY", "2024-10-31", "24500", "CE", token=43001, lot=25),
        option("NIFTY", "2024-10-31", "24500", "PE", token=43002, lot=25),
    ]
    http = FakeHttp()
    for day in week:
        serve_fo_session(http, day, market)
    local = fo_lake(make_lake, clock, http).get_fo_prices("NIFTY", week[0], week[-1])
    on_blob = fo_lake(lambda: make_lake(storage=storage), clock, http)
    bars = on_blob.get_fo_prices("NIFTY", week[0], week[-1])
    ids = ["revision_id", "fetched_at", "available_at"]
    pd.testing.assert_frame_equal(bars.drop(columns=ids), local.drop(columns=ids))
    silent = FakeHttp()
    restarted = fo_lake(lambda: make_lake(storage=storage), clock, silent)
    again = restarted.get_fo_prices("NIFTY", week[0], week[-1], cache="offline")
    pd.testing.assert_frame_equal(again, bars)
    assert silent.calls == []


def test_a_connection_that_breaks_while_opening_says_so(monkeypatch):
    """The SDK reports a reset connection as an HttpResponseError without a status or code."""
    from azure.core.exceptions import HttpResponseError

    def reset(*args, **options):
        raise HttpResponseError("Connection broken: reset by peer")

    monkeypatch.setattr(azure_blob_storage.ContainerClient, "list_blobs", reset)
    settings = AzureSettings(
        container="lake", account_url="http://127.0.0.1:9/acct", account_key=AZURITE_KEY
    )
    with pytest.raises(azure_blob_storage.AzureStorageError, match="Couldn't reach Azure"):
        AzureBlobStorage.from_settings(settings)
