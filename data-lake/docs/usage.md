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

## Making a lake

```python
from dsc_datalake import DataLake, Settings

lake = DataLake()  # data in DSC_DATALAKE_ROOT, or ~/lake-data
lake = DataLake(root="/data/lake")  # data in a folder you choose
lake = DataLake(settings=Settings(max_parallel_fetches=8))
```

| Environment variable | Default | What it does |
| --- | --- | --- |
| `DSC_DATALAKE_ROOT` | `~/lake-data` | Folder where all data is stored |
| `DSC_DATALAKE_MAX_PARALLEL_FETCHES` | `4` | How many keys are fetched at the same time |
| `DSC_DATALAKE_LOCK_TIMEOUT_SECONDS` | `600` | How long to wait while another process fetches the same item |

A new lake already knows the two Indian stock datasets. Pass `add_built_in_datasets=False` if you
only want your own.

Several programs can share one data folder at the same time. If two of them ask for the same
missing data, only one fetches it and the other waits, then reads what was stored.

## Getting data

### `lake.get(dataset, keys, start, end, *, cache="normal", on_error="raise", **options)`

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
- `**options`: extra options for the dataset, such as `adjust="total_return"` for stock prices.
  Datasets that don't take options raise `TypeError` if you pass any.

**What comes back** is a pandas DataFrame with the dataset's columns plus `fetched_at` (when each
row was fetched, in UTC). Rows are sorted by the dataset's unique columns, e.g. symbol then date.
Days are pandas timestamps at midnight, without a time zone.

**Days that aren't over yet are never returned.** For Indian stocks a day counts as complete
after 18:30 India time. Before then, a request that ends today stops at yesterday. Asking only
for days in the future gives an empty table, not an error.

### `lake.get_stock_prices(symbols, start, end, *, adjust="none", cache="normal", on_error="raise")`

A shortcut for `lake.get("stock_daily_prices", ...)`.

```python
prices = lake.get_stock_prices(["RELIANCE", "TCS"], start="2020-01-01", end="2024-12-31")
tr = lake.get_stock_prices(["TCS"], start="2020-01-01", end="2024-12-31", adjust="total_return")
```

### `to_wide(frame, column, *, key_column="symbol", date_column="date")`

Turns the long table into one row per day and one column per key:

```python
from dsc_datalake import to_wide

closes = to_wide(prices, "close")
```

## Managing what's stored

```python
lake.refresh("stock_daily_prices", keys="INFY")  # fetch again every day stored for INFY
lake.delete("stock_daily_prices", keys="INFY")  # remove what's stored for INFY
lake.summary("stock_daily_prices")  # one row per stored key
lake.list_datasets()  # every dataset, its source and cache mode
```

- `refresh` always raises if a key fails. Keys with nothing stored are logged and left alone.
- `delete` also deletes the datasets fetched together with this one. Deleting a stock's prices
  deletes its corporate actions too.
- `summary` has the columns `key, stored_from, stored_to, rows, last_fetched_at, is_current`.
  `is_current` is False when the data was stored by an older dataset version or with different
  source settings; the next `get` will fetch it again.

## The Indian stock datasets

| Dataset | Columns |
| --- | --- |
| `stock_daily_prices` | `symbol, date, open, high, low, close, volume, fetched_at` |
| `stock_corporate_actions` | `symbol, date, dividend, split_ratio, fetched_at` |

**Symbols.** `NSE:RELIANCE` and `BSE:RELIANCE` are the standard form, and that's what comes back
in the `symbol` column. `RELIANCE` on its own means NSE. `reliance`, `RELIANCE.NS` and
`RELIANCE.BO` are accepted too. Symbols may contain capital letters, digits, `&` and `-` (for
example `M&M`, `BAJAJ-AUTO`). Anything else raises `ValueError` before any fetch.

**Prices** are Yahoo's: adjusted for splits and bonus issues, not for dividends.
`adjust="total_return"` also adjusts for dividends, as if every dividend were reinvested. The
adjusted prices are pinned to the last day in the result, so asking for a different window gives
different price levels but the same day-to-day returns. Never mix adjusted prices from two
different calls in one series.

**Corporate actions** have one row per day with a dividend or a split. On a split-only day
`dividend` is 0.0; on a dividend-only day `split_ratio` is 1.0. A 1:1 bonus issue is a split
ratio of 2.

**Prices and corporate actions are fetched, stored and deleted together**, because they come
from the same Yahoo call. Asking for one stores both.

**Stock splits and bonus issues.** After a split, Yahoo rewrites a stock's whole price history.
When a missing range or explicit refresh triggers a source call, the lake compares overlapping
history and can fetch everything stored for that stock again, logging a
`history_rewritten` warning. You don't need to do anything, but a later call can be slower than
expected.

**Terms of use.** Yahoo Finance allows personal use only. Use it for building and research, and
switch to a licensed source before trading real money.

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
Offline reads use current cache contents; they are not pinned historical snapshot/as-of reads.

## Errors

All of these can be imported from `dsc_datalake`.

| Error | When |
| --- | --- |
| `FetchFailedError` | With `on_error="raise"`, some keys couldn't be fetched. `error.failures` maps each key to its error. |
| `CacheMissError` | With `cache="offline"`, something asked for isn't stored. |
| `SourceError` | The base class of source failures, found inside `FetchFailedError.failures`. |
| `TemporarySourceError` | A rate limit or network problem. Trying again later may work. Yahoo calls are already retried a few times before this is raised. |
| `UnknownKeyError` | The source doesn't know the key, e.g. a mistyped symbol. |
| `DataCheckError` | The fetched data failed a check, so it wasn't stored. The bad rows are saved under `_rejected/` in the data folder. |
| `ValueError` / `KeyError` / `TypeError` | The call itself is wrong: an unknown dataset, a bad symbol, missing dates, an unknown option. |

A failed fetch writes no data for that key. In a multi-key call, successful keys are still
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
| INFO | `cache_miss`, `cache_refresh`, `cache_saved`, `cache_deleted`, `cache_outdated` |
| WARNING | `fetch_failed`, `history_rewritten`, `cache_out_of_step`, `data_warning`, `skipped` |
| ERROR | `data_rejected` |

Each record also carries the fields `event`, `dataset`, `key` and `source` (plus `rows`,
`seconds` or `missing` for some events), for anyone who wants to send logs on as JSON.

`data_warning` means the data was kept but looks odd: zero volume, an open or close outside the
day's high-low range, or a close that moved more than 40% in a day. It's worth a look for small
companies, where Yahoo's data can be patchy.

## Where the data lives

```text
~/lake-data/
  <dataset>/<source>/<key folder>/
    _cache_entry.json     what's stored
    data-<id>.parquet     the rows
  _locks/                 lock files used while fetching
  _rejected/              rows that failed the data checks
```

Key folders escape every character except `A-Z`, `0-9` and `-`, so `NSE:M&M` is stored in
`NSE%3AM%26M`. You can delete the data folder at any time; it will be filled again on the next
request. Don't edit files inside it by hand. If you use the lake from Windows, keep the data
folder outside OneDrive.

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

- Yahoo has little data for delisted Indian stocks, so backtests over it look better than reality.
- Name changes and mergers aren't tracked; a renamed stock is a new symbol.
- Data for small companies can be patchy. The warnings point it out but can't fix it.
- v1 stores data only on this computer.
