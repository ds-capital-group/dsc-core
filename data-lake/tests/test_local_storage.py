"""LocalStorage-only behaviour. What every storage must do is in test_storage_contract.py."""

import os
from pathlib import Path

import pyarrow as pa
import pytest

from dsc_datalake.storage.local_storage import LocalStorage


@pytest.fixture
def storage(tmp_path):
    return LocalStorage(tmp_path / "lake")


def test_a_failed_write_keeps_the_old_file(storage):
    storage.write_table("item/data.parquet", pa.table({"x": [1]}))

    def broken_write(file):
        file.write(b"half a file")
        raise RuntimeError("the program crashed while writing")

    with pytest.raises(RuntimeError):
        storage._write_safely("item/data.parquet", broken_write)
    assert storage.read_table("item/data.parquet").equals(pa.table({"x": [1]}))
    assert storage.list_files("item") == ["data.parquet"]


@pytest.mark.skipif(os.name != "nt", reason="Windows extended-path namespace")
def test_long_paths_stay_inside_root_after_they_exist(tmp_path):
    # Windows resolve() may return a \\?\ path only after an ancestor exists.
    # The logical root and its extended spelling must have the same containment result.
    root = tmp_path / ("a" * 70) / ("b" * 70)
    storage = LocalStorage(root)
    key = "_locks/nse_bhavcopy/2024-10-24.lock"
    with storage.lock("nse_bhavcopy/2024-10-24"):
        assert storage._full_path(key).is_file()
        storage.write_json("nested/value.json", {"accepted": True})
        assert storage.read_json("nested/value.json") == {"accepted": True}
    with pytest.raises(ValueError, match="outside"):
        storage.read_json("../../escape.json")


@pytest.mark.skipif(os.name != "nt", reason="Windows extended-path namespace")
def test_resolve_namespace_changes_preserve_physical_containment(tmp_path, monkeypatch):
    storage = LocalStorage(tmp_path / "lake")
    resolve = Path.resolve

    def extended_path(path, *args, **kwargs):
        resolved = resolve(path, *args, **kwargs)
        native = str(resolved)
        return resolved if native.startswith("\\\\?\\") else Path("\\\\?\\" + native)

    # Model the Windows namespace change observed in concurrent session-file reads.
    monkeypatch.setattr(Path, "resolve", extended_path)
    storage.write_json("item/value.json", {"value": 1})
    assert storage.read_json("item/value.json") == {"value": 1}
    with pytest.raises(ValueError, match="outside"):
        storage.write_json("../outside.json", {"value": 2})
