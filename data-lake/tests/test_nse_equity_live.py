"""Live checks of canonical NSE equity bars against the real NSE archives.

Skipped by default. Run them with:  uv run pytest -m live tests/test_nse_equity_live.py

Two sessions either side of the legacy/UDiFF switch, one stock, one shared download each.
"""

import pytest

from dsc_datalake import DataLake

pytestmark = pytest.mark.live


@pytest.fixture
def lake(tmp_path):
    return DataLake(root=tmp_path / "lake")


def test_both_file_formats_give_the_same_raw_bar_shape(lake):
    bars = lake.get_nse_equity_prices(["RELIANCE", "TCS"], "2024-07-05", "2024-07-08")
    reliance = bars[bars["query"] == "RELIANCE"].set_index("date")
    assert reliance["file_format"].tolist() == ["legacy", "udiff"]  # 6-7 Jul: weekend, no file
    assert set(reliance["isin"]) == {"INE002A01018"} and set(reliance["series"]) == {"EQ"}
    # The UDiFF previous close is the legacy file's close: one security, one raw basis.
    assert reliance.loc["2024-07-08", "prev_close"] == reliance.loc["2024-07-05", "close"]
    assert (bars["volume"] > 0).all() and (bars["turnover"] > bars["volume"]).all()
    assert len(lake.summary("nse_cm_bhavcopy")) == 2


def test_an_etf_in_series_eq_is_not_an_equity_share(lake):
    coverage = lake.nse_equity_coverage(["NIFTYBEES", "INFY"], "2024-07-08", "2024-07-08")
    status = coverage.instruments.set_index("query")["instrument_status"]
    assert status["NIFTYBEES"] == "excluded_not_equity" and status["INFY"] == "present"
