"""LocalStorage-only behaviour. What every storage must do is in test_storage_contract.py."""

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
