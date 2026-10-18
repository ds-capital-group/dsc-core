# How `dsc_datalake` is built, and why

This is for people and agents who change the library. It explains the design and, above all,
the decisions behind it: the things you would otherwise have to rediscover by reading every file
or by breaking something. For how to *use* the library, see [`usage.md`](usage.md).

Keep this document true. If you change something described here, change the description in the
same piece of work. If you make a decision that a future reader couldn't work out from the code,
add it to [Decisions](#decisions).

## The pieces

```mermaid
flowchart TD
    DataLake["DataLake (data_lake.py): the public front door"] --> Cache["Cache (cache.py): read-through logic"]
    DataLake --> Registry["Datasets and their sources"]
    Cache --> Entry["CacheEntry (cache_entry.py): what's stored"]
    Cache --> Ranges["date_ranges.py: gaps and joins"]
    Cache --> Checks["checks.py: types and data checks"]
    Cache --> Storage["Storage interface (storage/storage.py)"]
    Cache --> Source["Source interface (sources/source.py)"]
    Storage --> Local["LocalStorage"]
    Source --> Yahoo["YahooFinanceSource"]
    Registry --> Stocks["datasets/indian_stocks.py"]
    Stocks --> Dividends["datasets/dividend_adjustment.py"]
```

| File | Its job |
| --- | --- |
| `data_lake.py` | `DataLake`: holds the dataset registry, turns user input into standard keys, builds the "fetched together" group, and runs a dataset's `after_read` step. No caching logic. |
| `cache.py` | `Cache`: everything about deciding what to fetch, fetching it, checking it and saving it. The heart of the library. |
| `dataset.py` | `Dataset`: a declarative description of one kind of data. Validates itself in `__post_init__`. |
| `registry.py`, `catalogue.json` | Onboarding metadata and structural acceptance gate; separate from runtime cache coverage. |
| `cache_entry.py` | `CacheEntry` and `StoredRange`: the JSON record of what's stored, and the provisional/final day logic. |
| `date_ranges.py` | `DateRange` (both ends included) and the set operations on lists of them. |
| `checks.py` | Column type enforcement, plus error and warning checks. |
| `storage/` | The `Storage` interface, `LocalStorage`, and key-to-folder-name escaping. |
| `sources/` | The `Source` interface, the error types, retries, and `YahooFinanceSource`. |
| `datasets/` | The built-in Indian stock datasets and the dividend adjustment. |

Rule of thumb: `Cache` knows nothing about stocks or Yahoo, and `DataLake` knows nothing about
how caching works. Anything specific to one kind of data goes into its `Dataset` definition
(fields, `checks`, `clean_key`, `after_read`) or its `Source`.

## What happens on `get`

For each key, in a thread pool of `max_parallel_fetches` workers (`Cache._for_each_key`):

1. **Clip to complete days.** `wanted.end` is cut to `dataset.last_complete_day(now)`. A day is
   complete after `day_complete_at` in `market_timezone`. This is what stops a half-finished day
   from ever being stored as if it were final.
2. **Look without a lock.** Load the cache entries of every dataset in the group and work out the
   needed days: days not stored, plus (only with `revalidate_cached=True`) provisional days due a re-check
   (`_needed_days`). If nothing is needed, it's a `cache_hit`.
3. **Lock and look again.** Take the lock for this source and key, reload, and recompute what's
   needed. Another process may have filled it while we waited. This double check is what makes
   two simultaneous requests cause one fetch.
4. **Plan the fetch.** For `keep_one_continuous_range` datasets, one range that covers every
   needed day, fills any gap up to the stored days, and reaches `history_check_rows` final rows
   into the stored days on each side (`_plan_continuous_fetch`). Otherwise, one fetch per gap.
5. **Fetch and check.** `source.fetch`, then `fix_column_types`, drop any rows outside the asked
   days, then `find_problems`. Any error raises before anything is written.
6. **History check.** Compare the re-fetched overlap rows with the stored ones. If they differ,
   fetch and replace everything for that key (see [Rewritten history](#rewritten-history)).
7. **Save.** Merge kept rows with new rows, write a new data file, then the entry.
8. **Read** what's stored and return the rows for `wanted`. Then `DataLake` runs `after_read`.

Only `SourceError`, `DataCheckError` and `CacheMissError` are treated as "this key failed" and
collected per key. Any other exception is a bug and propagates straight out. Keep it that way:
catching broadly would turn bugs into silently skipped keys.

## The cache entry is the single source of truth

Each stored item (one dataset, one source, one key) is a folder:

```text
<dataset>/<source>/<key folder>/_cache_entry.json
<dataset>/<source>/<key folder>/data-<uuid>.parquet
```

The entry lists the data files that hold the rows, which days are stored and when each stretch
was fetched, the `dataset_version` and the `source_settings`. **A data file the entry doesn't list
does not exist** as far as the lake is concerned.

That gives a simple, crash-safe save (`Cache._write_item`):

1. Write all rows for the item to a **new** file `data-<uuid>.parquet`.
2. Replace `_cache_entry.json` in one atomic step. This is the commit point.
3. Delete files the entry doesn't list. If deleting fails (a reader on Windows has it open),
   leave it; the next save cleans it up.

A crash before step 2 leaves the old entry pointing at the old file, so readers see old data.
`LocalStorage._write_safely` makes each file write atomic with a temporary file, `fsync` and
`os.replace`.

Readers can race with a writer that deletes the old file between reading the entry and reading
the file. `_load_item` handles that by re-reading the entry, up to three times.

Each save rewrites the whole item into one file. That is simple and fine for daily data (a few
thousand rows per stock). It would not be fine for intraday data; a dataset like that would need
files per period, and the entry already allows several `files`.

**Invalidation.** An entry whose `dataset_version` or `source_settings` don't match the current
ones is treated as not stored (`cache_outdated`) and gets replaced on the next fetch. That's how
you change the meaning of stored data safely: bump `Dataset.version`, or put the setting in
`Source.settings()`. `ENTRY_FORMAT_VERSION` is the version of the JSON layout itself; an unknown
one raises rather than guessing.

## Days: stored, provisional and final

`stored_ranges` is a list of `StoredRange(start, end, fetched_at)`. A day is **final** if it was
fetched at least `settle_days` days after it happened (in market time). Otherwise it is
**provisional**, because sources often correct the last day or two.

Only when `revalidate_cached=True`, a provisional day is due for a re-check (`CacheEntry.stale_days`) once a newer day has completed
since it was fetched. So data fetched this evening is not fetched again this evening, but is
fetched once more tomorrow evening, and after `settle_days` it's final.

`add_stored_range` replaces any older record of the same days, and joins neighbouring ranges
only when **all** their days are final. Provisional ranges are kept separate because their exact
`fetched_at` decides when they're re-checked. Joining final ranges keeps entries small.

`cache="offline"` returns provisional days even when they're due a re-check; offline means
"never fetch", not "only final data".

## Datasets fetched together

`stock_daily_prices` and `stock_corporate_actions` both come from one Yahoo call, so they list
each other in `fetched_with`. `DataLake._group` builds the group (the asked dataset first), and
the cache treats it as one unit:

- One `source.fetch` fills every dataset in the group (`FetchRequest.datasets`).
- They are always saved for the same days, so their entries always hold the same days.
- The lock is per **source and key**, not per dataset, so the group shares one lock.
- If their stored days differ anyway (the program stopped between two saves),
  `_load_group` logs `cache_out_of_step` and treats the whole key as empty, so it's fetched afresh.
- When everything is replaced, every entry in the group is deleted **before** anything is written
  (`_save` with `items=None`). A crash part-way then looks like "nothing stored", never like new
  prices next to old corporate actions.
- Group members must share a source, `key_columns` and `keep_one_continuous_range`; `_group`
  checks this on every call.

The **guide dataset** (`_guide_dataset`) is the member with `history_check_columns`, so it's the
one whose stored rows plan the fetch and get compared. For stocks that's prices: corporate
actions are sparse, so they can't show that history changed.

## Rewritten history

Yahoo's prices are adjusted for splits and bonus issues, and after a split Yahoo rewrites a
stock's **entire** history. If we then stored only the new days, old and new prices would sit
side by side on different bases, and every return across the join would be wrong. This is the
main reason for `keep_one_continuous_range` and `history_check_columns`:

- The stored days for each key always form one unbroken stretch. A request far before or after
  what's stored fetches the gap too. That costs a bit more on the first wide request, but means
  there's always an overlap to compare.
- Every fetch re-fetches up to `history_check_rows` (5) **final** rows next to the new days and
  compares `history_check_columns` (`close`) within `history_check_tolerance` (0.1%).
- If anything differs, or stored days have vanished from the source, the lake logs
  `history_rewritten` and fetches and replaces the whole span for that key.
- If that full re-fetch comes back **empty**, it raises `SourceError` and keeps what's stored. A
  source that suddenly has nothing for days we had is far more likely broken than right.
- Only final rows are compared, because provisional ones are allowed to differ. If there are no
  final rows to compare, the lake can't prove history is unchanged, so it re-fetches everything.

## Freshness and time

- All "now" values come from the injected `clock` and are converted to UTC (`Cache._now`). Day
  boundaries are worked out in `dataset.market_timezone`. Never call `datetime.now()` inside the
  library; tests depend on the fake clock.
- Weekends and holidays aren't special. If the source has no rows for a day, an empty answer is
  stored as "nothing here". There's deliberately no trading calendar: it would be one more thing
  to keep correct, and the occasional weekend session (Muhurat trading, budget days) just works.

## Types and dates

- `fix_column_types` converts what a source returns into the dataset's exact pyarrow schema with
  `safe=True`, and rejects missing or extra columns. This stops pandas' type guessing (for
  example, an all-null column becoming `object`, or ints becoming floats) from changing what's
  stored.
- Dates are stored as Parquet `date32` and returned as **naive midnight pandas timestamps**.
  Date values that carry a time zone or a time of day are refused, not silently truncated,
  because truncating a UTC timestamp for an India date moves it back a day.
- `fetched_at` is added by the cache, in UTC, on every row. Sources must not return it.

## Data checks

`find_problems` runs the checks every dataset gets (no nulls in unique columns, no duplicates,
every row belongs to the requested key) plus the dataset's own `checks`.

- An **error** rejects the whole fetch, nothing is stored, and the bad rows go to
  `_rejected/<item folder>/<timestamp>-<id>.parquet` for inspection.
- A **warning** is logged as `data_warning` and the data is kept.

The line is drawn at "could this be real?". A zero-volume day or a 40% move can be real, so they
warn. A negative price or a high below the low can't, so they reject.

## Sources and errors

The contract in `sources/source.py` is the most important rule in the library: **an empty table
means "the source answered and has no data", and is stored. Any failure must raise
`SourceError`.** If a source ever returned an empty table for a failure, the lake would cache the
failure as truth and never ask again.

- `TemporarySourceError` is for things that may pass: rate limits, network errors.
  `retry_with_backoff` retries only these, with doubling waits and jitter.
- `UnknownKeyError` is for keys the source has never heard of.
- `Source.settings()` returns anything that changes the values a source returns; it's stored in
  the entry so changing it invalidates old data.

### Yahoo Finance specifics

These are all in `sources/yahoo_finance.py` and each one fixes a real problem:

- `yf.config.debug.hide_exceptions = False`. By default yfinance logs errors and returns an empty
  table, which breaks the contract above.
- `auto_adjust=False`, and `Adj Close` is dropped. yfinance's default prices are adjusted for
  dividends, and those change every time a dividend is paid, which would make the history check
  fire on every dividend. `Close` (split-adjusted only) is stable between splits.
- `end + 1 day`, because Yahoo leaves out the end day.
- The trading day is taken in **India time** before dropping the time zone (`trading_days`).
  Converting to UTC first turns midnight on the 2nd into 18:30 on the 1st.
- yfinance keeps answers in an in-process memory cache. It's cleared before every call
  (`_forget_yfinance_memory_cache`), otherwise a long-running program would never see a rewritten
  history. This uses a yfinance internal and quietly does nothing if that changes.
- `YFPricesMissingError` becomes an empty table (Yahoo answered, no rows: e.g. before listing);
  `YFTzMissingError` becomes `UnknownKeyError`; rate limits, `YFDataException` and `OSError`
  become `TemporarySourceError`; anything else becomes `SourceError`.
- `_wait_for_turn` keeps at least `seconds_between_calls` between calls across all threads, on
  top of `max_parallel_fetches`.
- `repair` is off by default because it changes the data. It's in `settings()`.
- Rows with no close only carry an action, so they go to corporate actions only.
- Yahoo's split value 0 means "no split"; it's stored as `split_ratio` 1.0.

## Dividend adjustment is done when reading

`adjust="total_return"` is an `after_read` step, not stored data. Total-return prices are pinned
to the last day, so every new dividend changes every earlier adjusted price. Storing them would
mean rewriting history on every dividend. Instead, stored prices stay split-adjusted only and the
adjustment is computed on each read from stored corporate actions.

The formula: for a dividend D with ex-date t, every price before t is multiplied by
`1 - D / close on the trading day before t`. A dividend on the first day of the window, after the
last day, or bigger than the previous close moves nothing (the last one is logged).

When the price call used `cache="refresh"`, the corporate actions it needs were just fetched with
the prices, so `adjust_prices_after_read` reads them with `cache="normal"` instead of fetching
them twice.

## Storage

The cache only talks to the `Storage` interface. Paths are relative and use `/`. Adding S3 means
writing one class with the same methods; nothing else should change. Things a new backend must
keep true:

- `write_table` and `write_json` must never let a reader see a half-written file, and
  `write_json` must replace in one step (the commit point above).
- `read_json` returns `None` for a missing file; `delete_*` never fail on missing things.
- `lock(name)` must work across every process that shares the storage. `LocalStorage` uses
  `filelock` files under `_locks/`, which also works across threads in one process.

`LocalStorage._full_path` refuses paths that escape the root. `_replace_file` retries
`os.replace` a few times because Windows refuses it for a moment while a virus scanner has the
file open.

### Folder names

`folder_names.py` escapes everything except `A-Z`, `0-9` and `-` as `%XX`. Lowercase letters are
escaped too, so keys that differ only in case get different folders on case-insensitive file
systems (Windows, macOS). Windows reserved names (`CON`, `NUL`, ...) get their first letter
escaped. Multi-part keys are joined with `_`, which is always escaped inside a part, so it can't
be ambiguous. Datasets without keys use the folder `all`, which can't clash with an escaped key.

Dataset and source names must match `^[a-z][a-z0-9_]*$` because they're used as folder names
directly.

## Logging

Use the module helper `_log(level, event, dataset, key, source, message, **details)` in
`cache.py` rather than calling `logger` directly. It puts the event name first in the message and
attaches `event`, `dataset`, `key`, `source` and any details as record fields, so logs can be
shipped as JSON later. If you add an event, add it to the lists in [`usage.md`](usage.md#logs)
and the folder README.

## Tests

- `uv run pytest` runs the unit tests. They never touch the network. `uv run pytest -m live`
  runs only the live tests in `test_yahoo_live.py` against real Yahoo.
- `tests/conftest.py` has `FakeClock` (defaults to Friday 10 January 2025, 20:00 India time) and
  `make_lake`, which builds a lake in a temporary folder **without** the built-in datasets.
- `tests/fake_source.py` has small datasets (`daily_values`, `continuous_values`, the
  `paired_values`/`paired_events` group, the `fruit_prices` snapshot) and `FakeSource`, which
  records every request in `calls` so tests can assert exactly what was fetched. Its attributes
  (`multiplier`, `failures`, `unknown_keys`, `first_day`, ...) make it misbehave on demand.
- `test_safety.py` holds one test per safety rule in the README. A new safety rule needs a test
  there.
- Lint and format: `uv run ruff check . && uv run ruff format --check .` (line length 100).

## Decisions

Short records of choices that aren't obvious from the code. Newest last. Add to this list when
you make a choice a future reader might otherwise undo.

1. **Read-through cache, one item per key.** Each key is stored, locked and fetched on its own, so
   one failing symbol never blocks the others and parallel fetches are simple.
2. **The cache entry is the commit point.** Data files are immutable and uniquely named; only the
   entry is replaced. This gives crash safety without a database.
3. **No trading calendar.** Empty answers are stored as real "no data". See
   [Freshness and time](#freshness-and-time).
4. **Settle days instead of trusting the latest day (default replaced by decision 11).** Sources correct recent days, so they're
   provisional and re-checked once.
5. **Split-adjusted prices are stored; dividend adjustment is computed on read.** See
   [Dividend adjustment](#dividend-adjustment-is-done-when-reading).
6. **One continuous stretch per stock, with overlap checks.** Protects against Yahoo rewriting
   history after a split. See [Rewritten history](#rewritten-history).
7. **Prices and corporate actions are one group.** They come from one call and must never be out
   of step.
8. **Failures are never cached.** Enforced by the source contract and by making yfinance raise.
9. **An empty full re-fetch keeps stored data.** When history looks rewritten but the source then
   returns nothing, the lake raises instead of replacing stored history with nothing.
10. **Yahoo Finance for v1, knowingly.** It's personal-use only and has survivorship bias. It's
    behind the `Source` interface so it can be swapped for a licensed source or NSE bhavcopy files.

11. **Just-in-time by default.** `Dataset.revalidate_cached=False` prevents `_needed_days` from
    including stale ranges and prevents snapshot age expiry. Only a missing request, explicit
    refresh or incompatible version/settings causes ingestion. The opt-in flag keeps prior
    revalidation behavior available on reads. Daily completeness clipping and Yahoo continuity/
    history comparisons still protect stored price semantics. No scheduler is part of ingestion.
12. **Onboarding metadata is separate from executable datasets.** `load_registry` loads packaged
    JSON via importlib resources, checks format/uniqueness and validates `RegistryEntry` gates.
    Proposed entries cannot trigger ingestion. Nulls expose unknowns; Ready requires resolved
    metadata plus references for owner, rights, coverage, reconciliation, quality, snapshot
    reproduction and as-of queries. This is a structural gate, with evidence reviewed separately.
    Runtime cache coverage and successful empty responses are not acceptance evidence. The
    registry never claims snapshots exist merely because Parquet files have unique names.

## Planned next

S3 storage behind `Storage`; an API layer; more datasets (mutual fund NAVs and scheme list,
broker transactions, NSE bhavcopy); immutable receipts/manifests and snapshot/as-of reads;
an MCP server for agents. Fetching remains on demand. When one of
these lands, move it from here into the sections above.
