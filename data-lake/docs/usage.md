# Using `dsc_datalake`

This guide is for people (and agents) who use the library from their own code. It doesn't
explain how the library works inside; for that, see [`implementation.md`](implementation.md).

The idea in one sentence: you ask for data, and you get it from storage if it's there. If it
isn't, the lake fetches only the missing part, stores it, and returns it.

## Installing

From another project in this repo:

```bash
uv add --editable ../data-lake
```

To work on the library itself, run `uv sync` in `data-lake/`.

For notebooks, use the same venv as a Jupyter kernel instead of installing the library and its
dependencies into Jupyter's own environment. `ipykernel` is a dev dependency, so after `uv sync`:

```bash
uv run python -m ipykernel install --user --name dsc-data-lake --display-name "Python (dsc data-lake)"
```

Pick "Python (dsc data-lake)" in Jupyter (Kernel > Change Kernel). It runs `data-lake/.venv`,
so it always has what `uv sync` installed, and it reads `data-lake/.env` from any notebook
folder. After `uv sync` changes dependencies, restart the kernel; the kernel itself needs
registering only once.

## Making a lake

```python
from dsc_datalake import DataLake, Settings

lake = DataLake()  # Azure if .env has Azure settings, else DSC_DATALAKE_ROOT or ~/lake-data
lake = DataLake(root="/data/lake")  # data in a folder you choose, even when Azure is set up
lake = DataLake(settings=Settings(max_parallel_fetches=8))
```

