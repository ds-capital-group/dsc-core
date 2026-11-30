"""What a dataset is.

A dataset is one kind of data, for example "daily stock prices". You describe it once with a
`Dataset`, and the lake then knows how to store it, check it and fetch whatever is missing.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from enum import Enum
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

import pandas as pd
import pyarrow as pa

from dsc_datalake.date_ranges import ONE_DAY

if TYPE_CHECKING:
    from dsc_datalake.checks import Problem
    from dsc_datalake.data_lake import DataLake

FETCHED_AT = "fetched_at"
"""The lake adds this column to every stored row: the moment (in UTC) the row was fetched."""

NAME_PATTERN = re.compile(r"^[a-z][a-z0-9_]*$")
"""Dataset and source names are also folder names, so they are kept to lowercase letters, digits and _."""


class CacheMode(Enum):
    """How the lake keeps track of what's stored for a dataset."""

    DATE_RANGE = "date_range"
    """Data over time, such as prices, NAVs or transactions.
    The lake remembers which days are stored and fetches only the missing days."""

    SNAPSHOT = "snapshot"
    """Data without dates, such as a list of mutual fund schemes.
    The whole thing is stored and reused. Age expiry requires `revalidate_cached=True`."""


@dataclass(frozen=True)
class ReadRequest:
    """Details of a `lake.get(...)` call, handed to a dataset's `after_read` step."""

    lake: DataLake
    cache: str
    options: dict[str, Any]
    read_related: Callable[..., pd.DataFrame] | None = None
    """Read a related dataset using the exact group revisions that produced this result."""


