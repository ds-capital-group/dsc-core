"""Where data comes from. Every source follows the rules in `sources/source.py`."""

from dsc_datalake.sources.kite_connect import KiteConnectSource
from dsc_datalake.sources.source import (
    FetchRequest,
    FetchResult,
    Source,
    SourceError,
    TemporarySourceError,
    UnknownKeyError,
)

__all__ = [
    "KiteConnectSource",
    "FetchRequest",
    "FetchResult",
    "Source",
    "SourceError",
    "TemporarySourceError",
    "UnknownKeyError",
]
