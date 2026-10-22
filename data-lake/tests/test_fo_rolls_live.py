"""Live checks of futures roll maps and continuous series against the real NSE archives.

Skipped by default. Run them with:  uv run pytest -m live tests/test_fo_rolls_live.py

Each call reads a 45-day warm-up, so this downloads about 130 files once: the NIFTY session
files and prior contract masters from mid-September to early November 2024, and BANKNIFTY's from
mid-November 2024 to early January 2025, plus the FO calendar.
"""

from decimal import Decimal

import pandas as pd
import pytest

from dsc_datalake import DataLake

pytestmark = pytest.mark.live


@pytest.fixture(scope="module")
def lake(tmp_path_factory):
    return DataLake(root=tmp_path_factory.mktemp("lake"))


def test_nifty_rolls_into_november_on_the_october_expiry_with_inr_pnl(lake):
    frame = lake.get_continuous_futures("NIFTY", "2024-10-28", "2024-11-04", units=75)
    rows = frame.set_index(frame["session_date"].dt.strftime("%Y-%m-%d"))
    roll = rows.loc["2024-10-31"]
    assert roll.roll and roll.held_contract_key == "NSE:FO:IDX:NIFTY:FUT:2024-10-31"
    assert roll.target_contract_key == "NSE:FO:IDX:NIFTY:FUT:2024-11-28"
    assert roll.contracts_held == 3.0 and roll.value_per_price_unit == 1.0
    move = Decimal(repr(float(roll.settlement_price))) - Decimal(repr(float(roll.reference_price)))
    assert roll.pnl_inr == (move * 75).quantize(Decimal("0.01"))  # exact, not a float
    assert (frame["state_basis"] == "canonical").all() and frame["pnl_inr"].notna().all()
    after = rows.loc["2024-11-04"]
    assert after.held_contract_key == "NSE:FO:IDX:NIFTY:FUT:2024-11-28"


def test_banknifty_futures_redated_on_1_jan_2025_continue_the_position(lake):
    frame = lake.get_fo_roll_map("BANKNIFTY", "2025-01-01", "2025-01-03")
    rows = frame.set_index(frame["session_date"].dt.strftime("%Y-%m-%d"))
    linked = rows.loc["2025-01-02"]
    assert linked.link == "expiry_revised" and linked.link_status == "reviewed"
    assert linked.link_evidence == "NSE/FAOP/65336"
    assert linked.held_contract_key == "NSE:FO:IDX:BANKNIFTY:FUT:2025-01-30"
    assert pd.isna(linked.break_reason)
