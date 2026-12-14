"""Source: what every data source must be able to do.

A source fetches rows for one key at a time. For DATE_RANGE datasets it is asked for a range
of days (both ends included); for SNAPSHOT datasets it is asked for everything.

The rules every source must follow:
- Return a table for every dataset in the request, with exactly that dataset's columns
  (leave out `fetched_at`; the lake adds it).
- If the source answered but simply has no rows (for example, days before a stock was listed),
  return an empty table. The lake stores that as "nothing here", so it won't ask again.
- If anything goes wrong, raise a SourceError. Never return an empty table for a failure,
  or the lake would store the failure as if it were real data.
"""

from __future__ import annotations

import logging
import random
import time
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from typing import Any

import pandas as pd

logger = logging.getLogger("dsc_datalake")


class SourceError(Exception):
    """A source couldn't deliver the data."""

    payload: bytes | None = None
    """Bytes the source received and refused. The cache saves them under `_rejected/` and then
    sets this to None, so failed keys don't hold whole files in memory."""
    source_uri: str | None = None


class TemporarySourceError(SourceError):
    """A failure that may go away if we try again, such as a rate limit or a network problem."""


class UnknownKeyError(SourceError):
    """The source has never heard of this key, e.g. a mistyped stock symbol."""


@dataclass(frozen=True)
class FetchRequest:
    """What the lake asks a source for."""

    datasets: tuple[str, ...]
    """The datasets to fill. Usually one; more when datasets are fetched together."""
    key: dict[str, str]
    start: date | None = None
    """First day wanted (DATE_RANGE datasets only)."""
    end: date | None = None
    """Last day wanted, included (DATE_RANGE datasets only)."""


@dataclass
class FetchResult:
    """One table per requested dataset, plus optional original payload and provenance.

    complete=False rejects the response without publishing coverage. True preserves the
    successful-response contract, not proof of exchange completeness. Keep evidence unknown
    when unavailable. published_at must be an aware ISO timestamp verified by the provider;
    receipt time is assigned independently by the lake. Raw payloads follow two-version retention.
    """

    tables: dict[str, pd.DataFrame]
    raw_payload: bytes | None = None
    raw_media_type: str | None = None
    source_uri: str | None = None
    complete: bool = True
    completeness_evidence: str | None = None
    published_at: str | None = None
    """Verified provider publication timestamp, if actually supplied; never inferred."""


class Source(ABC):
    """A place data comes from, e.g. Yahoo Finance."""

    name: str = ""
    """Short name made of lowercase letters, digits and _. Also used as a folder name."""

    parser_version: str = "1"

    def settings(self) -> dict[str, Any]:
        """Settings that change the values this source returns.

        They are saved with the data. If they change later, the stored data is fetched again
        instead of mixing values made with different settings.
        """
        return {}

    def accepts_settings(self, stored: dict[str, Any]) -> bool:
        """True if data stored with the settings `stored` can still be read.

        Exact equality, unless a source lists an older form whose stored rows it knows are the
        same as today's. Keep such a list explicit: anything else must be fetched again.
        """
        return stored == self.settings()

    def accepts_older_rows(self, rows: pd.DataFrame) -> bool:
        """Last check on rows stored under accepted settings that aren't today's."""
        return True

    @abstractmethod
    def fetch(self, request: FetchRequest) -> FetchResult:
        """Fetch the rows for `request`. See the rules at the top of this file."""


def retry_with_backoff[T](
    action: Callable[[], T],
    *,
    attempts: int,
    first_wait_seconds: float,
    description: str,
) -> T:
    """Run `action`, retrying after a TemporarySourceError with a growing wait between tries.

    The wait doubles each time (2s, 4s, 8s, ...) with a little randomness, so many workers
    hitting a rate limit at once don't all retry at the same moment.
    """
    for attempt in range(1, attempts + 1):
        try:
            return action()
        except TemporarySourceError as error:
            if attempt == attempts:
                raise
            wait = first_wait_seconds * 2 ** (attempt - 1) * random.uniform(0.75, 1.25)
            logger.info(
                "retrying %s in %.1fs (attempt %d of %d failed: %s)",
                description,
                wait,
                attempt,
                attempts,
                error,
            )
            time.sleep(wait)
    raise AssertionError("unreachable")
