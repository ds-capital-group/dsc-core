"""DSC-75: every NSE dataset has a named owner and recorded, reviewable usage rights.

These tests check that the decision is *recorded*. They can't check whether it is legally right:
that needs written permission, a licence or advice, as the ticket says.

When the ticket is done, update the assertions in `test_registry.py` that say `license is None`
for NSE datasets: they record today's unresolved state and will fail.
"""

from pathlib import Path

import pytest
from quant_readiness_fixtures import blocked_by

from dsc_datalake import load_registry
from dsc_datalake.registry import unresolved_governance

ROOT = Path(__file__).parent.parent
PLACEHOLDERS = {"", "none", "tbd", "todo", "unknown", "unassigned", "unverified", "n/a"}


def nse_datasets() -> list[str]:
    """Catalogue entries filled from NSE, directly or from another NSE dataset."""
    entries = load_registry().values()
    sources = {e.dataset_id: str(e.metadata["source"] or "").lower() for e in entries}
    # Yahoo's datasets only mention NSE, to point at it.
    return sorted(n for n, s in sources.items() if "nse_" in s and not s.startswith("yahoo"))


def recorded(value) -> bool:
    return isinstance(value, str) and value.strip().lower() not in PLACEHOLDERS


def test_the_nse_datasets_are_found():
    found = set(nse_datasets())
    assert {
        "nse_cm_bhavcopy",
        "nse_equity_daily_prices",
        "exchange_calendar",
        "security_master",
        "corporate_action_observations",
        "futures_prices",
        "options_prices",
    } <= found
    assert not {"stock_daily_prices", "kalshi_minute_candles", "crypto_15m_candles"} & found


@blocked_by("DSC-75", "no NSE dataset has an owner")
@pytest.mark.parametrize("name", nse_datasets())
def test_every_nse_dataset_has_a_named_owner(name):
    assert recorded(load_registry()[name].metadata["owner"])


@blocked_by("DSC-75", "no NSE dataset has recorded usage rights")
@pytest.mark.parametrize("name", nse_datasets())
def test_every_nse_dataset_has_recorded_usage_rights(name):
    entry = load_registry()[name]
    assert recorded(entry.metadata["license"])
    reference = entry.evidence.get("rights", "").split("#")[0]
    assert reference and (ROOT / reference).is_file(), "evidence['rights'] must name a real file"


@blocked_by("DSC-75", "owner, licence and rights evidence are all missing")
@pytest.mark.parametrize("name", nse_datasets())
def test_the_librarys_own_governance_check_is_satisfied(name):
    """`status` is left out: becoming Ready needs more than rights."""
    missing = [m for m in unresolved_governance(load_registry()[name]) if "status=" not in m]
    assert missing == []
