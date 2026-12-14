"""What every Storage must do, run against LocalStorage and AzureBlobStorage (on Azurite).

The cache relies on each of these: atomic replace, None for a missing JSON file,
FileNotFoundError for a missing data file, direct-child listings, deletes that ignore missing
things, refusing paths outside the storage, and one lock shared by threads and processes.
"""

import time
from concurrent.futures import ThreadPoolExecutor

import pyarrow as pa
import pytest
from filelock import Timeout
from storage_backends import (
    azure_storage,
    azurite_connection_string,
    hold_lock_in_child,
    new_container,
)

from dsc_datalake.storage.local_storage import LocalStorage


@pytest.fixture(params=["local", "azure"])
def backend(request, tmp_path):
    """(storage factory, spec for a child process) for one backend."""
    if request.param == "local":
        root = tmp_path / "lake"
        yield (
            (lambda **options: LocalStorage(root, **options)),
            {"kind": "local", "root": str(root)},
        )
        return
    connection_string = azurite_connection_string()
    container = new_container(connection_string)
    spec = {
        "kind": "azure",
        "connection_string": connection_string,
        "container": container.container_name,
    }
    yield (
        (lambda **options: azure_storage(connection_string, container.container_name, **options)),
        spec,
    )
    container.delete_container()


@pytest.fixture
def storage(backend):
    return backend[0]()


def test_tables_and_json_round_trip(storage):
    table = pa.table({"x": [1, 2, 3]})
    storage.write_table("a/b/data.parquet", table)
    storage.write_json("a/b/_entry.json", {"hello": "world"})
    assert storage.read_table("a/b/data.parquet").equals(table)
    assert storage.read_json("a/b/_entry.json") == {"hello": "world"}
    assert storage.read_json("a/b/missing.json") is None


def test_missing_data_files_raise_file_not_found(storage):
    with pytest.raises(FileNotFoundError):
        storage.read_bytes("a/missing.bin")
    with pytest.raises(FileNotFoundError):
        storage.read_table("a/missing.parquet")


def test_writing_replaces_the_old_file_and_leaves_no_temporary_files(storage):
    storage.write_json("item/_entry.json", {"version": 1})
    storage.write_json("item/_entry.json", {"version": 2})
    assert storage.read_json("item/_entry.json") == {"version": 2}
    assert storage.list_files("item") == ["_entry.json"]


def test_binary_payload_round_trip(storage):
    payload = b"original response\x00\xff"
    storage.write_bytes("receipts/original.bin", payload)
    assert storage.read_bytes("receipts/original.bin") == payload


def test_listing_and_deleting(storage):
    storage.write_json("dataset/source/KEY1/_entry.json", {})
    storage.write_json("dataset/source/KEY2/_entry.json", {})
    storage.write_json("dataset/source/KEY2/receipts/r1/receipt.json", {})
    storage.write_json("dataset/source/top.json", {})
    assert storage.list_folders("dataset/source") == ["KEY1", "KEY2"]
    assert storage.list_files("dataset/source") == ["top.json"]
    assert storage.list_files("dataset/source/KEY2") == ["_entry.json"]
    assert storage.list_folders("nothing/here") == []
    assert storage.list_files("nothing/here") == []
    assert storage.list_folders("") == ["dataset"]
    storage.delete_file("dataset/source/KEY1/_entry.json")
    storage.delete_file("dataset/source/KEY1/_entry.json")  # deleting twice is fine
    assert storage.list_files("dataset/source/KEY1") == []
    storage.delete_folder("dataset/source/KEY2")
    storage.delete_folder("dataset/source/KEY2")
    assert "KEY2" not in storage.list_folders("dataset/source")
    assert storage.read_json("dataset/source/KEY2/receipts/r1/receipt.json") is None
    assert storage.list_files("dataset/source") == ["top.json"]  # emptied KEY1 isn't a file


def test_escaped_key_folder_names_survive(storage):
    folder = "stock_daily_prices/yahoo_finance/NSE%3AM%26M"
    storage.write_json(f"{folder}/_key.json", {"key": "NSE:M&M"})
    assert storage.list_folders("stock_daily_prices/yahoo_finance") == ["NSE%3AM%26M"]
    assert storage.read_json(f"{folder}/_key.json") == {"key": "NSE:M&M"}


@pytest.mark.parametrize("path", ["../outside.json", "a/../../outside.json"])
def test_paths_cannot_escape_the_storage(storage, path):
    with pytest.raises(ValueError):
        storage.read_json(path)
    with pytest.raises(ValueError):
        storage.write_bytes(path, b"x")


def test_lock_lets_only_one_thread_in_at_a_time(storage):
    inside, overlaps, completed = [], [], []

    def work(worker):
        with storage.lock("source/KEY"):
            inside.append(1)
            if len(inside) > 1:
                overlaps.append(1)
            time.sleep(0.05)
            inside.pop()
            completed.append(worker)

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(work, range(4)))  # Worker exceptions must fail the test.
    assert overlaps == []
    assert sorted(completed) == list(range(4))


def test_different_locks_do_not_block_each_other(storage):
    with storage.lock("source/KEY1"), storage.lock("source/KEY2"):
        pass


def test_a_lock_held_by_another_process_waits_then_succeeds(backend):
    make, spec = backend
    child = hold_lock_in_child(spec, name="source/KEY", hold=1.5)
    started = time.monotonic()
    with make().lock("source/KEY"):
        waited = time.monotonic() - started
    child.wait(timeout=30)
    assert waited > 0.5


def test_waiting_for_a_lock_gives_up_after_the_timeout(backend):
    make, spec = backend
    child = hold_lock_in_child(spec, name="source/KEY", hold=3)
    with pytest.raises(Timeout):
        with make(lock_timeout_seconds=0.5).lock("source/KEY"):
            pass
    child.wait(timeout=30)


def test_walking_lists_every_file_at_any_depth(storage):
    paths = ["top.json", "a/one.json", "a/b/two.json", "ab/three.json"]
    for path in paths:
        storage.write_json(path, {})
    assert sorted(storage.walk_files()) == sorted(paths)
    assert sorted(storage.walk_files("a")) == ["a/b/two.json", "a/one.json"]
    assert list(storage.walk_files("nothing/here")) == []
