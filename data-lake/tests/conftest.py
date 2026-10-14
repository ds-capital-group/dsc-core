"""Shared test helpers: a clock the tests control, and a lake stored in a temporary folder."""

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

INDIA = ZoneInfo("Asia/Kolkata")


class FakeClock:
    """A clock that only moves when a test moves it, so tests never depend on the real time."""

    def __init__(self, now: datetime):
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def set_india_time(self, year: int, month: int, day: int, hour: int = 20, minute: int = 0):
        self.now = datetime(year, month, day, hour, minute, tzinfo=INDIA)

    def advance(self, **amount) -> None:
        self.now += timedelta(**amount)


@pytest.fixture
def clock() -> FakeClock:
    # Friday 10 January 2025, 8 pm in India: the trading day is complete.
    return FakeClock(datetime(2025, 1, 10, 20, 0, tzinfo=INDIA))


@pytest.fixture
def lake_folder(tmp_path):
    return tmp_path / "lake"


@pytest.fixture
def make_lake(lake_folder, clock):
    """Returns a function that makes a DataLake in a temporary folder, with no built-in datasets."""
    from dsc_datalake import DataLake

    def make(**options):
        options.setdefault("add_built_in_datasets", False)
        return DataLake(root=lake_folder, clock=clock, **options)

    return make
