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


def pytest_configure(config):
    """Hide the developer's `.env` and Azure variables before any fixture of any scope runs, so
    no test can read them or touch real storage. `test_azure_live.py` gets them from
    `storage_backends.REAL_STORAGE_SETTINGS`, saved here first."""
    import os

    import storage_backends

    from dsc_datalake import settings

    storage_backends.REAL_STORAGE_SETTINGS.update(
        environment={k: v for k, v in os.environ.items() if k.startswith("DSC_DATALAKE_AZURE_")},
        env_files=settings.env_files(),
    )
    config._dsc_saved_environment = {
        k: v for k, v in os.environ.items() if k.startswith("DSC_DATALAKE_")
    }
    for name in config._dsc_saved_environment:
        if name.startswith("DSC_DATALAKE_AZURE_"):
            del os.environ[name]
    os.environ["DSC_DATALAKE_ENV_FILE"] = ""
    config._dsc_project_folder = settings.PROJECT_FOLDER
    settings.PROJECT_FOLDER = None


def pytest_unconfigure(config):
    import os

    from dsc_datalake import settings

    saved = getattr(config, "_dsc_saved_environment", None)
    if saved is None:
        return
    for name in [n for n in os.environ if n.startswith("DSC_DATALAKE_")]:
        del os.environ[name]
    os.environ.update(saved)
    settings.PROJECT_FOLDER = config._dsc_project_folder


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
