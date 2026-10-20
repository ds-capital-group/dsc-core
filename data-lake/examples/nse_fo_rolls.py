"""NSE futures roll maps, continuous series and roll-day PnL, decided only from earlier sessions.

Talks to NSE: `uv run python examples/nse_fo_rolls.py [lake-folder]`. Each `# %%` block is one
notebook cell. Every call reads a 45-day warm-up before its start, so the first run downloads
about 60 session files and their prior contract masters (mid-September to end-November 2024)
plus the FO calendar, spaced at least a second apart; later runs read everything from storage.
"""

# %% A lake and logging, so you can see what is downloaded and what comes from storage.
import logging
import sys

from dsc_datalake import DataLake

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
logging.getLogger("dsc_datalake").addFilter(
    lambda record: getattr(record, "event", "") != "governance_unverified"
)
root = sys.argv[1] if len(sys.argv) > 1 else None  # default: DSC_DATALAKE_ROOT or ~/lake-data
lake = DataLake(root=root)
SHOW = ["session_date", "held_contract_key", "roll", "target_contract_key", "trigger"]

# %% Hold the nearest NIFTY future and roll on its expiry session (sessions_before=0). Each row
# is the contract held at the session's open; `roll` switches at that session's settlement.
rolls = lake.get_fo_roll_map("NIFTY", "2024-10-21", "2024-11-29")
print(rolls.loc[rolls["roll"], SHOW + ["decision_session", "state_basis"]])

# %% Roll two trading sessions before expiry, counted with the FO calendar as NSE had
# published it by the decision day (sessions_left_min/max show the bounds).
early = lake.get_fo_roll_map("NIFTY", "2024-10-21", "2024-11-29", sessions_before=2)
print(early.loc[early["roll"], SHOW + ["sessions_left_min", "sessions_left_max"]])

# %% Roll when the next contract's open interest (in contracts) crosses the held one's, decided
# from the previous session's file, with the expiry rule as the backstop.
by_oi = lake.get_fo_roll_map("NIFTY", "2024-10-21", "2024-11-29", rule="open_interest")
print(by_oi.loc[by_oi["roll"], SHOW + ["held_oi_contracts", "target_oi_contracts"]])

# %% A continuous series with PnL at a constant 75 underlying units (3 contracts of 25). PnL is
# per leg at settlement prices; the gap between the two contracts on a roll is roll_basis_points,
# never PnL. Everything is a theoretical settlement rebalance, not a fill.
series = lake.get_continuous_futures(
    "NIFTY", "2024-10-21", "2024-11-29", units=75, adjustment="difference"
)
print(
    series[
        ["session_date", "held_contract_key", "settlement_price", "pnl_points", "pnl_inr",
         "roll_basis_points", "continuous_price", "contracts_held"]
    ].tail(12)
)  # fmt: skip
print("total PnL (INR):", round(series["pnl_inr"].sum(), 2), series.attrs["execution_model"])

# %% Back-adjust to the last session knowingly: the forward-anchored series minus that day's
# offset equals the actual contract's price there.
last = series.iloc[-1]
back = series["continuous_price"] - last["adjustment_offset"]
print("back-adjusted last value:", back.iloc[-1], "actual:", last["settlement_price"])

# %% A pin reproduces the series offline later. Pin from start - 45 days to cover the warm-up.
pin = lake.snapshot_fo_contracts("2024-09-06", "2024-11-29")
same = lake.get_continuous_futures(
    "NIFTY", "2024-10-21", "2024-11-29", units=75, adjustment="difference", snapshot_id=pin
)
print("pinned equal:", same.equals(series))
