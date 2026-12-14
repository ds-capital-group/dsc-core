"""Where the lake keeps its files: LocalStorage on this computer, or AzureBlobStorage in Azure.

AzureBlobStorage is imported only when used, so the Azure SDK stays an optional extra.
"""

from dsc_datalake.storage.copy import copy_storage
from dsc_datalake.storage.local_storage import LocalStorage
from dsc_datalake.storage.mirror import LakeVerification, MirrorResult, mirror_storage, verify_lake
from dsc_datalake.storage.storage import Storage

__all__ = [
    "AzureBlobStorage",
    "LakeVerification",
    "LocalStorage",
    "MirrorResult",
    "Storage",
    "copy_storage",
    "mirror_storage",
    "verify_lake",
]


def __getattr__(name: str):
    if name == "AzureBlobStorage":
        from dsc_datalake.storage.azure_blob_storage import AzureBlobStorage

        return AzureBlobStorage
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
