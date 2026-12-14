"""The quant-readiness tickets that are about what the shared lake holds (DSC-66, 67, 68, 72).

Reads the real Azure lake from `.env` or the environment: `pytest -m live tests/<this file>`.
The storage is wrapped so that every write, delete and lock is refused, and every read is
`cache="offline"`, so these tests can't change the lake or fetch from NSE. Skipped when no
Azure settings are configured.
"""

from datetime import date, timedelta

import pandas as pd
import pytest
from quant_readiness_fixtures import ReadOnlyStorage, blocked_by
from storage_backends import REAL_STORAGE_SETTINGS

from dsc_datalake import (
    AmbiguousIdentityError,
    CacheMissError,
    DataLake,
    FetchFailedError,
    Settings,
)
from dsc_datalake.revisions import revision_folder
from dsc_datalake.storage.azure_blob_storage import AzureBlobStorage

pytestmark = pytest.mark.live

PILOT_START = "2016-10-26"
FO_WARM_UP_START = "2016-09-17"
"""45 days before 1-Nov-2016, the first day of the continuous NIFTY series."""
OCTOBER_2016 = ["2016-10-26", "2016-10-27", "2016-10-28", "2016-10-30"]
REVIEWED_FO_GAPS = {date(2021, 3, 30)}
STORED_EMPTY = {date(2026, 10, 20)}
"""A market holiday with an empty equity file in the lake, so F&O rightly has none."""
FLAGGED = {"on_unverified_coverage": "flag"}
NOT_STORED = (CacheMissError, FetchFailedError)


@pytest.fixture(scope="module")
def storage():
    environment = REAL_STORAGE_SETTINGS["environment"]
    with pytest.MonkeyPatch.context() as patch:
        for name, value in environment.items():
            patch.setenv(name, value)
        settings = Settings.from_environment(REAL_STORAGE_SETTINGS["env_files"])
    if settings.azure is None:
        pytest.skip("No DSC_DATALAKE_AZURE_* settings in .env or the environment")
    return ReadOnlyStorage(AzureBlobStorage.from_settings(settings.azure))


@pytest.fixture(scope="module")
def lake(storage):
    lake = DataLake(storage=storage)
    yield lake
    assert not storage.refused, "an offline read tried to change the lake"


def sessions_of(lake, name: str) -> set[date]:
    """The stored sessions of a per-session dataset, from folder names only."""
    root = revision_folder(*lake._find(name))
    names = lake._cache.storage.list_folders(root)
    assert names, f"nothing is stored for {name}"
    return {date.fromisoformat(folder) for folder in names}


# ----- DSC-66 -----


@blocked_by("DSC-66", "the stored calendar has the previous settings", raises=NOT_STORED)
def test_the_stored_calendar_is_readable(lake):
    frame = lake.get_exchange_calendar("2025-01-01", "2025-12-31", cache="offline")
    assert set(frame["trading_status"]) == {"open", "closed"}


@blocked_by("DSC-66", "holidays are reported as missing sessions", raises=NOT_STORED)
def test_prices_across_holidays_are_readable(lake):
    bars = lake.get_equity_prices(["TCS", "INFY"], "2025-01-01", "2025-03-31", cache="offline")
    assert bars.groupby("query").size().to_dict() == {"INFY": 62, "TCS": 62}


# ----- DSC-67 -----


@blocked_by("DSC-67", "NSE's rename list isn't stored", raises=NOT_STORED)
def test_the_rename_list_is_stored(lake):
    stored = lake.summary("nse_symbol_changes")
    if stored.empty:
        raise CacheMissError("No nse_symbol_changes observation is stored")
    day = stored["stored_to"].iloc[0]
    changes = lake.get_symbol_changes(day, cache="offline")
    assert "UNITDSPR" in set(changes.loc[changes["old_symbol"] == "MCDOWELL-N", "new_symbol"])