| Environment variable | Default | What it does |
| --- | --- | --- |
| `DSC_DATALAKE_ROOT` | `~/lake-data` | Folder where all data is stored (without Azure settings) |
| `DSC_DATALAKE_MAX_PARALLEL_FETCHES` | `4` | How many keys are fetched at the same time |
| `DSC_DATALAKE_LOCK_TIMEOUT_SECONDS` | `600` | How long to wait while another process fetches the same item |
| `DSC_DATALAKE_ENV_FILE` | see below | The only `.env` file to read; empty reads none |
| `DSC_DATALAKE_AZURE_*` | unset | Azure Blob Storage; see [below](#storing-the-lake-in-azure-blob-storage) |

Settings come from the environment and from `.env` files. Unless `DSC_DATALAKE_ENV_FILE` names
one, the lake reads `data-lake/.env` (when it runs from this repo's source folder, as an
editable install), then the nearest `.env` from the working folder upwards. So a notebook in
`dsc-core/tmp/` or anywhere else in the repo gets the same settings as code run from
`data-lake/`. A value in the closer file wins over `data-lake/.env`, and a real environment
variable wins over both. Only `DSC_DATALAKE_*` names are read, and `os.environ` isn't changed.
`storage_selected` names the files read. `data-lake/.env.example` lists every setting; `.env`
is ignored by git.

### Storing the lake in Azure Blob Storage

Install the extra (`uv sync --extra azure`, or `dsc-datalake[azure]` from another project), create
a container, and put its settings in `.env`:

```bash
DSC_DATALAKE_AZURE_CONTAINER=dsc-lake
DSC_DATALAKE_AZURE_CONNECTION_STRING=DefaultEndpointsProtocol=https;AccountName=...;AccountKey=...
# or, instead of the connection string, the account URL and a key or a SAS token:
# DSC_DATALAKE_AZURE_ACCOUNT_URL=https://<account>.blob.core.windows.net
# DSC_DATALAKE_AZURE_SAS_TOKEN=sv=...   (which permissions: see below)
# DSC_DATALAKE_AZURE_PREFIX=research    (optional folder, so lakes can share a container)
```

Then `DataLake()` reads and fills the container, and logs `storage_selected` saying so. Which
storage a lake uses:

| You give | The lake uses |
| --- | --- |
| `storage=...` | That storage (Azure settings aren't even read) |
| `root=...` | That folder, whatever the Azure settings say (they aren't even read) |
| Complete Azure settings | The container (checked by listing it once, at start) |
| No `DSC_DATALAKE_AZURE_*` setting at all | `DSC_DATALAKE_ROOT`, or `~/lake-data` |
| Some Azure settings but not all, or wrong ones | Nothing: `StorageConfigError` |

The lake never falls back to the folder when Azure settings are present but unusable (a missing
container, a refused key, an unreachable account, the SDK not installed): writing there would
quietly start a second copy of the lake. It also never creates the container, so a typo in its
name fails instead of starting an empty lake. A SAS token that fills the lake needs read, add,
create, write, delete and list permissions on the container. Accounts with a hierarchical namespace (Data Lake
Storage Gen2) work too.

The lake keeps the same files and folders in the container (under the prefix) as on disk, and
everything else behaves the same: several programs and machines can share one container, and
two asking for the same missing item cause one fetch. Locks are blob leases that free
themselves within a minute if a program dies holding one.

**Read-only access, for research.** Give people who only read the lake a container SAS token with
**read and list** only, set with `DSC_DATALAKE_AZURE_ACCOUNT_URL`, `..._CONTAINER` and
`..._SAS_TOKEN` (no connection string, which would win and can write). Whoever owns the storage
account creates the token and sets its expiry. With it:

- Every read of stored data works: `cache="offline"`, `cache="normal"` when everything asked for
  is stored, `snapshot_id=...`, `as_of=...`, `history`, `receipts` and `summary`. Use
  `cache="offline"` for research, so a missing day is a `CacheMissError` and not an attempt to
  fetch.
- Anything that must change the lake raises `ReadOnlyLakeError` (a `PermissionError`) before
  anything is downloaded: a read that has to fetch, `refresh`, `delete`, `prune` and `snapshot`.
  It names the dataset and key. Ask someone with write access to make the pin and share its ID.
- An expired or wrong token is not reported as read-only. It stays an `AzureStorageError`, or a
  `StorageConfigError` when the lake is made.

Each stored file is a network request, so reads are slower than from disk. Measured from India
against an Azure Blob Storage test container, as the median of five runs:

| Read | Local disk | Blob |
| --- | --- | --- |
| A cached, offline one-month NIFTY `get_fo_prices` (23 sessions of small test files, 88 rows) | 0.58-0.81 s | 2.0-2.1 s |
| A small cached `get` (one key, one month of `daily_values`) | - | 0.13 s |

Real F&O session files are the whole market: about 3.5 MB per session since 2024, so a real
month reads roughly 80 MB from Blob. That is an estimate, not a measurement; expect the gap to
grow with the file sizes and your bandwidth.

To move an existing folder into a container (stop other programs writing to the folder first):

```python
from dsc_datalake import DataLake, copy_storage

local, cloud = DataLake("~/lake-data"), DataLake()  # the second one from the Azure settings
copy_storage(local.storage, cloud.storage)  # returns the number of files copied
```

`copy_storage` works between any two storages, skips lock and leftover temporary files, and
writes the group head pointers last, so a reader never sees a version whose files haven't
arrived. Reads check every data file's SHA-256 against its manifest, so an offline read
(`cache="offline"`) from the copy is the check that it's complete.

The target must be empty: if it already holds lake files, `copy_storage` raises
`FileExistsError`, because copying would replace its head pointers with the source's and so roll
back anything newer stored there. `overwrite=True` copies anyway and replaces every file with the
same path; use it only when the source is known to be the newer lake.
`examples/azure_blob_storage.py` does this and compares read times.

A new lake knows Yahoo daily prices/actions, the NSE equity security-master observations, the
NSE exchange calendar, NSE corporate-action evidence and NSE bhavcopy files, which also serve
[official NSE daily equity prices](#official-nse-daily-equity-prices), and the NSE F&O contract
master and session files behind [F&O contract specifications](#nse-futures-and-options-contracts). Pass
`add_built_in_datasets=False` if you only want your own.

Several programs can share one data folder at the same time. If two of them ask for the same
missing data, only one fetches it and the other waits, then reads what was stored.

## Getting data

### `lake.get(dataset, keys, start, end, *, cache="normal", on_error="raise", snapshot_id=None, as_of=None, **options)`

The general call. It works for every dataset.

```python
prices = lake.get(
    "stock_daily_prices", keys=["RELIANCE", "BSE:INFY"], start="2024-01-01", end="2024-12-31"
)
```

- `keys`: one key or a list of keys. A key is a string for datasets with one key column (like
  `symbol`), or a dict for datasets with several. Leave it out for datasets without keys.
  Repeated keys are only fetched once.
- `start`, `end`: the first and last day, **both included**. Strings like `"2024-01-31"`, `date`,
  `datetime` and pandas timestamps all work. Snapshot datasets don't take dates.
- `cache`:
  - `"normal"` uses what's stored and fetches what's missing. Cached age does not expire coverage
    unless the dataset explicitly opts into `revalidate_cached=True`. There is no daily refresh job.
  - `"refresh"` fetches everything asked for again.
  - `"offline"` never fetches. It raises `CacheMissError` if a day asked for isn't stored. Use it
    for backtests that must give the same answer every time.
- `on_error`:
  - `"raise"` raises `FetchFailedError` if any key fails. Keys that worked are still stored, so
    calling again only fetches the ones that failed.
  - `"skip"` returns the keys that worked and logs a `skipped` warning for each one that didn't.
- `snapshot_id`: read an explicit snapshot pin, without fetching. It may include this dataset's
  fetched-together partners. A pin whose data was pruned raises `HistoryUnavailableError`.
- `as_of`: a timezone-aware datetime or ISO timestamp. Select the latest retained group commit
  published no later than that moment. Use either `as_of` or `snapshot_id`. `cache="refresh"`
  is rejected for historical reads. Historical reads require requested range coverage and do
  not clip requests to today's date or fill missing historical data with a new download.
- `**options`: extra options for the dataset, such as `adjust="total_return"` for stock prices.
  Datasets that don't take options raise `TypeError` if you pass any.

**What comes back** is a pandas DataFrame with the dataset's columns plus `fetched_at` (when each
row was fetched, in UTC). Rows are sorted by the dataset's unique columns, e.g. symbol then date.
Days are pandas timestamps at midnight, without a time zone.

**Price days that aren't over yet are never returned.** For Indian stocks a day counts as complete
after 18:30 India time, and for NSE symbols not before the session's close plus 3 hours (see
[the session-aware cutoff](#session-aware-daily-price-cutoff)). Before then, a request that
ends today stops at yesterday. Asking only for days in the future gives an empty table, not an
error.

### `lake.get_equity_prices(identifiers, start, end, *, adjust="none", ...)`

The default way to get Indian equity prices: official NSE bhavcopy bars, raw or adjusted. See
[Canonical NSE equity prices](#canonical-nse-equity-prices-get_equity_prices).

```python
prices = lake.get_equity_prices(["RELIANCE", "TCS"], start="2020-01-01", end="2024-12-31")
tr = lake.get_equity_prices(["TCS"], "2020-01-01", "2024-12-31", adjust="total_return")
```

### `lake.get_equity_returns(identifiers, start, end, ...)`

The lake's official daily returns: what a holder at the previous close earned. Use these for return calculations instead of `adj_close.pct_change()`.

```python
r = lake.get_equity_returns(["TCS", "ITC"], "2020-01-01", "2024-12-31")
r.pivot(index="date", columns="query", values="total_return")
```

- `total_return = price_return + dividend_yield`.
- `price_return` is the price move on the pre-event share basis: splits, bonuses, rights and reviewed demergers are taken into account, so a 1:5 split day isn't −80%.
- `dividend_yield` is the cash going ex that day over the close it was set against, so on a dividend day `total_return` is (P_t + D) / P_{t−1} − 1, CRSP's convention. `adjust="total_return"` prices instead reinvest the dividend at P − D, which differs by about `dividend_yield × return` on dividend days only.
- **No lookahead from later events:** a return depends only on events going ex since the previous row, so later events never change it. To see only what was known at a past moment, pass `known_at` with `replay="assume_original"`, as for adjusted prices.
- **One read:** both conventions come from one read of each stock's actions and one factor table, so they can't disagree.
- **Missing returns:** the first row of each query has none (widen `start` by one session), and nor does a row across a `continuity_break`.
- **Flags:** `action_coverage`, `coverage_reason` and `quality_flags` work as in `get_equity_prices`. The other options are the same too.

### Migrating to `get_equity_prices`

From version 0.2.0 `get_stock_prices` is a deprecated alias. It warns with
`FutureWarning`, which Python shows even when the call is made from a library module, and
answers NSE symbols with `get_equity_prices`; the old Yahoo behaviour is
`get_yahoo_prices`. `lake.get("stock_daily_prices", ...)` still reads Yahoo.

| Before (0.1) | Now |
|---|---|
| `get_stock_prices(symbols, ...)` (Yahoo, split- and bonus-adjusted) | `get_equity_prices(symbols, ..., adjust="split_adjusted")`; the alias maps `adjust="none"` to this |
| `get_stock_prices(..., adjust="total_return")` | `get_equity_prices(..., adjust="total_return")`; the alias also accepts `"split_adjusted"` and `"special_dividend_adjusted"` |
| `close` was Yahoo's adjusted close | `close` is the raw NSE close; adjusted values are `adj_open` ... `adj_close`, `adj_volume` |
| `symbol` keyed the rows, as `"NSE:RELIANCE"` | `query` keys them (`to_wide` follows it). `symbol` is now the bare ticker NSE printed that day (`"RELIANCE"`), so a filter like `df.symbol == "NSE:RELIANCE"` matches nothing: filter on `query` |
| `BSE:` symbols | `MigrationError`; use `get_yahoo_prices` |
| `quarantine=`, `as_of=` | `MigrationError`; Yahoo-only, use `get_yahoo_prices` (`known_at`/`snapshot_id` for NSE) |
| a `snapshot("stock_daily_prices", ...)` pin | `MigrationError` from the new API; read it with `get_yahoo_prices` |
| adjusted rows always returned | `unverified` rows raise `ActionCoverageError`; `exchange_ledger_only` rows come back with an `ActionCoverageWarning` |

The alias passes other keyword arguments to `get_equity_prices`. Until the reviewed coverage,
census and identity facts are approved no row is `verified` (see the DSC-44 evidence), so
existing callers get rows labelled `exchange_ledger_only` with a warning: read
`action_coverage`, or stay on `get_yahoo_prices`.

### `lake.get_yahoo_prices(symbols, start, end, *, adjust="none", quarantine="drop", cache="normal", on_error="raise", snapshot_id=None, as_of=None)`

A shortcut for `lake.get("stock_daily_prices", ...)`: Yahoo prices, for BSE symbols or for
comparison. Not the canonical NSE series.

```python
prices = lake.get_yahoo_prices(["RELIANCE", "BSE:TCS"], start="2020-01-01", end="2024-12-31")
tr = lake.get_yahoo_prices(["TCS"], start="2020-01-01", end="2024-12-31", adjust="total_return")
defects = lake.provider_defects(["RELIANCE"], "1996-01-01", "2024-12-31")
```

**Reviewed Yahoo defects.** An approved `provider_defect` fact in the reviewed evidence names a
Yahoo row known to be wrong by symbol, date and a fingerprint of the bad values (with the
Yahoo payload hash and the hash of the evidence showing the right value). While the stored row
still matches the fingerprint it is dropped, or kept with `provider_defect` set to the fact ID
when `quarantine="keep"`. Once Yahoo corrects the row it no longer matches: it is kept, the read
logs `defect_not_reproduced` and the defect is listed as `not_reproduced` so the fact can be
reviewed again. `attrs["defects"]` (and `lake.provider_defects(...)`) lists every defect a read
touched with its `status` (`dropped`, `kept`, `not_reproduced`). Unapproved records change
nothing. `stock_daily_prices` is at dataset version 2, so rows stored by older versions are
fetched again once.

### `to_wide(frame, column, *, key_column=None, date_column="date")`

Turns the long table into one row per day and one column per key:

```python
from dsc_datalake import to_wide

closes = to_wide(prices, "close")
```

The key defaults to `query` for `get_equity_prices` frames and `symbol` otherwise.

## Managing what's stored

```python
lake.refresh("stock_daily_prices", keys="INFY")  # fetch again every day stored for INFY
lake.delete("stock_daily_prices", keys="INFY")  # remove what's stored for INFY
lake.summary("stock_daily_prices")  # one row per stored key
lake.list_datasets()  # every dataset, its source and cache mode
```

- `refresh` always raises if a key fails. Keys with nothing stored are logged and left alone.
- `delete` publishes a tombstone for the dataset and its partners. Current reads miss; the
  earlier versions remain readable by pin or `as_of` until `prune`.
  This is not a permanent privacy erasure operation.
- `summary` has the columns `key, stored_from, stored_to, rows, last_fetched_at, is_current`.
  `is_current` is False when the data was stored by an older dataset version or with different
  source settings; the next `get` will fetch it again.

### Backfilling years of NSE files

**Don't start a new backfill before DSC-75 settles the rights to collect NSE data**
([ownership and permitted use](catalogue.md#ownership-and-permitted-use)).

Every call fetches on demand, so the first read of a long range downloads thousands of
session files. `scripts/backfill_nse_fo.py` loads them ahead of time into the configured storage
(Azure when `.env` has the settings, otherwise `--root`):

```bash
uv sync --extra azure
uv run python scripts/backfill_nse_fo.py --estimate-only    # sample one file a year, print the size, stop
PYTHONUNBUFFERED=1 uv run python scripts/backfill_nse_fo.py 2>&1 | tee -a backfill.log
```

It stores, in this order and through the normal `get`: the F&O bhavcopy of every open FO
session (`nse_fo_session_contracts`), the contract masters from 5-Feb-2024
(`nse_fo_contract_master`, `--no-masters` skips them), the equity bhavcopies (`nse_cm_bhavcopy`,
`--no-cm`), and the corporate-action ledger of every stock that had F&O contracts on any session
in the range (`--no-actions`). A renamed stock's ledger is read under its current symbol when an
ISIN-verified rename leads there (see [Ticker renames](#ticker-renames)). The default range is
the 10 years to yesterday (`--years`, `--start`, `--end`); 10 years is about 25 GB and 6-8
hours.

- **Resumable.** Files already stored are skipped without being read; a failed or interrupted
  run is continued by running it again.
- **Estimate.** It fetches one file per year and dataset first, then prints the stored size,
  the projected size and an ETA, again every `--report-every` files (100).
- **Run files** go to `--out` (`backfill-output/`): `fo_sessions_seen.json` (indices and stock
  F&O turnover per session), `fo_universe.json` (each stock's first and last F&O session,
  session count, turnover, and `ledger_symbol`/`rename_status` from the rename lookup) and
  `fo_backfill_failures.json` (what failed, by dataset and key; removed when nothing did) and
  `fo_warning_summary.json` (the run's `data_warning` events by dataset, warning and day, the
  worst days and unusual days; see [Counting data warnings](#counting-data-warnings)). Its top
  lines are printed at the end.
- **Exit status** is 0 when every session file is stored, 1 when any failed, 130 after Ctrl+C.
  A day named by an approved `source_file_gap` fact (`provider_gap_reviewed`) is reported but
  is not a failure. Corporate-action failures (delisted stocks, renames that couldn't be
  verified) are listed but don't change the status.

## Versions, snapshots and receipts

```python
# Normal fetching remains just in time.
lake.get_yahoo_prices("TCS", "2024-01-01", "2024-12-31")

# A pin captures currently stored keys and their fetched-together partners without a download.
pin = lake.snapshot("stock_daily_prices", keys="TCS")
info = lake.snapshot_info(pin)
prices = lake.get_yahoo_prices("TCS", "2024-01-01", "2024-12-31", snapshot_id=pin)

versions = lake.history("stock_daily_prices", keys="TCS")
recorded_at = versions.iloc[0]["published_at"]
same_prices = lake.get_yahoo_prices("TCS", "2024-01-01", "2024-12-31", as_of=recorded_at)
receipts = lake.receipts("stock_daily_prices", keys="TCS")
lake.prune("stock_daily_prices", keys="TCS")  # give up old versions to free space
```

- `snapshot(dataset, keys)` returns a 32-character snapshot ID. All requested keys are locked
  in a stable order during capture. No missing keys are fetched. Capture after preparing the
  cache, then run the research query against the pin; a separate earlier live query may have
  observed another version if someone refreshed concurrently.
- `snapshot_info(id)` returns pin metadata, including source, datasets, creation time and
  per-key group revision references. Metadata can remain after its data is pruned.
- `history(dataset, keys)` returns a DataFrame with `key, revision_id, published_at, reason,
  rows, receipts`, current first for each key. These are **group revisions**, not snapshot pin IDs.
- `receipts(dataset, keys)` returns a list of dictionaries containing source URI (without URL
  credentials/query/fragment), parser version, source settings, requested range/keys, received
  and verified publication timestamps, original row counts, completeness claim/evidence and
  content hashes. `payload_folder` is relative to the storage root; `payload_retained` says
  whether the archived payload files are still present. A receipt is not proof of acceptance:
  responses failing validation can have receipts but never enter a published data version.
- `prune(dataset, keys)` deletes every version except the current and the previous one. It is the
  only call that does, and it can't be undone: `lake.at()` and `as_of` can no longer show what
  was known before. Nothing in the library calls it.

**Every version is kept**, per source/key/fetched-together group, so what was known at any earlier
moment stays readable. (Up to 0.4.0 only the current and the previous version were.)
Each successful range fill, refresh or deletion is a commit; multiple gap fills can create
multiple revisions during one request. Unchanged monthly partitions are shared, not copied.
After `prune`, pins and `as_of` requests for the deleted versions raise `HistoryUnavailableError`
rather than downloading a substitute; pinning doesn't protect a version from it. Metadata and
rejected-row diagnostics remain for auditing. Files left by an interrupted write are removed by
the next failed download or `prune`; they are never readable.

**Upgrading:** restart notebook kernels and other clients together before writing to an upgraded
cache. Old library processes do not understand group manifests and must not share the data root
with the new writer. Legacy caches are adopted automatically; do not hand-edit their files.

**Which versions can share a lake.** `dsc_datalake.__version__` says which one you have.

| Version | Exchange calendar it stores | Reads a calendar stored by |
| --- | --- | --- |
| 0.5.0 | parser version 2 | Every row of this table |
| 0.4.0 | parser version 2 | Every row of this table |
| 0.3.0 from before 30-Nov-2026 | no parser version | Only itself |
| 0.3.0 from 30-Nov-2026 on | parser version 2 | Itself, 0.4.0 and 0.5.0 |

**0.5.0 keeps every version; earlier versions delete all but two on each write.** One write by
0.4.0 therefore deletes history that 0.5.0 kept. Upgrade every program that writes before the
first 0.5.0 write. Readers can be upgraded later.

Both 0.3.0 builds carry the same number, so upgrade everyone to 0.4.0. Upgrade the readers before
the program that fills the lake: once 0.4.0 (or the later 0.3.0) writes the calendar, the earlier
0.3.0 treats it as not stored. Offline, that build then reports market holidays as missing
sessions; online, it replaces the calendar with its own form. 0.4.0 refuses an older calendar
only if its reviewed evidence differs, or if a stored year shows no holiday at all (the older
parser could store an empty NSE list as "no holidays"); the next online read fetches it again.

**Knowledge time is conservative.** A version is usable historically only after its local commit
and receipt time, and no earlier than a verified provider publication timestamp if supplied.
This does not manufacture provider publication history. Yahoo's verified publication time stays
unknown; downloading a 2020 bar today does not make it available to a 2020 historical query.
Legacy caches can be read without a download; pinning or the next write adopts them at the
current time, without backdating historical availability. There is no pre-migration history.
Historical reads reject incompatible `Dataset.version` values. An unchanged version must keep
the same schema, keys and transformation semantics; bump it when those change.

Related datasets publish through one atomic manifest. Dividend adjustment reads actions from
the exact revisions that produced the prices, including for live reads. If a
revision is pruned before a related read, the operation fails instead of mixing versions.
Atomicity is per source/key/group, not a transaction across the whole lake or several providers.

The archive always includes the adapter's tables before normalization/checks. Adapters may
also supply `FetchResult.raw_payload`, `raw_media_type`, `source_uri`, `published_at` and
`completeness_evidence`. Yahoo archives a serialized yfinance history DataFrame; it does not
claim to retain Yahoo's original HTTP response bytes. `complete=False` rejects a response
without publishing coverage. The default True preserves the successful-response source contract;
it does not certify a complete exchange session. An empty successful answer can establish
no-data coverage, with missing completeness evidence still visible in its receipt.

## Backtests without lookahead (`lake.at`)

```python
past = lake.at("2025-11-10T20:00:00+05:30")
prices = past.get_equity_prices(["TCS", "INFY"], "2024-01-01", adjust="split_adjusted")
futures = past.get_fo_prices("NIFTY", "2025-11-01", instrument="FUTIDX")
actions = past.get_corporate_actions("TCS")
calendar = past.get_exchange_calendar("2025-01-01", "2025-12-31")
```

`lake.at(moment)` is the lake as it stood then. Something published on 10 November and corrected
on 20 November shows its first value at every moment before the correction was stored, and the
corrected value after. Use it for every backtest: make one per decision time and read from it.
Plain reads (`lake.get_equity_prices(...)`) always show today's corrected data.

- It never downloads or writes, and refuses a moment in the future or without a timezone.
- A session counts from the moment its file was stored or, for history downloaded later, from the
  start of the next India day. `end` is cut to the latest session that was public.
- Adjusted prices are anchored at each stock's last bar in the answer and use only events that had
  taken effect, so a later split changes neither the returns nor the price level.
- `get_corporate_actions` shows an event from its ex-date, or earlier when the lake or a reviewed
  document shows its terms earlier. An announcement time alone proves no terms.
- The calendar marks a day `unknown` when nothing published by then settled it.
- `with_specs`, contract specifications, rolls, the security master, rename lists, Yahoo and
  crypto have no rule for what was public when. They raise `NotPointInTimeError`.

**What can't be known.** The lake sees corrections from its first download on. Most history was
downloaded in October 2026, so a correction NSE made before that is already inside the first
download. Price and action rows say which case they are in the column `point_in_time_basis`:

| `point_in_time_basis` | Meaning |
| --- | --- |
| `observed` | The lake had stored exactly this by that moment. |
| `first_download` | Stored later; assumed to equal what was first published. |

If the lake knows that an older version existed and it was deleted, the read raises
`HistoryUnavailableError` instead of showing the correction.

## The Indian stock datasets

| Dataset | Columns |
| --- | --- |
| `stock_daily_prices` | `symbol, date, open, high, low, close, volume, fetched_at` |
| `stock_corporate_actions` | `symbol, date, dividend, split_ratio, fetched_at` |

**Symbols.** `NSE:RELIANCE` and `BSE:RELIANCE` are the standard form, and that's what comes back
in the `symbol` column. `RELIANCE` on its own means NSE. `reliance`, `RELIANCE.NS` and
`RELIANCE.BO` are accepted too. Symbols may contain capital letters, digits, `&` and `-` (for
example `M&M`, `BAJAJ-AUTO`). Anything else raises `ValueError` before any fetch.

**Prices** are Yahoo's: adjusted for splits and bonus issues, not for dividends. Yahoo also
applies its own factors to some rights issues and demergers (see
[corporate actions](#corporate-actions-and-adjustment-factors)), so these are not raw exchange
prices. `adjust="total_return"` also adjusts for dividends, as if every dividend were reinvested. The
adjusted prices are pinned to the last day in the result, so asking for a different window gives
different price levels but the same day-to-day returns. Never mix adjusted prices from two
different calls in one series. The result declares its basis in `prices.attrs["price_basis"]`
(`provider_adjusted`, or `provider_adjusted_yahoo_total_return` with `adjust="total_return"`), which
the factor functions below check so they never adjust twice.

**Corporate actions** have one row per day with a dividend or a split. On a split-only day
`dividend` is 0.0; on a dividend-only day `split_ratio` is 1.0. A 1:1 bonus issue is a split
ratio of 2. Yahoo restates past dividends for later splits, and the rows carry no announcement
time or identity. For an auditable ledger use
[`get_corporate_action_ledger`](#corporate-actions-and-adjustment-factors); keep this dataset
as a secondary comparison.

**Prices and corporate actions are fetched, stored and deleted together**, because they come
from the same Yahoo call. Asking for one stores both.

**Stock splits and bonus issues.** After a split, Yahoo rewrites a stock's whole price history.
When a missing range or explicit refresh triggers a source call, the lake compares overlapping
history and can fetch everything stored for that stock again, logging a
`history_rewritten` warning. You don't need to do anything, but a later call can be slower than
expected.

**Terms of use.** Yahoo Finance allows personal use only. Use it for building and research, and
switch to a licensed source before trading real money.

**Official exchange prices** are a separate call, `get_nse_equity_prices` below. The Yahoo
datasets are never relabelled as raw exchange data, and their cached data is unaffected.

## Canonical NSE equity prices (`get_equity_prices`)

```python
raw = lake.get_equity_prices(["RELIANCE", "TCS"], "2024-10-21", "2024-10-31")
adjusted = lake.get_equity_prices(
    "RELIANCE",
    "2024-10-21",
    "2024-10-31",
    adjust="split_adjusted",
    on_unverified_coverage="flag",  # label rows without approved coverage, without a warning
)
pin = lake.snapshot_adjusted_equity_prices(
    "RELIANCE", "2024-10-21", "2024-10-31", convention="split_adjusted"
)
same = lake.get_equity_prices(
    "RELIANCE",
    "2024-10-21",
    "2024-10-31",
    adjust="split_adjusted",
    on_unverified_coverage="flag",
    snapshot_id=pin,
)
```

`get_equity_prices(identifiers, start, end, *, adjust="none", price_quality="raw", by="symbol",
series_priority=("EQ", "BE", "BZ"), anchor=None, known_at=None, replay="observed", reviewed_terms=(),
on_unresolved="raise", on_unverified_coverage="warn", cache="normal", on_error="raise",
snapshot_id=None)` is the canonical equity price contract. It reads the official NSE session
files described in the next section, and adds:

- **One row per (query, date).** The series is the first of `series_priority` traded that
  day; `series_selected_by` says why (`only_series`, `series_priority`, `approved_alias`).
  Two rows of the same priority on one date raise `AmbiguousIdentityError`.
- **NSE only.** `BSE:` symbols, or NSE and BSE mixed in one call, raise `MigrationError`;
  use `get_yahoo_prices` for BSE.
- **Identity.** Before 22-Jun-2011 a row gets its ISIN only from an approved identity alias
  in the reviewed evidence (`identity_basis="approved_alias"`, `identity_fact_id`). Without
  one, the rows raise `UnknownIdentityError` (or come back unresolved with
  `on_unresolved="flag"`). `lineage_id` ties ISINs an approved lineage fact joins (e.g. a
  face-value split that changed the ISIN); a symbol whose ISIN changed without one raises.
  `pre_event_instrument_id` and `post_event_instrument_id` are the bar's own instrument.
- **Exact observed replay.** Set timezone-aware `known_at`. The default
  `replay="observed"` selects the archive revision already committed by that cutoff
  and exposes its `replay_available_at`. It never refreshes or applies current
  identity overlays. It supports raw prices only, not adjustments or pinned overrides.
  A selected calendar closure and a positive-volume bhavcopy retained by the same cutoff
  raise `SessionEvidenceConflictError`, even when the trades are in other instruments.
  The exception carries the segment, date and archive SHA-256. Missing or expired
  vintages do not become today's archive.
- **Publication diagnostics.** Without a cutoff, publication-rule estimates can
  still be inspected. With a cutoff, `replay="assume_original"` explicitly opts into
  applying those session-level estimates to the selected archive, even when its
  exact release time or version is unproved. Do not use it for strict backtests.
- **Adjustment.** `adjust` is `"none"` or a convention. Adjusted calls add `adj_open` to
  `adj_volume`, `price_factor`, `volume_factor`, `continuity_break`, `factor_available_at`,
  `anchor_date` and `convention`, using NSE ledger factors plus approved reviewed terms and
  your `reviewed_terms` (which must agree with the approved ones, or the call raises).
  `anchor` defaults to each query's last bar.
- **Coverage.** Each adjusted row has `action_coverage`: `verified` when approved coverage
  and census facts cover every event between the row's date and the anchor (in either
  order: a row may be dated after an earlier `anchor`) and nothing in that window is
  unresolved; `exchange_ledger_only` when there is no coverage fact (the NSE feed is all
  there is); `unverified` otherwise, with `coverage_reason` (e.g.
  `anchor_after_verified_through`, `row_after_verified_through`, `unresolved_factor:<date>`,
  `unexplained_price_jump:<date>`, `unverified_session:<date>`, or `action_list_unavailable`
  when `on_error="skip"` skipped the stock's action list, so nothing was adjusted)
  and `coverage_fact_ids`. By default `unverified` rows raise `ActionCoverageError`
  and `exchange_ledger_only` rows come back with one `ActionCoverageWarning` naming the
  stocks: NSE's list is their only evidence and may miss events.
  `on_unverified_coverage="raise"` refuses both, for work that needs reviewed data, and
  `"flag"` labels both without a warning.
- **Weekends nobody reviewed.** NSE circulars were reviewed only for the dates in
  `nse_calendar_evidence`, so an earlier or later weekend can't be proved closed. If NSE's
  previous close on the next bar equals the last bar's close, the rows are
  `exchange_ledger_only` (reason `unreviewed_weekend:<date>` for a reviewed stock), never
  `verified`. If it differs, a session may be missing and they are `unverified`.
- **Unexplained price jumps.** An adjusted read compares each bar with the one before it. If
  NSE printed a different previous close (by more than 5%; 25% down or 50% up when the stock was
  absent in between), or the ISIN changed and the price moved by more than 25% down or 50% up,
  and no listed corporate action explains it, the day is an unresolved `unexplained_price_jump`:
  the call raises `UnresolvedAdjustmentError`, or with `on_unresolved="flag"` sets
  `continuity_break` and leaves the rows before it `unverified`. Large moves with a matching
  previous close and the same ISIN are treated as real. Raw prices are never changed.
- **Possible missed splits and bonuses.** NSE doesn't restate the previous close for a bonus, so
  one missing from its list looks like a real fall. An overnight move of 25% or more with
  nothing listed, in rows that aren't `verified`, gets `possible_missed_action` in
  `quality_flags` and an `ActionCoverageWarning` (not with `"flag"`). Check it: if it was an
  event, the adjusted prices before it are wrong. Smaller ones, such as a 1:4 bonus, are missed.
- **Warnings.** The call warns with `IncompletePricesWarning` (a `UserWarning`) when:
  - an identifier has no rows in the whole range, e.g. a mistyped symbol;
  - part of the range is under another symbol because NSE renamed the stock. The warning names
    the symbols; `by="isin"` returns every symbol's rows. It needs the rename list, which a
    normal read fetches only when a symbol falls short. "ISIN not checked" means the files
    around the rename aren't stored. A rename that also changed the ISIN isn't reported;
  - a symbol falls short and the rename list can't be read, so renames can't be ruled out. A
    new listing gets this too, until the list is stored;
  - with `cache="offline"` and `adjust`, the prices or the anchor run past the day the stock's
    corporate-action list was last fetched, so later events are missing.

  `bars.attrs["incomplete"]` holds the same messages. To make them fatal: `warnings.simplefilter("error", IncompletePricesWarning)`.
- **attrs.** `dsc_frame="equity_prices"`, `evidence_digest`, `evidence_facts` (each fact used,
  with its digest), `versions` (parser, factors, coverage, identity), `skipped_sessions`
  (with `on_error="skip"`; each query's next bar gets `after_unverified_session` in
  `quality_flags`) and `ledger_symbols`. `to_wide(frame, "close")` pivots on `query`.
  The frame can't be passed to `get_adjusted_prices` or `adjust_prices` again.

`snapshot_adjusted_equity_prices(identifiers, start, end, *, convention, anchor=None,
by="symbol", series_priority=..., reviewed_terms=())` never fetches: run the read first. It
pins the session files and calendar, the corporate-action observations, the evidence facts
used and their manifest, the four rule versions, the convention, the anchor and your terms.
Reading with `snapshot_id=pin` uses only pinned data and raises `HistoryUnavailableError`
naming whatever no longer matches (a different `adjust`, `anchor` or `reviewed_terms`, a
library with other rule versions, a fact whose digest changed). A `snapshot_nse_equity_prices`
pin also works for `adjust="none"`.

**What was checked.** The [DSC-44 reconciliation](evidence/dsc-44-reliance-equity-prices.json)
reads RELIANCE through `get_equity_prices` over three sessions around each of the 11
corporate actions NSE serves from 2017 to 2025 (two 1:1 bonuses, eight dividends, the 2020
rights issue and the 2023 JFSL demerger), under every convention. Raw closes stayed untouched,
every cumulative factor and every dividend and bonus factor matched an independent
recomputation from the ex-date file, and the rights issue and demerger came back as continuity
breaks: 0 differences. No row is `verified`, because no coverage, census or identity record
in the reviewed evidence is approved yet; the accepted window is empty until it is.
`examples/equity_prices_reconciliation.py` re-creates the file (`--offline` against a lake that
already holds the sessions).

## Official NSE daily equity prices

```python
from dsc_datalake import DataLake, raw_prices_for_adjustment

lake = DataLake()
bars = lake.get_nse_equity_prices(["RELIANCE", "TCS"], "2024-10-21", "2024-10-31")
infy = lake.get_nse_equity_prices("INFY", "2024-10-21", "2024-10-31")  # same files, no download
eternal = lake.get_nse_equity_prices("INE758T01015", "2025-04-07", "2025-04-09", by="isin")
coverage = lake.nse_equity_coverage(["RELIANCE", "HDFC"], "2024-10-21", "2024-11-03")
pin = lake.snapshot_nse_equity_prices("2024-10-21", "2024-10-31")
same = lake.get_nse_equity_prices(["RELIANCE", "TCS"], "2024-10-21", "2024-10-31", snapshot_id=pin)
```

`examples/nse_equity_prices.py` runs every step below against real NSE files (one notebook
cell per `# %%` block).

`get_nse_equity_prices(identifiers, start, end, *, by="symbol", series=("EQ", "BE", "BZ"),
identity="strict", price_quality="raw", probe_unknown_weekends=False, cache="normal", on_error="raise",
snapshot_id=None, as_of=None)` returns official, **unadjusted** NSE cash-market daily bars
for every day from `start` to `end`, both included. Scope: NSE CM equity shares, daily only.
Futures, options, intraday, live data and BSE are not covered.

**Where the prices come from.** Each bar is a row of NSE's CM bhavcopy for that session (the
[`nse_cm_bhavcopy`](#reference-prices-nse_cm_bhavcopy) dataset). One file holds every
instrument, so a missing session is downloaded once, stored, and then reused by every symbol,
overlapping range, concurrent caller and process. Asking for another stock over cached
sessions downloads nothing. Only the requested days are fetched; nothing is fetched ahead, and
there is no scheduled refresh. Files before 8-Jul-2024 are NSE's legacy format and later ones
UDiFF; both give the same columns.

**Identifiers** (`by`):

| `by` | Matches | Renames |
| --- | --- | --- |
| `"symbol"` | The ticker exactly as each day's file published it, e.g. `"RELIANCE"` or `"NSE:M&M"`. | Not followed: `ZOMATO` stops on 8-Apr-2025, `ETERNAL` starts on 9-Apr-2025. |
| `"isin"` | The ISIN each day's file reported. | Followed while the ISIN is unchanged; `symbol` shows each day's ticker. |
| `"instrument_id"` | The lake's `sec_...` security ID, derived from the reported ISIN. | Same as ISIN. |

A changed ISIN (a merger, a demerger, often a face-value split) is a different security, and
the lake never joins two ISINs. With `identity="strict"` (the default):

- a symbol whose rows carry more than one ISIN in the range raises `AmbiguousIdentityError`,
  because the ticker was reused or the security changed. Query `by="isin"` to follow one
  security, or pass `identity="unresolved"` to get the literal symbol rows, labelled
  `identity_status="multiple_isins_for_symbol"`;
- rows without a valid ISIN raise `UnknownIdentityError`. NSE's files carry ISINs only from
  22-Jun-2011, so older bars need `identity="unresolved"` (`identity_status="isin_not_reported"`,
  `instrument_id` null);
- `by="isin"`/`"instrument_id"` over files without an ISIN column raise `UnknownIdentityError`,
  because the security can't be looked for there. With `identity="unresolved"` those days are
  left out and logged as `session_coverage_unresolved`.

Identity checks only see the requested range. Today's security master is never used for these
bars, and historical data is never filtered through today's list of listed companies.

**Which instruments count as equity.** `series` defaults to `EQ` (normal rolling settlement),
`BE` and `BZ` (trade-for-trade). Series alone isn't enough: ETFs such as `NIFTYBEES` trade in
`EQ` too. So a row also needs an ISIN whose security-type digits (characters 8-9) are `01`
(equity shares) with an `INE` or `IN9` prefix. `IN9` covers partly-paid shares and
differential-voting shares such as `TATAMTRDVR`. Fund units (`INF`), debt, preference shares,
warrants, rights entitlements, REIT/InvIT units and government securities are left out even
if you ask for their series. Pass `series=` to choose others, e.g. `series="SM"` for SME
equities or `series="T0"` for T+0 settlement. This classification reads the ISIN layout; it is
not a verified instrument master. Rows from before 22-Jun-2011 have no ISIN and are classified
by series only (`classification="unverified_no_isin"`). Different series are separate rows,
never merged.

**Columns.** One row per identifier, session, symbol and series, sorted in that order. An
empty result has the same columns and types.

| Column | Meaning |
| --- | --- |
| `query` | The identifier you asked for, standardized (upper-case symbol, ISIN, or `sec_` ID). |
| `date` | The session's India date (midnight, no time zone). |
| `exchange`, `segment` | `NSE`, `CM`. |
| `symbol`, `series`, `isin` | As published in that session's file. `isin` is null before 22-Jun-2011. |
| `instrument_id`, `listing_id` | ISIN-scoped security ID and its NSE listing ID, only when the reported ISIN is valid. |
| `identity_basis` | `bhavcopy_isin`, `isin_not_reported` or `isin_invalid`. |
| `identity_status` | `resolved`, `multiple_isins_for_symbol`, `isin_not_reported` or `isin_invalid`. |
| `classification` | `equity_share_isin`, `unverified_no_isin` or `unverified_invalid_isin`. |
| `open`, `high`, `low`, `close`, `last`, `prev_close` | INR per share, as NSE published them. `prev_close` is NSE's raw previous close. |
| `volume` | Shares traded. |
| `turnover` | Traded value in INR (not lakhs; checked for both formats from 2005 to 2026). |
| `trades` | Number of trades; null before 22-Jun-2011. |
| `currency`, `granularity`, `price_basis` | `INR`, `1d`, `raw`. |
| `bar_status` | `traded`, `no_trades_reported` (volume 0), `prices_missing` or `volume_not_published`. |
| `quality_flags` | `;`-separated warnings, see below. Empty when there are none. |
| `calendar_status`, `session_type` | From the CM exchange calendar, e.g. `open`/`regular`, `open`/`muhurat`, or `unknown`. |
| `session_open_utc`, `session_close_utc` | Normal-market hours from the calendar; null when the calendar has no reviewed hours. |
| `file_format`, `evidence_url`, `evidence_sha256` | The original NSE file and its SHA-256. |
| `revision_id` | The lake's stored revision of that session file. |
| `fetched_at` | When this lake downloaded the file (UTC). |
| `available_at`, `availability_basis` | When this lake committed the file (`lake_commit`); see below. |

`bars.attrs` repeats the basis, currency and units (`bars.attrs["units"]["turnover"] == "INR"`).

**Zero and blank values are not prices.** Legacy files write `0` for a missing last price where
UDiFF leaves it blank. Both come back as NaN, flagged `zero_sentinel:<column>` or
`not_published:<column>`. The stored file keeps what NSE wrote, so `get_bhavcopy` still shows
the `0`. A bar is never invented or forward-filled.

**Quality flags** mark things that can be real, so nothing is rejected for them:
`outside_high_low` (open or close outside the day's range), `large_move` (close more than 40%
from NSE's previous close, as on a bonus ex-date), `prev_close_differs` (NSE's previous close
isn't the previous bar's close), `after_absence` (the instrument was missing from a valid file
since its last bar) and `after_unverified_session` (a day since the last bar had no usable file
and no proof of closure). Impossible values (negative, infinite or `nan`-text numbers, a high
below the low, duplicate rows, another date) reject that session's whole file before it's
stored. A non-finite value in a file stored before that check is returned as NaN, flagged
`non_finite:<column>`, and its bar is never `traded`.

**Days and missing data.** Every day in the range gets one of these outcomes:

| Outcome | Meaning | Effect |
| --- | --- | --- |
| `valid` | The session file was downloaded (or read) and passed every check. | Bars for the instruments in it. |
| `closed` | The CM calendar shows the day closed. | Not fetched; no bars. |
| `not_yet_available`, `future` | Today before 18:30 and the CM close plus 3 hours, or after today. | Not fetched; not stored. |
| `archive_missing_open` | NSE has no file for a day the calendar shows open, or for a weekday when the calendar couldn't be read. | Error. |
| `fetch_failed` | HTTP error, access refusal, rate limit or network failure. | Error. |
| `invalid_file` | Malformed, wrong date, missing columns, duplicates or impossible values. The message names the failed check. | Error. The refused bytes are kept under `_rejected/`. |
| `incomplete_download` | NSE answered, but the zip or gzip was cut off or damaged on every retry. | Error. The bytes are kept under `_rejected/`; the next call tries again. |
| `not_stored` | `cache="offline"` and an open day, or any weekday not proven closed, isn't stored. | `CacheMissError`. |
| `not_in_snapshot`, `history_unavailable` | A pinned or `as_of` read has no retained file for such a day, or for any day whose file the lake has ever stored. A stored closure also falls here if the selected calendar shows the session open. | `HistoryUnavailableError`. |
| `archive_missing_calendar_unknown` | A live 404, and the calendar says `unknown` (or, before 2011, has nothing). | Unresolved: warned, not filled. |
| `calendar_unknown_not_probed` | An unknown weekend that wasn't asked for (see below). | Unresolved. |
| `calendar_unknown_not_stored` | An unknown weekend never stored, in an offline or historical read. | Unresolved. |
| `stored_no_session` | An empty item stored when the calendar then said closed, but the selected calendar does not prove closure. | Unresolved, or `history_unavailable` on a historical read with an open calendar. |
| `provider_gap_reviewed` | F&O only: an approved `source_file_gap` names a missing file for an open session. Applies on live, offline, `as_of` and pinned reads; a pin applies only the gaps it recorded. The packaged 30-Mar-2021 candidate is unapproved. | Unresolved. Strict price-quality and observed reads require coverage. |

A refused file (a parser failure or a cut-off download) is saved as
`_rejected/<dataset>/<source>/<key>/<sha256>.bin` with a `<sha256>.json` note giving the error,
the check that failed, the URL, the size and when it was received. The same bytes are saved once.

Errors raise `FetchFailedError` (one entry per failed day in `error.failures`) with
`on_error="raise"`. With `on_error="skip"` the other days are returned and each failed day is
logged as `skipped`. Unresolved days never raise; they are logged once per call as
`session_coverage_unresolved`. A failure never becomes stored "no data".

**The calendar decides what is fetched.** Closed days are never requested. Weekdays the calendar
can't vouch for are fetched. Weekends outside the reviewed window (before 2019) are `unknown`
because NSE held some weekend sessions; they are only fetched with `probe_unknown_weekends=True`,
which costs one request per weekend day and, for a 404, is repeated on the next call (nothing is
stored for it). NSE has no holiday list before 2011 (`calendar_status="no_nse_calendar"`), so
older holidays show up as `archive_missing_calendar_unknown` on a live read. If the calendar
can't be read (`calendar_status="calendar_unavailable"`), weekdays are treated as expected
sessions, so a missing archive is an error rather than unresolved. Offline and historical reads
can't probe, so they require a stored file for every weekday not proven closed: an offline read
over a pre-2011 holiday raises `CacheMissError` (use `nse_equity_coverage` or `on_error="skip"`).
Today's file is used only after 18:30 India time and the CM close plus 3 hours (22:00 after a
19:00 Muhurat close); if today's session has no known close, not before the next day. Pinned
and `as_of` reads don't clip to today: a day without retained coverage raises.

**Instrument completeness is separate from file completeness.** A valid whole-market file proves
NSE published that session, not that every stock traded. An instrument missing from a valid file
is `absent` in the coverage report: it didn't trade, was suspended, wasn't listed yet, or had
been delisted, and the file can't say which.

**Three kinds of time.** `date` is when trading happened. `available_at` is when this lake
committed the file, never earlier than `fetched_at`; NSE's own publication time is not recorded,
and the session close is not proof the file was out then. `as_of` and `snapshot_id` select the
lake's stored revisions. A file downloaded today is not available to a query `as_of` 2024.

**Cache options.** `cache="normal"` reads stored sessions and fetches missing ones.
`cache="offline"` never fetches; a stored file is required for every weekday not proven
closed, and unknown weekends are reported. `cache="refresh"` downloads every requested session again (a deliberate correction;
each is a new revision). Requests share the NSE client's one-second spacing and retries. Reading
is about 20 ms per stored session file, so ten years (about 2,500 sessions) takes about a minute.

### Coverage report

`nse_equity_coverage(identifiers, start, end, *, by="symbol", series=..., probe_unknown_weekends=False,
cache="normal", snapshot_id=None, as_of=None)` follows the same fetching rules but never raises
for failed sessions, nor for an expired or not-yet-stored historical calendar (it reports the
calendar as unavailable instead). It returns an `NseEquityCoverage` with:

- `sessions`: one row per date: `date, calendar_status, session_type, session_open_utc,
  session_close_utc, file_status, file_format, rows_in_file, evidence_url, evidence_sha256,
  revision_id, fetched_at, available_at, detail`. `calendar_status` is the calendar's
  `open`/`closed`/`unknown`, `calendar_unavailable` when its year couldn't be read, or
  `no_nse_calendar` before 2011.
- `instruments`: one row per identifier and date: `query, date, file_status,
  instrument_status, symbols, series, isins, bars`. `instrument_status` is `present`, `absent`,
  `other_series_only` (in the file, but not in the chosen series), `excluded_not_equity` (e.g.
  an ETF), `isin_not_in_file` (an ISIN query on a file without ISINs) or `not_applicable`
  (no valid file that day).
- `summary`: one row per identifier with day counts per outcome, `market_files_complete`
  (True only when no day is failed, unresolved, `not_yet_available` or `future`; a range that
  reaches past now is never complete), `present_in_every_valid_file` (about the valid files
  only; read it together with `market_files_complete`), `first_observed_date`, `last_observed_date`, the symbols,
  series and ISINs seen, and `identity_status`.
- `limitations`: what the report can't tell you, plus notes such as years without a calendar.

`first_observed_date`/`last_observed_date` are the first and last requested sessions with a
bar. They are not listing or delisting dates. To audit a longer window, call
`nse_equity_coverage` over it deliberately: 2015 to today is about 2,900 session files, at
least a second apart. Nothing does this automatically.

### Pinning and `as_of`

`snapshot_nse_equity_prices(start, end)` pins every stored session file in the range together
with the CM calendar and returns one ID. It never fetches, so run the query first; with no
session file stored in the range it raises `CacheMissError`. Read it back
with `get_nse_equity_prices(..., snapshot_id=pin)` (or `nse_equity_coverage`) for any
identifiers and any sub-range: the result uses the pinned files *and* the pinned calendar, so
a later calendar or file correction doesn't change it. A day the pin doesn't hold raises
`HistoryUnavailableError` (open days and weekdays not proven closed) or is reported unresolved
(unknown weekends); nothing is
downloaded. `as_of=` instead resolves each session file and the calendar at that moment.

Corrections add versions **per session file** and the pin keeps reading the old ones. After
`prune` of a pinned session, reading the pin (or an `as_of` before it) raises
`HistoryUnavailableError` instead of returning newer data. `snapshot_info(pin)["components"]`
shows the session-file pin and the calendar pin it refers to. `lake.get(...)` refuses this kind
of pin.

### Adjusting for corporate actions (optional)

The bars are never adjusted. For research series, shape them with
`raw_prices_for_adjustment(bars, *, ledger_symbol=None)` and use the existing factor engine:

```python
reliance = bars[bars["query"] == "RELIANCE"]
adjusted = lake.get_adjusted_prices(
    "RELIANCE",
    "2024-10-21",
    "2024-10-31",
    prices=raw_prices_for_adjustment(reliance),
    price_basis="raw",
    convention="split_adjusted",
    on_unverified_coverage="flag",  # read action_coverage: nothing is verified yet
)  # close stays 2655.70 on 25-Oct-2024; adj_close is 1327.85 for the 1:1 bonus
```

`get_equity_prices(..., adjust=...)` does all of this in one call, with coverage labels and
composite pins. `raw_prices_for_adjustment` (optionally with `lineage_table=` from approved
lineage facts, to accept an ISIN change within one lineage) needs one identifier with one row
per date (pick one series; empty bars give an empty frame), and
every row must be one proven security: `identity_status="resolved"` and a single
`instrument_id`. Bars of a reused ticker or a changed ISIN (from `identity="unresolved"`)
raise `AmbiguousIdentityError`, and bars without a valid ISIN (before 22-Jun-2011) raise
`UnknownIdentityError`, because one adjusted series across two securities would be wrong. It
returns `symbol, date, open, high, low, close, volume, series, isin` with `symbol` set to
`NSE:<ledger_symbol>` and `attrs["price_basis"] = "raw"`. The ledger lists a renamed stock's
actions under its *current* symbol, so bars that span a rename must name it:
`raw_prices_for_adjustment(eternal, ledger_symbol="ETERNAL")`. Passing the bars straight to
`adjust_prices` or `get_adjusted_prices` raises `IncompatibleAdjustmentError`, because their
`symbol` wouldn't match the ledger and every factor would be silently missed. All the factor
rules still apply: unresolved rights issues and demergers raise `UnresolvedAdjustmentError`,
adjusted output can't be adjusted again, and raw prices can't be declared `provider_adjusted`.
Adjustment doesn't turn raw traded prices into theoretical ex-dividend prices.

For a reproducible adjusted series, pin the factor inputs as well: the ledger
(`lake.snapshot("corporate_action_observations", keys=...)`) and its ex-date bhavcopy sessions.
`get_adjusted_prices` reads today's ledger; compute factors with
`get_adjustment_factors(..., snapshot_id=ledger_pin)` and call `adjust_prices` yourself for a
pinned run.

### What was checked

The [DSC-31 sample](evidence/dsc-31-nse-equity-prices-sample.json) holds real NSE and Yahoo
records with URLs and SHA-256 hashes: RELIANCE, TCS, INFY and HDFCBANK across the
legacy/UDiFF switch (3-9 Jul 2024), RELIANCE around its 1:1 bonus ex-date (28-Oct-2024), the
ZOMATO to ETERNAL rename (9-Apr-2025, same ISIN) and HDFC's last sessions before its merger
(absent from 13-Jul-2023): 17 sessions in all. Every compared bar matched NSE's separately
published security-wise report (`sec_bhavdata_full`) field for field, and Yahoo's closes and
volumes after undoing Yahoo's split factors. For 5-Jul-2024, the one session NSE published in both formats, all 2,775 rows agreed
except the `0`-versus-blank last price above. A 12-file audit from 2005 to 2026 confirmed the
units and the 22-Jun-2011 ISIN boundary. `examples/nse_equity_prices_reconciliation.py`
re-creates the sample. It is a sample, not a completeness check of 2015 to today.

## Equity identities and dated reference observations

```python
from dsc_datalake import DataLake

lake = DataLake()
master = lake.get_security_master()  # today's India observation date; fetches only on a miss
day = master["observation_date"].iloc[0].date()
identity = lake.resolve_security("RELIANCE", on=day)
print(identity.instrument_id, identity.listing_id, identity.isin)

# Generic form is a date-range dataset with no instrument keys: one whole-market file per date.
same = lake.get("security_master", start=day, end=day, cache="offline")
pin = lake.snapshot("security_master")
pinned = lake.get_security_master(day, snapshot_id=pin)
receipts = lake.receipts("security_master")
```

`get_security_master(on=None, *, cache="normal", snapshot_id=None, as_of=None)` returns a pandas
DataFrame. `on` is the observation date, defaulting to today in Asia/Kolkata. Its columns are
`observation_date, instrument_id, listing_id, issuer_id, exchange, currency, symbol, series,
isin, company_name, listing_date, delisting_date, valid_from, valid_to, available_at,
validity_basis, evidence_url, evidence_sha256, fetched_at`.

The built-in source downloads NSE's current mainboard equity list and the public symbol/name
change files, preserving all three original files in a receipt. Only the current list is
normalized into security rows. Changes without historical ISIN evidence are retained raw,
not silently attached to today's security. SME, ETFs, BSE and derivatives are not covered by
this source. No paid broker account is required. This begins DSC-27 and remains Limited.

Security IDs are deterministic UUID5 identifiers scoped to an ISIN; ticker renames with the
same ISIN retain identity. A listing has a different stable ID for each exchange. Issuer IDs
are null: a company name does not establish an issuer relationship. Different ISINs are not
automatically linked through a merger/demerger/share-class change. Predecessor/successor and
issuer relationships still require reviewed evidence and further onboarding work.

Current list evidence has `validity_basis="observed_day"`: `[valid_from, valid_to)` covers
only its observation date. A published listing date does not establish when the current ticker
started. `available_at` is local end-of-download time, not an invented exchange publication
timestamp. Missing historical dates fail with `FetchFailedError`; the source never backfills
them with today's list. An already cached older observation remains available after a security
disappears from later lists. Disappearance does not populate `delisting_date`.

The same-day repeat makes no network call. A request for a new current observation day fetches
that missing date on demand; there is no scheduler or age refresh. Reference data can be
observed during the day without waiting for the price-bar 18:30 cutoff. This does not mean that
those securities traded or that today's prices are complete. Explicit correction uses
`get_security_master(on=today, cache="refresh")`. A whole-history `refresh("security_master")`
cannot repair past dates through a mutable current-list source and will fail when archives
are needed. Future observation dates return an empty frame under the generic clipping policy.

`lake.resolve_security(identifier, on, *, exchange="NSE", series=None, cache="normal",
snapshot_id=None, as_of=None)` returns an immutable `SecurityIdentity` containing the IDs,
exchange, symbol, series, ISIN, company name, currency, validity basis and evidence URL/hash.
It accepts a symbol or ISIN; an exchange prefix must match the exchange argument. Specify
series when evidence would otherwise be ambiguous. An unknown mapping raises
`UnknownIdentityError`, and conflicting identities/series raise `AmbiguousIdentityError`.
The lookup does not silently choose the latest row. Missing cache/source coverage can fail
before lookup. This resolver does not alter the existing Yahoo ticker-based price API.

For already verified interval tables, the pure helper `resolve_security(frame, identifier, on,
*, exchange="NSE", series=None, known_at=None)` is importable from `dsc_datalake`. It resolves
only explicit half-open validity intervals and optional aware knowledge-time bounds. This
helper neither ingests an archive nor claims that arbitrary caller-supplied rows were verified.
`listing_date` is inclusive and `delisting_date` is treated as the exclusive first invalid date;
source adapters must normalize contrary provider conventions before using that field.

Snapshot/as_of selection uses the existing no-fetch historical API, and every version is kept.
Local knowledge starts at commit/receipt time.
Historical backfill, delisting/issuer evidence and acceptance reconciliation remain pending.

### Guidelines for using identities

**History only exists from the days you asked.** The source can only record today's list, so
your identity history starts from the first day anyone called `get_security_master()` or
`resolve_security(..., on=today)` against this lake folder. If you want a running record, call
`lake.get_security_master()` once on each day you work. There is no background job to do it for you.

**Read one day at a time.** A range such as `lake.get("security_master", start=a, end=b)` fails
if any day in it was never observed, even with `cache="offline"`. `lake.summary()` shows only
the first and last stored day, not the gaps between them. To collect what you have, loop over
days offline and skip the missing ones:

```python
import pandas as pd
from dsc_datalake import CacheMissError

frames = []
for day in pd.date_range("2025-01-01", "2025-01-31").date:
    try:
        frames.append(lake.get_security_master(day, cache="offline"))
    except CacheMissError:
        pass  # not observed that day; don't fill it from another day
observed = pd.concat(frames) if frames else pd.DataFrame()
```

**Store IDs, not tickers.** Save `instrument_id` (the security) or `listing_id` (the security on
one exchange) in your own tables. A ticker can be renamed or reused; the ID only changes when
the ISIN changes. When an ISIN changes (merger, demerger, share-class change), you get a new
ID with no link to the old one. Don't join the two by company name.

**Resolve on the date you mean.** Pass the trading date you care about as `on`, not today's
date. An `UnknownIdentityError` for an old date means "not observed", not "didn't exist".
Don't retry with today's date and assume it applies to the past.

**Handle ambiguity explicitly.** If you get `AmbiguousIdentityError`, pass `series=` (for
example `"EQ"`) or look at the rows with `get_security_master(day)`. The resolver never picks
one for you.

**Joining to prices is manual.** To price a resolved NSE security, pass its ISIN to
`get_equity_prices(..., by="isin")`. `get_yahoo_prices` uses Yahoo tickers: pass
`f"{identity.exchange}:{identity.symbol}"` for the same date, and since a renamed stock may have
its whole Yahoo history under the new ticker, check the dates you get back.

**Don't use it as a universe.** A day's list contains securities listed on that day. It doesn't
show which stocks existed in the past, and a symbol missing from a later list hasn't
necessarily been delisted. Backtests that pick stocks from today's list have survivorship bias.

**Only fix today.** `get_security_master(cache="refresh")` re-downloads today's list. Past days
can't be corrected from this source; a refresh that includes them fails and leaves the stored
data as it was.

**Coverage.** NSE mainboard equities only (series such as `EQ`, `BE`, `BZ`). SME, ETFs, BSE
and derivatives aren't included. NSE's files are public reference data; check NSE's terms
before redistributing them.

### Ticker renames

```python
changes = lake.get_symbol_changes()  # today's NSE symbolchange.csv, one row per rename
lineage = lake.nse_symbol_lineage(["LTI", "AMARAJABAT"], cache="offline")
lineage[
    [
        "requested_symbol",
        "hop",
        "old_symbol",
        "new_symbol",
        "effective_date",
        "status",
        "ledger_symbol",
    ]
]
```

`nse_symbol_changes` is a daily observation of NSE's cumulative rename list (`observation_date,
old_symbol, new_symbol, effective_date, company_name, available_at, evidence_url,
evidence_sha256, fetched_at`), fetched for today only, like the security master. The list has no
ISINs, so it is evidence, not identity.

`nse_symbol_lineage(symbols, *, on=None, cache="normal", as_of=None)` follows each symbol's
renames after `on` and returns one row per hop: `requested_symbol, hop, old_symbol, new_symbol,
effective_date, company_name, isin_before, isin_after, status, ledger_symbol`. A hop is followed
only when the CM bhavcopies within 30 days either side of the effective date show the same ISIN
for the old and new symbol, or an approved `security_lineage` fact joins the two ISINs.

| `status` | Meaning | Followed? |
| --- | --- | --- |
| `isin_verified` | Same ISIN before and after the rename. | Yes |
| `lineage_verified` | Different ISINs joined by an approved `security_lineage` fact. | Yes |
| `isin_changed` | Different ISINs, no approved lineage. | No |
| `not_traded_near_rename` | No equity bar for one side within 30 days of the date. | No |
| `not_stored` | A session file in the search window is missing (offline) or failed. | No |
| `no_isin` | The rename is before 22-Jun-2011, when bhavcopies had no ISIN column. | No |
| `currently_listed` | The symbol is in the latest security master, so it is never followed (a reused ticker can't lead to another company). One row, hop 0. | No |
| `not_renamed` | NSE lists no rename after `on`. One row, hop 0. | n/a |

`ledger_symbol` is the last symbol reached: the one NSE serves the actions under. The chain stops
at the first hop that isn't followed. Two different next symbols for one ticker raise
`AmbiguousIdentityError` unless `on` picks one. `cache="offline"` and `as_of` never fetch;
the normal mode fetches today's list and any CM files in the search windows.

`get_equity_prices(..., adjust=...)` uses this for its factors: bars published as LTI before
5-Dec-2022 take their factors from LTM's actions, and the frame's `attrs["symbol_lineage"]`
says how. An adjusted pin records those hops and replays them, so a later change to NSE's list
can't change a pinned read. The existing `lineage_id` check still marks a factor of another
security `identity_mismatch`. `get_corporate_action_ledger`, `get_adjustment_factors` and
`get_adjusted_prices` take `follow_renames=True` for the same lookup.

The lookup never stops prices coming back. If the rename list can't be read (not stored, with
`cache="offline"`; NSE unreachable; an ambiguous entry), adjusted reads keep each query's
published symbol and log `rename_lookup_unavailable` once per call. A stock that was never
renamed (a merged-away MINDTREE or HDFC, say) then reads exactly as before, and a renamed one
fails as it did before 0.3.0, naming NSE's renames when a list is stored. One call reads the
security master and the rename list at most once each, and only their newest stored day.

## Exchange calendar and trading sessions

```python
from dsc_datalake import DataLake

lake = DataLake()
sessions = lake.get_exchange_calendar("2024-01-01", "2024-12-31")  # CM and FO rows per date
fo = lake.get_exchange_calendar("2024-11-01", "2024-11-01", segments="FO")
print(fo[["trading_status", "session_type", "open_local", "close_local", "close_utc"]])

# What NSE had published by a moment, for point-in-time research.
known = lake.get_exchange_calendar("2024-01-15", "2024-01-31", known_at="2024-01-18T20:00+05:30")

# Classify stored daily bars against the calendar.
report = lake.daily_completeness(["TCS", "INFY"], "2024-10-01", "2024-10-31")
```

`get_exchange_calendar(start, end, *, segments=("CM", "FO"), known_at=None, cache="normal",
snapshot_id=None, as_of=None)` returns one row per segment and India date, for dates up to
today. `CM` is NSE equities; `FO` is NSE index and stock futures and options. A miss fetches
whole calendar years from NSE's public trading- and clearing-holiday lists once, stores them,
and reuses them for every instrument and after restarts. There is no daily refresh job.

| Column | Meaning |
| --- | --- |
| `trading_status` | `open`, `closed` or `unknown`. Unknown means no reviewed evidence; never read it as closed. |
| `session_type` | `regular`, `special` (weekend or exceptional live session), `muhurat`, `trading_holiday`, `weekend` or `unknown`. |
| `holiday_name` | Name from NSE's trading-holiday list, also on Muhurat days when the normal market was closed. |
| `open_local`, `close_local` | Normal-market open and close as Asia/Kolkata timestamps; null when closed or unknown. |
| `open_utc`, `close_utc` | The same instants in UTC. `session_date` is always the India date. |
| `breaks` | Local `HH:MM-HH:MM` gap inside a split session, e.g. `10:00-11:30` on 2-Mar-2024. |
| `hours_basis` | `standard_rule`, `special_circular`, `standard_rule_unreviewed`, `exception_notice_unreviewed` or `not_known_at`. |
| `hours_note`, `hours_evidence` | Caveats (e.g. closing-auction scope) and the circular references for the hours. |
| `settlement_holiday`, `settlement_holiday_name` | From NSE's clearing-holiday list; weekends are settlement holidays; null when NSE has no clearing list. |
| `status_basis`, `status_evidence`, `status_evidence_url`, `status_evidence_sha256` | Why the status was chosen and the document behind it. |
| `status_available_at`, `hours_available_at`, `available_at` | When NSE had published the status, the hours, and both. Null when not verified. |
| `exceptions_reviewed` | True when circulars for that date were reviewed for special sessions and hour changes. |

**Trading and settlement holidays are different.** For example, 19-Feb-2026 is open for trading
but is a settlement holiday; 21-Oct-2025 had a Muhurat session but no settlement.

**Special sessions and changed hours come from dated circulars.** Budget-day sessions
(1-Feb-2025, a Saturday; 1-Feb-2026, a Sunday), the split disaster-recovery sessions on
2-Mar-2024 and 18-May-2024, and Muhurat sessions (1-Nov-2024 18:00-19:00; 21-Oct-2025
13:45-14:45) are open rows. From 3-Aug-2026 the CM close is 15:35 (closing auction for
derivative-eligible stocks) and the FO close is 15:40. Dates before 18-Oct-2010 have no hours rule.

**What is unknown.** Circulars were reviewed for 2019-01-01 to 2026-12-16. Outside that window,
weekends, Muhurat days and holiday-list rows that describe a session are `unknown`, and
weekday hours carry `hours_basis="standard_rule_unreviewed"`. Known 2011-2018 extended sessions
have no hours. Unplanned outages without a circular are not captured. Years before 2011 have
no NSE list, so asking for them raises `FetchFailedError` and stores nothing.
An empty trading list for either CM or FO also fails: it is unavailable calendar evidence,
not proof of a year of open weekdays. An empty clearing segment leaves its settlement status
unknown rather than asserting no settlement holidays. Calendar parser version 2 invalidates current coverage
made with older source settings; historical pins still reproduce their original evidence.

**Two kinds of time.** `known_at` (also available as the pure helper `as_known_at(frame,
known_at)`) hides NSE evidence published after that moment. Withheld statuses and hours lose
their holiday names, source references and publication timestamps. Clearing fields are null in
this view because clearing lists have no separate publication timestamp in the schema. A circular is treated as
published at the start of the India day after its date. `as_of` and `snapshot_id` instead pick
the lake's own stored revisions, by when this lake downloaded them. Only the current and
previous revisions are kept.

Future dates are not returned or stored, because published schedules can still change. Today's
row is available from 00:00 India time; that is the published schedule, not proof the session
has finished. Use `close_utc` for that.

### Daily completeness

`daily_completeness(symbols, start, end, *, segment="CM", publication_lag=timedelta(hours=3),
cache="normal")` fetches what's missing for the NSE symbols and the calendar, then returns one
row per symbol and date with columns `symbol, date, segment, trading_status, session_type,
close_utc, expected_available_at, has_bar, fetched_at, status`. The pure function
`daily_completeness(calendar, bars, symbols, now, ...)` does the same on frames you supply.

| `status` | Meaning |
| --- | --- |
| `present` | A bar exists, with volume. |
| `reported_no_trade` | The price source reported a bar with zero volume. |
| `closed` | The calendar says the segment was closed. |
| `calendar_unknown` | No session evidence for that date. |
| `session_not_closed` | Open, and the session hasn't closed yet. |
| `awaiting_publication` | Closed less than `publication_lag` ago (default 3 hours, an assumption); the bar may still come. |
| `missing` | Open, past the expected publication time, and no bar: either the report is missing or the instrument didn't trade or was suspended. The calendar cannot tell which. |
| `hours_unknown` | Open but with unreviewed hours, and no bar. |
| `bar_on_closed_session` | A bar exists on a closed day. Check the data. |
| `fetched_before_close` | The bar was fetched before the session closed (e.g. a Muhurat evening after the 18:30 price cutoff), so it may be partial. Refresh it. |

Only NSE symbols are accepted. A suspension, delisting or no-trade is an instrument fact; this
report never infers one from the calendar. `fetched_before_close` can still appear for bars
cached before the session-aware cutoff below existed.

### Session-aware daily price cutoff

For NSE symbols, `stock_daily_prices` and `stock_corporate_actions` treat a day as complete
only after **both** the fixed 18:30 India cutoff **and** that day's CM session close plus
3 hours (`Dataset.publication_lag`). On a Muhurat evening (1-Nov-2024, 18:00-19:00) the day
is fetched from 22:00, not 18:31; from 3-Aug-2026 the 15:35 close moves the normal cutoff to
18:35. The calendar can only delay the cutoff, never bring it forward. When the day is closed,
unknown or without reviewed hours, or the calendar can't be read, the fixed cutoff applies; a
read failure logs `calendar_unavailable`. A delay logs `cutoff_delayed`. `cache="offline"`
price reads use only the stored calendar and never download it. BSE symbols keep the fixed
cutoff. Normal price requests may fetch the current calendar year once (two small NSE files).

### Timing event-driven trades (earnings after the close)

```python
import pandas as pd

published = pd.Timestamp("2024-10-25 19:00", tz="Asia/Kolkata")  # Friday, after the close
first = lake.next_session(published, known_at=published)
first.session_date  # date(2024, 10, 28): Monday, never Friday's close
```

`next_session(available_at, *, segment="CM", known_at=None, cache="normal")` returns a
`NextSession` with `available_at, segment, session_date, session_type, open_utc, close_utc,
evidence`. It's the first session that opens strictly after `available_at`:

- Results released during a session map to the next session. That's conservative for daily
  strategies, which can't trade at a close they didn't know about in advance.
- A pre-open release (e.g. 08:00) maps to the same day's session.
- Holidays and weekends are skipped. Special and Muhurat sessions count, because they trade
  (Friday 19-Jan-2024 results map to Saturday 20-Jan-2024).
- Pass `known_at=available_at` to use only calendar evidence published by then. If a session
  was announced but its hours came later, `open_utc` is `None` and the session still counts.
- An unknown day before the answer raises `SessionUnknownError`. An answer after today raises
  `ValueError`. The pure `next_session(calendar, available_at, ...)` works on a frame you supply.

The lake doesn't hold earnings timestamps yet (DSC-34). Supply the verified publication time
yourself.

### Holiday-adjusted expiry

```python
result = lake.expiry_session("MIDCPNIFTY", "2024-01-22")
result.effective  # date(2024, 1, 20): the Saturday special session, per NSE/FAOP/60337
lake.expiry_session("NIFTY", "2025-10-21").effective  # date(2025, 10, 20), Muhurat skipped
```

`expiry_session(underlying, scheduled, *, known_at=None, cache="normal")` returns an
`ExpiryAdjustment` with `underlying, scheduled, effective, adjusted, basis, evidence,
available_at`. You supply the scheduled expiry; [`get_fo_contract_specs`](#nse-futures-and-options-contracts)
gives each contract's published expiry and checks it against the reviewed weekday rules.

- `basis="circular"`: an NSE circular fixed the date for this underlying or for every
  contract on that day (22-Jan-2024 to 20-Jan-2024; 20-May-2024 to 17-May-2024; BANKNIFTY
  25-Dec-2025 to 24-Dec-2025; all 31-Mar-2026 contracts to 30-Mar-2026).
- `basis="previous_regular_session_rule"`: no circular is recorded, so the expiry moves to the
  most recent regular FO session. Special and Muhurat sessions are never chosen by rule,
  because NSE used one Saturday session (20-Jan-2024) and declined another (18-May-2024).
  Treat this as a derived answer and check the exchange contract file when it matters.
- `basis="scheduled_session"`: the scheduled day was a regular session.

An unknown day on the way (for example an unreviewed 2018 Muhurat day) raises
`SessionUnknownError`. `known_at` hides holidays and circulars not yet published: on
19-Jan-2024 the 22-Jan holiday was unknown, so the adjustment raises. Future dates raise
`ValueError` because the calendar stops at today. The pure function `adjust_expiry(calendar,
underlying, scheduled, *, notices=(), known_at=None)` works on a calendar frame you supply.

## Corporate actions and adjustment factors

```python
from dsc_datalake import DataLake, holding_entitlements

lake = DataLake()

# Actions (issuer level) and entitlements (security level) with ex-dates in the window.
ledger = lake.get_corporate_action_ledger("HDFCBANK", "2019-01-01", "2025-12-31")
ledger.actions  # one row per action: dates, status, announcement evidence, lineage
ledger.entitlements  # one row per component: cash per share, share ratio, status

# Only what had been published by a moment (point-in-time research).
known = lake.get_corporate_action_ledger("HDFCBANK", known_at="2025-07-01T00:00+05:30")

# Per-event factors under one convention, with NSE's raw reference close for dividends.
factors = lake.get_adjustment_factors(
    "HDFCBANK", "2019-01-01", "2025-12-31", convention="total_return", on_unverified_coverage="flag"
)

# Adjusted columns next to untouched raw ones. Without `prices`, Yahoo prices are used.
adjusted = lake.get_adjusted_prices(
    "HDFCBANK", "2019-01-01", "2025-12-31", convention="total_return", on_unverified_coverage="flag"
)

# Cash and shares a holder received; value them with raw prices only.
held = holding_entitlements(ledger.entitlements, {"NSE:HDFCBANK": 100})

raw_file = lake.get_bhavcopy("2024-10-28")  # NSE's raw end-of-day prices for one session
```

`examples/corporate_actions.py` runs these steps against real NSE data, and
`examples/corporate_actions_reconciliation.py` re-creates the
[reconciliation sample](evidence/dsc-30-corporate-actions-sample.json).

### Where the data comes from

The ledger is built from official NSE records: the corporate-action list for a symbol and its
action-related announcements (record date, book closure, dividend, bonus, rights, scheme...).
Both requests use NSE’s direct API origin, `www.nseindia.in`, without following redirects.
NSE serves **today's view only, under the symbol's current name**, so the lake stores one
observation per symbol and India day and derives the ledger from every stored observation.
Dividend reference prices and ex-date ISINs come from NSE's CM bhavcopy for the ex-date session.
Yahoo is not used except for `compare_provider_actions`. BSE filings and issuer documents are not
read. No paid account or cookie is used; an access refusal fails the fetch.

NSE answers `[]` alike for an unknown symbol, a renamed-away symbol (`TATAMOTORS`, now `TMPV`)
and a stock that never had an action, so an empty answer is stored only when today's security
master lists the symbol. Otherwise the call fails with `FetchFailedError` and nothing is stored.
Look up a renamed stock under its current symbol; its older actions are listed there. When the
lake has a stored symbol-change list, the error names NSE's renames for the symbol, for example
`LTI -> LTIM (2022-12-05) -> LTM (2026-02-27)`. `follow_renames=True` does the lookup for you,
following only ISIN-verified renames (see [Ticker renames](#ticker-renames)).

NSE also lists bond and debenture records under some equity symbols (IDFC and IDFCFIRSTB bond
series H1 to HE: interest payments and buybacks). Entitlements on such a trade line (series
`H?`/`N?`) are `not_adjusted` with reason `not_equity_trade_line` and never adjust equity prices.

### Query axis, fetching and corrections

`get_corporate_action_ledger(symbols, start=None, end=None, *, known_at=None,
include_history=False, cache="normal", on_error="raise", snapshot_id=None, as_of=None,
follow_renames=False)`

- **`follow_renames=True`** reads each renamed symbol's actions under its ISIN-verified current
  symbol (`nse_symbol_lineage`). Rows keep the requested `symbol` and add `ledger_symbol`, as
  factors do. It can't be combined with `snapshot_id` (a ledger pin doesn't record the rename
  list): resolve with `nse_symbol_lineage` and pass the ledger symbols instead.

- **Query axis is the ex-date** (else record date, else book-closure start). Leave out `start`
  and `end` for the whole history. Because each observation holds the symbol's whole list,
  events announced long before (or after) their ex-date are found whatever the window.
- **Fetching.** A symbol with no stored observation is observed now. A stored symbol is observed
  again only when the window reaches the day of its latest observation (or has no end), at most
  once per India day. An old window is answered from storage with no download. There is no
  scheduler: if you never ask again, nothing is fetched again.
- **Corrections** are found only by a new observation: a later request as above, or a
  deliberate `cache="refresh"` (re-observe today). A changed record becomes a new revision of
  the same action; a record missing from a later observation becomes `withdrawn` from then on,
  including when NSE lists nothing at all. Every observation, empty or not, is recorded in
  `corporate_action_observation_log`. A same-day refresh appends another observation. Identical
  responses at the same timestamp reuse the observation. A change in either response body,
  including an announcement that the parser would filter out, fails the refresh because
  the order is unknown. A reappearance starts a new revision and preserves the
  period when the preceding revision was withdrawn.
- A withdrawal on or after the ex-date (an event that already took effect) is not treated as a
  cancellation: its factor is `unresolved` with `withdrawn_after_ex_date`, so adjusted series
  raise or flag it instead of silently dropping it. A withdrawal before the ex-date is `inactive`.
  Past observation days can't be fetched again; `lake.refresh("corporate_action_observations")`
  fails for them and keeps what's stored.
- `cache="offline"` never fetches and raises `CacheMissError` if a symbol was never observed. A
  symbol observed with no actions returns an empty ledger offline, and isn't fetched again
  that day.
  `snapshot_id`/`as_of` read the lake's retained revisions and never fetch.
- Only NSE symbols are accepted; `BSE:` raises `ValueError` before any download.

**Two kinds of history.** An action's revisions and withdrawal are *event facts*: every stored
observation stays in the current dataset revision. The lake's own *dataset revisions*
are kept too, until `prune`. After that a pin raises `HistoryUnavailableError`, while the facts it
saw remain in today's ledger (`include_history=True`).

### Action columns (`ledger.actions`)

| Column | Meaning |
| --- | --- |
| `action_id` | ID from provider, listing symbol, series, effective date and action family. If additional actions share the same key, each additional action's ID includes its first record hash. A symbol rename gives new IDs. Actions from reviewed facts get an ID from the fact. |
| `revision`, `record_status` | Event revision (1, 2, ...) and `active`, `superseded`, `withdrawn`, `cancelled` (subject says so), `ambiguous` (NSE served another record for the same symbol, date and family alongside it, and no reviewed fact settles which is right) or `contradicted` (an approved fact says this record is wrong). |
| `assertion_id`, `link_basis` | The assertion this revision is: `ast_<record hash>` for an NSE record, the fact ID for a reviewed fact. How it was linked to the revision before: `first`, `same_key_replacement`, `reappeared` or `manifest_fact`. |
| `verification_status`, `fact_ids` | What approved reviewed evidence says: `unverified`, `verified`, `conflicting` (agrees on the event but not its terms; never adjusted), `contradicted` or `known_gap`. The facts involved (JSON list). |
| `processing_status` | `supported`, `partially_supported`, `unresolved`, `not_adjusted` (meetings, buybacks) or `unrecognized`. |
| `action_type` | Family, e.g. `cash_dividend`, `bonus`, `split`, `rights`, `demerger`, `bonus+cash_dividend`. |
| `symbol`, `series`, `reported_isin` | The queried NSE symbol and NSE's record fields. `reported_isin` is **not** an event-time ISIN. |
| `issuer_id`, `issuer_name_reported` | Issuer ID is always null: a company name doesn't establish an issuer. |
| `served_isin`, `served_instrument_id`, `served_listing_id` | Today's security-master identity of the symbol NSE served the record under. Provenance only. |
| `original_description`, `provider`, `provider_record_id`, `source_record_sha256` | NSE's subject text; who asserted the action (`nse`, or `issuer`/`exchange_circular`/`depository` for a reviewed fact NSE never served; never `reviewed`); null (NSE has no record ID); the original record's hash. |
| `ex_date`, `record_date`, `book_closure_start`, `book_closure_end` | As published; null when NSE shows `-`. |
| `payment_date`, `effective_date` | Null: NSE's action records don't give them. |
| `announced_at`, `timestamp_confidence` | Time of the matched record-date or book-closure notice, and how exact it is: `exchange_dissemination`, `exchange_announcement_time`, `announcement_date_only` (counted from the next India day) or `lake_first_seen` (no notice matched). |
| `announcement_category`, `announcement_seq_id`, `announcement_url`, `announcement_sha256` | The notice and its attachment link. |
| `first_seen_at`, `last_seen_at`, `superseded_at`, `withdrawn_at` | When this lake observed the revision (lake times, not publication times). |
| `source_available_at`, `source_availability_basis` | When the terms were public; null and `unknown` when that can't be shown. Used by `known_at`. See below. |
| `known_at_status` | Null without `known_at`; otherwise `known`, `source_availability_unknown`, `later_revision_time_unknown` or `withdrawal_time_unknown`. |
| `available_at`, `availability_basis` | Kept for compatibility: `source_available_at` when it is earlier than the lake's first sight, else the first sight (`lake_first_seen`). A conservative local time; `known_at` doesn't read it. |
| `source_url`, `response_sha256`, `parser_version`, `lineage` | Where it came from, the response hash, the parser version and a JSON list of observation dates and hashes. |
| `derivatives_note` | Equity factors never apply to F&O contracts; see below. |

### Entitlement columns (`ledger.entitlements`)

`entitlement_id, action_id, revision, component, entitlement_type, status, status_reason,
dividend_kind, dividend_label, symbol, series, instrument_id, listing_id, isin, identity_basis,
ex_date, window_to, record_date, payment_date, cash_amount, currency, old_shares, new_shares,
share_ratio, terms, provider, assertion_id, verification_status, fact_ids, source_available_at,
known_at_status, record_status, withdrawn_at`. `window_to` is set only for an approved known gap,
whose `ex_date` is the start of the window it blocks.

- `entitlement_type`: `cash_dividend`, `bonus`, `split`, `consolidation`, `rights`, `demerger`,
  `merger`, `capital_reduction`, `delisting`, `buyback`, `meeting` or `other`.
- `status`: `supported` (terms read), `unresolved` (with `status_reason`), `not_adjusted` or
  `unrecognized`. One record can hold several entitlements, e.g. a final and a special dividend.
- `dividend_kind` is `special` when NSE labels it so, else `ordinary`; `cash_amount` is INR per
  share as published. Percent dividends ("Dividend-45%") are `unresolved`
  (`percent_of_face_value`): the record's face value is today's, not the event's.
- Share terms: a holder of `old_shares` ends with `new_shares`. NSE writes "Bonus a:b" as a new
  shares for every b held (Bonus 1:1 is 1 to 2; Bonus 10:1 is 1 to 11). "Face Value Split from
  Rs 10 to Rs 2" is 1 to 5; a consolidation from Rs 1 to Rs 10 is 10 to 1.
- Identity is `unverified` in the ledger. `get_adjustment_factors(verify_identity=True)` adds the
  ISIN NSE reported in the ex-date bhavcopy and the IDs derived from it
  (`identity_basis="nse_bhavcopy_isin_on_ex_date"`). Today's security master is never used.

### Information availability

An ex-date is when an event takes effect. `source_available_at` comes from the published
documents of an approved fact that corroborates the terms, or is null when that proof is
missing. `announced_at` comes from the matched record-date or book-closure notice, which can
date the announcement without establishing the amount, ratio or other terms of the record.

`known_at` returns the revision that was provably public at that moment. A revision counts as
public by then when its `source_available_at` is no later, or when this lake saw it on NSE by
then. When the public time can't be shown, the row is kept and labelled in `known_at_status`
rather than hidden or trusted. A correction or withdrawal the lake saw later may have been public
before `known_at`, unless NSE was seen still serving the earlier revision at or after `known_at`.
An additional same-key record makes the first one ambiguous from the first observation where
they were served together. Use `as_of` to require the lake's own retained revision at a cutoff.
Factors for labelled rows are unresolved, so `get_adjusted_prices` raises
`SourceAvailabilityUnknownError` (or flags them with `on_unresolved="flag"`).

To find the first session after an announcement, pass `announced_at` to `lake.next_session`.
The RELIANCE 2024 bonus notice came at 20:04 India time on 16-Oct-2024 and maps to 17-Oct.

### Reviewed facts in the ledger

Approved `action` facts from the packaged evidence manifest (see `dsc-evidences/README.md`)
take part in every ledger read; `ledger.evidence_digest` names the manifest. A fact that lists
NSE assertion IDs in `corroborates` verifies them, and its terms fill what NSE wrote as a
percentage. If its terms differ, or none of the assertions it names were ever observed by this
lake, the action is `conflicting` and unresolved. A fact that
`contradicts` an assertion makes that record `contradicted` (inactive) and stands as the action
itself. Any other fact is an action of its own, which is how events NSE no longer serves (for
example before 2011) get into the ledger. If NSE also serves an unlinked record of the same type
on the same ex-date, both stay unresolved (`unlinked_overlap`) until a reviewer links them: the
same dividend is never counted twice. An approved known gap is an unresolved row over its window.
Leads and unapproved or revoked facts are never applied.

### Conventions and factors

`get_adjustment_factors(symbols, start=None, end=None, *, convention="total_return",
known_at=None, replay="observed", reviewed_terms=(), extraordinary_threshold=None, verify_identity=False,
cache="normal", on_error="raise", snapshot_id=None, as_of=None, follow_renames=False)` returns
one row per
entitlement: `symbol, ex_date, action_id, entitlement_id, entitlement_type, dividend_kind,
dividend_class_basis, cash_amount, share_ratio, reference_close, reference_status, reference_url,
reference_sha256, price_factor, volume_factor, in_convention, status, status_reason,
instrument_id, listing_id, isin, identity_basis, evidence_ref, convention, factor_version,
parser_version, terms_method, terms_fact_id, lineage_id, pre_event_instrument_id,
post_event_instrument_id, action_source_available_at, reference_available_at, terms_available_at,
factor_available_at, fact_ids`. Approved `price_adjustment_terms` facts apply together with
`reviewed_terms`; a caller term that disagrees with an approved one raises `ValueError` naming
the fact. `reference_snapshot_id` reads reference closes from a session-file pin and
`evidence` replaces the packaged manifest (both are what composite pins use). `status` is `applied`, `not_in_convention`, `not_adjusted`, `unresolved` or
`inactive` (withdrawn, cancelled or superseded). With `follow_renames=True` a renamed symbol's
factors come from its ISIN-verified current symbol, and rows keep the requested `symbol` (so
they join your prices) plus a `ledger_symbol` column. `get_adjusted_prices` takes the same
option. With `known_at`, reviewed capital-event terms need a proven `source_available_at` at or
before the cutoff. A missing or later timestamp leaves the event unresolved. For timed caller
terms use `PriceAdjustmentTerms`; legacy `ReviewedTerms` has no publication timestamp.

With `known_at`, the default `replay="observed"` reads retained action observations and
ex-date bhavcopies at or before the cutoff without fetching. An explicit `as_of` can select an
earlier vintage. Missing retained references raise `HistoryUnavailableError` by default.
`reference_available_at` is the commit time of the selected reference file, and
`attrs["reference_availability_basis"]` is `"lake_commit"`. `factor_available_at` is bounded
by both the selected action-ledger commit and the reference commit, as well as any reviewed
terms. Observed replay matches each action's reported ISIN when available, including across a
rename. Without a reported ISIN it uses a unique ticker and series. An unresolved issuer
match or a missing, nonpositive or infinite reference close yields an unresolved dividend
factor. Use `replay="assume_original"` for source-publication
diagnostics or pinned diagnostic inputs. Canonical observed equity prices support
`adjust="none"` only.

| Convention | Adjusts for | A dividend shows up as |
| --- | --- | --- |
| `split_adjusted` | splits, consolidations, bonus issues | a price drop on its ex-date |
| `special_dividend_adjusted` | the above plus special dividends | a drop, unless labelled special |
| `total_return` | the above plus every cash dividend | reinvested: no drop |

- **Direction and anchor.** Prices before an ex-date are multiplied by the event's factor; the
  ex-date session is already on the new basis. Adjusted prices equal raw prices on the anchor
  (default: each symbol's last date), and returns don't depend on the anchor.
- **Share events:** price factor `old/new` (Bonus 1:1 gives 0.5), volume factor `new/old`.
- **Cash dividends:** price factor `1 - D/P`, where `P` is the raw close of the last session
  before the ex-date, read from NSE's ex-date bhavcopy (`prev_close`, never adjusted by NSE).
  Dividends on one ex-date are combined as `1 - sum(D)/P`. Volume is unchanged.
- **Unresolved on purpose:** a dividend without a reference file, dividends whose total on one
  ex-date is at or above `P` (even if each is below it),
  a dividend and a share event on the same ex-date (the share base isn't stated), percent
  dividends, rights, demergers, mergers, capital reductions, delistings, bonuses of debentures
  or preference shares (`non_equity_bonus`, e.g. BRITANNIA 2019) and unrecognized subjects.
  Subjects are read with NSE's abbreviations and misspellings seen in real records ("Fv Splt
  Frm Rs 10 To Re 1", "Divdend", "Dividned"); parser version `nse-subject-4`.
- `extraordinary_threshold=0.25` additionally treats any dividend of at least 25% of `P` as
  special; the row says so in `dividend_class_basis`. By default only NSE's label counts.
- **Reviewed terms.** Pass `ReviewedTerms(symbol, ex_date, entitlement_type, evidence_ref,
  evidence_url, evidence_sha256, price_factor=...)` for a demerger (for example the
  discovered-price ratio), or `rights_new=, rights_held=, issue_price=` for a rights issue
  (factor TERP/P), or `price_factor=` for a `non_equity_bonus`. They apply in every convention.
  The lake ships none: no rights or demerger terms have been reviewed yet.

### Adjusted prices and price basis

`get_adjusted_prices(symbols, start, end, *, convention="total_return", prices=None,
price_basis=None, anchor=None, known_at=None, reviewed_terms=(), extraordinary_threshold=None,
on_unresolved="raise", on_unverified_coverage="warn", cache="normal")` and the pure
`adjust_prices(prices, factors, *, price_basis, convention, anchor=None, on_unresolved="raise")`
keep `open, high, low, close, volume` unchanged and add `adj_open, adj_high, adj_low, adj_close,
adj_volume, price_factor, volume_factor, continuity_break, price_basis, adjustment_convention,
anchor_date, factor_version`. `get_adjusted_prices` also adds `action_coverage`,
`coverage_reason` and `coverage_fact_ids` under the same rules as `get_equity_prices`, for
Yahoo and caller-supplied prices alike. `on_unverified_coverage`
works as it does there. The pure `adjust_prices` has
no evidence and adds no coverage. Without approved coverage facts nothing is `verified`, so
the early-history call `get_adjusted_prices("RELIANCE", "1996-01-01", "2004-12-31")` warns, and
raises with `on_unverified_coverage="raise"`.

| `price_basis` | Means | What is applied |
| --- | --- | --- |
| `raw` | Exchange prices as traded, e.g. `raw_prices_for_adjustment(get_nse_equity_prices(...))` | every factor of the convention |
| `provider_adjusted` | A provider already applied splits/bonuses (Yahoo `stock_daily_prices`) | dividends only; share factors are counted in `attrs["dsc_adjustment"]` as already applied |
| anything else | e.g. Yahoo total return, or output of `adjust_prices` | rejected with `IncompatibleAdjustmentError` |

Caller-supplied prices must declare `price_basis`, use exchange-qualified symbols
(`NSE:RELIANCE`, not a bhavcopy's bare `RELIANCE`) and, in `get_adjusted_prices`, only symbols
passed as `symbols`; otherwise no factor would match and the result would silently equal the
input. A frame whose `attrs["price_basis"]`
disagrees, a frame with `adj_` columns and frames with futures/options columns (`expiry`,
`strike`, ...) are rejected. Reviewed rights/demerger factors are rejected on
`provider_adjusted` prices, because Yahoo applies its own: the reconciliation found Yahoo's
RELIANCE closes 8.57% below NSE's before the 2020 rights issue and 7.7% before the 2023
demerger, TATASTEEL 4.73% before its 2018 rights issue and ITC 3.71% before its 2025 demerger.

An unresolved event the convention needs raises `UnresolvedAdjustmentError` (its `events`
attribute lists them). `on_unresolved="flag"` returns the series instead, with
`continuity_break=True` on the first session on or after each such ex-date; returns across that
row are not comparable.

### Prices, total returns and portfolio accounting

Use exactly one of these per calculation:

- **Split-adjusted prices** for price-return comparisons. Dividends are not included.
- **Total-return prices** for performance including dividends. The factor convention equals
  reinvesting each dividend at `P - D` at the ex-date: a Rs 2 dividend on a Rs 100 close with a
  Rs 98.50 ex-date close is a 0.51% total return (`98.5 / 98 - 1`).
- **Portfolio accounting** with raw prices plus `holding_entitlements(entitlements, holdings)`:
  rows `symbol, ex_date, record_date, action_id, entitlement_id, entitlement_type,
  shares_before, shares_after, share_delta, fractional_shares, cash_amount, currency,
  payment_date, status, status_reason, holder_event, event_date, instrument_isin, units,
  fact_id`. Holdings are shares held at the close before each
  ex-date, carried forward without trades. The same dividend gives a 0.50% return here
  (`(98.5 + 2) / 100 - 1`) because the cash isn't reinvested.
  After an event that may change the share count without proven terms (rights, mergers,
  demergers, capital reductions, an unreadable or ambiguous share event, or a share event
  withdrawn after its ex-date), the count is unknown: that row and every later row for the
  symbol are `unresolved` (`share_count_unknown_after_<date>`) with null shares and cash. A
  dividend on the same ex-date as a share event is `unresolved` too.

**Rights issues and demergers in holdings.** `holding_entitlements(entitlements, holdings, *,
terms=(), rights_policy=None)` settles them only from reviewed `PortfolioEntitlementTerms`:
dated `HolderEvent`s, each naming its instrument's ISIN. Approved
`portfolio_entitlement_terms` facts come from `lake.equity_evidence.portfolio_terms()`; a
lead or unapproved record gives none. A demerger needs `demerger_allotment` events. A rights
issue also needs `rights_policy`: `"subscribe"` (take up every entitlement and pay every
call) or `"lapse"`. Renouncing (selling entitlements) isn't modelled, because the sale price
isn't known.

```python
from dsc_datalake import HolderEvent, PortfolioEntitlementTerms

terms = PortfolioEntitlementTerms(
    "RELIANCE",
    "INE002A01018",
    "2020-05-14",
    "rights",
    events=(
        HolderEvent("rights_entitlement_receipt", "2020-05-15", "INE002A20018", new=1, held=15),
        HolderEvent("subscription", "2020-06-03", "INE002A20018", amount=314.25),
        HolderEvent("allotment", "2020-06-10", "IN9002A01024"),
        HolderEvent("call", "2021-05-27", "IN9002A01024", amount=314.25),
        HolderEvent("call", "2021-11-12", "IN9002A01024", amount=628.5),
        HolderEvent("conversion", "2021-11-29", "IN9002A01024", converts_to="INE002A01018"),
    ),
    evidence=(EvidenceRef("letter of offer, p. 1", url, sha256),),
)
held = holding_entitlements(
    ledger.entitlements, {"NSE:RELIANCE": 150}, terms=[terms], rights_policy="subscribe"
)
```

(The dates and amounts above illustrate the shape; they are not reviewed facts.)

Each holder event is its own row after the ex-date row, with `holder_event`, `event_date`,
`instrument_isin`, `units` and `fact_id`. Subscription and call payments are negative
`cash_amount`. The parent count doesn't change on the ex-date. A conversion into the parent
ISIN adds its units for ex-dates after the conversion date. A dividend whose ex-date is the
conversion date is paid on the old count, because entitlement follows the shares held at the
previous close. Rows come in date order. From allotment until a conversion, a parent share
event (e.g. a bonus) makes the count unknown (`share_event_while_partly_paid_outstanding`),
because it would also change the partly paid units. Terms with no conversion event leave the
partly paid units outstanding indefinitely. Incomplete terms block the count instead
of guessing (`subscription_terms_missing`, `lapse_date_unknown`). The new instruments' own
dividends and actions are in their own ledgers. Price factors never use these terms:
`get_adjustment_factors` refuses them, and `holding_entitlements` refuses price terms.

Valuing entitlement shares or cash at split-adjusted or total-return prices counts the same
benefit twice. Fractional bonus/split shares are reported in `fractional_shares` and not
credited (issuers sell fractions and pay the cash later). `payment_date` stays null, so cash
timing is unknown; don't assume it is paid on the ex-date.

### Futures and options

Equity factors are never applied to F&O contracts. NSE adjusts F&O contracts for corporate
actions through separate F&O circulars, which this ledger doesn't ingest; the `derivatives_note`
column says so. `adjust_prices` rejects frames with contract columns. The contracts' own
amended strikes and lots come from NSE's dated contract files; see
[NSE futures and options contracts](#nse-futures-and-options-contracts).

### Reference prices (`nse_cm_bhavcopy`)

`lake.get_bhavcopy(session, *, cache="normal", snapshot_id=None, as_of=None)` returns NSE's CM
bhavcopy for one session: `session, trade_date, symbol, series, isin, open, high, low, close,
last, prev_close, volume, turnover, trades, file_format, evidence_url, evidence_sha256,
fetched_at`. One file serves every instrument and is fetched once. Prices are raw, exactly as
NSE wrote them (including legacy `0` placeholders for a missing last price). `isin` and
`trades` are null before 22-Jun-2011, when NSE's files had no such columns. A closed session
(per the exchange calendar) stores an empty item; a missing file on an open or unknown day
fails and stores nothing. Today's file is fetched only after 18:30 and the CM close plus
3 hours, and not at all on a day whose session has no known close. Only sessions you ask for
are stored. For bars across a date range, use
[`get_nse_equity_prices`](#official-nse-daily-equity-prices), which reads these same items.

### Comparing with Yahoo

`compare_provider_actions(entitlements, provider_actions, *, tolerance=0.005)` compares ledger
dividends and share ratios with a provider's rows (`symbol, date, dividend, split_ratio`), after
converting Yahoo's restated dividends back with the ledger's later share ratios. Statuses are
`match`, `mismatch`, `missing_in_provider` and `missing_in_ledger`. A mismatch needs a person to
look; neither side is assumed right.

### What works and what doesn't

**Works:** cash dividends with a stated amount, splits, consolidations and bonus issues on NSE
equity symbols, with corrections, withdrawals, ambiguity, notice-based availability and raw
reference prices. The [sample](evidence/dsc-30-corporate-actions-sample.json) reconciled four
symbols (RELIANCE, HDFCBANK, TATASTEEL, ITC) with ex-dates 2005-05-12 to 2026-06-19, and their
factors against 56 official bhavcopy files for ex-dates 2017-01-01 to 2026-06-19.

**Unknown:** completeness of NSE's feed for other symbols, before about 2005, for delisted
securities and after renames; payment dates; fractional cash; when NSE edits a record in place
(seen only at the next observation); BSE and issuer documents.

**Unsupported backtest uses:** survivorship-free universes (only requested symbols are
observed); adjusting across unresolved rights issues or demergers; using `lake_first_seen`
availability as historical publication time; cash-timing studies needing payment dates; event
studies on board-meeting announcement times (only record-date/book-closure notices are matched);
F&O, BSE, SME, ETF or REIT units. NSE's terms restrict automated collection and simulation use;
see [Ownership and permitted use](catalogue.md#ownership-and-permitted-use).

## NSE futures and options contracts

```python
from dsc_datalake import DataLake, fo_notional, fo_tick_value, requires_delivery

lake = DataLake()
futures = lake.find_fo_contracts("NIFTY", "2024-10-25", instrument="FUTIDX")  # incl. expired
contract = lake.resolve_fo_contract("NIFTY24OCTFUT", "2024-10-25")  # a dated alias
spec = lake.get_fo_contract_specs(contract, "2024-10-25")  # terms on that session
fo_notional(spec, 24500, contracts=2)  # Decimal('1225000'): 24,500 x 25 units x 2
coverage = lake.fo_contract_coverage("RELIANCE", "2024-10-25", "2024-10-28")
pin = lake.snapshot_fo_contracts("2024-10-25", "2024-10-28")
```

`examples/nse_fo_contracts.py` runs every step below against real NSE files (one notebook
cell per `# %%` block). This is contract reference data for NSE index and stock futures and
options; daily prices are in [NSE futures and options daily
prices](#nse-futures-and-options-daily-prices) and rolls in [NSE futures roll maps and
continuous series](#nse-futures-roll-maps-and-continuous-series). Margins and Greeks are not
here.

### Where the terms come from

For a session S the lake reads two official whole-market files, each downloaded once and
shared by every contract, query and process:

| File | What it proves | History |
| --- | --- | --- |
| Contract master `NSE_FO_contract_DDMMYYYY.csv.gz` (`nse_fo_contract_master`) | Generated at the end of the previous FO session P(S) and loaded before trading on S: token, trading symbol, market lot, tick, settlement method, exercise style, contract start date. | Requested from 5-Feb-2024, the earliest file found; 2-Feb-2024 and every older sampled date is missing, so nothing earlier is asked for. |
| F&O bhavcopy (`nse_fo_session_contracts`) | The contracts listed in session S, with NSE's raw daily prices (used only by the [price calls](#nse-futures-and-options-daily-prices)). UDiFF files (from 1-Jan-2024) add the token, trading symbol, actual expiry and that session's market lot. | Legacy files before 2024 (sampled back to 2010) give identity and prices, including the `SETTLE_PR` settlement price, but no lot, tick, token or settlement method. |

P(S) comes from the FO [exchange calendar](#exchange-calendar-and-trading-sessions). Closed
days are never requested. A file missing on an open day, an HTTP or access failure, a rate
limit and a malformed file (bad header, `inf`/`nan`/decimal text in a whole-number field, a
sub-paise strike, two tokens for one contract) raise and store nothing. A 404 is stored as
"no contracts" only on a day the calendar shows closed. Dates outside the archives are
reported, never filled from another date, and today's files never stand in for history. The
session file's prices are stored but never used for terms. Dated NSE circulars, reviewed by
hand and pinned by SHA-256, explain or cross-check what the files show; they never supply a
value no file published.

### Contract identity

```text
NSE:FO:IDX:NIFTY:FUT:2024-12-26
NSE:FO:STK:RELIANCE:OPT:2024-10-31:2960.00:CE
```

`contract_key` is built from exchange-published terms only: exchange and segment, index
(`IDX`) or stock (`STK`), NSE's underlying symbol, future or option, the expiry date and, for
options, the exact strike (two decimals, from whole paise) and the option code (`CE`/`PE`
European, `CA`/`PA` American in older legacy files). `contract_id` is a UUID5 of the key
(`fo_...`), the same on every machine and in every process; `fo_contract_key` and
`fo_contract_id` compute them. Strikes are compared as whole paise: `"44800"`, `44800.0`,
`Decimal("44800.00")` and `"4.48E4"` are one strike; `0.1 + 0.2`, `"1.234"`, `inf` and `nan`
raise. Use `strike_paise` or the `Decimal` `strike` column for equality, never floats.

- **A lot, tick or token change keeps the contract.** The 2024 NIFTY lot cut kept every
  contract ID.
- **An expiry or strike change makes a new contract**, linked to the old one by evidence,
  never merged. When NSE moved BANKNIFTY to Wednesday expiries, token 36611 went from
  `...:FUT:2024-03-28` (session 29-Feb-2024) to `...:FUT:2024-03-27` (1-Mar-2024); both IDs
  stay valid for the sessions they were observed on.
- **Tokens and trading symbols are dated aliases.** NSE reuses tokens: 35089 was a BANKNIFTY
  August 2024 future in June 2024 and a NIFTY November 2024 future in October 2024. A token
  reused after its contract expired is never linked to the old one.
- **Trading symbols are not parsed.** Weekly options use another layout (`NIFTY24N0719150CE`).
- **Index underlyings** get `idx_...` IDs from NSE's F&O index symbol. NIFTY, BANKNIFTY,
  FINNIFTY, MIDCPNIFTY and NIFTYNXT50 are tabulated in NSE/FAOP/64625
  (`underlying_status="reviewed_index_symbol"`); other index symbols are
  `unreviewed_index`. No index is given an ISIN.
- **Stock underlyings** get the ISIN-scoped `sec_...` ID from the same session's CM bhavcopy
  (`underlying_basis="nse_cm_bhavcopy_same_session"`), never today's security master.
  Otherwise `underlying_id` is null with a status such as `cm_file_unavailable`,
  `cm_file_not_stored` (offline), `symbol_not_in_cm_file`, `multiple_isins_in_cm_file` or
  `not_known_at`. A renamed stock's contracts carry
  the new symbol, so they are new contracts.

### Finding and resolving contracts

`find_fo_contracts(underlying, on, *, instrument=None, expiry=None, option_type=None,
strike=None, cache="normal", snapshot_id=None, as_of=None)` returns one row per contract seen
for session `on`, expired or not: `session_date, contract_id, contract_key, exchange, segment,
instrument, product_type, underlying_kind, underlying_symbol, expiry_date, strike,
strike_paise, option_type, option_side, token, trading_symbol, in_session_file,
in_contract_master, prtd_to_trad, master_file_date, session_file_format`, sorted by contract
key; an empty result has the same columns and types. `underlying=None` means every
underlying. `instrument` is `FUTIDX`, `FUTSTK`, `OPTIDX` or `OPTSTK` (any case); `option_type` is a code
(`CE`, `PE`, `CA`, `PA`) or `"call"`/`"put"`. Any other value raises `ValueError`, as does a
naive `as_of`.

A contract with `in_session_file=False` is defined in the master but absent from that
session's bhavcopy; NSE keeps tens of thousands of such strikes (consistent with its
reserve-strike scheme). Don't treat it as having been listed or traded that session.
`prtd_to_trad` is NSE's raw `PrtdToTrad` code; in sampled files the contracts in the bhavcopy
had 0 and most master-only contracts had 1, so its meaning is unverified and the lake
doesn't use it.

Today, before the session's files are final (18:30 and the FO close plus 3 hours), only the
previous session's master is used. Dates after today return nothing: the calendar stops at
today, so the next session can't be named.

`resolve_fo_contract(identifier, on, ...)` returns an `FoContract` (`contract_id,
contract_key, exchange, segment, instrument, product_type, underlying_kind,
underlying_symbol, expiry_date, strike, option_type, option_side, session_date, token,
trading_symbol, evidence`). The identifier is a contract ID, a contract key, a token (an int,
a NumPy integer, a whole float such as `35382.0`, or digits) or a trading symbol. A malformed
contract key raises `ValueError`. A token the session file and master disagree on raises
`AmbiguousIdentityError` for either value; resolve that contract by its key. Nothing observed for `on` raises `UnknownIdentityError`; several
contracts raise `AmbiguousIdentityError`. It never picks the latest contract, and an old key
is not resolved on a date after its contract was re-dated.

### Specifications on a session

`get_fo_contract_specs(contracts, on, *, known_at=None, replay="observed", resolve_underlying=True,
cache="normal", snapshot_id=None, as_of=None)` takes identifiers, `FoContract`s or a frame
with `contract_id` and returns one row per contract with the terms it traded under on
session `on`. Every field has a status; anything the evidence doesn't prove is null and its
reason is in `unresolved_fields` (`field:reason;...`). `spec_status` is `resolved` (lot, value
per point, tick and settlement all proven), `partially_resolved` or `unresolved`.

| Columns | Meaning |
| --- | --- |
| `units_per_contract`, `lot_status`, `lot_evidence` | NSE's market lot: units of the underlying in one contract. `verified_master_and_session` (both files agree), `contract_master`, `session_file`, or null with `not_published_in_legacy_session_file`, `conflict_master_vs_session`, `conflict_min_lot_vs_market_lot`, `conflict_with_reviewed_circular`, `not_known_at`, `no_dated_evidence`. `lot_evidence` names the reviewed circular the lot agrees with. |
| `value_per_price_unit`, `multiplier_status`, `multiplier_evidence` | INR per 1.00 of quoted price per unit: `1` for index points and shares (contract value = price x lot, per NSE/FAOP/61415, 64625 and 64286). NSE's files leave their multiplier field blank, so the lot is the only quantity: never multiply by a second factor. `reviewed_contract_value_rule` inside the reviewed window (2024-02-05 to 2026-10-19); after it, `contract_value_rule_unreviewed_since_window`: the rule still applies until a reviewed circular changes it, and `fo_evidence_review_stale` is logged once. Null before 5-Feb-2024 (`outside_reviewed_window`). |
| `currency`, `quote_unit` | `INR`; `INR per index point` or `INR per share`. |
| `tick_size`, `tick_paise`, `tick_status` | The minimum price step published in the prior master for that contract (`0.05` for most; `0.01` for some low-priced stock futures; larger for index futures in the 2025-2026 samples). Only the master has it; tick rules are not modelled beyond what each day's file says. |
| `settlement_method`, `settlement_status`, `delivery_status` | `cash` or `physical` from the master; `delivery_status` is `cash_settled`, `physical_delivery_schedule_not_ingested` or `unresolved`. |
| `exercise_style` | Options: `european`/`american` from the master and the option code; null for futures. |
| `expiry_date`, `expiry_basis`, `actual_expiry_date` | The published expiry (part of the identity) and UDiFF's actual-expiry field. |
| `expiry_calendar_status` | `calendar_open_session`, `calendar_closed_conflict`, `calendar_unknown`, `calendar_unavailable`, or `source_published_future` for an expiry after today: NSE published it, but no calendar has confirmed that day. |
| `expiry_rule_status`, `expiry_rule_evidence` | Monthly futures on NIFTY, BANKNIFTY and stocks: `matches_reviewed_rule` or `differs_from_reviewed_rule` against the weekday rule in force when the contract was observed (BANKNIFTY Thursday, Wednesday from 1-Mar-2024, Thursday from 2-Jan-2025, Tuesday for September 2025 and later expiries; NIFTY and stocks Thursday, then Tuesday), moved for holidays by the FO calendar or, after today, the published annual holiday list. `no_reviewed_rule`, `rule_holiday_unknown` or `not_checked_options` otherwise. The published date is kept either way. |
| `expiry_conflict` | Why the expiry evidence disagrees, `;`-separated, or null: `actual_expiry_differs` (UDiFF's actual expiry isn't the published one), `token_claimed_by_another_contract` (one token names two contracts that session), `differs_from_reviewed_rule`, `expiry_on_closed_day`. Any conflict leaves the last trading date null and the spec `partially_resolved`. |
| `last_trading_date`, `last_trading_time_local`, `last_trading_status` | The expiry day and its FO close (e.g. 15:30) once the calendar confirms the session and no expiry evidence conflicts (`expiry_evidence_conflict` otherwise); null for future expiries (`future_session_unconfirmed`), and the time is null from 3-Aug-2026 (`expiry_day_cutoff_unreviewed_closing_auction`). |
| `final_settlement_date`, `final_settlement_status` | Always null, `not_ingested`: NSE Clearing schedules aren't read. NSE equity derivatives have no first-notice date, and none is invented. |
| `underlying_id`, `underlying_status`, `underlying_basis`, `underlying_isin` | See [Contract identity](#contract-identity). |
| `contract_start_date`, `token`, `trading_symbol` | From the master (token and symbol fall back to UDiFF). |
| `terms_basis`, `master_*`, `session_*`, `evidence_version` | `pre_session_contract_master` or `session_file_only`; each file's URL, SHA-256, lake revision, fetch and commit times; the reviewed-evidence version. |

**Lot size versus multiplier.** NSE's `NewBrdLotQty`, `MinLot` and the UDiFF bhavcopy's
`NewBrdLotQty` describe the same quantity; they are cross-checked, never multiplied. A
disagreement leaves the lot unresolved.

**Historical lot changes are per contract and per maturity.** The lake reads each session's
own files, so a rule that reached only some maturities is reflected as published: on
26-Apr-2024 the NIFTY May contract went from 50 to 25 (NSE/FAOP/61415), while a FINNIFTY
weekly created that day kept 40 because its expiry was before July 2024. Reviewed revisions
(April 2024, November 2024, April 2025 and October 2025 for the five indices) cross-check the
observed lot: a lot contradicting the revision in force is `conflict_with_reviewed_circular`
and unresolved.

**Observed replay and publication diagnostics.** With `known_at`, default `replay="observed"`
selects retained revisions committed by the cutoff for the prior master, session file,
calendar and any CM underlying join. A missing or expired required revision raises
`HistoryUnavailableError` without downloading. An explicit `as_of` may select an earlier
vintage, never a later one; a snapshot or refresh cannot override the cutoff. Current reviewed
provider-gap exemptions cannot excuse missing observed history. Before the session opens the
master is hidden. From the open until the verified FO close, contract terms can come from the
retained prior master alone. The same-day FO session file and CM underlying join are deferred.
At and after the close the session-file requirement resumes. Calendar evidence and circulars
are filtered by publication time. File lineage columns expose the selected revisions and commit times.

`replay="assume_original"` explicitly retains the older diagnostic behavior: the selected
prior master is assumed public from the session open even if downloaded or corrected later.
Session and CM bhavcopies count from their selected lake commits; dated circulars from the
next India day. This diagnostic mode does not prove historical archive bytes and is unsuitable
for strict replay. The result's `attrs["replay"]` names the mode when a cutoff is supplied.
Without a cutoff, latest, `as_of` and pinned reads keep their usual behavior.

### Coverage, aliases and amendments

`fo_contract_coverage(underlying, start, end, *, instrument=None, probe_unknown_weekends=False,
cache="normal", snapshot_id=None, as_of=None)` reads the same files for every day from
`start` to `end` (both included) and never raises for failed files. It returns an
`FoContractCoverage`:

- `sessions`: one row per date with `calendar_status`, the session file's and the master's
  status, format, row count, URL, SHA-256, revision and times, and `detail`. Statuses are
  those of the [equity coverage](#official-nse-daily-equity-prices) plus `before_archive`,
  `before_fo_segment`, `previous_session_unknown` and `calendar_unavailable`.
- `contracts`: one row per contract with `first_observed_session`, `last_observed_session`
  and counts. These are the requested sessions that had evidence, **not** listing or
  last-trading dates; `contract_start_date` (from the master) and `last_trading_date` are the
  published or calendar-confirmed facts.
- `aliases`: dated tokens and trading symbols per contract, with the first and last session
  each was observed.
- `amendments`: changes of one token between consecutive observed sessions. `relation` is
  `same_contract` (lot, tick or settlement changed), `expiry_revised`, `strike_adjusted` or
  `token_reassigned`, with `before`/`after`, the two sessions, `boundary` (`exact` when they
  are consecutive FO sessions, else `bracketed`) and `status`: `reviewed` with the circular,
  `unexplained` (no reviewed circular: not reviewed, not wrong),
  `contradicts_reviewed_circular` (a circular covers the date, but the new expiry is not its
  weekday or that weekday moved back over days the FO calendar shows closed, lands on a closed
  day, moves a monthly future into another month, or has an `expiry_conflict` in the new
  contract's specs; `evidence` names the circular and `detail` the reason). An expiry change is
  `reviewed` only where the specifications accept the new date, so the two never disagree), or
  `matches_deferred_circular_only` (a circular NSE deferred, such as the 2025 Monday-expiry
  plan NSE/FAOP/66938, is never applied).
- `unresolved`: every unresolved field per contract with its reason and the sessions it
  applies to.
- `limitations`: what the report can't tell you.

The RELIANCE 1:1 bonus (ex 28-Oct-2024, NSE/FAOP/64728) shows a corporate-action amendment:
each option kept its token while its strike halved, so 2,960 CE became a new contract at
1,480 CE (`strike_adjusted`, `reviewed`) and its lot went from 250 to 500; futures kept their
IDs and changed lot (`same_contract`). Equity adjustment factors are never applied to
contracts, and amended terms are never inferred from adjusted prices.

Costs: under a second per session for one underlying once its files are stored, about
10 seconds per session for `underlying=None`, plus about 3 MB of downloads per session.
Nothing is fetched ahead and there is no daily job.

### Calculations

`fo_notional(spec, price, contracts=1)` (futures), `fo_premium_value(spec, premium,
contracts=1)` (options) and `fo_tick_value(spec, contracts=1, ticks=1)` take one row from
`get_fo_contract_specs` and return an exact `Decimal` in INR: price (or premium, or tick) x
`value_per_price_unit` x `units_per_contract` x contracts. A synthetic 50-unit contract at
20,000 is 1,000,000; a 0.05 tick is 2.50 per contract. Premium x units is the premium's cash
value, not delta-adjusted exposure. `contracts` and `ticks` are signed whole numbers (Python or
NumPy integers): a negative count is a short or written position and gives a negative value.
Prices must be positive and premiums non-negative. They raise `UnresolvedContractTermsError` (a
`ValueError`) when the lot, value per point or tick is unresolved, and `ValueError` for
non-finite prices or fractional contracts; no default lot or multiplier is ever used.
`requires_delivery(spec)` returns False for cash settlement and True for physical delivery,
and raises when settlement is unresolved, so nothing can conclude that a position is safe to
carry through expiry without evidence.

### Pinning, offline and as_of

`snapshot_fo_contracts(start, end)` never fetches. It pins every stored session file in the
range, every stored master from 14 days before `start` (a session's terms come from the
previous session's master), the CM bhavcopies used for underlying IDs and the FO calendar,
and records the reviewed-evidence version. Read it back with `snapshot_id=pin` in any of the
four calls for dates in the range. A day without retained files raises
`HistoryUnavailableError`, and so does an expired pinned CM bhavcopy or FO calendar (also under
`as_of`): a reproduced spec never quietly loses its underlying ID or expiry checks; a pin made under another evidence version raises `ValueError`
rather than re-interpreting old files. Every version of a file is
kept, so a pin works until someone prunes the file. `cache="offline"`
never fetches and raises `CacheMissError` for a missing file. `cache="refresh"` downloads the
dates' files again, the deliberate way to pick up an NSE correction.

### What was checked

The [DSC-32 sample](evidence/dsc-32-fo-contracts-sample.json) holds real files with URLs and
SHA-256 hashes: NIFTY and BANKNIFTY futures on 25-Oct-2024, a RELIANCE future, call and put,
the BANKNIFTY re-dating (29-Feb/1-Mar-2024), the NIFTY lot change (25/26-Apr-2024, 2,403
amended NIFTY contracts, all `reviewed`), the RELIANCE bonus (618 strike adjustments, all
`reviewed`), the token reuse above, the Tuesday-expiry era (1-Sep-2025), the published 2026
schedule (NIFTY 23-Nov-2026, moved from the 24-Nov holiday) and a legacy-only 2015 session.
In six sampled sessions every bhavcopy contract was in the prior master with the same lot and
token, and all 16 reviewed circular hashes matched. NSE's current `fo_mktlots.csv` agrees
with today's master for current contracts and is not used: it has no history.
`examples/nse_fo_contracts_reconciliation.py` re-creates the sample; `uv run pytest -m live
tests/test_nse_fo_live.py` is a short live check. This is a sample, not a completeness audit.

**Not covered:** lot, tick and settlement before 6-Feb-2024 (no archived master), weekly
option expiry cycles, expiry-day rules for FINNIFTY, MIDCPNIFTY and NIFTYNXT50, stock lot
revisions and most stock corporate-action adjustments (circulars not reviewed, so changes
show as `unexplained`), expiry-day cutoffs under the 2026 closing auction, final settlement
and delivery schedules, margins and position limits.

## NSE futures and options daily prices

```python
from dsc_datalake import DataLake

lake = DataLake()
nifty = lake.get_fo_prices(
    "NIFTY", "2024-10-25", "2024-10-31"
)  # every NIFTY contract, incl. expired
october = lake.get_fo_prices(
    "NIFTY",
    "2024-10-25",
    "2024-10-31",
    contracts=["NSE:FO:IDX:NIFTY:FUT:2024-10-31"],
    with_specs=True,  # adds each session's lot, multiplier, tick and settlement method
)
calls = lake.get_fo_prices(
    "NIFTY", "2024-10-31", "2024-10-31", expiry="2024-10-31", option_type="call"
)
coverage = lake.fo_price_coverage("NIFTY", "2024-10-25", "2024-10-31")
pin = lake.snapshot_fo_contracts("2024-10-25", "2024-10-31")
same = lake.get_fo_prices("NIFTY", "2024-10-25", "2024-10-31", snapshot_id=pin)
```

`examples/nse_fo_prices.py` runs these against real NSE files (one notebook cell per `# %%`
block). Scope: NSE index and stock futures and options, **daily only**, including contracts
that have since expired. Intraday bars, bid/ask, Greeks and implied volatility are not here;
rolls and continuous futures are in [the next section](#nse-futures-roll-maps-and-continuous-series).

`get_fo_prices(underlying, start, end, *, contracts=None, instrument=None, expiry=None,
option_type=None, strike=None, price_quality="raw", with_specs=False, resolve_underlying=None,
probe_unknown_weekends=False, cache="normal", snapshot_id=None, as_of=None, known_at=None)` returns one row
per contract and session, sorted by session and contract key.

**Where the prices come from.** Each bar is a row of that session's F&O bhavcopy, the same
whole-market file the contract calls read (`nse_fo_session_contracts`). It is downloaded once
and shared by every underlying, contract, overlapping range and process; a price-only call
never downloads a contract master. Raw prices consult the FO
[exchange calendar](#exchange-calendar-and-trading-sessions) for the requested dates only;
prior-session calendar lookback is needed only with specifications. Days are planned as for
the contract calls:
closed days are never asked for, a missing file on an open day raises `FetchFailedError`, and
unknown weekends (before 2019) are read only if stored unless `probe_unknown_weekends=True`.
Legacy files run to 31-Dec-2023 (sampled back to 2015 for prices); UDiFF files start on
1-Jan-2024.

**Choosing contracts.**

- `underlying` is a symbol, a list of symbols, or `None` for every underlying.
- `contracts` takes contract IDs (`fo_...`), contract keys (`NSE:FO:...`), `FoContract`
  objects or a frame with a `contract_id` column, such as `find_fo_contracts` output. With
  `underlying` too, you get the intersection; a contract on another underlying raises
  `ValueError` (checked before reading when its underlying is known, against the stored files
  for a bare ID).
- Tokens and trading symbols raise `ValueError`: NSE reuses them, so over a range they can name
  several contracts. Resolve one with `resolve_fo_contract(identifier, on)` first.
- A requested contract that no session file in the range lists raises `UnknownIdentityError`
  (naming the first few and counting the rest), but only when at least one session file was
  actually read; a range of closed or unresolved days returns an empty frame. Contracts that
  appear only in a contract master don't count.
- Frame rows with `in_session_file` False (`find_fo_contracts` lists contracts that were only in
  that day's contract master, often half of an option chain on an expiry day) are optional:
  you get their bars on any session whose file lists them, and no error if none does. So
  `get_fo_prices(u, start, end, contracts=lake.find_fo_contracts(u, start))` just works.
- `instrument`, `expiry`, `option_type` (`CE`/`PE`/`CA`/`PA` or `call`/`put`) and exact `strike`
  filter as in `find_fo_contracts`.

**Columns.** An empty result has the same columns and types.

| Column | Meaning |
| --- | --- |
| `session_date` | The session's India date. |
| `contract_id`, `contract_key` | The [contract identity](#contract-identity). |
| `exchange`, `segment`, `instrument`, `product_type`, `underlying_kind`, `underlying_symbol` | `NSE`, `FO`, e.g. `OPTIDX`, `index_option`, `index`, `NIFTY`. |
| `expiry_date`, `actual_expiry_date` | Published expiry; actual expiry (UDiFF only). |
| `strike`, `strike_paise`, `option_type`, `option_side` | Options only (`Decimal`, exact paise, `CE`..., `call`/`put`). |
| `token`, `trading_symbol`, `session_lot` | From UDiFF files only; `session_lot` is that session's market lot. |
| `open`, `high`, `low`, `close`, `last`, `prev_close` | NSE's prices, unadjusted. `last`, `prev_close` are UDiFF only. `close` is not always a trade: in legacy files NSE writes the settlement price there for some futures (the APOLLOHOSP August 2015 future traded only at 1295.00 yet shows close 1312.05); such rows are flagged `outside_high_low`. For the last traded price use `last` (UDiFF). |
| `underlying_price` | UDiFF only. |
| `settlement_price` | NSE's daily settlement price for the contract (see below). |
| `underlying_settlement_price` | An expiring option's settlement field, which is the underlying's price (see below). |
| `contracts_traded` | Number of contracts traded (both formats publish contracts). |
| `volume_raw`, `volume_raw_unit` | The file's volume and its unit. |
| `turnover_inr` | NSE's turnover in rupees (legacy lakhs x 100,000). For options this is notional value, (strike + premium) x quantity, not premium paid. |
| `trades` | Number of trades (UDiFF only). |
| `open_interest_contracts`, `change_in_oi_contracts` | In contracts: the file's value divided by `session_lot`, null when there is no session lot (legacy files, not flagged: the format has none) or it doesn't divide exactly (flagged `unit_unresolved:`). |
| `open_interest_raw`, `change_in_oi_raw`, `oi_raw_unit` | As published; NSE publishes open interest in `underlying_units` (shares or index units). |
| `price_unit` | `index_points` or `inr_per_share`. |
| `currency`, `granularity`, `price_basis` | `INR`, `1d`, `raw`. |
| `bar_status` | `traded`, `no_trades_reported` (zero contracts), `volume_not_published` or `prices_missing`. |
| `quality_flags` | `;`-separated: `zero_sentinel:<col>`, `not_published:<col>`, `stale_price_dropped:<col>`, `zero_settlement`, `settlement_is_underlying_price`, `unit_unresolved:<col>`, `outside_high_low`, `non_finite:<col>`. |
| `expiry_session` | True on the contract's own expiry session (its actual expiry, else published). The authoritative last trading date is in the specs. |
| `calendar_status`, `session_type`, `session_open_utc`, `session_close_utc` | From the FO calendar; hours null without reviewed evidence. |
| `file_format`, `evidence_url`, `evidence_sha256` | The session file. |
| `revision_id`, `fetched_at`, `available_at`, `availability_basis` | The lake revision read; `available_at` is the lake's commit time (`lake_commit`), never a guessed NSE publication time. |

The frame's `attrs` hold `dsc_frame="nse_fo_prices"`, `price_basis="raw"`, `granularity`,
`currency`, `units` (the unit of every quantity column; a value naming another column, such as
`price_unit` or `oi_raw_unit`, means the unit that column gives), and with `with_specs=True`
the same keys plus `evidence_version`. A range with no sessions returns an empty frame with
the same columns, with or without specs. Legacy rows don't carry `unit_unresolved:` flags, so filtering on
`quality_flags == ""` keeps pre-2024 history.

**How NSE's values are read.** These rules come from comparing real files (see
[What was checked](#what-was-checked-2)):

- **Untraded contracts** are listed with zero open, high and low and the previous close carried
  forward in `close` (often `last` too). A bar with zero contracts traded has NaN open, high,
  low, close and last, `bar_status="no_trades_reported"` and `stale_price_dropped:` flags; its
  `prev_close` and settlement price stay.
- **A zero** in a traded-price field or the underlying price is NSE's "no value" marker: NaN with
  `zero_sentinel:<col>`. Blank fields are NaN with `not_published:<col>`.
- **Settlement price.** A zero futures settlement is a marker and becomes NaN. Before expiry a
  zero option settlement is a value: NSE writes 0 for deep out-of-the-money options, traded or
  not, so it is kept as 0.0 and flagged `zero_settlement`.
- **Expiring options.** On an option's own expiry session NSE's settlement field holds the
  underlying's settlement price (2024 files) or 0 (2015 files), never the option's premium. It
  is moved to `underlying_settlement_price` (flag `settlement_is_underlying_price`; NaN when 0)
  and the option's `settlement_price` is NaN. A future's expiry-session settlement is its final
  settlement price and stays in `settlement_price`.
- Stored files keep every value exactly as NSE published it; only the bars are labelled.

**With specifications.** `with_specs=True` also reads each session's prior contract master (and
enforces the reviewed-evidence version on pins) and appends, per contract and session:
`underlying_id`, `underlying_status`, `underlying_basis`, `underlying_isin`, `exercise_style`,
`units_per_contract`, `lot_status`, `lot_evidence`, `value_per_price_unit`,
`multiplier_status`, `quote_unit`, `tick_size`, `tick_status`, `settlement_method`,
`settlement_status`, `delivery_status`, `last_trading_date`, `last_trading_status`,
`expiry_conflict`, `master_file_date`, `evidence_version`, `spec_status`, `unresolved_fields`.
They mean exactly what they mean in [`get_fo_contract_specs`](#specifications-on-a-session),
built separately for each session in one pass, so a lot change shows on the session it took
effect. `settlement_method` (cash or physical) is a contract term; `settlement_price` is the
bhavcopy's price. `resolve_underlying` (default True with specs) reads each session's CM
bhavcopy once for stock underlying IDs; `False` makes no CM request and marks them
`not_requested`. Passing `resolve_underlying` without `with_specs=True` raises `ValueError`.

### Backtest price quality for NSE equity and F&O

`get_equity_prices` (with `adjust="none"`), `get_nse_equity_prices` and `get_fo_prices`
accept `price_quality`. The default `"raw"` preserves the regular bar output.

- `"flag"` returns the regular bars with `backtest_eligible` and semicolon-separated
  `price_quality_reasons`. The check requires positive reported volume and finite,
  positive open, high, low and close. Both open and close must be inside the inclusive
  low–high range. Reasons identify the field (for example `missing:close`,
  `nonpositive:open`, `outside_high_low:close`) or trading status
  (`no_trades_reported` or `volume_not_published`).
  F&O rows after the actual expiry date, or after the stated expiry when the actual date is
  absent, also carry `after_expiry`. The expiry session itself can pass.
- `"strict"` returns the same columns when all selected rows pass and no requested session
  has an unresolved file. Otherwise it raises `PriceQualityError`, with offending dates,
  identifiers and reasons in `rows` and file statuses in `session_gaps`. Existing fetch and
  history errors still apply. A proved closure needs no file. Neither future dates nor
  sessions awaiting publication are treated as missing archives.

Both opt-in modes add `published_open`, `published_high`, `published_low`,
`published_close`, `published_last` and `published_prev_close` before bar normalization,
and report failed or unresolved session files in `attrs["session_gaps"]`. F&O also adds
`published_underlying_price` and `published_settlement_price`. These columns preserve blank
fields as null and literal zeroes as zero. For example, a no-trade option can expose its
carried close and a genuine zero premium settlement while remaining ineligible. For an
expiring option, the raw settlement field can quote the underlying. See the settlement
columns above for its interpreted meaning.

Eligibility checks prices, reported volume and the F&O expiry date. Execution, liquidity
and publication time require separate evidence.
F&O settlement fields are valuation inputs and the opt-in result has
`attrs["settlement_executable"] = False`. The gate never substitutes last, settlement or
open interest for any price. Use the coverage reports for missing instruments or contracts.

### F&O price coverage

`fo_price_coverage(underlying, start, end, *, contracts=None, instrument=None, expiry=None,
option_type=None, strike=None, probe_unknown_weekends=False, cache="normal",
snapshot_id=None, as_of=None)` uses the same selection and fetching rules but never raises for
a failed or expired file or calendar. A requested contract no file lists appears with
`contract_status="not_observed"`; tokens, trading symbols and contradicting keys still raise
`ValueError`. It returns `FoPriceCoverage`:

| Part | What it holds |
| --- | --- |
| `sessions` | One row per day, in the [equity coverage](#coverage-report) session columns: `file_status`, `file_format`, `rows_in_file`, evidence, revision and hours. |
| `summary` | Whole-market files: `requested_days`, `closed_days`, `expected_sessions`, `valid_files`, `failed_days`, `unresolved_days`, `reviewed_gap_days`, `not_yet_available_days`, `market_files_complete` (no failed, unresolved, future or not-yet-final day) and `market_files_complete_except_reviewed_gaps` (the same, but the only unresolved days are `provider_gap_reviewed`: every file NSE has is there, and each missing one is named by an approved fact). |
| `contracts` | Per contract: `contract_status`, `first_observed`, `last_observed`, `sessions_present`, `traded_sessions`, `no_trade_sessions`, `gap_sessions` (valid files inside the observed span without the contract), `unverified_sessions` (failed or unresolved days inside it) and `contract_complete`. |
| `gaps` | One row per contract and day: `reason` is `absent_from_valid_file` or that day's file status. |
| `limitations` | What the report can't show. |

Market files can be complete while a contract has gaps. Observed dates are not listing or last
trading dates.

### Pinning, offline and as_of for prices

Timezone-aware `known_at` selects only retained session and calendar revisions committed by
that cutoff (or an explicit earlier `as_of`), then admits bars whose session close is no
later than the cutoff. It never downloads. A missing vintage raises `HistoryUnavailableError`;
unknown session hours raise `SourceAvailabilityUnknownError` naming the affected dates,
instead of silently returning an empty or partial selection. A known close after the cutoff
excludes that session. Inspect `fo_price_coverage` and the retained calendar to diagnose
missing hours. Current reviewed provider gaps cannot hide missing observed vintages.
A retained positive-volume F&O bhavcopy that contradicts a selected calendar closure raises
`SessionEvidenceConflictError` before contract filters. Both inputs must be visible at the
selected cutoff, and a later empty closure marker does not erase retained trading evidence.
`known_at` cannot be combined with `with_specs=True`, `snapshot_id`, or refresh. This is
observed lake knowledge; an old session downloaded today was not in this lake years ago.

Prices reuse `snapshot_fo_contracts(start, end)` pins. A price-only read of a pin doesn't depend
on the reviewed-evidence version (raw prices don't use it); with `with_specs=True` a pin from
another version raises `ValueError`, as for specs. `as_of`, `cache="offline"` and
`cache="refresh"` behave as for the contract calls, and every version of a file is kept until
`prune`. A pin or `as_of` revision stored under an older dataset version
(session files before DSC-33 had no prices) raises `HistoryUnavailableError` naming both
versions; the coverage call reports it as `history_unavailable`. Stored session files from
before DSC-33 are downloaded again once on the next normal read. Until then `cache="offline"`
raises `CacheMissError` for those days, for the contract calls too, saying the file is stored
under another dataset version rather than missing.

### What was checked

The [DSC-33 sample](evidence/dsc-33-fo-prices-sample.json) holds real files with URLs and
SHA-256 hashes. On 28 and 29-Feb-2024, when NSE published both formats, the legacy and UDiFF
files list the same 55,404 and 55,582 contracts with identical open, high, low, close,
settlement price, contracts traded, open interest and change in open interest; UDiFF turnover
is legacy turnover x 100,000; open interest is a whole number of session lots on 99.99% of
rows. It also shows the NIFTY October 2024 future into its expiry (with terms), the 24500
call and put on their expiry session, a 2015 legacy expiry session, the April 2024 NIFTY lot
change (50 to 25), the RELIANCE bonus (future lot 250 to 500 at half the price; options with
adjusted strikes are new contracts), zero option settlements before expiry in 2015, 2019, 2024
and 2026, files present for every sampled June week from 2015 to 2026, and a restarted lake and
a pin reading the same bars. `examples/nse_fo_prices_reconciliation.py` re-creates it;
`uv run pytest -m live tests/test_nse_fo_prices_live.py` is a short live check. This is a
sample, not a completeness audit.

**Not covered:** sessions other than those sampled; legacy unit conventions before 2015; final
settlement prices beyond the expiry-session field; open interest in contracts before 2024
(legacy files publish no session lot); rights to use or redistribute NSE data.

## NSE futures roll maps and continuous series

```python
from dsc_datalake import DataLake

lake = DataLake()
rolls = lake.get_fo_roll_map("NIFTY", "2024-10-21", "2024-11-29")  # roll on each expiry session
early = lake.get_fo_roll_map("NIFTY", "2024-10-21", "2024-11-29", sessions_before=2)
by_oi = lake.get_fo_roll_map("NIFTY", "2024-10-21", "2024-11-29", rule="open_interest")
series = lake.get_continuous_futures(
    "NIFTY", "2024-10-21", "2024-11-29", units=75, adjustment="difference"
)  # 75 underlying units held throughout: 3 contracts of 25
pin = lake.snapshot_fo_contracts("2024-09-06", "2024-11-29")  # cover the 45-day warm-up
same = lake.get_continuous_futures("NIFTY", "2024-10-21", "2024-11-29", units=75, snapshot_id=pin)
```

`examples/nse_fo_rolls.py` runs these against real NSE files. They answer which future to hold
on each session and when to switch, decided only from earlier sessions, and what holding it
earned at NSE's daily settlement prices. Nothing is stored: both calls read the same session
files, prior contract masters and FO calendar as `get_fo_prices(with_specs=True)`.

**Theoretical settlement rebalances, never trades.** Every switch is assumed to happen at the
roll session's settlement price on both contracts. There is no slippage, spread, fees, taxes,
margin, physical delivery or check that a whole number of contracts could be traded
(`attrs["execution_model"]`, `attrs["executable"] = False`). The actual contracts stay the
source of truth: each row carries the held contract and its own settlement price.
These are retrospective computations on the selected archive versions
(`attrs["replay"] = "retrospective"`, `attrs["point_in_time_safe"] = False`). Session ordering
prevents D's OI from triggering D's roll, but a historical file or master may have been
corrected or downloaded after that decision. A pin reproduces the selected inputs and rules;
it does not prove they were available before the historical execution. Neither settlement
prices nor OI constitute executable fills.

**Scope.** Index and stock futures get roll maps from 2015-01-01. Continuous series and PnL
are for index futures only: NSE adjusts stock futures for bonuses, splits and extraordinary
dividends, and those adjustments are not reviewed evidence yet
([DSC-43](https://linear.app/devesh-shah/issue/DSC-43)). Options never roll.

`get_fo_roll_map(underlying, start, end, *, rule="expiry", sessions_before=0,
probe_unknown_weekends=False, cache="normal", snapshot_id=None)` and
`get_continuous_futures(underlying, start, end, *, units, rule="expiry", sessions_before=0,
adjustment="none", ...)` (same remaining options) return one row per FO session in
[start, end] with a valid file, whether or not it lists a future of `underlying` (one symbol).
A session that doesn't list it is a break (`underlying_not_listed`), never skipped: skipping it
would make the next decision use the session before it and bridge its PnL silently.
`unverified_days_before` counts days since the previous session that had no file and no proof
the market was closed (e.g. unknown weekends before 2019), or that NSE has no file for
(`provider_gap_reviewed`). On the next session the PnL is the move over both
sessions and `pnl_inr_status` can still be `ok`, so check `unverified_days_before` before
reading one row's PnL as one day's.

**What a row means.** `held_contract_id` is the position at the session's open, held from the
previous settlement. `roll=True` means it moves into `target_contract_id` at this session's
settlement. `held_after_contract_id` is the position after the settlement.

**The rules.**

- `rule="expiry"` rolls on the first session where at most `sessions_before` (0 to 15) FO
  sessions *provably* remain before the held contract's last trading date. Sessions are counted
  with the FO calendar as NSE had published it by 00:00 India time on the decision day; a day
  the lake can't prove closed counts as a possible session. `sessions_before=0` rolls on the
  expiry session at the final settlement, in every year.
- `rule="open_interest"` rolls on a crossover of `open_interest_contracts`: the next contract
  strictly greater on the previous session, after being less than or equal on the decision
  session before it, for the *same* target with both counts resolved both times. Any session
  that breaks that (no target, two targets with one expiry, a missing count, a new target)
  resets the comparison, so a contract that disappears and comes back above the held one, or
  a data gap, never fires a roll; it shows `no_crossover:lead_without_prior`.
  Days between valid files with no file and no proof of closure reset the comparison too;
  other unresolved calendar reasons may take precedence in `decision_status`.
  The expiry rule with the same `sessions_before` is always the backstop. Legacy files (before
  2024) have no lot, so their contract counts are null and only the backstop rolls. Contract
  counts are not exposure: in January 2025 the 25-lot January future and the 75-lot February
  future crossed in contracts only on the expiry session, two sessions after underlying units.
- The holding is always the nearest or second-nearest future; a rule never rolls further out.

**No future information.** The decision for session D, and the contract it rolls into, come
from the previous session's file (S): its futures, their expiries and open interest. D's own
file only supplies the settlement prices the switch trades at; a contract first listed on D is
never D's target. Extending `end`, or changing anything after D, never changes rows up to D.

**Warm-up and canonical rows.** Every call reads from `start` - 45 days (never before
2015-01-01). After an expiry the holding is always the nearest unexpired future, whatever path
led there, so rows after the warm-up's first expiry are `state_basis="canonical"` and the same
for any `start`. Rows before such an expiry are `query_start`. Only `continuous_price`,
`adjustment_offset`, `adjustment_factor` and `stretch_start` on the first row depend on
`start`.

**Calendar evidence.** `sessions_left_min`/`sessions_left_max` bound the sessions left. The
window decides only when the bounds agree; otherwise the row is `unresolved:sessions_unknown`
and the position holds. `calendar_basis` is `point_in_time` (2019 onward), `no_publication_evidence`
(2015-2018: NSE's holiday lists for those years are not reviewed, so every day counts as a
possible session and rolls with `sessions_before > 0` can come up to a few sessions late; see
[DSC-42](https://linear.app/devesh-shah/issue/DSC-42)) or `calendar_unavailable`.
`provisional=True` marks rows whose window reaches days the lake's calendar doesn't have yet
(after today, or an unavailable year); they can change once those days are stored.

**Execution.** A triggered roll is latched to its target (an open-interest reversal doesn't
cancel it) and trades when D's file has settlements for both contracts. Otherwise the row says
`pending:held_settlement_missing`, `pending:target_settlement_missing`,
`pending:target_not_listed`, `pending:no_successor` or `pending:duplicate_expiry` and tries
again on the next session; a roll waiting for a successor takes one as soon as the previous
session's file lists exactly one. If the held contract's expiry session passes first, it
settles there and the row says `failed:<reason>`.

**Links.** A contract NSE re-dates keeps the position (`link="expiry_revised"`) only when the
amendment report says `expiry_revised`, `reviewed` and `exact`, as for BANKNIFTY on 29-Feb-2024
and 1-Jan-2025. A lot change of the held index future is `link="lot_revision"` (`reviewed` or
`unexplained`): exposure in units is unchanged and the contract count is recomputed.

**Breaks.** The first session where the position can't be continued is a restart row with
`break_reason`: `held_contract_absent` (missing from a valid file before expiry, with no
accepted re-dating; every legacy re-dating, as legacy files have no tokens),
`underlying_not_listed` (the session's file lists no future of the underlying),
`roll_failed`, `no_successor` or `held_expired_unobserved`. Its PnL is null; the position
re-enters at that row's settlement in the nearest future S lists that the rule wouldn't
immediately roll out of (never between two contracts with one expiry). Failed files raise
`FetchFailedError`; there is no partial output.

**PnL** (in `get_continuous_futures`). `units` is a constant, signed exposure in underlying
units (75 = 3 NIFTY contracts of 25; negative is short), at most 100,000,000 in size (a
sanity bound far above any NSE position).

- `pnl_points = settlement_price - reference_price`, where the reference is the held contract's
  last priced settlement (following re-datings) or its entry settlement. A missing price is
  null, never a zero move; the next priced row spans the gap (`pnl_status="spans_sessions"`,
  `pnl_from_session` names the reference). Across days without proof of closure it says
  `spans_unverified_days`.
- `pnl_inr` is an exact `Decimal` (Arrow `decimal128(38, 2)`): (settlement - reference) x
  `units` x `value_per_price_unit`, from the published two-decimal prices, rounded half-even to
  the paisa only at the end. It is null with `pnl_inr_status="terms_unresolved:..."` when the
  session's reviewed terms don't prove the value per point (always before 2024-02-05).
  `pnl_points` is a float, for charts.
- The switch itself is never PnL: `roll_basis_points` (incoming minus outgoing settlement on
  the roll session) is reported separately. Summed over one holding, `pnl_inr` equals
  `fo_notional` at exit minus `fo_notional` at entry; it is never compared across a roll.
- `contracts_held = units / units_per_contract`. When it isn't whole (a roll into another lot,
  or an NSE lot conversion), `contracts_not_whole=True` and `fo_fractional_contracts` is logged:
  Indian futures trade only whole contracts, so that position is theoretical. It is never
  rounded.

**Continuous price** (`adjustment` none, difference or ratio), forward-anchored at the first
returned row (or a restart's entry price):

| adjustment | `continuous_price` |
| --- | --- |
| `none` | the held contract's settlement |
| `difference` | previous continuous price + `pnl_points` |
| `ratio` | previous continuous price x `settlement_price / reference_price` |

`adjustment_offset = continuous_price - P` and `adjustment_factor = continuous_price / P`,
where P is the settlement of the contract held after that row (the target on a roll row). They
change only on roll rows. To back-adjust to session X: `continuous_price - offset(X)` or
`continuous_price / factor(X)`, which equals the actual contract price on X. A row with a
missing price has no continuous value (it is never carried forward); each break starts a new
stretch (`stretch_start=True`).

**Columns.** Roll map: `session_date, underlying_symbol, instrument, held_contract_id,
held_contract_key, held_expiry_date, linked_from_contract_id, target_contract_id,
target_contract_key, target_expiry_date, held_after_contract_id, held_after_contract_key,
roll, decision_session, unverified_days_before, trigger, decision_status, execution_status,
sessions_left_min,
sessions_left_max, provisional, calendar_basis, held_oi_contracts, target_oi_contracts, link,
link_status, link_evidence, break_reason, state_basis, session_evidence_url,
session_evidence_sha256, session_revision_id, decision_evidence_sha256, master_sha256,
calendar_evidence, calendar_evidence_sha256, available_at, availability_basis, roll_rule,
roll_version, evidence_version`. The continuous
frame adds `settlement_price, target_settlement_price, roll_basis_points, reference_price,
pnl_from_session, units, units_per_contract, contracts_held, contracts_not_whole, pnl_points,
value_per_price_unit, pnl_inr, pnl_status, pnl_inr_status, continuous_price,
adjustment_offset, adjustment_factor, stretch_start`. Exact Arrow types are `ROLL_MAP_SCHEMA`
and `CONTINUOUS_SCHEMA` in `datasets/fo_rolls.py`; `attrs["units"]` names every unit.

| Column | Values |
| --- | --- |
| `trigger` | `sessions_window`, `oi_crossover`, `backstop`, or null |
| `decision_status` | `hold`, `triggered`, `latched`, `entry`, `no_crossover:lead_without_prior`, `unresolved:<reasons>` (`sessions_unknown`, `expiry_conflict`, `oi_missing:held`, `oi_missing:target`, `duplicate_expiry`, `no_decision_session`) |
| `execution_status` | `none`, `executed`, `entered`, `pending:<reason>`, `failed:<reason>`, `not_entered:<reason>` |
| `pnl_status` | `ok`, `spans_sessions`, `spans_unverified_days`, `price_missing`, `series_start`, `break`, `no_position` |
| `break_reason` | `held_contract_absent`, `underlying_not_listed`, `held_expired_unobserved`, `roll_failed`, `no_successor`, or null |

**Lineage.** Every row names the session file behind its prices, the decision session's file
(`decision_evidence_sha256`), the prior master behind its terms (`master_sha256`), the
calendar evidence its session window rests on (`calendar_evidence`,
`calendar_evidence_sha256`), the circular behind a link, and `available_at`, the latest lake
commit or receipt among them (the calendar rows included).

**Errors.** `ValueError` for an unknown `rule` or `adjustment`, `sessions_before` outside 0..15,
`units` that is zero, a bool, not whole or larger than 100,000,000, a non-string
`underlying`, a `start` before 2015-01-01, a stock future in `get_continuous_futures`, `as_of`,
or a pin made under another roll or evidence version or not covering the warm-up. `UnknownIdentityError` when no valid file from the
warm-up start to `end` lists a future on the underlying; one listed only in the warm-up gets
`underlying_not_listed` breaks, the same rows an earlier `start` returns. A range with no session (a weekend) returns a typed empty frame
without reading anything.

**Pins.** `snapshot_fo_contracts` records `roll_version` (now `"3"`; pins made under `"1"` or
`"2"` refuse because OI gap handling changed). Pin from `start` - 45 days so the
warm-up is inside the pin; a pin from before roll maps existed is refused by the roll calls (and
still works for prices and specs). `as_of` is refused: it reproduces the stored files but not
the roll rules or reviewed evidence of that time, so a later library could give a different
answer without saying so. Pins record both versions and refuse a mismatch.
`cache="offline"` works as for prices.

**Memory.** Each whole-market file is narrowed to the underlying's futures as soon as it is
read, so memory stays about flat over long ranges (about 1 GiB peak for a two-month NIFTY call,
mostly the parallel file reads).

### What was checked (rolls)

The [rolls sample](evidence/dsc-33-fo-rolls-sample.json) takes every expected value from NSE's
raw files alone, read with pandas: which days were sessions (NSE published a file), expiries,
settlements, open interest, lots and tokens. Only the reproduction checks compare the lake with
itself. The cases: the NIFTY October to November 2024 roll with `sessions_before` 0 and 2
(per-leg PnL equal to raw settlements and to `fo_notional`), the open-interest crossover in
October 2024 and January 2025, the January 2025 roll from a 25-lot into a 75-lot future with 75
and 25 units, the April 2024 lot conversion, the BANKNIFTY re-datings of 29-Feb-2024 and
1-Jan-2025, a 2015 legacy roll, a 2018 window against a 2019 window, start and end invariance,
an offline restart and a pinned read. `examples/nse_fo_rolls_reconciliation.py` re-creates it;
`uv run pytest -m live tests/test_fo_rolls_live.py` is a short live check.

**Not covered:** stock-futures continuous series and PnL (DSC-43); exact session counts for
2015-2018 (DSC-42); fills, costs, margin and delivery; sessions other than those sampled.

## Daily refresh for production forecasts

**Don't schedule this yet.** NSE's terms restrict automated collection
([ownership and permitted use](catalogue.md#ownership-and-permitted-use)); DSC-75 must settle
the rights first. The library never runs it by itself.

To run it from a scheduler with alerts, use `python -m dsc_datalake.daily_job refresh` and its
`watch`; [the operations runbook](operations.md) has the settings, the schedule and when each
alert fires.

```python
from dsc_datalake import DataLake
from dsc_datalake.daily_refresh import (
    check_refresh_ran,
    read_ready_prices,
    refresh_daily,
    require_ready,
)

lake = DataLake()
refresh_daily(lake, ["TCS", "INFY"], start="2024-01-01", alert=send_message)  # the job
check_refresh_ran(lake, ["TCS", "INFY"], alert=send_message)  # a separate check, later

run = require_ready(lake, ["TCS", "INFY"])  # first line of a forecast; raises NotReadyError
prices = read_ready_prices(lake, run)  # run.usable_symbols, run.start to run.session, as pinned
```

`read_ready_prices` reads each stock as the run checked it. A stock renamed since `start` (its
rows begin under an earlier symbol) was checked by its ISIN, which a rename doesn't change; it is in
`run.isins` and pinned in `run.isin_snapshot_id`. Its `query` stays the current symbol, and its
`symbol` column shows the old one on the old rows. Reading `run.usable_symbols` yourself with
`get_equity_prices(..., snapshot_id=run.snapshot_id)` would leave those stocks short (with an
`IncompletePricesWarning`): `snapshot_id` holds every stock, but by symbol.

`alert` is any function that takes one line of text. A run fetches every missing session file
from `start` to the latest session whose file is final (18:30 India time, later after a late
session), the calendar and each stock's action list. It isn't ready, and alerts, when:

- the calendar, a session file or an action list can't be fetched;
- the newest file's row count is outside 0.7 to 1.3 times the median of the 20 sessions before it
  (`row_count_range` changes this; the limits are a starting point, not measured);
- a stock has no row on the latest session (renamed, suspended or untraded), changed ISIN
  without an approved link, or has an unresolved corporate action;
- part of a stock's history since `start` is missing. A stock renamed since `start` is checked
  by its ISIN instead, and is ready only if that ISIN's rows begin on the first session and still
  end under the stock's symbol, so a rename that came with an ISIN change isn't completed this
  way. Where the stored files show that the ISIN changed and no link is approved, the lake treats
  the new ISIN as a new security: the stock is ready from the change on, with a "first row"
  warning in `run.warnings`. A rename whose ISIN the files can't check yet is left out.

**One bad stock among many.** With `max_excluded=5`, up to five stocks with a problem of their own
are left out instead of blocking the rest. Each is alerted and listed with its reason in
`run.excluded`. The first two kinds of problem above concern the whole market and always block (an
action list that can't be read concerns only its stock). `require_ready` refuses a run that left
out a stock you ask for, unless you pass `allow_excluded=True`; then forecast only
`run.usable_symbols`, which is what the snapshot holds. A later run that left one of your stocks
out outranks an earlier run that passed it. A storage or connection fault met while checking one
stock (a reset connection, NSE throttling) is never blamed on that stock: it blocks the run.

`run.warnings` lists what doesn't block: overnight moves of 25% or more with no listed corporate
action (see "Possible missed splits and bonuses" above), first sessions after days without a
trade, and stocks whose rows begin after the first session (a new listing, or history that NSE's
rename list doesn't connect). Those on the latest session are alerted too. An action list read before the session's file
was final is read again.

`require_ready` uses the newest run that had all the stocks asked for. A later run for any of
them that wasn't ready blocks until they are refreshed together again. It works with read-only
access: after the last run, any weekday counts as a session once its file would be final, so run
the refresh on holidays too, or forecasts stay blocked after one. A weekend counts only when a
reviewed circular announced a session, so a special weekend session announced after the calendar
review ends is not expected, with or without write access.

A stock whose actions nobody has reviewed doesn't block the run. It is listed in
`run.unreviewed_symbols`, so a forecast can refuse it. `refresh_history(lake)` lists every run.

The inputs of each ready run are copied to `_run_inputs/`, so its `snapshot_id` keeps working
even if someone prunes the lake. Runs share copies of unchanged files: the first run roughly doubles the
space of the session files it uses, and each later run adds one session file, one calendar and one
action list per stock. Nothing removes old copies. A library with different parser, factor or
coverage versions refuses the pin, so keep the version that made it.

### Runbook

| What happened | What to do |
| --- | --- |
| A run failed or you're unsure | Run it again. Stored files aren't fetched again, and the newest run for the session decides. |
| NSE is down or the file is late | Forecasts stay blocked. Rerun once the file is out; missed sessions are filled in the same run. Don't bypass `require_ready`. |
| A run was missed | The next run fills the gap. If `check_refresh_ran` alerted, find out why the job didn't start. |
| A file looks wrong (row count) | Compare it with NSE's site. If NSE has corrected it, call `lake.refresh("nse_cm_bhavcopy", "<date>")` and rerun. If it is right, rerun with a wider `row_count_range`. |
| Renamed stock or changed ISIN | Use the new symbol with a `start` on or after the rename. `start` applies to every stock in a run, so refresh renamed stocks in a run of their own to keep the others' history. For a changed ISIN, get the ISIN link reviewed and approved. |
| Unresolved corporate action | It needs reviewed terms. Until then `max_excluded` leaves the stock out, or run without it. |
| "calendar review covers ... only through" | The calendar owner must review newer NSE circulars. This alerts but doesn't block. |

## Onboarding registry

```python
from dsc_datalake import RegistryEntry, load_registry

entries = load_registry()  # bundled metadata; no network or ingestion
prices_entry = entries["stock_daily_prices"]
assert prices_entry.metadata["fetch_policy"] == "on_demand"
# load_registry("/path/to/catalogue.json") also supports a custom catalogue.
```

The result maps dataset IDs to `RegistryEntry` objects with `title`, `issue`, `status`,
`metadata`, `acceptance`, `evidence` and `prohibited_uses`. Unknown metadata is `None`.
Unsupported formats, duplicate IDs, invalid states and failed acceptance gates raise `ValueError`.
The loader requires nonempty evidence references and resolved metadata for Ready. Reviewers
must verify those references; loading does not run quality checks or prove the evidence true.
See [the catalogue](catalogue.md) for the common checklist and dataset-specific requirements.
Entries describe planned datasets as well as implemented ones; `lake.list_datasets()` lists
only callable datasets. Registry metadata does not modify runtime `Dataset` or source settings.

The default cache persists coverage across processes and only downloads on demand. Snapshot
datasets also reuse cached data indefinitely; request explicit refresh to receive corrections.
For independent-range datasets only requested missing intervals are fetched. Yahoo datasets
also fill continuity gaps and compare overlap on a miss, and prices/actions share one fetch.
Cache version/source-setting changes invalidate coverage. Empty successful answers follow the
source's no-data contract; errors do not establish coverage. Neither proves onboarding completeness.
Offline reads use current cache contents. Use `snapshot_id` or `as_of` for retained historical
versions.

## Historical universes and the accepted sample

```python
from dsc_datalake import load_accepted_sample
from dsc_datalake.datasets.index_membership import members

members(events, "NIFTY50", "2024-06-03", known_at="2024-06-03T00:00:00Z")
sample = load_accepted_sample()  # raises NoAcceptedSampleError: none is accepted yet
```

`members` answers who was in an index on a day from membership events **you supply**; the library
ships none, because there is no verified source yet (DSC-29). `events` has one row per interval
`[effective_from, effective_to)` with `index_id`, `instrument_id`, `announced_at`, `available_at`
and `reason`. It is append-only: to end a membership, append the interval again with its
`effective_to` and the later publication time. Each index starts with rows of reason `baseline`.
A missing index, or a date before its baseline, raises `LookupError` instead of returning today's
members. With `known_at`, later notices are ignored. The call can't tell how far you reviewed:
dates after your last notice return the last known members.

`load_accepted_sample` returns the stocks and dates approved for forecast research, as a fresh
dict. It re-runs the acceptance gate (`sample_problems`) on each load and raises
`InvalidSampleError` when the file doesn't pass. The gate needs a named person's acceptance,
approved action coverage for every stock up to `label_end`, a reason for every exclusion, counts
that add up, and the `survivor_selected` label where there is no dated membership. Pass a path to
check a draft. No sample has been accepted yet (DSC-55).

## Errors

All of these can be imported from `dsc_datalake`.

| Error | When |
| --- | --- |
| `FetchFailedError` | With `on_error="raise"`, some keys couldn't be fetched. `error.failures` maps each key to its error. |
| `HistoryUnavailableError` | A requested pin/key/historical version is absent, deleted or expired, or (F&O calls) was stored under an older dataset version. Never causes a download. |
| `DataIntegrityError` | Stored data bytes fail hash verification, or a committed manifest is missing. |
| `UnknownIdentityError` | No proven symbol/ISIN mapping for the requested date and knowledge selection. |
| `AmbiguousIdentityError` | Several identities/series match; reconcile evidence or specify series. |
| `SessionUnknownError` | The calendar has no reviewed evidence for a day an expiry adjustment or next-session lookup depends on. |
| `IncompatibleAdjustmentError` | The prices' basis can't take the requested adjustment without double-counting (already adjusted, mislabelled, provider total return, derivatives, or reviewed capital factors on provider-adjusted prices). A `ValueError`. |
| `UnresolvedAdjustmentError` | An event the convention needs has no proven factor; `error.events` lists them. Use `on_unresolved="flag"` to get the series with `continuity_break` marks. |
| `ActionCoverageError` | `get_equity_prices` adjusted rows are `unverified` over their date-to-anchor window (or, with `on_unverified_coverage="raise"`, rest on NSE's list alone); `error.rows` lists them. Use `on_unverified_coverage="flag"` to label them. |
| `SourceAvailabilityUnknownError` | Under equity `known_at`, a row or factor depends on something whose public time isn't proven; `on_unresolved="flag"` labels it. Under F&O price `known_at`, retained calendar hours cannot prove session completion; the call raises with dates, never silently drops those bars. |
| `NoAcceptedSampleError` / `InvalidSampleError` | `load_accepted_sample` found no packaged sample (a `LookupError`), or one that fails the acceptance gate (a `ValueError`). |
| `EvidenceError` | A reviewed-evidence manifest is malformed, or a pinned manifest digest isn't packaged with this library. A `ValueError`. |
| `MigrationError` | A request the canonical NSE call doesn't serve (BSE symbols, mixed exchanges, a Yahoo pin), with what to use instead. A `ValueError`. |
| `UnresolvedContractTermsError` | `fo_notional`, `fo_tick_value`, `fo_premium_value` or `requires_delivery` needs a contract term the dated evidence doesn't prove. A `ValueError`. |
| `CacheMissError` | With `cache="offline"`, something asked for isn't stored. |
| `SourceError` | The base class of source failures, found inside `FetchFailedError.failures`. |
| `TemporarySourceError` | A rate limit or network problem. Trying again later may work. Yahoo calls are already retried a few times before this is raised. |
| `UnknownKeyError` | The source doesn't know the key, e.g. a mistyped symbol. |
| `DataCheckError` | The fetched data failed a check, so it wasn't stored. The bad rows are saved under `_rejected/` in the data folder. |
| `ValueError` / `KeyError` / `TypeError` | The call itself is wrong: an unknown dataset, a bad symbol, missing dates, an unknown option. |
| `StorageConfigError` | Making a lake: the storage settings are incomplete or wrong (including a malformed connection string), the `.env` file named by `DSC_DATALAKE_ENV_FILE` doesn't exist, or the Azure container can't be used (missing, refused credentials, unreachable, SDK not installed). The message names the setting. A `ValueError`; nothing is written anywhere. |
| `FileExistsError` | `copy_storage` into a storage that already holds lake files, without `overwrite=True`. |
| `ReadOnlyLakeError` | The call has to change the lake (fetch, `refresh`, `delete`, `prune` or `snapshot`), but the storage credential can only read. Names the dataset and key. A `PermissionError`. |
| `AzureStorageError` | Azure refused or failed a storage request while the lake was working. An `OSError`, like a disk error with local storage. |
| `LockLostError` | An `AzureStorageError`: a held lock's lease couldn't be renewed, so another program may have written the same item at the same time. Raised when the work under the lock finishes; check that item. |

A failed fetch publishes no new coverage for that key. Receipt metadata and rejected rows can
remain for diagnosis. In a multi-key call, successful keys are still
stored even if another key fails and the call raises `FetchFailedError`.

## Logs

The lake logs with Python's `logging` under the name `dsc_datalake`. Turn on INFO to see what it
fetches:

```python
import logging

logging.basicConfig(level=logging.INFO)
```

| Level | Events |
| --- | --- |
| DEBUG | `cache_hit` |
| INFO | `cache_miss`, `cache_refresh`, `cache_saved`, `cache_deleted`, `cache_outdated`, `cutoff_delayed`, `storage_selected`, `storage_copied` |
| WARNING | `fetch_failed`, `warning_check_failed`, `history_rewritten`, `cache_out_of_step`, `data_warning`, `skipped`, `calendar_unavailable`, `governance_unverified`, `calendar_review_stale`, `calendar_unverified`, `calendar_unreviewed_change`, `session_coverage_unresolved`, `fo_coverage_unresolved`, `fo_evidence_review_stale`, `fo_roll_provisional`, `fo_fractional_contracts`, `rename_lookup_unavailable`, `rejected_save_failed` |
| ERROR | `data_rejected`, `payload_rejected`, `storage_lock_lost`, `alert_failed` |

Each record also carries the fields `event`, `dataset`, `key` and `source` (plus `rows`,
`seconds` or `missing` for some events), for anyone who wants to send logs on as JSON.

`governance_unverified` is logged once per process for each dataset whose owner and permitted
use aren't verified in the registry, which is currently every dataset. The three `calendar_*`
warnings say the calendar can't vouch for some rows: dates after the review horizon, unknown
rows, or NSE holiday-list changes nobody has reviewed. See
[Ownership and permitted use](catalogue.md#ownership-and-permitted-use) for what they mean and
how to resolve them.

`data_warning` records also carry `warning` (the check's message), `rows` and `rows_by_day`
(bad rows per date, empty when the rows have no date column).

`data_warning` means the data was kept but looks odd: zero volume, an open or close outside the
day's high-low range, or a close that moved more than 40% in a day. It's worth a look for small
companies, where Yahoo's data can be patchy. For NSE bhavcopy files it also fires for a zero or
blank close or previous close and for out-of-range rows. In the DSC-31 sample this was always
an NSE `T0` (T+0 settlement) row whose close lay outside its own high-low; `T0` is not in the
default equity series. For F&O session files it fires for a non-positive close, an open or
close outside the day's range on a fully priced row, and a zero futures settlement.

`session_coverage_unresolved` (from `get_nse_equity_prices`) lists days with no session file
and no proof the market was closed, e.g. unknown weekends before 2019. They are not filled.

`fo_evidence_review_stale` is logged once per lake when F&O specs cover sessions after the
reviewed window (2026-10-19): the value-per-point rule, lot revisions and expiry weekdays were
not re-audited for them.

`fo_coverage_unresolved` (from the F&O contract and price calls) lists days whose session file
or prior contract master can't be named or read without failing: before the archives, a
previous session the calendar can't decide, or an unknown weekend. Fields from them stay
unresolved. Price-only calls request no masters, so only session files count there. The
message names the report to read: `fo_contract_coverage` for contract calls,
`fo_price_coverage` for price and roll calls.

`storage_selected` is logged once per lake and names the storage, why it was chosen
(`storage given`, `root given`, `Azure settings` or `no Azure settings`) and the `.env` files
read (also in its `env_files` field). If a lake unexpectedly uses the local folder, this line
says which files it saw. `storage_copied`
reports a `copy_storage`. `storage_lock_lost` means an Azure lock's lease couldn't be renewed
while held; `LockLostError` follows when that work finishes. The Azure SDK's own per-request
INFO logs are turned down to WARNING unless you set the level of
`azure.core.pipeline.policies.http_logging_policy` yourself.

`fo_roll_provisional` (from the roll calls) lists rows whose roll window reaches days the
lake's calendar doesn't have yet; they can change once those days are stored.
`fo_fractional_contracts` (from `get_continuous_futures`) lists sessions where the constant
`units` exposure isn't a whole number of contracts, so the position is theoretical there.

### Counting data warnings

A long call or a backfill can log thousands of `data_warning` lines. To see which day or check
stands out, count them:

```python
from dsc_datalake import collect_data_warnings

with collect_data_warnings() as warnings:
    lake.get_equity_prices("TCS", "2016-11-01", "2026-11-06")
print("\n".join(warnings.lines()))
summary = warnings.summary()  # a dict, ready for json.dumps
```

`summary()` holds `messages` (log records) and `rows` (bad rows), `by_dataset`, `by_warning`
(each with its messages, rows and days), `by_day`, `worst_days` (the `top` days with the most
rows, 10 by default) and `unusual_days`. A day is unusual for one warning when its rows are at
least `factor` (5) times that warning's median per day and at least `min_rows` (20); a warning
seen on fewer than three days has no usual level and flags nothing. A changed file layout tends
to show up here before it causes a rejection. Warnings are still logged as usual, and nothing
stored changes. The library's logger must let WARNING through (the default).

## Where the data lives

```text
~/lake-data/
  <dataset>/<source>/<key folder>/
    _key.json                       key discovery metadata
    data-<YYYY-MM>-<id>.parquet       monthly immutable partitions
  _revisions/<group>/<source>/<key>/
    _head.json                      pointers to the current, previous and oldest version
    <id>.json                       immutable group version metadata
    receipts/<id>/receipt.json       source provenance and payload hashes
    receipts/<id>/*.parquet          original adapter tables, while retained
    receipts/<id>/original.bin       optional adapter payload, while retained
  _snapshots/<id>.json               immutable pins; metadata only
  _daily_refresh/<number>.json       one record per daily refresh run
  _run_inputs/                      data kept for ready runs, same paths as above
  _locks/                           lock files
  _rejected/                        rejected-row diagnostics
```

Key folders escape every character except `A-Z`, `0-9` and `-`, so `NSE:M&M` is stored in
`NSE%3AM%26M`. You can delete the data folder at any time; it will be filled again on the next
request. Don't edit files inside it by hand. If you use the lake from Windows, keep the data
folder outside OneDrive. In Azure the same paths are blob names in the container, under
`DSC_DATALAKE_AZURE_PREFIX` if set; `_locks/` holds one small blob per lock.

## Adding your own dataset

You need a `Dataset` (what the data looks like and how to cache it) and a `Source` (where it
comes from). The [folder README](../README.md#adding-a-new-dataset-or-source) has a complete
example for mutual fund NAVs. The fields of `Dataset` that matter most:

| Field | What it's for |
| --- | --- |
| `name` | Lowercase letters, digits and `_`. Also the folder name. |
| `columns` | A pyarrow schema. Leave out `fetched_at`. |
| `key_columns` | What one stored item is about, e.g. `["symbol"]`. `[]` for a single item. |
| `unique_columns` | What makes a row unique. Must include the key columns (and the date column). |
| `cache_mode` | `CacheMode.DATE_RANGE` for data over time, `CacheMode.SNAPSHOT` for data without dates. |
| `date_column` | DATE_RANGE only. Must be `pa.date32()`. |
| `market_timezone`, `day_complete_at` | When a day counts as complete. Defaults: India, 18:30. |
| `session_segment`, `publication_lag` | Optional: a function from key to calendar segment (e.g. `"CM"`), and the delay after that session's close (default 3 hours). Can only delay completeness. |
| `revalidate_cached` | Default False: only fetch missing data. True opts into age revalidation on reads. |
| `settle_days` | How many days a source may still correct recent data (default 2). |
| `snapshot_max_age` | SNAPSHOT age limit when revalidate_cached=True (default 1 day). |
| `version` | Bump it when the meaning of stored data changes; old data is then fetched again. |
| `checks` | Extra data checks; see `dsc_datalake.checks`. |

The rules a source must follow are at the top of `src/dsc_datalake/sources/source.py`. The one
that matters most: **raise a `SourceError` when something goes wrong, and return an empty table
only when the source really has no data.** An empty table is stored as "nothing here", and the
lake won't ask for those days again.

## Known limits

- No dataset has a named owner or a verified permitted use; treat all data as personal research
  data until [that is resolved](catalogue.md#ownership-and-permitted-use). NSE's terms of use
  prohibit systematic or automated collection and simulation use; that applies to every NSE
  source here (calendar, security master, corporate actions, bhavcopy).
- Yahoo has little data for delisted Indian stocks, so backtests over it look better than reality.
- Official NSE equity bars include delisted securities for the sessions they traded, but only
  for identifiers you ask for: the library has no historical universe data yet (DSC-29). Equity
  classification reads ISIN digits, not a verified instrument master; bars before 22-Jun-2011
  have no ISIN; NSE's publication time is not recorded. Only a small sample is reconciled (see
  [What was checked](#what-was-checked)).
- Dated NSE equity observations support separate identity lookup. Historical rename/issuer/merger evidence and automatic joins to legacy Yahoo prices remain incomplete.
- The corporate-action ledger covers NSE equity symbols you ask for. Rights issues, demergers and
  mergers stay unresolved without reviewed terms; payment dates are unknown. See
  [What works and what doesn't](#what-works-and-what-doesnt).
- F&O contract terms: lot, tick and settlement only from 6-Feb-2024 (the archived contract
  masters), identity and prices only before 2024; final settlement and delivery schedules,
  weekly option cycles and unreviewed stock lot changes are not covered. See
  [What was checked](#what-was-checked-1).
- F&O daily prices are raw, daily and unadjusted; open interest in contracts needs a session
  lot (from 2024); option turnover is notional. Only a sample is reconciled (see
  [What was checked](#what-was-checked-2)).
- Futures rolls and continuous series are theoretical settlement rebalances (no fills, costs,
  margin or delivery). Continuous series and PnL cover index futures only (stock adjustments:
  DSC-43); session counts in 2015-2018 are conservative (DSC-42); open-interest rolls before
  2024 fall back to the expiry rule. See [the rolls section](#nse-futures-roll-maps-and-continuous-series).
- The exchange calendar covers NSE CM and FO only. Exceptions are reviewed for 2019-01-01 to 2026-12-16; other years leave weekends and special sessions unknown, so their late sessions fall back to the fixed 18:30 price cutoff.
- Data for small companies can be patchy. The warnings point it out but can't fix it.
- Azure storage signs in with a connection string, account key or SAS token only (no managed
  identity or `az login` yet), and has no local read cache, so every stored file read is a
  request. A lock whose lease can't be renewed for about 40 seconds (a long network outage) is
  reported with `LockLostError` after the work finishes, not stopped in the middle. Putting
  NSE files in shared cloud storage falls under the open
  [permitted-use decision](catalogue.md#ownership-and-permitted-use).
- v1 stores data only on this computer.

## Kalshi native minute candles

The default lake does not register Kalshi. The adapter can run from any machine with access to
the provider and a supported DataLake backend. The operator must confirm API and destination
storage rights before live use; the adapter does not validate credentials, locations or IPs.
See [the Kalshi design and authorization boundary](kalshi-design.md) first.

In a separately authorized Kalshi lake (or the isolated synthetic fixture lake),
`get_kalshi_candles(market, start, end)` returns raw native one-minute data for one binary market.
Use the exact native ticker or its `kalshi:market:` identity, not an event, series, NSE symbol, or
trade side. Start and end are inclusive UTC dates, at most seven days, ending no earlier than
the previous UTC day after 00:05 UTC. A candle ending at 00:00 belongs to its preceding day.

`get_kalshi_market_observations(market, start, end)` exposes observed market and route metadata
plus window status. Its date is the date queried, not when a result became known. A provider-empty
window is distinguishable from an unverified or failed window. Neither prices nor missing minutes
are filled; a quote-only candle may have null trade OHLC even when quotes are populated.
Offline, snapshot and `as_of` reads use local revision history, not a point-in-time claim about
provider availability. Every version this lake stored is kept.

### Plan or resume an explicitly approved capture

From the repository root, preview the market tickers and completed UTC days without opening
storage or the provider API:

```bash
uv run --project data-lake python data-lake/examples/kalshi_backfill.py \
  --market "$MARKET_TICKER" --start "$START_UTC" --end "$END_UTC"
```

After merge and separate approval to run, configure the authorized destination through the
normal DataLake environment/.env settings (with any existing backend optional dependencies).
Then run the same command with `--execute` to affirm the necessary permission and perform capture.
The command refuses an implicit fallback destination. Keep credentials in the normal backend
configuration; do not put them on the command line. A provider denial stops the run.

```bash
uv run --project data-lake python data-lake/examples/kalshi_backfill.py \
  --market "$MARKET_TICKER" --start "$START_UTC" --end "$END_UTC" --execute
```

Repeat `--market` for another explicit ticker (no discovery). Each plan is limited to 31 UTC days
and 70 market-days total, grouped into at most seven-day cache windows. The first failure stops
the run. Rerunning the same selection resumes from accepted windows without refreshing them.
The output separates days with returned candles from valid provider-empty days. A successful run
confirms accepted request windows, not full-minute coverage or reconciliation.

### Opt-in crypto market data

See [the crypto pilot](crypto.md) for identifiers, datasets, the capture command and offline reads.
