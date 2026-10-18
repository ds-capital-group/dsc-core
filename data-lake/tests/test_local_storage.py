"""Tests for LocalStorage: reading, writing safely, listing, deleting and locking."""

import threading
import time

import pyarrow as pa
import pytest

from dsc_datalake.storage.local_storage import LocalStorage


@pytest.fixture
def storage(tmp_path):
    return LocalStorage(tmp_path / "lake")


def test_tables_and_json_round_trip(storage):
    table = pa.table({"x": [1, 2, 3]})
    storage.write_table("a/b/data.parquet", table)
    storage.write_json("a/b/_entry.json", {"hello": "world"})
    assert storage.read_table("a/b/data.parquet").equals(table)
    assert storage.read_json("a/b/_entry.json") == {"hello": "world"}
    assert storage.read_json("a/b/missing.json") is None


def test_writing_replaces_the_old_file_and_leaves_no_temporary_files(storage):
    storage.write_json("item/_entry.json", {"version": 1})
    storage.write_json("item/_entry.json", {"version": 2})
    assert storage.read_json("item/_entry.json") == {"version": 2}
    assert storage.list_files("item") == ["_entry.json"]


def test_a_failed_write_keeps_the_old_file(storage):
    storage.write_table("item/data.parquet", pa.table({"x": [1]}))

    def broken_write(file):
        file.write(b"half a file")
        raise RuntimeError("the program crashed while writing")

    with pytest.raises(RuntimeError):
        storage._write_safely("item/data.parquet", broken_write)
    assert storage.read_table("item/data.parquet").equals(pa.table({"x": [1]}))
    assert storage.list_files("item") == ["data.parquet"]


def test_listing_and_deleting(storage):
    storage.write_json("dataset/source/KEY1/_entry.json", {})
    storage.write_json("dataset/source/KEY2/_entry.json", {})
    assert storage.list_folders("dataset/source") == ["KEY1", "KEY2"]
    assert storage.list_folders("nothing/here") == []
    storage.delete_file("dataset/source/KEY1/_entry.json")
    storage.delete_file("dataset/source/KEY1/_entry.json")  # deleting twice is fine
    assert storage.list_files("dataset/source/KEY1") == []
    storage.delete_folder("dataset/source/KEY2")
    assert storage.list_folders("dataset/source") == ["KEY1"]


def test_paths_cannot_escape_the_storage_folder(storage):
    with pytest.raises(ValueError):
        storage.read_json("../outside.json")


def test_lock_lets_only_one_thread_in_at_a_time(storage):
    inside = []
    overlaps = []

    def work():
        with storage.lock("source/KEY"):
            inside.append(1)
            if len(inside) > 1:
                overlaps.append(1)
            time.sleep(0.05)
            inside.pop()

    threads = [threading.Thread(target=work) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert overlaps == []


def test_binary_payload_roundtrip_and_path_safety(storage):
    payload = b"original response\x00\xff"
    storage.write_bytes("receipts/original.bin", payload)
    assert storage.read_bytes("receipts/original.bin") == payload
    with pytest.raises(ValueError):
        storage.write_bytes("../outside.bin", payload)
