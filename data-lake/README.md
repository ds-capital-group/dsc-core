# data-lake (`dsc_datalake`)

A Python library that gives you data without making you think about where it comes from.

You ask for data. If it's already stored, you get it straight from storage. If it isn't, the library logs a
cache miss, fetches only the missing part from the data source, stores it, and returns it.

The library stores data on this computer (or in Azure Blob Storage) and comes with daily prices and corporate actions for Indian
stocks (NSE and BSE) from Yahoo Finance, official unadjusted NSE daily equity prices built from
NSE's bhavcopy files, dated NSE futures and options contract specifications, plus official NSE
identity, calendar and corporate-action evidence. Any
other kind of data can be added: mutual fund NAVs, transactions, reference lists, and so on.

For the full guide, see [`docs/usage.md`](docs/usage.md). To change the library, start with
[`docs/implementation.md`](docs/implementation.md), which explains how it's built and why.

## Setup

The library is developed in WSL (Ubuntu) with [uv](https://docs.astral.sh/uv/). From this folder:

```bash
uv sync          # creates .venv and installs everything
uv run pytest    # runs the tests
```

To use it from another project in this repo, add it as a path dependency, e.g.
`uv add --editable ../data-lake`.

## Live-source examples

For an offline demo with no vendor data, start with the [synthetic quickstart](../README.md#try-it-with-synthetic-data). The examples below may contact external sources.

```python
import logging
from dsc_datalake import DataLake, to_wide

logging.basicConfig(level=logging.INFO)  # see cache misses and saves

lake = DataLake(root="./lake-data")  # explicitly use a local cache

prices = lake.get_equity_prices(["RELIANCE", "TCS", "INFY"], start="2024-01-01", end="2024-12-31")
closes = to_wide(prices, "close")  # official NSE closes, one column per stock
```

The first time, the lake fetches the NSE session files it doesn't have and logs `cache_miss`
and `cache_saved` lines. The second time nothing is fetched (`cache_hit` lines are logged at
DEBUG level). Each session file is shared by every symbol.

`examples/quickstart.py` shows the cache at work with Yahoo prices:
`uv run python examples/quickstart.py`.

**Upgrading from 0.1:** `get_stock_prices` is now a deprecated alias of `get_equity_prices`
and the old Yahoo behaviour is `get_yahoo_prices`. See "Migrating to `get_equity_prices`" in
[docs/usage.md](docs/usage.md).

### More things you can do

```python
# The general form works for every dataset.
prices = lake.get(
    "stock_daily_prices", keys=["RELIANCE", "BSE:INFY"], start="2015-01-01", end="2025-12-31"
)

# Adjusted for splits, bonuses and dividends. Nobody has reviewed these action lists yet,
# so the rows are labelled in `action_coverage` and a warning says so; "raise" refuses them.
prices = lake.get_equity_prices(["TCS"], "2020-01-01", "2024-12-31", adjust="total_return")

# Yahoo prices (BSE symbols too), already split- and bonus-adjusted by Yahoo.
yahoo = lake.get_yahoo_prices(["TCS", "BSE:INFY"], start="2020-01-01", end="2024-12-31")

# Dividends and splits.
actions = lake.get("stock_corporate_actions", keys="RELIANCE", start="2015-01-01", end="2025-12-31")

# Never fetch: only use what's stored (good for repeatable backtests).
prices = lake.get_equity_prices(["TCS"], start="2024-01-01", end="2024-12-31", cache="offline")

# Many stocks at once, carrying on if some fail.
symbols = ["RELIANCE", "TCS", "HDFCBANK", "INFY", "M&M", "BAJAJ-AUTO"]
prices = lake.get_equity_prices(symbols, start="2024-01-01", end="2024-12-31", on_error="skip")

lake.refresh("stock_daily_prices", keys="INFY")  # fetch again what's stored for INFY
lake.delete("stock_daily_prices", keys="INFY")  # remove what's stored for INFY
lake.summary("stock_daily_prices")  # a table of what's stored
lake.list_datasets()  # every dataset and its source
```

## Official NSE daily equity prices

```python
bars = lake.get_nse_equity_prices(["RELIANCE", "TCS"], "2024-10-21", "2024-10-31")
eternal = lake.get_nse_equity_prices("INE758T01015", "2025-04-07", "2025-04-09", by="isin")
coverage = lake.nse_equity_coverage(["RELIANCE", "HDFC"], "2024-10-21", "2024-11-03")
pin = lake.snapshot_nse_equity_prices("2024-10-21", "2024-10-31")
```

NSE's own unadjusted end-of-day prices (INR per share, volume in shares, turnover in INR) with
the published symbol, series and ISIN, session hours, the original file's URL and SHA-256, and
when this lake committed it. Each session's whole-market file is downloaded once and shared by
every stock, query and process; closed days are never requested. By default only equity shares
in series `EQ`, `BE` and `BZ` are returned (ETFs in `EQ` are left out by their ISIN). `by="isin"`
follows a rename; a symbol that carried two ISINs raises instead of being joined. Failed or
missing sessions raise; days the calendar can't vouch for are reported, never filled. This is
separate from the Yahoo prices above, which are provider-adjusted. See the
[NSE price guide](docs/usage.md#official-nse-daily-equity-prices) and
`examples/nse_equity_prices.py`.

## NSE futures and options contracts

```python
from dsc_datalake import fo_notional

futures = lake.find_fo_contracts("NIFTY", "2024-10-25", instrument="FUTIDX")  # incl. expired
spec = lake.get_fo_contract_specs("NIFTY24OCTFUT", "2024-10-25")
fo_notional(spec, 24500, contracts=2)  # Decimal('1225000'); raises if the lot is unproven
coverage = lake.fo_contract_coverage("RELIANCE", "2024-10-25", "2024-10-28")  # amendments
```

The terms a contract traded under on a session (market lot, value per point, tick, cash or
physical settlement, exercise style, expiry checked against dated rules and the FO calendar,
last trading time) come from NSE's dated contract master for the previous session and that
session's F&O bhavcopy, each downloaded once and shared by every contract. Contract IDs come
from published terms (`NSE:FO:IDX:NIFTY:FUT:2024-12-26`); tokens and trading symbols are dated
aliases. Lot, tick and settlement are proven from 6-Feb-2024; earlier sessions give identity
only, and anything unproven is null with its reason. See the
[F&O guide](docs/usage.md#nse-futures-and-options-contracts) and `examples/nse_fo_contracts.py`.

## NSE futures and options daily prices

```python
bars = lake.get_fo_prices(
    "NIFTY", "2024-10-25", "2024-10-31"
)  # every NIFTY contract, incl. expired
bars = lake.get_fo_prices(
    "NIFTY",
    "2024-10-25",
    "2024-10-31",
    contracts=["NSE:FO:IDX:NIFTY:FUT:2024-10-31"],
    with_specs=True,
)
coverage = lake.fo_price_coverage("NIFTY", "2024-10-25", "2024-10-31")  # never raises for gaps
```

Official, unadjusted daily bars for NSE index and stock futures and options from the same F&O
bhavcopy the contract calls use (one download per session, no contract master unless
`with_specs=True`). Untraded contracts get no traded price, a zero futures settlement is NaN, an
expiring option's settlement field (the underlying's price) is `underlying_settlement_price`,
and open interest in contracts needs the session's own lot (from 2024). See the
[F&O price guide](docs/usage.md#nse-futures-and-options-daily-prices) and
`examples/nse_fo_prices.py`.

## NSE futures rolls and continuous series

```python
rolls = lake.get_fo_roll_map("NIFTY", "2024-10-21", "2024-11-29", sessions_before=2)
by_oi = lake.get_fo_roll_map("NIFTY", "2024-10-21", "2024-11-29", rule="open_interest")
series = lake.get_continuous_futures(
    "NIFTY", "2024-10-21", "2024-11-29", units=75, adjustment="difference"
)  # 75 underlying units throughout; PnL per leg at NSE's settlement prices
```

Which future to hold on each session and when to switch, decided only from the previous
session's file and the FO calendar as published by then: N trading sessions before the last
trading date, or an open-interest crossover in contracts with that backstop. A 45-day warm-up
makes rows independent of `start`; every session with a file is a row; reviewed re-datings
continue the position; a contract that can't be continued restarts on an explicit row. Pins
(not `as_of`) reproduce results, because they record the roll and evidence versions. Continuous prices are forward-anchored, PnL
never includes the roll basis, and everything is a theoretical settlement rebalance, never a
fill. Continuous series and PnL are for index futures only (stock adjustments: DSC-43). See the
[rolls guide](docs/usage.md#nse-futures-roll-maps-and-continuous-series) and
`examples/nse_fo_rolls.py`.

## Equity security identities

```python
master = lake.get_security_master()  # current NSE list, fetched on demand once per requested date
day = master["observation_date"].iloc[0].date()
identity = lake.resolve_security("RELIANCE", on=day)
print(identity.instrument_id, identity.listing_id, identity.isin)
```

This is dated reference evidence for daily research. ISIN-scoped IDs survive a ticker rename
when ISIN is unchanged; venue listings have separate IDs. Current lists cannot establish old
aliases, historical universes or issuer links. Missing historical observation dates fail rather
than using today's constituents. The [full identity guide](docs/usage.md#equity-identities-and-dated-reference-observations)
describes nulls, validity/knowledge time, raw change evidence and pending DSC-27 work. Read its
[guidelines](docs/usage.md#guidelines-for-using-identities) before building on the IDs.

## NSE trading sessions

```python
sessions = lake.get_exchange_calendar("2024-01-01", "2024-12-31", segments="CM")
report = lake.daily_completeness(["TCS", "INFY"], "2024-10-01", "2024-10-31")
```

One row per segment (`CM` equities, `FO` futures and options) and India date: `open`,
`closed` or `unknown`, local and UTC open/close, settlement holidays, NSE publication times and
the evidence used. Whole years are fetched once from NSE's holiday lists and reused by every
instrument. Weekend, Budget-day and Muhurat sessions and changed hours come from hand-reviewed
circulars for 2019-01-01 to 2026-10-19; outside that window weekends and Muhurat days are
`unknown`, never assumed closed. `daily_completeness` separates closed days, sessions not yet
published and missing bars, without inferring suspensions. Daily NSE prices wait for the
session close, and `lake.expiry_session("MIDCPNIFTY", "2024-01-22")` returns where a holiday
expiry actually fell, with its circular. `lake.next_session(published_at)` gives the first
session after an event such as after-close earnings, so a backtest never buys at a close that
predates the news. See the
[calendar guide](docs/usage.md#exchange-calendar-and-trading-sessions).

## Corporate actions and adjustment factors

```python
ledger = lake.get_corporate_action_ledger("HDFCBANK", "2019-01-01", "2025-12-31")
factors = lake.get_adjustment_factors(
    "HDFCBANK", "2019-01-01", "2025-12-31", convention="total_return"
)
prices = lake.get_adjusted_prices(
    "HDFCBANK", "2019-01-01", "2025-12-31", convention="total_return", on_unverified_coverage="flag"
)  # "flag" silences the warning about unreviewed action lists; read `action_coverage`
```

An auditable ledger from official NSE records: issuer-level actions and security-level
entitlements (cash per share, share ratios) with ex/record dates, NSE's original text, hashes,
corrections and withdrawals, and when each became public (a matched record-date notice's
dissemination time, else when the lake first saw it). Each symbol is observed at most once per
day, only when a request needs it. Factors are computed separately, with the raw reference
close from NSE's ex-date bhavcopy, under `split_adjusted`, `special_dividend_adjusted` or
`total_return`; raw prices stay untouched, and adjusted or mislabelled prices are refused.
Cash dividends, splits and bonus issues work. Rights issues and demergers stay unresolved without reviewed
terms. See the [corporate-action guide](docs/usage.md#corporate-actions-and-adjustment-factors)
and `examples/corporate_actions.py`.

## Dataset catalogue

Initial price onboarding is **daily (1d) only** across supported instruments, starting with
NSE equities, futures and options. Prefer NSE CM/F&O archives, including legacy/UDiFF formats;
intraday, ticks and live feeds are deferred. The F&O contract, price and roll datasets are
callable and `Limited` (rights and full historical coverage are unresolved).

`load_registry()` loads the packaged machine-readable onboarding entries without fetching data.
See [`docs/catalogue.md`](docs/catalogue.md) for dataset-specific requirements and the Ready gate.
Yahoo daily prices/actions, NSE security observations, the NSE exchange calendar, NSE
corporate-action evidence, NSE bhavcopy files and the official NSE equity bars built from them
(`nse_equity_daily_prices`), and the NSE F&O contract files with the futures and options
specifications built from them, are callable; all remain Limited. Unknown fields are null.
Snapshot pins and historical reads are supported with current-plus-one-previous retention.
Provider reconciliation and verified rights/coverage are still required before any dataset is Ready.

## Repeatable reads

```python
# After fetching the desired keys/range, pin what is stored and read the pin for research.
pin = lake.snapshot("stock_daily_prices", keys="TCS")
prices = lake.get_yahoo_prices("TCS", "2024-01-01", "2024-12-31", snapshot_id=pin)
lake.history("stock_daily_prices", keys="TCS")  # every version, newest first
lake.receipts("stock_daily_prices", keys="TCS")  # provenance and payload availability
```

`as_of="2026-10-19T00:00:00+05:30"` selects the retained revision recorded by that time.
It cannot reconstruct historical provider knowledge from a download obtained later. Yahoo has
no verified publication timestamps here, so the lake uses its own receipt/commit time.
For backtests, `lake.at("2025-11-10T20:00:00+05:30")` shows only what was known at that moment.
Every version is kept until someone calls `lake.prune`; monthly files are shared between versions.

## Main ideas

| Idea | What it means |
| --- | --- |
| **Dataset** | A kind of data, such as daily stock prices. Described once with a `Dataset`: its columns, its key, which columns make a row unique, and how it's cached. |
| **Key** | What one stored item is about, e.g. a stock symbol like `NSE:RELIANCE`. Each key is stored and fetched on its own. |
| **Source** | Where a dataset's data comes from, e.g. `YahooFinanceSource`. |
| **Storage** | Where the data is kept: `LocalStorage` (a folder on this computer) or `AzureBlobStorage` (a container in Azure). |
| **Cache entry** | A small `_cache_entry.json` next to each stored item, saying which days are stored, when they were fetched, and which files hold them. |

A dataset is cached in one of two ways:

- `CacheMode.DATE_RANGE` is for data over time (prices, NAVs, transactions). The lake remembers
  which days are stored and fetches only the days that are missing.
- `CacheMode.SNAPSHOT` is for data without dates (a list of mutual fund schemes, say). The whole
  thing is fetched once and reused until an explicit refresh or version/settings change.

## How caching works

```mermaid
flowchart TD
    Caller["Your code or an agent"] --> Get["lake.get(dataset, keys, start, end)"]
    Get --> Entry["Read the cache entry for each key"]
    Entry --> Check{"Anything missing or out of date?"}
    Check -->|"no: log cache_hit"| Read["Read the stored files"]
    Check -->|"yes: log cache_miss"| Lock["Lock this item and check again"]
    Lock --> Fetch["Fetch only the missing part from the source"]
    Fetch -->|"fails"| Fail["Log fetch_failed, raise an error, store nothing"]
    Fetch --> Quality["Check the data"]
    Quality -->|"serious problem"| Fail
    Quality --> Save["Save new files, then update the cache entry, log cache_saved"]
    Save --> Read
    Read --> Adjust["Optional dataset step, e.g. dividend adjustment"]
    Adjust --> Caller
```

**Options on every call**

- `cache="normal"` (the default) uses what's stored and fetches what's missing.
  `cache="refresh"` always fetches again. `cache="offline"` never fetches and raises
  `CacheMissError` if something isn't stored.
- `on_error="raise"` (the default) raises `FetchFailedError` listing the keys that failed. Keys that
  worked are still saved, so trying again only fetches the ones that failed. `on_error="skip"`
  returns what worked and logs what was skipped.

**Freshness**

- Price days are fetched only once complete. For Indian stock prices that's after 18:30 India time,
  and for NSE symbols also not before the session's close plus 3 hours (a 19:00 Muhurat close
  means 22:00). Before then, a price request stops at yesterday. Security-master observations and today's published calendar row may be requested during the day.
- Cached age never triggers downloads by default. Sources may correct recent days, so use an
  explicit refresh when you want corrections. `Dataset(revalidate_cached=True, ...)` opts into
  the previous settle-day and snapshot-age revalidation behavior on reads.
- No daily refresh job is required. Yahoo integrity checks still run when a missing range is
  requested; they can fetch overlapping history to keep split-adjusted prices consistent.

**Safety rules** (each one has tests)

1. **Failures never publish coverage.** Rate limits, network errors, unknown symbols and explicitly
   incomplete responses raise errors. Receipt metadata and rejected diagnostics can still be recorded.
2. **Incomplete answers are never returned silently** (with `on_error="raise"`).
3. **Related datasets publish together.** New period files and one group manifest are staged,
   then a shared pointer commits prices/actions in one atomic step. Interrupted staging leaves
   the previous complete version visible.
4. **Old and new prices are never mixed.** Yahoo rewrites a stock's whole price history after a
   split or bonus issue. So each stock's stored days form one unbroken stretch, every fetch also
   re-fetches a few stored days, and if those don't match, everything for that stock is fetched again.
   If the source suddenly returns nothing for days that were stored, the stored data is kept and an
   error is raised instead.
5. **Parallel requests are safe.** Each item is locked while it's being filled, so two programs
   (or agents) asking for the same data cause one fetch.
6. **Column types are enforced.** Data is converted to the dataset's exact column types before it
   is saved.
7. **Data is checked.** Serious problems (duplicate rows, missing keys, prices at or below zero,
   a high below the low) reject the fetch, and the bad rows are saved under `_rejected/` so you can
   look at them. Smaller oddities (zero volume, a close outside the day's range, a jump of more than
   40%) are logged as warnings and the data is kept.

8. **Historical reads never substitute new data.** Pins and `as_of` reads use retained versions
   without downloading. Every version is kept; pins to versions removed with `lake.prune` fail
   with `HistoryUnavailableError`.

9. **Current security lists never establish missing historical identity coverage.** Only the
   requested observation date is covered. Missing older dates fail; issuer/delisting relationships
   and old ticker lifetimes are never inferred from today's company names or listing dates.

10. **Missing calendar evidence is never a closed session.** Unreviewed weekends, Muhurat days
   and session-like holiday rows are `unknown`; years without an NSE holiday list fail and store
   nothing, including empty CM or FO trading lists; hours apply only from dated circulars.

11. **Session evidence can delay daily completeness, never advance it.** A late session (such as
   Muhurat) holds back that day's prices until close plus publication lag. Holidays, unknown
   days and calendar failures keep the fixed 18:30 cutoff.

12. **Capital events without reviewed terms never become factors.** Rights issues, demergers,
   mergers and unreadable subjects are unresolved; an adjusted series raises or flags a
   continuity break there instead of guessing.

13. **Prices are never adjusted twice.** Only declared `raw` or `provider_adjusted` prices are
   adjusted; adjusted output, Yahoo total-return frames, contradicting basis labels and
   futures/options frames are refused, and provider-applied splits are not reapplied.

14. **An empty or missing answer is not "no actions".** An empty NSE action list is stored only
   for a symbol listed today, and a missing bhavcopy only for a session the calendar shows closed.

15. **Corporate-action terms have their own publication cutoff.** `known_at` uses corroborating
   publications or the first observation of the exact record. Record-date notices date the
   announcement. Same-day refreshes preserve each accepted observation.

16. **Official NSE bars are never filled, fabricated or relabelled.** A missing file on an open
   session is an error; an absent instrument has no bar; NSE's `0` placeholders are NaN, not
   prices; nothing is forward-filled; Yahoo prices are never presented as exchange raw data.

17. **F&O terms are never filled from another date.** A session's terms come only from its own
   bhavcopy and the previous session's contract master; a missing or failed file raises, dates
   outside the archives stay unresolved, and today's file never stands in for history.

18. **Calculations never assume a contract size.** Notional, tick value and delivery helpers
   raise when the lot, value per point, tick or settlement isn't proven.

19. **An untraded F&O contract never gets a traded price.** NSE lists untraded contracts with
   zero open/high/low and the previous close carried forward; their bars have NaN prices and
   `bar_status="no_trades_reported"`, while the stored file keeps NSE's values.

20. **A zero futures settlement or an expiring option's underlying price is never a settlement
   price.** A zero futures settlement is NSE's "no value" marker and becomes NaN; an expiring
   option's settlement field (the underlying's price) moves to `underlying_settlement_price`.
   F&O bars are never equity-adjusted.

21. **A roll trigger uses the previous session's data.** Whether to roll on session
   D, and into which contract, comes from the previous session's file and the calendar as
   published by 00:00 India time on D; D's file only prices the switch. These archive-based
   models are labelled `replay="retrospective"`, `point_in_time_safe=False`: selected files
   may have been corrected or downloaded later. Unverified days reset OI comparison memory.

22. **A continuous futures value is never a contract price.** The held contract's actual
   settlement sits beside it, frames say `executable=False` (theoretical settlement
   rebalances), and `adjust_prices` refuses roll and continuous frames.

23. **PnL never includes a roll basis or bridges a break.** The gap between outgoing and
   incoming settlements is `roll_basis_points`, never PnL; a break restarts on its own row with
   null PnL, and a missing price stays null instead of looking like a zero move.

24. **A theoretical position is never presented as tradable.** Constant underlying-unit
   exposure that isn't a whole number of contracts is flagged (`contracts_not_whole`) and
   logged (`fo_fractional_contracts`); it is never rounded.

25. **Unusable storage settings never fall back to the local folder.** Only the complete
   absence of Azure settings keeps the lake on disk. Partial or wrong settings, a missing
   container or an unreachable account raise `StorageConfigError` before anything is written,
   and the lake never creates a container.

26. **Observed NSE cutoffs never backdate an archive.** Raw equity/F&O prices and F&O contract
   specs and adjustment-factor references select retained vintages committed by `known_at`; missing history raises without
   fetching. Current reviewed gap exemptions cannot hide a missing observed F&O vintage.
   Missing F&O session-completion hours raise an availability error, never a silent empty
   result. From the open until the verified close, observed specs can use the prior master on
   its own. A selected closure that conflicts with retained trades raises
   `SessionEvidenceConflictError`. Observed factors use the selected action and reference commits.
   Spec and factor publication diagnostics require explicit `replay="assume_original"`.

27. **Strict NSE OHLC checks refuse unusable bars and unresolved files.** On raw equity
   and F&O reads, `price_quality="strict"` requires positive reported volume and complete,
   positive, in-range OHLC. F&O sessions after effective expiry are ineligible.
   Use `price_quality="flag"` to inspect reasons and published values.
   F&O settlement prices are for valuation. [Backtest price-quality guide](docs/usage.md#backtest-price-quality-for-nse-equity-and-fo)

28. **Corporate-action retries must agree on both response bodies.** At one observation
   timestamp, a changed action or announcement response fails without publishing the group.

**Logs**

Everything is logged with Python's `logging`, under the logger name `dsc_datalake`. The events are
`cache_hit` (DEBUG), `cache_miss`, `cache_refresh`, `cache_saved`, `cache_deleted`, `cache_outdated`,
`cutoff_delayed`, `storage_selected`, `storage_copied` (INFO), and `fetch_failed`, `history_rewritten`, `cache_out_of_step`, `data_warning`,
`skipped`, `calendar_unavailable`, `governance_unverified`, `calendar_review_stale`,
`calendar_unverified`, `calendar_unreviewed_change`, `session_coverage_unresolved`,
`fo_coverage_unresolved`, `fo_evidence_review_stale`, `fo_roll_provisional`,
`fo_fractional_contracts` (WARNING), and `data_rejected`, `storage_lock_lost` (ERROR). Each log record also carries fields such as `event`,
`dataset`, `key` and `source`, so the logs can be sent somewhere as JSON later without code changes.

## Where the data is stored

```text
~/lake-data/
  stock_daily_prices/yahoo_finance/NSE%3ARELIANCE/
    _key.json                         key discovery metadata
    data-2024-01-<id>.parquet           immutable monthly partitions
  stock_corporate_actions/yahoo_finance/NSE%3ARELIANCE/...
  _revisions/<group>/yahoo_finance/NSE%3ARELIANCE/
    _head.json                        current, previous and oldest group commit IDs
    <id>.json                         immutable version metadata
    receipts/<id>/receipt.json         provenance, hashes, completeness claim
    receipts/<id>/original.bin         optional original adapter payload
  _snapshots/<id>.json                 pins; metadata only, no data copies
  _locks/                             lock files used while fetching
  _rejected/                          rows that failed data checks
```

Keys become folder names by escaping every character except `A-Z`, `0-9` and `-` (so `NSE:M&M`
becomes `NSE%3AM%26M`). That keeps folder names safe on every system, including Windows, which
ignores letter case. If you use the lake from Windows, keep the data folder outside OneDrive,
because syncing locks files while they are being written.

## Settings

| Environment variable | Default | What it does |
| --- | --- | --- |
| `DSC_DATALAKE_ROOT` | `~/lake-data` | Folder where all data is stored (without Azure settings) |
| `DSC_DATALAKE_MAX_PARALLEL_FETCHES` | `4` | How many keys are fetched at the same time |
| `DSC_DATALAKE_LOCK_TIMEOUT_SECONDS` | `600` | How long to wait for another process's fetch |
| `DSC_DATALAKE_ENV_FILE` | `data-lake/.env`, then the nearest `.env` | The only `.env` file to read; empty reads none |
| `DSC_DATALAKE_AZURE_CONTAINER` and `..._CONNECTION_STRING` (or `..._ACCOUNT_URL` with `..._ACCOUNT_KEY` / `..._SAS_TOKEN`), optional `..._PREFIX` | unset | Keep the lake in Azure Blob Storage |

They're read from the environment and from `.env` files: `data-lake/.env`, then the nearest
`.env` from the working folder upwards, so notebooks anywhere in the repo get the same settings.
The closer file wins, and real environment variables win over both. `.env.example` lists them
all. You can also set
them in code: `DataLake(root="/data/lake")`, or
`DataLake(settings=Settings(max_parallel_fetches=8))` with `from dsc_datalake import Settings`.

## Storing the lake in Azure

```bash
uv sync --extra azure     # the Azure SDK is optional
cp .env.example .env      # then fill in DSC_DATALAKE_AZURE_CONTAINER and the connection string
```

With Azure settings, `DataLake()` keeps the same files in that container instead of
`~/lake-data`; with none, nothing changes. Partial or wrong settings raise
`StorageConfigError` rather than falling back to the folder, and the container is never
created for you. Locks are blob leases, so several machines can share one container.
`copy_storage(DataLake("~/lake-data").storage, DataLake().storage)` moves an existing lake
into an empty container (it refuses a container that already holds one). `root=` or
`storage=` always wins, even over broken Azure settings.
See [Storing the lake in Azure Blob Storage](docs/usage.md#storing-the-lake-in-azure-blob-storage).

To fill the lake ahead of time instead of on first read, `scripts/backfill_nse_fo.py` loads
every FO session's F&O bhavcopy, the contract masters (from 5-Feb-2024), the equity bhavcopies
and the corporate-action ledgers of every stock that was in F&O during the range, renamed
stocks under their current symbol (default: the last 10 years, about 25 GB). It prints a size
estimate when it starts, is resumable, and writes the universe and any failures to
`backfill-output/`. See [Backfilling years of NSE files](docs/usage.md#backfilling-years-of-nse-files),
or run `uv run python scripts/backfill_nse_fo.py --help`.

## The Indian stock datasets

| Dataset | Columns |
| --- | --- |
| `stock_daily_prices` | `symbol, date, open, high, low, close, volume, fetched_at` |
| `stock_corporate_actions` | `symbol, date, dividend, split_ratio, fetched_at` |
| `security_master` | Dated equity identity rows, validity/knowledge evidence and source hashes; see the identity guide |
| `nse_symbol_changes` | NSE's ticker-rename list as observed each day; followed only through ISIN-verified hops with `nse_symbol_lineage` |
| `exchange_calendar` | NSE CM/FO session status, local and UTC hours, settlement holidays, publication times and evidence; see the calendar guide |
| `corporate_action_observations`, `corporate_action_notices`, `corporate_action_observation_log` | NSE action records, related announcements and one log row per observation (raw ledger evidence); read with `get_corporate_action_ledger` |
| `nse_cm_bhavcopy` | NSE's raw CM bhavcopy for one session, keyed by session date; read with `get_bhavcopy`, or across dates and stocks with `get_nse_equity_prices` (which stores nothing else) |
| `nse_fo_contract_master` | NSE's end-of-day F&O contract master for one file date (applies to the next session); read through the F&O contract calls |
| `nse_fo_session_contracts` | One F&O bhavcopy session: contract identity (and UDiFF token and lot) plus NSE's raw prices, settlement price, volume, turnover and open interest; read across dates with `get_fo_prices` |

- Symbols are written `NSE:RELIANCE` or `BSE:RELIANCE`. `RELIANCE` on its own means NSE, and
  Yahoo-style `RELIANCE.NS` / `RELIANCE.BO` work too.
- Prices are Yahoo's, adjusted for splits and bonus issues but not for dividends. Ask for
  `adjust="total_return"` to adjust for dividends as well. Adjusted prices are pinned to the last
  day you asked for, so the price levels depend on the window, but the returns don't.
- In corporate actions, a 1:1 bonus issue shows up as a split ratio of 2. `split_ratio` is 1.0 on
  days without a split, and `dividend` is 0.0 on days without a dividend.
- Both datasets come from the same Yahoo call, so they're always fetched, saved and deleted together.
- `date` comes back as a pandas timestamp at midnight (no time zone); `fetched_at` is in UTC.

## Adding a new dataset or source

Describe the dataset, write a source, and add both to the lake:

```python
from datetime import time

import pandas as pd
import pyarrow as pa
from dsc_datalake import (
    CacheMode,
    DataLake,
    Dataset,
    FetchRequest,
    FetchResult,
    Source,
    TemporarySourceError,
)

mutual_fund_nav = Dataset(
    name="mutual_fund_nav",
    columns=pa.schema([("scheme_code", pa.string()), ("date", pa.date32()), ("nav", pa.float64())]),
    key_columns=["scheme_code"],
    unique_columns=["scheme_code", "date"],
    cache_mode=CacheMode.DATE_RANGE,
    date_column="date",
    day_complete_at=time(23, 0),  # NAVs are published late in the evening
)


class MutualFundNavSource(Source):
    name = "my_nav_provider"

    def fetch(self, request: FetchRequest) -> FetchResult:
        scheme_code = request.key["scheme_code"]
        try:
            rows = download_navs(scheme_code, request.start, request.end)  # your code
        except ConnectionError as error:
            raise TemporarySourceError(str(error)) from error
        frame = pd.DataFrame(rows, columns=["scheme_code", "date", "nav"])
        return FetchResult({"mutual_fund_nav": frame})


lake = DataLake()
lake.add_dataset(mutual_fund_nav, MutualFundNavSource())
navs = lake.get("mutual_fund_nav", keys=["119551"], start="2024-01-01", end="2024-12-31")
```

The rules a source must follow are at the top of `src/dsc_datalake/sources/source.py`. The most
important one: raise a `SourceError` when something goes wrong, and return an empty table only when
the source really has no data for those days.

## Running the tests

```bash
uv run pytest              # unit tests; they never touch the network
DSC_DATALAKE_TEST_AZURITE=1 uv run pytest   # plus the Azure storage tests, on a local Azurite
uv run pytest -m live      # only the live checks against real Yahoo Finance, NSE and the Azure container in .env
uv run ruff check . && uv run ruff format --check .
```

Start Azurite (the Azure Blob Storage emulator) with
`npx azurite-blob --inMemoryPersistence --skipApiVersionCheck`. Tests never read your `.env`,
except the live Azure check, which works under a throwaway folder and deletes it.

GitHub Actions ([`.github/workflows/data-lake.yml`](../.github/workflows/data-lake.yml)) runs the
lint checks and unit tests (with Azurite) on Python 3.12 and 3.13 for every pull request and push
to `main` that touches `data-lake/`. Live tests only run when you start the workflow by hand with
`live` ticked.

## Files

```text
src/dsc_datalake/
  data_lake.py        DataLake, the one class you use
  cache.py            the read-through logic shown above
  dataset.py          Dataset and CacheMode
  registry.py         validated onboarding catalogue loader
  catalogue.json      metadata and acceptance checks for every onboarding dataset
  cache_entry.py      CacheEntry, coverage and partition references
  revisions.py        atomic group versions, receipts and two-version retention
  date_ranges.py      joining date ranges and finding gaps
  checks.py           data checks (errors and warnings)
  settings.py         settings from environment variables
  storage/            the Storage interface, LocalStorage, AzureBlobStorage (optional `azure`
                      extra), copy_storage, safe folder names
  sources/            Source, Yahoo, NSE security-master, calendar, corporate-action, bhavcopy and
                      F&O contract-file sources; reviewed calendar and F&O circular evidence
  datasets/           daily prices/actions, identities, sessions, corporate-action ledger and factors,
                      official NSE equity bars and coverage (nse_equity_prices.py), F&O contract
                      identity (nse_fo_contracts.py), specifications (fo_contract_specs.py),
                      daily F&O bars and coverage (nse_fo_prices.py), NSE backtest price checks
                      (nse_price_quality.py) and futures rolls,
                      continuous series and PnL (fo_rolls.py)
tests/                unit tests, plus live tests marked "live"
examples/             quickstart, corporate actions, NSE equity prices, F&O contracts, F&O prices,
                      futures rolls, and the live reconciliations
scripts/              backfill_nse_fo.py: bulk-load years of F&O and equity files;
                      validate_lake.py: measure every stored session
                      write_validated.py: write ../validated.md from the measurements
docs/                 usage guide, implementation notes, operations runbook and nse-replay-audit.md
.agents/skills/       instructions for AI agents, e.g. keeping the docs up to date
AGENTS.md             where agents should start
```

### Pilot coverage preflight

Run the read-only `scripts/dsc45_pilot_preflight.py` against a retained F&O
session inventory. It reports observed dates and raw stock symbols, excluding
indices. It does not approve a snapshot or count stable security identities.

```sh
python scripts/dsc45_pilot_preflight.py backfill-output/fo_sessions_seen.json \
  --overlay backfill-output/recovered-sessions.json > pilot-preflight.json
```

The overlay is optional and cannot replace a conflicting retained row. Supply
`--expected-sessions` only with an independently reviewed list of session dates.

## Known limits

- **Ownership and permitted use are unresolved for every dataset.** Nobody is assigned to keep
  them correct (for example, to add a newly announced NSE holiday), and no provider's terms
  have been accepted for firm use or sharing. The lake logs `governance_unverified` and the
  `calendar_*` warnings until this is fixed. See
  [Ownership and permitted use](docs/catalogue.md#ownership-and-permitted-use).
- **Licensing.** Yahoo Finance's terms allow personal use only, and yfinance is unofficial. That's
  fine for building and research, but switch to a licensed source before trading real money.
  That means writing a new `Source` class, not changing the lake.
- **Survivorship bias.** Yahoo has little data for delisted Indian stocks, so backtests over
  Yahoo data look better than reality. Official NSE bars include delisted stocks for the
  sessions they traded, but only for the identifiers you ask for: there is no historical
  universe yet, and a missing bar doesn't prove a suspension or delisting.
- **NSE terms.** NSE's terms of use prohibit systematic or automated data collection and use for
  simulation, and allow downloads for personal, non-commercial or educational purposes. That
  covers every NSE source here; whether this use is permitted is an open owner decision.
- **Corporate events.** NSE change files are retained as unresolved evidence. Historical alias/issuer/merger coverage and automatic identity joins to Yahoo prices are not complete.
  The corporate-action ledger covers requested NSE symbols only; rights issues, demergers and
  mergers need reviewed terms and payment dates are unknown. Yahoo's prices include its own
  unverified rights/demerger factors.
- **F&O contracts.** Lot, tick and settlement only from 6-Feb-2024 (NSE's archived contract
  masters); identity only before. Final settlement and delivery schedules, margins, weekly
  option cycles, stock lot revisions and most stock corporate-action adjustments are not
  reviewed or ingested.
- **F&O prices.** Daily, raw and unadjusted; only a sample is reconciled. Open interest in
  contracts needs a session lot (from 2024) and option turnover is NSE's notional value.
- **Futures rolls.** Theoretical settlement rebalances: no fills, costs, margin or delivery.
  Continuous series and PnL cover index futures only (DSC-43); 2015-2018 session counts are
  conservative (DSC-42); open-interest rolls before 2024 fall back to the expiry rule.
- **Data quality.** Data for small companies can be patchy. The warning checks point it out but
  can't fix it.
- **Calendar coverage.** NSE CM/FO only, from 2011. Special sessions and hour changes are reviewed
  for 2019-01-01 to 2026-10-19; unplanned outages without circulars aren't captured, and late
  sessions outside that window fall back to the fixed price cutoff.

## What's next

These are planned as separate pieces of work:

- An S3 storage backend (an `S3Storage` class behind the same `Storage` interface, checked by
  the same storage contract tests as Azure), and managed-identity sign-in for Azure.
- An API layer on top of the library.
- More datasets: mutual fund NAV history, the mutual fund scheme list, broker transactions, and
  historical universes, so official NSE bars can be selected without survivorship bias.
- Reviewed stock-futures corporate-action adjustments, so continuous series cover stock futures
  (DSC-43), and point-in-time 2015-2018 calendar evidence for exact session counts (DSC-42).
- An MCP server so AI agents can query the lake. Ingestion stays on demand.

The optional [Kalshi minute-data adapter](docs/kalshi-design.md) is not registered by default.
Use it only in an isolated synthetic fixture lake or with specific API and destination-storage permission. It does not start a live ingestion or backfill job.

### Crypto market data

See [the crypto pilot](docs/crypto.md) for the opt-in Binance, Bybit and Deribit capture command and limits.