@blocked_by("DSC-67", "NSE's rename list isn't stored", raises=NOT_STORED)
def test_a_renamed_stock_adjusts_under_its_old_symbol(lake):
    bars = lake.get_equity_prices(
        "MCDOWELL-N",
        "2024-05-02",
        "2024-05-17",
        adjust="split_adjusted",
        cache="offline",
        **FLAGGED,
    )
    assert bars["adj_close"].notna().all() and bars.attrs["ledger_symbols"] == ["UNITDSPR"]


# ----- DSC-68 -----


@blocked_by("DSC-68", "no approved ISIN link", raises=(AmbiguousIdentityError, *NOT_STORED))
@pytest.mark.parametrize(
    ("symbol", "start", "end"),
    [
        ("HDFCBANK", "2019-09-16", "2019-09-24"),
        ("BAJFINANCE", "2025-06-11", "2025-06-18"),
        ("KOTAKBANK", "2026-01-12", "2026-01-16"),
    ],
)
def test_a_stock_reads_continuously_across_its_isin_change(lake, symbol, start, end):
    bars = lake.get_equity_prices(
        symbol, start, end, adjust="split_adjusted", cache="offline", **FLAGGED
    )
    assert bars["isin"].nunique() == 2 and bars["lineage_id"].nunique() == 1
    moves = bars.sort_values("date")["adj_close"].pct_change().dropna()
    assert moves.abs().max() < 0.2, moves.tolist()


# ----- DSC-72 -----


@blocked_by("DSC-72", "late October 2016 is missing for equities")
def test_equities_cover_the_start_of_the_pilot_window(lake):
    stored = sessions_of(lake, "nse_cm_bhavcopy")
    assert [day for day in OCTOBER_2016 if date.fromisoformat(day) not in stored] == []


@blocked_by("DSC-72", "late October 2016 is missing for equities")
def test_equities_and_fo_cover_the_same_sessions(lake):
    equities = sessions_of(lake, "nse_cm_bhavcopy")
    fo = sessions_of(lake, "nse_fo_session_contracts")
    start = date.fromisoformat(PILOT_START)
    differ = {day for day in equities ^ fo if day >= start} - REVIEWED_FO_GAPS - STORED_EMPTY
    assert sorted(map(str, differ)) == []


@blocked_by("DSC-72", "F&O is missing before 26-Oct-2016")
def test_fo_covers_the_continuous_futures_warm_up(lake):
    """Or document a later first day for continuous futures and change this start."""
    fo = sessions_of(lake, "nse_fo_session_contracts")
    first = date.fromisoformat(FO_WARM_UP_START)
    stored = sum(first <= day < date(2016, 11, 1) for day in fo)
    assert stored >= 28, f"{stored} sessions stored from {first} to 31-Oct-2016"


@blocked_by("DSC-72", "the reference prices aren't stored", raises=NOT_STORED)
@pytest.mark.parametrize("symbol", ["DHFL", "HCLTECH", "MINDTREE"])
def test_factors_work_from_the_start_of_the_pilot_window(lake, symbol):
    factors = lake.get_adjustment_factors(
        symbol, PILOT_START, "2016-12-31", convention="total_return", cache="offline"
    )
    assert "applied" in set(factors["status"])


@blocked_by("DSC-72", "action lists and the calendar are older than the prices")
def test_prices_calendar_and_actions_end_together(lake):
    prices = max(sessions_of(lake, "nse_cm_bhavcopy"))
    actions = lake.summary("corporate_action_observation_log")
    calendar = lake.summary("exchange_calendar")
    old = actions[pd.to_datetime(actions["stored_to"]).dt.date < prices]
    assert old.empty, f"{len(old)} of {len(actions)} action lists are older than {prices}"
    assert pd.to_datetime(calendar["stored_to"]).dt.date.min() >= prices


@blocked_by("DSC-72", "nobody tops up the lake")
def test_prices_are_recent(lake):
    """A long weekend plus holidays is under seven days."""
    newest = max(sessions_of(lake, "nse_cm_bhavcopy"))
    assert date.today() - newest <= timedelta(days=7), f"the newest session is {newest}"