@dataclass(frozen=True)
class Dataset:
    """Describes one kind of data so the lake can store it, check it and fetch it."""

    name: str
    """Short name made of lowercase letters, digits and _, e.g. "stock_daily_prices".
    It is also used as a folder name."""

    columns: pa.Schema
    """The columns and their types. Leave out `fetched_at`; the lake adds it."""

    key_columns: list[str]
    """What one stored item is about, e.g. ["symbol"]. Each key is stored and fetched on its own.
    Use [] when the whole dataset is a single item."""

    unique_columns: list[str]
    """The columns that together make a row unique, e.g. ["symbol", "date"]."""

    cache_mode: CacheMode

    version: int = 1
    """Bump this when the meaning of the stored data changes. Data stored under an older
    version is then fetched again rather than mixed with new data."""

    description: str = ""

    revalidate_cached: bool = field(default=False, kw_only=True)
    """Opt in to age-based revalidation on reads. By default only missing data is fetched;
    settle_days and snapshot_max_age do not expire existing coverage."""

    # ----- For DATE_RANGE datasets -----

    date_column: str | None = None
    """The column holding each row's day. Required for DATE_RANGE datasets, and must be a date32."""

    market_timezone: str = "Asia/Kolkata"
    """The time zone the dates are in."""

    day_complete_at: time = time(18, 30)
    """The local time after which a day's data is complete. Days that aren't complete yet are
    never fetched, so a half-finished day is never stored as if it were final."""

    session_segment: Callable[[dict[str, str]], str | None] | None = None
    """Optional: the exchange-calendar segment (e.g. "CM") whose session governs a key's days.
    When set and the lake has session evidence, a day also waits for that session's close plus
    `publication_lag`. Session evidence can only delay `day_complete_at`, never bring it forward."""

    publication_lag: timedelta = timedelta(hours=3)
    """Assumed delay between a session's close and the source having that day's final data."""

    settle_days: int = 2
    """Sources sometimes correct the last day or two. A day fetched less than this many days
    after it happened is provisional. With revalidate_cached=True it is fetched again after
    the next day completes; otherwise coverage is reused until an explicit refresh."""

    append_observations: bool = field(default=False, kw_only=True)
    """Keep previously accepted observations when the same date range is fetched again.

    `unique_columns` must distinguish observations within the same day. Identical rows can
    repeat, but conflicting rows with the same key fail the fetch.
    """

    # ----- For SNAPSHOT datasets -----

    snapshot_max_age: timedelta = timedelta(days=1)
    """Snapshot age limit, used only when revalidate_cached=True."""

    # ----- Protection against a source rewriting history -----

    keep_one_continuous_range: bool = False
    """If True, the stored days for each key always form one unbroken stretch, and every fetch
    also re-fetches a few days that are already stored, so they can be compared."""

    history_check_columns: list[str] = field(default_factory=list)
    """Columns compared on those re-fetched days. If they changed, the source has rewritten its
    history (Yahoo does this after a stock split), so everything stored for that key is fetched again."""

    history_check_rows: int = 5
    """How many already-stored rows to re-fetch and compare."""

    history_check_tolerance: float = 0.001
    """How much a value may change (0.001 means 0.1%) before history counts as rewritten."""

    # ----- Datasets filled by the same fetch -----

    fetched_with: list[str] = field(default_factory=list)
    """Other datasets that the same source call fills, e.g. prices and corporate actions.
    They are always fetched, saved and deleted together, so they never get out of step."""

    # ----- Hooks -----

    clean_key: Callable[[dict[str, str]], dict[str, str]] | None = None
    """Turns a key into its standard form, e.g. {"symbol": "reliance"} into {"symbol": "NSE:RELIANCE"}."""

    checks: list[Callable[[pd.DataFrame], list[Problem]]] = field(default_factory=list)
    """Extra data checks run on every fetch. See `dsc_datalake.checks`."""

    after_read: Callable[[pd.DataFrame, ReadRequest], pd.DataFrame] | None = None
    """An optional step run on the result of `lake.get`, e.g. dividend adjustment.
    It receives any extra keyword options passed to `lake.get`."""

    def __post_init__(self) -> None:
        names = self.columns.names
        if not NAME_PATTERN.match(self.name):
            raise ValueError(
                f"Dataset name {self.name!r} must use only lowercase letters, digits and _"
            )
        if FETCHED_AT in names:
            raise ValueError(
                f"{self.name}: don't include {FETCHED_AT!r} in columns; the lake adds it"
            )
        for label, wanted in [
            ("key_columns", self.key_columns),
            ("unique_columns", self.unique_columns),
            ("history_check_columns", self.history_check_columns),
        ]:
            unknown = [column for column in wanted if column not in names]
            if unknown:
                raise ValueError(f"{self.name}: {label} names columns that don't exist: {unknown}")
        if not self.unique_columns:
            raise ValueError(f"{self.name}: unique_columns can't be empty")
        if not set(self.key_columns) <= set(self.unique_columns):
            raise ValueError(f"{self.name}: every key column must also be in unique_columns")

        if self.cache_mode is CacheMode.DATE_RANGE:
            if self.date_column is None or self.date_column not in names:
                raise ValueError(
                    f"{self.name}: DATE_RANGE datasets need a date_column from columns"
                )
            if self.columns.field(self.date_column).type != pa.date32():
                raise ValueError(f"{self.name}: the date column must have type pa.date32()")
            if self.date_column not in self.unique_columns:
                raise ValueError(f"{self.name}: the date column must be in unique_columns")
        else:
            if self.date_column is not None:
                raise ValueError(f"{self.name}: SNAPSHOT datasets don't have a date column")
            if self.keep_one_continuous_range or self.fetched_with:
                raise ValueError(
                    f"{self.name}: SNAPSHOT datasets can't use keep_one_continuous_range "
                    "or fetched_with"
                )

        if self.history_check_columns and not self.keep_one_continuous_range:
            raise ValueError(
                f"{self.name}: history_check_columns needs keep_one_continuous_range=True"
            )
        if self.append_observations and (
            self.cache_mode is not CacheMode.DATE_RANGE or self.keep_one_continuous_range
        ):
            raise ValueError(f"{self.name}: append_observations needs a non-continuous date range")
        if self.publication_lag < timedelta(0):
            raise ValueError(f"{self.name}: publication_lag can't be negative")
        if self.session_segment is not None and self.cache_mode is not CacheMode.DATE_RANGE:
            raise ValueError(f"{self.name}: session_segment needs a DATE_RANGE dataset")
        if self.settle_days < 0 or self.history_check_rows < 1:
            raise ValueError(f"{self.name}: settle_days must be >= 0 and history_check_rows >= 1")
        ZoneInfo(self.market_timezone)  # Fails early if the time zone name is wrong.

    @property
    def timezone(self) -> ZoneInfo:
        return ZoneInfo(self.market_timezone)

    @property
    def stored_schema(self) -> pa.Schema:
        """The columns as stored on disk: the dataset's columns plus `fetched_at`."""
        return self.columns.append(pa.field(FETCHED_AT, pa.timestamp("us", tz="UTC")))

    def make_key(self, value: str | dict[str, str]) -> dict[str, str]:
        """Turn a key as the user wrote it into the dataset's standard key.

        Example for stock prices: "reliance" becomes {"symbol": "NSE:RELIANCE"}.
        """
        if not self.key_columns:
            raise ValueError(f"{self.name} is stored as a single item and doesn't take keys")
        if isinstance(value, dict):
            if sorted(value) != sorted(self.key_columns):
                raise ValueError(f"{self.name} keys need exactly these parts: {self.key_columns}")
            key = {column: str(value[column]).strip() for column in self.key_columns}
        else:
            if len(self.key_columns) != 1:
                raise ValueError(
                    f"{self.name} keys have several parts {self.key_columns}; pass each key as a dict"
                )
            key = {self.key_columns[0]: str(value).strip()}
        if self.clean_key is not None:
            key = self.clean_key(key)
        if any(not part for part in key.values()):
            raise ValueError(f"{self.name}: keys can't be empty")
        return key

    def last_complete_day(self, now: datetime) -> date:
        """The most recent day whose data is complete at the moment `now`."""
        local_now = now.astimezone(self.timezone)
        if local_now.time() >= self.day_complete_at:
            return local_now.date()
        return local_now.date() - ONE_DAY

    def latest_ready_moment(self, now: datetime) -> datetime:
        """The most recent moment at which a day became complete, e.g. today 18:30 India time."""
        return datetime.combine(
            self.last_complete_day(now), self.day_complete_at, tzinfo=self.timezone
        )

    def to_table(self, frame: pd.DataFrame, *, include_fetched_at: bool = True) -> pa.Table:
        """Convert a DataFrame to a pyarrow table with exactly this dataset's column types.

        Raises an error if a value can't be converted safely (for example 1.5 into a whole-number column).
        """
        schema = self.stored_schema if include_fetched_at else self.columns
        frame = frame.loc[:, schema.names].copy()
        if self.date_column is not None:
            # pandas holds days as midnight timestamps; Parquet stores them as plain dates.
            frame[self.date_column] = pd.to_datetime(frame[self.date_column]).dt.date
        return pa.Table.from_pandas(frame, schema=schema, preserve_index=False, safe=True)

    def to_frame(self, table: pa.Table) -> pd.DataFrame:
        """Convert a stored pyarrow table back to a DataFrame. Days come back as pandas timestamps."""
        frame = table.to_pandas()
        if self.date_column is not None:
            frame[self.date_column] = pd.to_datetime(frame[self.date_column])
        return frame

    def empty_frame(self) -> pd.DataFrame:
        """A DataFrame with this dataset's stored columns and no rows."""
        return self.to_frame(self.stored_schema.empty_table())


def key_label(key: dict[str, str]) -> str:
    """A short readable name for a key, used in logs. Datasets without keys are called "all"."""
    return ", ".join(key.values()) if key else "all"
