"""Official NSE daily equity prices: query, inspect, reuse, check coverage, pin and adjust.

Talks to NSE: `uv run python examples/nse_equity_prices.py [lake-folder]`. Each `# %%` block
is one notebook cell. The first run downloads one bhavcopy per NSE session in the windows
below (about a dozen files, spaced at least a second apart) and the CM calendar for 2024;
later runs read everything from the lake folder.
"""

# %% A lake and logging, so you can see what is downloaded and what comes from storage.
import logging
import sys

from dsc_datalake import DataLake, raw_prices_for_adjustment

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
logging.getLogger("dsc_datalake").addFilter(
    lambda record: getattr(record, "event", "") != "governance_unverified"
)
root = sys.argv[1] if len(sys.argv) > 1 else None  # default: DSC_DATALAKE_ROOT or ~/lake-data
lake = DataLake(root=root)

# %% Two equities over a short range (both days included). Weekends are closed in the CM
# calendar, so their files are never requested.
bars = lake.get_nse_equity_prices(["RELIANCE", "TCS"], "2024-10-21", "2024-10-31")
print(bars[["query", "date", "symbol", "series", "isin", "open", "close", "volume"]])

# %% What the columns mean. Prices are NSE's own, unadjusted. Units travel with the frame.
print(bars.attrs["units"])  # INR per share; volume in shares; turnover in INR
row = bars.iloc[0]
print(row[["exchange", "segment", "currency", "granularity", "price_basis", "bar_status"]])
print(row[["session_open_utc", "session_close_utc", "calendar_status", "session_type"]])
print(row[["evidence_url", "evidence_sha256", "revision_id", "fetched_at", "available_at"]])
# available_at is when this lake committed the file (availability_basis="lake_commit"), not
# when NSE published it; a file downloaded today is not "known" in 2024.

# %% Another stock from the same, already stored session files: no new download.
before = len(lake.summary("nse_cm_bhavcopy"))
infy = lake.get_nse_equity_prices("INFY", "2024-10-21", "2024-10-31")
assert len(lake.summary("nse_cm_bhavcopy")) == before
print(infy[["date", "close", "prev_close", "trades", "quality_flags"]])

# %% After a restart: a new lake object on the same folder, reading offline (never fetches).
restarted = DataLake(root=root)
offline = restarted.get_nse_equity_prices(
    ["RELIANCE", "TCS"], "2024-10-21", "2024-10-31", cache="offline"
)
assert offline.equals(bars)

# %% Coverage: which days had files, and where each instrument was present. HDFC merged into
# HDFCBANK in July 2023, so it is absent from every valid file here. Absent is not "zero".
coverage = lake.nse_equity_coverage(["RELIANCE", "HDFC"], "2024-10-21", "2024-11-03")
print(coverage.sessions[["date", "calendar_status", "session_type", "file_status"]])
print(
    coverage.summary[
        ["query", "valid_files", "present_sessions", "absent_sessions", "unresolved_sessions"]
        + ["failed_sessions", "first_observed_date", "last_observed_date", "identity_status"]
    ]
)
for note in coverage.limitations:
    print("-", note)

# %% A rename: by ISIN follows ZOMATO -> ETERNAL (9-Apr-2025); the literal symbol does not.
renamed = lake.get_nse_equity_prices("INE758T01015", "2025-04-07", "2025-04-09", by="isin")
print(renamed[["date", "symbol", "isin", "instrument_id", "close"]])
print(lake.get_nse_equity_prices("ZOMATO", "2025-04-07", "2025-04-09")["date"].tolist())

# %% Pin the stored session files and the calendar, then reproduce the result from the pin.
pin = lake.snapshot_nse_equity_prices("2024-10-21", "2024-10-31")
pinned = lake.get_nse_equity_prices(
    ["RELIANCE", "TCS"], "2024-10-21", "2024-10-31", snapshot_id=pin
)
assert pinned.equals(lake.get_nse_equity_prices(["RELIANCE", "TCS"], "2024-10-21", "2024-10-31"))
print(lake.snapshot_info(pin)["components"])
# Only the current and one previous revision of each session file is kept: after a pinned
# file is refreshed twice, reading the pin raises HistoryUnavailableError instead of
# returning newer data.

# %% Optional research adjustment with the existing factor engine. RELIANCE's 1:1 bonus had
# its ex-date on 28-Oct-2024: raw prices halve; split-adjusted ones don't. Raw columns stay.
reliance = bars[bars["query"] == "RELIANCE"]
adjusted = lake.get_adjusted_prices(
    "RELIANCE",
    "2024-10-21",
    "2024-10-31",
    prices=raw_prices_for_adjustment(reliance),
    price_basis="raw",
    convention="split_adjusted",
    on_unverified_coverage="flag",  # read action_coverage: nothing is verified yet
)
print(adjusted[["date", "close", "adj_close", "price_factor", "price_basis"]])
