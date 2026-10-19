"""Settings for the data lake, read from environment variables.

DSC_DATALAKE_ROOT                   folder where all data is stored (default ~/lake-data)
DSC_DATALAKE_MAX_PARALLEL_FETCHES   how many keys are fetched at the same time (default 4)
DSC_DATALAKE_LOCK_TIMEOUT_SECONDS   how long to wait for another process's fetch (default 600)

The Kite source separately reads DSC_KITE_API_KEY, DSC_KITE_ACCESS_TOKEN and
DSC_KITE_CREDENTIALS (optional private JSON file). None are part of Settings or cache metadata.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def default_root() -> Path:
    """The default storage folder: `lake-data` in your home folder."""
    return Path.home() / "lake-data"


@dataclass(frozen=True)
class Settings:
    """Settings for a DataLake."""

    root: Path = field(default_factory=default_root)
    """Folder where all data is stored."""

    max_parallel_fetches: int = 4
    """How many keys are fetched at the same time. Sources add their own limits on top."""

    lock_timeout_seconds: float = 600.0
    """How long to wait when another process is already fetching the same item."""

    @classmethod
    def from_environment(cls) -> Settings:
        """Build settings from environment variables, using the defaults for any that aren't set."""
        defaults = cls()
        root = os.environ.get("DSC_DATALAKE_ROOT")
        return cls(
            root=Path(root).expanduser() if root else defaults.root,
            max_parallel_fetches=int(
                os.environ.get("DSC_DATALAKE_MAX_PARALLEL_FETCHES", defaults.max_parallel_fetches)
            ),
            lock_timeout_seconds=float(
                os.environ.get("DSC_DATALAKE_LOCK_TIMEOUT_SECONDS", defaults.lock_timeout_seconds)
            ),
        )
