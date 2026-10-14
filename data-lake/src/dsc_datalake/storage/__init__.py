"""Where the lake keeps its files. v1 stores them on this computer with LocalStorage."""

from dsc_datalake.storage.local_storage import LocalStorage
from dsc_datalake.storage.storage import Storage

__all__ = ["LocalStorage", "Storage"]
