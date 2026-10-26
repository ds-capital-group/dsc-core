"""Corporate actions, adjustment factors and entitlements for one NSE stock.

Talks to NSE (and Yahoo for the last step): `uv run python examples/corporate_actions.py`.
The first run downloads one NSE action/announcement pair and one bhavcopy per dividend
ex-date; later runs on the same day read everything from the lake.
"""

import logging

from dsc_datalake import DataLake, UnresolvedAdjustmentError, holding_entitlements

logging.basicConfig(level=logging.INFO)
lake = DataLake()

# Issuer-level actions and security-level entitlements, by ex-date.
ledger = lake.get_corporate_action_ledger("HDFCBANK", "2019-01-01", "2025-12-31")
print(
    ledger.actions[
        ["ex_date", "action_type", "record_status", "available_at", "timestamp_confidence"]
    ]
)
print(ledger.entitlements[["ex_date", "entitlement_type", "status", "cash_amount", "share_ratio"]])

# What was known before the 2025 bonus record-date notice: point-in-time research.
known = lake.get_corporate_action_ledger(
    "HDFCBANK", "2025-01-01", "2025-12-31", known_at="2025-07-01T00:00+05:30"
)
print(f"{len(known.actions)} actions known on 1-Jul-2025")

# Per-event factors; dividends use NSE's raw previous close from the ex-date bhavcopy.
factors = lake.get_adjustment_factors(
    "HDFCBANK", "2019-01-01", "2025-12-31", convention="total_return", on_unverified_coverage="flag"
)
print(factors[["ex_date", "entitlement_type", "reference_close", "price_factor", "status"]])

# Yahoo's prices already contain splits/bonuses, so only dividends are added (no double count).
total_return = lake.get_adjusted_prices(
    "HDFCBANK", "2019-01-01", "2025-12-31", convention="total_return", on_unverified_coverage="flag"
)
print(total_return[["date", "close", "adj_close", "price_factor"]].tail())

# A rights issue or demerger without reviewed terms breaks continuity: refuse, or flag it.
try:
    lake.get_adjusted_prices("RELIANCE", "2020-01-01", "2020-12-31", convention="split_adjusted")
except UnresolvedAdjustmentError as error:
    print(error)
flagged = lake.get_adjusted_prices(
    "RELIANCE",
    "2020-01-01",
    "2020-12-31",
    convention="split_adjusted",
    on_unresolved="flag",
    on_unverified_coverage="flag",
)
print(flagged.loc[flagged["continuity_break"], ["date", "close", "adj_close"]])

# Cash and shares a holder of 100 shares received: value these with raw prices only.
print(holding_entitlements(ledger.entitlements, {"NSE:HDFCBANK": 100}))
