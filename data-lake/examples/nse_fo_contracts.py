"""NSE F&O contract specifications: discover, resolve, read dated terms, calculate, pin.

Talks to NSE: `uv run python examples/nse_fo_contracts.py [lake-folder]`. Each `# %%` block is
one notebook cell. The first run downloads about a dozen whole-market files (one F&O bhavcopy
and one contract master per session used below, the FO calendars for 2015 and 2024 and one CM
bhavcopy), spaced at least a second apart; later runs read everything from the lake folder.
"""

# %% A lake and logging, so you can see what is downloaded and what comes from storage.
import logging
import sys

from dsc_datalake import DataLake, fo_notional, fo_premium_value, fo_tick_value, requires_delivery

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
logging.getLogger("dsc_datalake").addFilter(
    lambda record: getattr(record, "event", "") != "governance_unverified"
)
root = sys.argv[1] if len(sys.argv) > 1 else None  # default: DSC_DATALAKE_ROOT or ~/lake-data
lake = DataLake(root=root)

# %% Discover an expired future. Session 25-Oct-2024 is read from its own F&O bhavcopy and from
# the contract master NSE generated at the end of 24-Oct (the terms loaded before trading).
futures = lake.find_fo_contracts("NIFTY", "2024-10-25", instrument="FUTIDX")
print(futures[["contract_key", "token", "trading_symbol", "in_session_file", "master_file_date"]])
october = futures.iloc[0]  # NIFTY October 2024 future, expired on 31-Oct-2024

# %% Resolve its dated aliases. A token or trading symbol only means something on a date: NSE
# reused token 35089 for a BANKNIFTY future in June 2024 and a NIFTY future in October 2024.
contract = lake.resolve_fo_contract("NIFTY24OCTFUT", "2024-10-25")
assert contract == lake.resolve_fo_contract(int(october.token), "2024-10-25")
print(contract.contract_id, contract.contract_key, contract.expiry_date)

# %% Its specifications on that session. Every field has a status; unproven fields are null.
spec = lake.get_fo_contract_specs(contract, "2024-10-25")
print(
    spec.iloc[0][
        [
            "units_per_contract",  # market lot: units of the index per contract
            "lot_status",
            "lot_evidence",
            "value_per_price_unit",  # INR per index point per unit
            "tick_size",
            "settlement_method",
            "expiry_date",
            "expiry_rule_status",
            "last_trading_date",
            "last_trading_time_local",
            "final_settlement_status",  # not ingested: never guessed
            "unresolved_fields",
        ]
    ]
)

# %% Lot size and expiry under two historical dates: NSE/FAOP/61415 cut the NIFTY lot from 50
# to 25 for every contract trading from 26-Apr-2024, on the same contract and token.
may = "NSE:FO:IDX:NIFTY:FUT:2024-05-30"
for day in ("2024-04-25", "2024-04-26"):
    row = lake.get_fo_contract_specs(may, day).iloc[0]
    print(day, row.units_per_contract, row.lot_status, row.lot_evidence, row.expiry_date.date())

# %% A call and a put on a stock. Stock options are physically settled and European; the
# underlying's ISIN-scoped ID comes from that session's CM bhavcopy, never today's list.
options = lake.find_fo_contracts("RELIANCE", "2024-10-25", expiry="2024-10-31", strike="2960")
pair = lake.get_fo_contract_specs(options, "2024-10-25")
print(pair[["contract_key", "option_side", "exercise_style", "units_per_contract"]])
print(pair[["settlement_method", "delivery_status", "underlying_id", "underlying_isin"]])

# %% Notional and tick value, only from resolved terms (they raise instead of assuming a lot).
print("notional of 2 contracts at 24,500:", fo_notional(spec, 24500, contracts=2))
print("one tick on 2 contracts:", fo_tick_value(spec, contracts=2))
call = pair[pair["option_side"] == "call"]
print("premium cash value of 1 call at 12.50:", fo_premium_value(call, "12.50"))  # not delta
print("index future goes to delivery?", requires_delivery(spec))  # False: cash settled
print("stock option goes to delivery?", requires_delivery(call))  # True: physical

# %% Unresolved coverage. 2015 has only the legacy bhavcopy: no lot, tick or settlement, so the
# specs say so and the calculations refuse them.
old = lake.find_fo_contracts("NIFTY", "2015-06-25", instrument="FUTIDX")
legacy = lake.get_fo_contract_specs(old.head(1), "2015-06-25")
print(legacy.iloc[0][["lot_status", "tick_status", "settlement_status", "spec_status"]])
coverage = lake.fo_contract_coverage("NIFTY", "2024-04-25", "2024-04-26", instrument="FUTIDX")
print(coverage.sessions[["date", "session_file_status", "master_file_date", "master_file_status"]])
print(coverage.amendments[["token", "relation", "field", "before", "after", "evidence"]])
print(coverage.unresolved[["contract_key", "field", "reason", "sessions"]])
print(*coverage.limitations, sep="\n")

# %% Reopen the lake offline: nothing is downloaded, the answer is the same.
restarted = DataLake(root=root)
again = restarted.get_fo_contract_specs(contract, "2024-10-25", cache="offline")
assert again.equals(spec)

# %% Pin the files, calendar and evidence version, then reproduce the specs from the pin.
pin = lake.snapshot_fo_contracts("2024-10-25", "2024-10-25")
pinned = lake.get_fo_contract_specs(contract, "2024-10-25", snapshot_id=pin)
assert pinned["units_per_contract"].equals(spec["units_per_contract"])
print(lake.snapshot_info(pin)["components"])
