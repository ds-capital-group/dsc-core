"""A pretend data source and a few small datasets for tests. Nothing here touches the network."""

import threading
import time
from datetime import date, timedelta

import pandas as pd
import pyarrow as pa

from dsc_datalake import CacheMode, Dataset, FetchRequest, FetchResult, Source, UnknownKeyError
from dsc_datalake.date_ranges import DateRange

VALUE_COLUMNS = pa.schema([("item", pa.string()), ("date", pa.date32()), ("value", pa.float64())])

DAILY_VALUES = Dataset(
    name="daily_values",
    columns=VALUE_COLUMNS,
    key_columns=["item"],
    unique_columns=["item", "date"],
    cache_mode=CacheMode.DATE_RANGE,
    date_column="date",
)

CONTINUOUS_VALUES = Dataset(
    name="continuous_values",
    columns=VALUE_COLUMNS,
    key_columns=["item"],
    unique_columns=["item", "date"],
    cache_mode=CacheMode.DATE_RANGE,
    date_column="date",
    keep_one_continuous_range=True,
    history_check_columns=["value"],
    history_check_rows=3,
)

# Two datasets filled by the same fetch, like stock prices and corporate actions.
PAIRED_VALUES = Dataset(
    name="paired_values",
    columns=VALUE_COLUMNS,
    key_columns=["item"],
    unique_columns=["item", "date"],
    cache_mode=CacheMode.DATE_RANGE,
    date_column="date",
    keep_one_continuous_range=True,
    history_check_columns=["value"],
    fetched_with=["paired_events"],
)
PAIRED_EVENTS = Dataset(
    name="paired_events",
    columns=VALUE_COLUMNS,
    key_columns=["item"],
    unique_columns=["item", "date"],
    cache_mode=CacheMode.DATE_RANGE,
    date_column="date",
    keep_one_continuous_range=True,
    fetched_with=["paired_values"],
)

FRUIT_PRICES = Dataset(
    name="fruit_prices",
    columns=pa.schema([("fruit", pa.string()), ("price", pa.float64())]),
    key_columns=[],
    unique_columns=["fruit"],
    cache_mode=CacheMode.SNAPSHOT,
    snapshot_max_age=timedelta(hours=12),
)

ALL_TEST_DATASETS = [DAILY_VALUES, CONTINUOUS_VALUES, PAIRED_VALUES, PAIRED_EVENTS, FRUIT_PRICES]


class FakeSource(Source):
    """Makes one row per calendar day, whose value is the day's number times `multiplier`.

    Tests change these attributes to make it behave in different ways:
    - multiplier: change it to pretend the source rewrote its history.
    - failures: errors to raise on the next calls, one per call.
    - unknown_keys: keys the source has never heard of.
    - first_day: no rows before this day, like a stock before it was listed.
    - only_days: if set, rows exist only on these days.
    - delay_seconds: how long each fetch takes.
    - duplicate_rows: return every row twice, which is bad data.
    - mode: a setting that changes the values, so it is part of `settings()`.
    """

    name = "fake"

    def __init__(self):
        self.calls: list[FetchRequest] = []
        self.multiplier = 1.0
        self.failures: list[Exception] = []
        self.unknown_keys: set[str] = set()
        self.first_day: date | None = None
        self.only_days: set[date] | None = None
        self.delay_seconds = 0.0
        self.duplicate_rows = False
        self.mode = "standard"
        self._lock = threading.Lock()

    def settings(self):
        return {"mode": self.mode}

    def fetch(self, request: FetchRequest) -> FetchResult:
        with self._lock:
            self.calls.append(request)
            failure = self.failures.pop(0) if self.failures else None
        if self.delay_seconds:
            time.sleep(self.delay_seconds)
        if failure is not None:
            raise failure
        item = next(iter(request.key.values()), "")
        if item in self.unknown_keys:
            raise UnknownKeyError(f"never heard of {item}")

        tables = {}
        for name in request.datasets:
            if name == FRUIT_PRICES.name:
                tables[name] = pd.DataFrame(
                    {
                        "fruit": ["apple", "pear"],
                        "price": [1.0 * self.multiplier, 2.0 * self.multiplier],
                    }
                )
            else:
                tables[name] = self._daily_rows(item, request.start, request.end)
        return FetchResult(tables)

    def _daily_rows(self, item: str, start: date, end: date) -> pd.DataFrame:
        days = [start + timedelta(days=number) for number in range((end - start).days + 1)]
        if self.first_day is not None:
            days = [day for day in days if day >= self.first_day]
        if self.only_days is not None:
            days = [day for day in days if day in self.only_days]
        frame = pd.DataFrame(
            {
                "item": [item] * len(days),
                "date": days,
                "value": [day.toordinal() * self.multiplier for day in days],
            }
        )
        if self.duplicate_rows:
            frame = pd.concat([frame, frame])
        return frame

    def fetched_ranges(self) -> list[DateRange]:
        """The day ranges asked for, one per call, in order."""
        return [DateRange(call.start, call.end) for call in self.calls]


def days(start: str, end: str) -> DateRange:
    """Shorthand for a DateRange in tests."""
    return DateRange(date.fromisoformat(start), date.fromisoformat(end))


def expected_values(frame: pd.DataFrame, multiplier: float = 1.0) -> list[float]:
    """The values FakeSource makes for the days in `frame`."""
    return [day.toordinal() * multiplier for day in frame["date"].dt.date]
