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
    """What a source returns: one table per requested dataset."""

    tables: dict[str, pd.DataFrame]


class Source(ABC):
    """A place data comes from, e.g. Yahoo Finance."""

    name: str = ""
    """Short name made of lowercase letters, digits and _. Also used as a folder name."""

    def settings(self) -> dict[str, Any]:
        """Settings that change the values this source returns.

        They are saved with the data. If they change later, the stored data is fetched again
        instead of mixing values made with different settings.
        """
        return {}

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
