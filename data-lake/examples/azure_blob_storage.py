"""Move a local lake into Azure Blob Storage and compare read times. Nothing is fetched from NSE.

Needs the `azure` extra and Azure settings in `.env` (see `.env.example`):
`uv sync --extra azure && uv run python examples/azure_blob_storage.py [local-folder]`.
Each `# %%` block is one notebook cell. The copy uploads every file of the local lake once;
stop other programs writing to that folder first.
"""

# %% Logging, the local lake, and the Azure lake from `.env`.
import logging
import sys
import time

from dsc_datalake import DataLake, LocalStorage, Settings, copy_storage

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
logging.getLogger("dsc_datalake").addFilter(
    lambda record: getattr(record, "event", "") != "governance_unverified"
)
settings = Settings.from_environment()
assert settings.azure is not None, "put DSC_DATALAKE_AZURE_* settings in .env first"
local = DataLake(sys.argv[1] if len(sys.argv) > 1 else settings.root)  # a root keeps it on disk
cloud = DataLake()  # no root: the Azure settings choose the container
print(local.storage, "->", cloud.storage)

# %% Copy everything. Head pointers go last, so the cloud lake never points at a missing file.
# The container must be empty: copying over a lake would roll its newer versions back.
started = time.monotonic()
copied = copy_storage(local.storage, cloud.storage)
print(f"copied {copied} files in {time.monotonic() - started:.0f}s")

# %% The same offline read from both. Every data file's SHA-256 is checked against its
# manifest on read, so equal frames mean the copy is complete.
frames = {}
for name, lake in (("local", local), ("azure", cloud)):
    started = time.monotonic()
    frames[name] = lake.get_fo_prices("NIFTY", "2024-11-01", "2024-11-29", cache="offline")
    took = time.monotonic() - started
    print(f"{name:5s}: {len(frames[name])} NIFTY F&O bars for Nov 2024 in {took:.1f}s")
assert frames["local"].equals(frames["azure"]), "the Azure copy reads differently"

# %% From now on, `DataLake()` with these settings reads and fills the container; pass a root
# (or `storage=LocalStorage(...)`) to use a local folder instead.
assert isinstance(DataLake(settings.root).storage, LocalStorage)
