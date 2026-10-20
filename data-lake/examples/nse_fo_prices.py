"""NSE F&O daily prices: bars for expired contracts, terms per session, coverage, pins.

Talks to NSE: `uv run python examples/nse_fo_prices.py [lake-folder]`. Each `# %%` block is one
notebook cell. The first run downloads about a dozen whole-market files (one F&O bhavcopy per
session used below, the prior contract masters where terms are asked for, and the 2024 FO
calendar), spaced at least a second apart; later runs read everything from the lake folder.
"""

# %% A lake and logging, so you can see what is downloaded and what comes from storage.
import logging
import sys

from dsc_datalake import DataLake, fo_notional

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
logging.getLogger("dsc_datalake").addFilter(
    lambda record: getattr(record, "event", "") != "governance_unverified"
)
root = sys.argv[1] if len(sys.argv) > 1 else None  # default: DSC_DATALAKE_ROOT or ~/lake-data
lake = DataLake(root=root)

# %% Daily bars of an expired future, through its expiry session. One bhavcopy per session is
# downloaded and shared by every contract; no contract master is needed for prices.
future = "NSE:FO:IDX:NIFTY:FUT:2024-10-31"
bars = lake.get_fo_prices("NIFTY", "2024-10-25", "2024-10-31", contracts=[future])
print(bars[["session_date", "open", "high", "low", "close", "settlement_price", "expiry_session"]])
print(bars[["contracts_traded", "turnover_inr", "open_interest_contracts", "session_lot"]])

# %% The same bars with each session's terms (lot, multiplier, settlement method) from the
# contract master NSE generated before that session, so a lot change shows on the right day.
with_terms = lake.get_fo_prices(
    "NIFTY", "2024-04-25", "2024-04-26", contracts=["NSE:FO:IDX:NIFTY:FUT:2024-05-30"],
    with_specs=True,
)  # fmt: skip
print(with_terms[["session_date", "close", "units_per_contract", "lot_evidence"]])
last = with_terms.iloc[-1]
print("notional of 1 contract at its close:", fo_notional(last, last.close))

# %% A call and a put on their expiry session. NSE's settlement field there is the underlying's
# settlement price, so it is reported as underlying_settlement_price, not as the premium.
expiring = lake.get_fo_prices(
    "NIFTY", "2024-10-31", "2024-10-31", expiry="2024-10-31", strike=24500
)
print(expiring[["contract_key", "close", "settlement_price", "underlying_settlement_price"]])

# %% Untraded contracts have no traded price: NSE lists them with zero open/high/low and the
# previous close carried forward; the bar keeps only the settlement price.
chain = lake.get_fo_prices("NIFTY", "2024-10-25", "2024-10-25", instrument="OPTIDX")
untraded = chain[chain["bar_status"] == "no_trades_reported"]
print(len(untraded), "untraded of", len(chain))
print(untraded[["contract_key", "close", "prev_close", "settlement_price", "quality_flags"]].head())

# %% What the lake can prove: market files per day, and gaps per contract inside its span.
coverage = lake.fo_price_coverage("NIFTY", "2024-10-25", "2024-10-31", contracts=[future])
print(coverage.summary)
print(coverage.sessions[["date", "calendar_status", "file_status", "file_format"]])
print(coverage.contracts[["contract_key", "first_observed", "last_observed", "contract_complete"]])
print(*coverage.limitations, sep="\n")

# %% Reopen the lake offline, then pin the files and read the same bars back from the pin.
restarted = DataLake(root=root)
again = restarted.get_fo_prices(
    "NIFTY", "2024-10-25", "2024-10-31", contracts=[future], cache="offline"
)
assert again.equals(bars)
pin = lake.snapshot_fo_contracts("2024-10-25", "2024-10-31")
pinned = lake.get_fo_prices(
    "NIFTY", "2024-10-25", "2024-10-31", contracts=[future], snapshot_id=pin
)
assert pinned.equals(bars)
