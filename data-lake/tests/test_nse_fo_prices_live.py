"""Live checks of NSE F&O daily prices against the real NSE archives.

Skipped by default. Run them with:  uv run pytest -m live tests/test_nse_fo_prices_live.py

About eight downloads: the NIFTY October 2024 expiry week (session files and the prior contract
masters for two of its days), the 2024 FO calendar, and the same 2024 session in both formats.
"""

from datetime import date

import pandas as pd
import pytest

from dsc_datalake import DataLake
from dsc_datalake.sources.nse_fo_contracts import parse_session_file
from dsc_datalake.sources.nse_http import NseHttp

pytestmark = pytest.mark.live

FUTURE = "NSE:FO:IDX:NIFTY:FUT:2024-10-31"


@pytest.fixture(scope="module")
def lake(tmp_path_factory):
    return DataLake(root=tmp_path_factory.mktemp("lake"))


def test_expired_future_has_bars_and_terms_through_its_expiry(lake):
    bars = lake.get_fo_prices(
        "NIFTY", "2024-10-30", "2024-10-31", contracts=[FUTURE], with_specs=True
    )
    assert bars["bar_status"].tolist() == ["traded", "traded"]
    assert bars["expiry_session"].tolist() == [False, True]
    assert (bars["units_per_contract"] == 25).all() and (bars["session_lot"] == 25).all()
    assert bars["settlement_price"].notna().all() and bars["contracts_traded"].gt(0).all()
    assert bars["oi_raw_unit"].eq("underlying_units").all()


def test_expiring_options_report_the_underlying_settlement(lake):
    bars = lake.get_fo_prices(
        "NIFTY", "2024-10-31", "2024-10-31", expiry="2024-10-31", strike=24500
    )
    assert sorted(bars["option_type"]) == ["CE", "PE"]
    assert bars["settlement_price"].isna().all()
    future = lake.get_fo_prices("NIFTY", "2024-10-31", "2024-10-31", contracts=[FUTURE]).iloc[0]
    assert (bars["underlying_settlement_price"] == future.settlement_price).all()


def test_legacy_and_udiff_files_of_one_session_agree():
    http, day = NseHttp(), date(2024, 2, 29)
    frames = []
    for url, file_format in (
        (
            "https://nsearchives.nseindia.com/content/historical/DERIVATIVES/2024/FEB/"
            "fo29FEB2024bhav.csv.zip",
            "legacy",
        ),
        (
            "https://nsearchives.nseindia.com/content/fo/BhavCopy_NSE_FO_0_0_0_20240229_F_0000.csv.zip",
            "udiff",
        ),
    ):
        raw = http.get(url, accept="application/zip", what=file_format)
        frames.append(parse_session_file(raw, day=day, file_format=file_format, url=url)[0])
    legacy, udiff = (f.set_index("contract_id").sort_index() for f in frames)
    assert legacy.index.equals(udiff.index)
    for column in ("close", "settlement_price", "volume", "open_interest", "change_in_oi"):
        pd.testing.assert_series_equal(legacy[column], udiff[column], check_names=False)
