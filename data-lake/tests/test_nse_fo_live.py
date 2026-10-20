"""Live checks of NSE F&O contract terms against the real NSE archives and circulars.

Skipped by default. Run them with:  uv run pytest -m live tests/test_nse_fo_live.py

About ten small downloads: two sessions around the RELIANCE bonus (bhavcopy plus the prior
contract master each), the 2024 FO calendar and two reviewed circulars.
"""

import hashlib

import pytest

from dsc_datalake import DataLake, fo_notional, requires_delivery
from dsc_datalake.sources.nse_fo_evidence import RELIANCE_BONUS_STRIKES, TUESDAY_EXPIRY
from dsc_datalake.sources.nse_http import NseHttp

pytestmark = pytest.mark.live


@pytest.fixture(scope="module")
def lake(tmp_path_factory):
    return DataLake(root=tmp_path_factory.mktemp("lake"))


def test_expired_nifty_future_has_dated_terms(lake):
    found = lake.find_fo_contracts("NIFTY", "2024-10-25", instrument="FUTIDX")
    assert list(found["trading_symbol"]) == ["NIFTY24OCTFUT", "NIFTY24NOVFUT", "NIFTY24DECFUT"]
    spec = lake.get_fo_contract_specs(found.head(1), "2024-10-25")
    row = spec.iloc[0]
    assert (row.units_per_contract, row.lot_status) == (25, "verified_master_and_session")
    assert str(row.tick_size) == "0.05" and row.settlement_method == "cash"
    assert row.expiry_rule_status == "matches_reviewed_rule"
    assert fo_notional(spec, 24000) == 600000 and requires_delivery(spec) is False


def test_reliance_bonus_adjustment_is_linked_to_the_circular(lake):
    coverage = lake.fo_contract_coverage("RELIANCE", "2024-10-25", "2024-10-28")
    changes = coverage.amendments
    strikes = changes[changes["relation"] == "strike_adjusted"]
    assert len(strikes) > 0 and set(strikes["status"]) == {"reviewed"}
    futures = changes[(changes["relation"] == "same_contract")]
    assert set(zip(futures["before"], futures["after"], strict=True)) == {("250", "500")}


def test_reviewed_circular_hashes_still_match():
    http = NseHttp()
    for circular in (RELIANCE_BONUS_STRIKES, TUESDAY_EXPIRY):
        raw = http.get(circular.url, accept="*/*", what=circular.ref)
        assert hashlib.sha256(raw).hexdigest() == circular.sha256
