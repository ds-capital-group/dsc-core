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
    Storage --> Azure["AzureBlobStorage (optional)"]
    Source --> Yahoo["YahooFinanceSource"]
    Registry --> Stocks["datasets/indian_stocks.py"]
    Stocks --> Dividends["datasets/dividend_adjustment.py"]
    DataLake --> Ledger["datasets/corporate_actions.py: ledger on read"]
    Ledger --> Factors["datasets/adjustment_factors.py: factors, basis checks"]
    Factors --> Bhavcopy["nse_cm_bhavcopy: raw reference closes"]
    DataLake --> EquityBars["datasets/nse_equity_prices.py: official daily bars on read"]
    EquityBars --> Bhavcopy
    DataLake --> FoSpecs["datasets/fo_contract_specs.py: F&O terms on read"]
    FoSpecs --> FoFiles["nse_fo_contract_master, nse_fo_session_contracts"]
    FoSpecs --> FoEvidence["sources/nse_fo_evidence.py: reviewed circulars"]
    DataLake --> FoPrices["datasets/nse_fo_prices.py: F&O daily bars on read"]
    FoPrices --> FoFiles
    DataLake --> FoRolls["datasets/fo_rolls.py: roll maps, continuous series, PnL on read"]
    FoRolls --> FoPrices
    FoRolls --> FoSpecs
```

| File | Its job |
| --- | --- |
| `data_lake.py` | `DataLake`: holds the dataset registry, turns user input into standard keys, builds the "fetched together" group, and runs a dataset's `after_read` step. No caching logic. |
| `cache.py` | `Cache`: everything about deciding what to fetch, fetching it, checking it and saving it. The heart of the library. |
| `dataset.py` | `Dataset`: a declarative description of one kind of data. Validates itself in `__post_init__`. |
| `registry.py`, `catalogue.json` | Onboarding metadata and structural acceptance gate, separate from runtime cache coverage; `unresolved_governance` feeds the `governance_unverified` warning. |
| `revisions.py` | Group manifests, raw response receipts, hash verification, monthly partition staging and kept history; `IncompatibleVersionError` for a retained revision stored under another dataset version. |
| `point_in_time.py` | `DataLake.at(moment)`: the read-only view of the lake at a past moment, and which reads it allows. |
| `daily_job.py` | What a scheduler runs: `refresh` (retries quietly until 07:30, alerts once per line) and `watch` (from another machine, read-only). See `docs/operations.md`. |
| `validation.py` | Checks of stored sessions against each other; `scripts/validate_lake.py` runs them over the lake. |
| `daily_refresh.py` | The production refresh: fills missing sessions, checks them, keeps a ready run's inputs, records runs, and gates forecasts. Schedules nothing. |
| `cache_entry.py` | `CacheEntry` and `StoredRange`: the JSON record of what's stored, and the provisional/final day logic. |
| `date_ranges.py` | `DateRange` (both ends included) and the set operations on lists of them. |
| `checks.py` | Column type enforcement, plus error and warning checks. |
| `storage/` | The `Storage` interface, `LocalStorage`, `AzureBlobStorage` (`azure_blob_storage.py`, optional extra), `copy_storage` (`copy.py`), `mirror_storage` and `verify_lake` (`mirror.py`; a backup keeps history the lake pruned, and `verify_lake(copy, against=lake)` also proves nothing is missing) and key-to-folder-name escaping. |
| `settings.py` | `Settings`, `AzureSettings`, `StorageConfigError` and reading `.env` plus the environment. |
| `sources/` | The `Source` interface, the error types, retries, and `YahooFinanceSource`. |
| `datasets/` | The built-in Indian stock datasets and the dividend adjustment. |
| `datasets/security_master.py` | Dated equity identity schema, ISIN/UUID checks and explicit interval resolver. |
| `sources/nse_security_master.py` | Current NSE list observations plus original unresolved change-file evidence. |
| `datasets/exchange_calendar.py` | Session schema and checks, `as_known_at`, `adjust_expiry`, `next_session` and the pure `daily_completeness` classifier. |
| `sources/nse_exchange_calendar.py` | NSE trading/clearing holiday masters per year, combined row by row with reviewed evidence. |
| `sources/nse_calendar_evidence.py` | Hand-reviewed, hash-pinned NSE circulars: hours rules, special/Muhurat sessions, late holidays, annual lists, expiry notices, pre-window notices and the review window. |
| `datasets/corporate_actions.py` | Observation/notice schemas, the NSE subject parser, notice date matching, `ReviewedTerms` and `build_ledger` (actions, entitlements, revisions, availability). |
| `datasets/adjustment_factors.py` | Conventions, `reference_prices`, `event_factors`, basis-checked `adjust_prices`, `holding_entitlements` and `compare_provider_actions`. |
| `datasets/nse_bhavcopy.py` | The per-session raw reference-price dataset and its file checks. |
| `datasets/nse_equity_prices.py` | Pure logic for official NSE daily bars: identifier/series rules, ISIN classification, matching one session file, bar building and flags, identity checks, the coverage report and `raw_prices_for_adjustment`. Stores nothing. |
| `sources/nse_corporate_actions.py` | NSE action list plus announcements for one symbol, observed today only; empty answers need a current listing. |
| `sources/nse_bhavcopy.py` | Legacy and UDiFF bhavcopy files; a 404 counts only on a closed session. |
| `sources/nse_http.py` | Shared identified, spaced, retried GET for the new NSE sources (no cookies, no redirects). |
| `datasets/nse_fo_contracts.py` | The two stored F&O datasets, their checks (`check_session_prices` for the session file's raw prices), `expiry_session`, and the contract identity model (`contract_key`, `contract_id`, `strike_paise`, `index_underlying_id`). |
| `sources/nse_fo_contracts.py` | Contract-master and F&O bhavcopy URLs, parsers (identity plus raw prices) and sources; a 404 counts only on a closed FO day. |
| `datasets/nse_fo_prices.py` | Pure logic for daily F&O bars: `FO_UNITS`, `FO_BAR_SCHEMA`, `build_fo_bars` (untraded rows, zero markers, settlement rules, unit normalisation), `SPEC_JOIN_COLUMNS` and `FoPriceCoverage`/`build_fo_price_coverage`. Stores nothing. |
| `datasets/nse_price_quality.py` | Shared read-time checks for NSE equity and F&O backtest OHLC, with diagnostics and strict refusal. |
| `sources/nse_fo_evidence.py` | Hand-reviewed, hash-pinned F&O circulars: index symbols, value per point, lot revisions, the RELIANCE bonus adjustment, expiry re-datings (one deferred) and monthly-futures weekday rules. |
| `datasets/fo_contract_specs.py` | Pure logic: merge a session's files, build specs with statuses, aliases, amendments, and the `fo_notional`/`fo_tick_value`/`fo_premium_value`/`requires_delivery` calculations. Stores nothing. |
| `datasets/fo_rolls.py` | Pure logic for futures rolls: `RollInputs`, the roll state machine (`build_roll_map`), PnL and the forward-anchored series (`build_continuous_futures`), `ROLL_MAP_SCHEMA`, `CONTINUOUS_SCHEMA`, `ROLL_VERSION`. Stores nothing. |

Rule of thumb: `Cache` knows nothing about stocks or Yahoo, and `DataLake` knows nothing about
how caching works. Anything specific to one kind of data goes into its `Dataset` definition
(fields, `checks`, `clean_key`, `after_read`) or its `Source`.

## What happens on `get`

For each key, in a thread pool of `max_parallel_fetches` workers (`Cache._for_each_key`):

1. **Clip to complete days.** `wanted.end` is cut to `Cache._last_complete_day`. A day is
   complete after `day_complete_at` in `market_timezone`. If the dataset has `session_segment`
   and the lake supplied `session_close`, an open session's close plus `publication_lag` can
   push that day back by one (log `cutoff_delayed`). This is what stops a half-finished day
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
7. **Save.** Merge kept rows with new rows. Date-range datasets with `append_observations`
   keep earlier rows in the fetched range. Stage changed monthly files, publish one group
   manifest through the atomic head pointer. Nothing older is deleted.
8. **Read** what's stored and return the rows for `wanted`. Then `DataLake` runs `after_read`.

Only `SourceError`, `DataCheckError` and `CacheMissError` are treated as "this key failed" and
collected per key. Any other exception is a bug and propagates straight out. Keep it that way:
catching broadly would turn bugs into silently skipped keys.

## Group manifests are the commit point

`RevisionStore` stages immutable monthly files and `CacheEntry` metadata for every member of
the source/key/fetched-together group. One JSON document lists every member's files, coverage,
dataset version, source settings, partition periods and SHA-256 file hashes. It also references
the ingestion receipt. A new manifest is written before replacing a single `_head.json` with
the current, previous and oldest kept revision IDs. Only that pointer publishes the group. An orphan manifest
from interrupted staging is not part of history and cannot be selected by `as_of`.

Current readers resolve one manifest for the whole group. No data files are overwritten. A
reader racing `prune` can lose a version; unlocked live reads retry when the
head changes. Historical/related reads take no lock either, so they work with a read-only
credential. `RevisionStore.read_retained` resolves the revision again if one of its files
disappears: a pruned revision then raises `HistoryUnavailableError`, while a file missing from
a revision that is still retained raises `DataIntegrityError`. They never silently substitute the latest revision.
Hash mismatches raise `DataIntegrityError`. Snapshot capture locks all keys in sorted folder-name
order, then writes one immutable pin referencing their group revisions. It does not copy data.

`CacheEntry` still describes each item but its JSON now lives inside the group manifest.
`_key.json` only makes empty items discoverable by summary; it does not publish data. Existing
`_cache_entry.json` files are a legacy fallback only while no group head exists. A pin or next
write adopts consistent legacy entries at the current time, hashes their files and then uses
the shared manifest. Adoption does not invent earlier historical versions or receipts. A legacy
pair with mismatched coverage is fetched together, preserving the prior recovery behavior.

Entries with a different dataset version or source settings are misses for current reads.
Historical reads deliberately ignore today's source settings but reject incompatible dataset
versions. `Dataset.version` covers schema, keys and after-read transformation semantics; callers
must bump it for incompatible changes. Cache entry JSON retains format version 1 with optional
partition/hash fields so legacy metadata remains readable. The new manifest/pin format is version 1. Restart all old clients during upgrade: old
writers do not understand the manifest layout and can delete files the new versions retain.

## Retention and partitioning

**Every group revision is kept.** Every successful fill, refresh and tombstone is a commit, and
`lake.at()` needs all of them to show what was known at an earlier moment. `_head.json` names the
`oldest` revision whose data is kept; `RevisionStore.retained` walks the parents from `current` to
it. Unchanged monthly partitions are shared, so a commit costs only the months it changed.
Rejected-row diagnostics are separate and follow the existing diagnostic policy.

Only an explicit `DataLake.prune` gives versions up. It moves `oldest` to the previous revision
first and deletes after, so an interruption leaves unreferenced files and never a version that is
listed but incomplete. Manifests and receipts stay for audit. `RevisionStore.sweep` deletes files
that no kept revision names; it runs under the key's lock after a failed download and in `prune`.
Metadata from orphan manifests is used only for that, never for historical selection.

**Heads from before 0.5.0** have no `oldest`. Those lakes deleted everything but current and
previous, so the chain is read only that far. The first commit by 0.5.0 writes `oldest` and stops
the loss. An older library writing to the same lake would delete the history again, so upgrade
every writer before the first 0.5.0 write.

Stage only the months intersecting the changed range. Reuse references and hashes for other
months; remove affected partition references when a refresh returns no rows for that month.
Legacy whole-history files are rewritten into months on the first changed write. Standalone
snapshot datasets use one `snapshot` partition. Reads/merge validation still load the whole
item: this change reduces writes, not read-memory usage or intraday support.

Deletion publishes an empty group manifest (a tombstone), preserving the prior revision under
the same retention rule. It is a cache removal, not an immediate physical privacy erasure.

### The exception: inputs of production runs

A production run must stay reproducible even if someone prunes the lake.
`daily_refresh.py` therefore calls `RevisionStore.archive` for every revision a ready run's pin
names. It copies the data files, then the manifest, to `_run_inputs/` under their usual paths.
A read by `revision_id` looks there only when the revision has been pruned;
`as_of`, pruning and all other pins are unchanged. Files are immutable and named by a random ID,
so runs share copies, and the usual SHA-256 check applies. The archive is never pruned.

Runs take one storage lock (`_daily_refresh`) from the first fetch to the record, so numbers
can't clash. A record is written before alerts are sent: if alerting fails, forecasts still
block. `require_ready` blocks on anything it can't establish.

## Reads as of a past moment (`point_in_time.py`)

`DataLake.at(moment)` is a small allow-list of reads on a second `DataLake` whose storage is
`PointInTimeStorage`. Every version is reached through `_head.json`, so that is the one place where
time is applied: the view answers each head with the newest revision committed by the moment. No
caller, present or future, can reach a later version by forgetting a parameter. Its clock is the
moment too, so `known_at`, staleness and "today" follow.

When nothing had been stored by the moment, the oldest kept revision is used and labelled
`first_download`. If that revision has a parent, the original was deleted (by `prune`, or by a
library before 0.5.0) and the read raises: showing the later correction would be lookahead. A
revision adopted from pre-version storage (`legacy_adoption`) raises too, since earlier refreshes
may have overwritten it. The
calendar folder is exempt because each of its rows carries its publication time and
`as_known_at` hides later evidence.

Version selection hides what the lake learned later; it doesn't prove that a row was public. So
each method also applies a publication rule: sessions from the next India day unless already
stored, actions from the start of the ex-date or earlier proof, calendar rows by `known_at`.
**A read without such a rule isn't offered** and raises `NotPointInTimeError`; a test compares the
allow-list with `DataLake`'s public methods, so a new one is refused until someone decides.

Adjusted prices need no extra rule: the anchor is each stock's last bar in the answer, and only
events with an ex-date up to the anchor enter a factor.

Two inputs aren't versions of the stored item, so the inner lake limits them itself
(`_with_storage(horizon=...)`):

- **Renames.** The newest stored rename list may be a later download that names renames which
  hadn't happened yet. Renames effective after the moment's India date are not followed, so a
  stock's actions are read under the symbol NSE served them under then. If that list wasn't
  stored, the adjusted read fails rather than using the later symbol's list.
- **Reviewed evidence.** `EquityEvidence.known_by(moment)` keeps only facts whose documents were
  public by the moment, or that have no publication time at all. Known gaps and publication
  rules stay: they only say whether and when NSE published a file.

## Receipts and knowledge time

After a successful source call and before normalization/checks, archive its adapter tables,
optional original payload, request/key/range, source settings, parser version, received time,
verified publication time and completeness claim/evidence. SHA-256 hashes identify stored bytes.
URLs lose credentials, query and fragment before persistence. Sources must never put secrets
in settings or payload metadata. Yahoo additionally serializes its yfinance history DataFrame;
that is an adapter representation, not a claim to have retained the original HTTP wire response.

`complete=False` raises `SourceError` without publishing coverage. True preserves the legacy
successful-response contract, including no-data answers, while missing completeness evidence
stays null. A receipt is not acceptance evidence by itself. Rejected responses may have receipt
metadata; their uncommitted raw payloads are removed on failure cleanup or the next prune.

`as_of` selects the newest retained commit at or before an aware UTC-normalized timestamp.
Commit time is at least receipt time and any supplied verified provider publication time.
It increases strictly along the parent chain, even if an injected clock repeats or moves backward.
Provider publication time is never inferred from a session date or from `fetched_at`.
This is conservative local knowledge, not reconstructed provider history: a bar downloaded now
cannot appear in a query predating its ingestion. Missing/expired history fails without fetching.
Coverage is checked against the requested historical range, without today's completeness clipping.

`Cache` carries transient revision selections through its internal DataFrame attributes. The
public `DataLake.get` removes these attributes and hands a `ReadRequest.read_related` callback
to hooks. Dividend adjustment uses that callback to read the actions from the same revisions as
the price rows; it never reads today's actions for older prices. Custom hooks that read related
datasets should use the callback too. The input selections include successful empty responses.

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

`stock_daily_prices` and `stock_corporate_actions` declare the same full `fetched_with` group.
`DataLake._group` verifies symmetric membership, a shared source, key columns, cache mode and
continuity policy. One source call fills them; one manifest publishes them; one source/key lock
serializes writes. The guide dataset with history-check columns plans overlap comparisons.
Version retention and snapshot pins apply to the complete group, including sparse actions.
Atomicity is per group/key, not a global transaction over unrelated datasets or instruments.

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
- The cache itself still treats weekends and holidays like any other day. If the source has no
  rows for a day, an empty answer is stored as "nothing here", so weekend sessions (Muhurat
  trading, budget days) just work. Calendar evidence never skips days in the cache. It can only
  delay today's completeness through `session_close` (see decision 21). The NSE equity range
  query plans above the cache and does skip closed days (decision 37).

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
- A source that refuses a file before there are rows (a parser failure, or a cut-off
  download) raises a `SourceError` carrying the bytes in `payload`. `Cache._fetch` writes them
  to `_rejected/<item folder>/<sha256>.bin` with a `<sha256>.json` note (error, reason, URL,
  size, `received_at`) and logs `payload_rejected`. Without this the DSC-47 backfill left no
  trace of why six files failed, and two causes were misdiagnosed. The name is the content
  hash, so retrying the same bad file adds nothing. The payload is then set to None, because
  failed keys stay in `FetchFailedError.failures` and the F&O run's errors for the whole call,
  and thousands of whole files would sit in memory. A failure to save is logged as
  `rejected_save_failed` and the source's own error is raised, never the storage one.

The line is drawn at "could this be real?". A zero-volume day or a 40% move can be real, so they
warn. A negative price or a high below the low can't, so they reject.

### Checks of the stored lake and the sign-off (`validation.py`, `validated.md`)

The checks above see one file at a time. `validation.py` compares each stored session with the
one before it: previous close against the last close, open interest against yesterday's less
its change, the nearest future against the share, row counts against the usual range, and
contracts past expiry. `scripts/validate_lake.py` measures every stored session (not a sample)
into a JSONL file, in parallel processes, and `scripts/write_validated.py` turns that into
`../validated.md`, the list of data and dates signed off for production.

- A session **fails** when a measure is over its limit in `LIMITS` / `FO_LIMITS`. The limits are
  set from the full scan: real data on normal days sits well inside them, and a few distressed
  stocks (JETAIRWAYS, DHFL in 2019) set the futures-to-share limit.
- **Open interest is judged on its own** (`open_interest_breaks`). NSE's open interest doesn't
  carry over on a few days, across the whole market, while prices are right, so it's listed as
  an exception instead of failing the prices. A day after a missing file always shows it.
- `session_states` labels each calendar session passed, failed, missing or `known_gap` (an
  approved `source_file_gap` record). An empty file is right on a closed day. `signed_off_range`
  is the unbroken run ending at the newest session, so an old hole ends the range rather than
  being quietly skipped; days before it are listed as exceptions, as date ranges.
- The adjusted-price check reads every stock with an action list split-adjusted over the whole
  range and lists the ones with continuity breaks, unresolved factors or large unexplained moves.

## Sources and errors

The contract in `sources/source.py` is the most important rule in the library: **an empty table
means "the source answered and has no data", and is stored. Any failure must raise
`SourceError`.** If a source ever returned an empty table for a failure, the lake would cache the
failure as truth and never ask again.

- `TemporarySourceError` is for things that may pass: rate limits, network errors.
  `retry_with_backoff` retries only these, with doubling waits and jitter.
- `UnknownKeyError` is for keys the source has never heard of.
- `IncompleteDownloadError` (a `TemporarySourceError`, in `sources/nse_http.py`) is a 200
  response whose zip or gzip is cut off or fails a CRC. `NseHttp.get(check=...)` runs
  `complete_zip` / `complete_gzip` inside the retried call, so a bad copy is retried instead
  of reaching the parser, which would call it `invalid_file`: a status that reads as
  permanent and was never retried. That is what happened to the 4-Apr and 5-Apr-2024
  contract masters, which NSE served whole the next day. Bytes that don't start like a zip or
  gzip (an HTML page) pass the check and the parser refuses them as invalid, since another
  try won't change them. There is no `Content-Length` check: `http.client` already raises
  `IncompleteRead` on a short body. In-call retries come seconds apart and may hit the same
  stale CDN copy, so the lake reports `incomplete_download` (a failed status, kept apart from
  `fetch_failed` and `invalid_file`) and the next run tries again.
- `Source.settings()` returns anything that changes the values a source returns; it's stored in
  the entry so changing it invalidates old data. `Source.accepts_settings(stored)` decides
  whether an entry can be read; the default is exact equality. Override it only for a listed
  older form whose rows are known to equal today's, and use `accepts_older_rows` to refuse rows
  the older form could have got wrong.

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

### NSE security-master observations

`security_master` is an unkeyed DATE_RANGE dataset: one whole-market observation per requested
India date, not one download per ticker. `get_security_master` defaults to today's observation;
`resolve_security` uses explicit validity bounds and optional series/knowledge selection.
The source clock is the same injected clock as the cache. A midnight reference cutoff permits
today's observation; it must never be copied into price-bar completeness policies.

The adapter fetches the fixed official equity list, symbol changes and name changes. It checks
CSV structure, ISIN checksums, required fields, ID derivation and alias uniqueness. Raw bytes
are bundled with file URLs/hashes and row counts in a receipt. HTTP/network/parse failures
reject the entire fetch, with no successful empty identity coverage. Only temporary failures
retry; redirects and arbitrary response/error text are not forwarded into logs. No broker auth
or paid data entitlement is used.

Identity IDs are UUID5(ISIN), not UUID5(ticker). Listing IDs are UUID5(security ID, exchange).
Series is a trade-line attribute, not the issuer or security identity. ISIN changes remain
separate provisional securities until reviewed relationship evidence exists. Current public
list fields do not provide reliable issuer IDs; never hash company names to join share classes.
Symbol/name changes without ISINs are preserved as unresolved evidence, not automatically
traversed back to today's security. Every source row has observed-day half-open validity;
listing dates remain independent facts, and missing later observations do not prove delisting.

The source refuses requests for missing dates other than today before any network call. Already
cached older observations remain in date-range coverage, even if securities disappear from a
new date's list. A correction to a date replaces that date's rows under normal bounded revisions;
only current and one prior revision/payload are retained. Distinct historical observation dates
are dataset facts, not additional data versions. Pure resolver fixtures also support explicitly
verified intervals; this is not a claim that a historical source has been accepted. Unknown or
ambiguous identities raise rather than selecting today's/latest row. Legacy Yahoo price keys
are intentionally not migrated by this first DSC-27 slice.

### NSE ticker renames (`nse_symbol_changes`, `datasets/symbol_lineage.py`)

NSE serves a renamed stock's whole corporate-action history under its *current* symbol only,
and answers `[]` for the old one. The DSC-47 backfill's 25 corporate-action failures were
exactly the universe's 25 renamed stocks, and for five of them (ARE&M, ABREL, GUJENERGY, EMBDL,
CCAVENUE) the current symbol was never fetched, so their splits and demergers were missing.
Renames also chain (LTI -> LTIM -> LTM). What goes wrong without each guard:

- **Its own daily observation.** `symbolchange.csv` is also in every security-master receipt,
  but receipts keep two payload versions, so they can't say which list a pin followed. Adding
  the dataset to the security-master group would change its group folder and orphan the
  stored observations. So `NseSymbolChangeSource` downloads the small file again, today only.
- **A hop needs ISIN proof.** The list carries no ISINs and the rule above (no traversal
  without identifiers) still holds: `nse_symbol_lineage` follows a hop only when the CM
  bhavcopies within `SEARCH_DAYS` (30 days) either side of its effective date show the same
  ISIN for the old and new symbol, or an approved `security_lineage` fact joins them. The
  window is wide because a stock can be suspended or untraded for days around a rename, trade
  in BE, or have an effective date a day off. It reuses the equity run (`_nse_equity_run`), so
  the ISINs are those the files reported, as for `by="isin"`.
- **Listed tickers are never followed.** NSE reuses tickers, so a symbol in the latest
  security-master observation stays itself (`currently_listed`). `rename_chain` also requires
  each hop to take effect after the previous one, and two next symbols for one step raise
  `AmbiguousIdentityError` unless `on` (the date the ticker is used for) picks one.
- **Pins replay, never re-derive.** `get_equity_prices(adjust=...)` resolves each query's last
  published symbol to its ledger symbol before fetching factors, and records
  `attrs["symbol_lineage"]` (the hops and ISINs). `snapshot_adjusted_equity_prices` stores that,
  and a pinned read uses it without looking anything up, because re-verifying would read CM
  files outside the pin. `_equity_versions()` includes `LINEAGE_VERSION`.
- **Ordinary reads cost nothing.** A ticker in today's security master skips the rename list
  entirely; only unlisted tickers read it. The exception is a `get_equity_prices` symbol that
  doesn't reach both ends of its range: a warning then needs the list.
- **`follow_renames` keeps the requested symbol.** Factor rows join the caller's prices by
  `symbol`, so relabelling them to the current symbol would make the join guard in
  `get_adjusted_prices` raise, or rows silently get no factor. The ledger has the same shape
  (`symbol` requested, `ledger_symbol` current) so the two can't be joined the wrong way round.
  It refuses `snapshot_id`: a ledger pin doesn't record the rename list, so a pinned read would
  silently use today's.
- **The lookup fails safe.** `_ledger_symbol` runs for every adjusted query, including stocks
  that were never renamed but aren't listed today (merged away, like MINDTREE). A missing
  rename list offline (the Azure lake had none when 0.3.0 was written), a missing security
  master, an NSE outage or an ambiguous entry keeps the published symbol and logs
  `rename_lookup_unavailable`; raising would have broken reads that worked before. Nothing is
  lost: a renamed stock still fails with `UnknownKeyError`, and the `lineage_id` check still
  marks factors of another security.
- **One read per call, newest day only.** The listing and the rename list go in a per-call
  context, and an offline read loads only the newest stored observation day: the security
  master grows by about 2,600 rows a day, and a 500-stock call re-reading its history per
  query made 6 full reads for three symbols.
- **The `UnknownKeyError` hint reads stored data only.** An error path must never fetch.

### NSE exchange calendar

`exchange_calendar` is an unkeyed DATE_RANGE dataset: one row per segment (`CM`, `FO`) and India
date, shared by every instrument. `DataLake.get_exchange_calendar` widens a normal miss to whole
calendar years (capped at today) because NSE serves one file per year; partial requests through
`lake.get` still work but download the same files. `day_complete_at` is midnight so today's
published schedule can be read; it is not a session-finished signal, which is why rows carry
exact `close_utc`. Future dates are clipped away by the normal cache rule and never stored.

The source downloads `holiday-master?type=trading&year=Y` and `type=clearing` for each year and
archives both bodies in the receipt. Receipts strip URL queries, so the per-year URLs live in
the payload envelope and in `status_evidence_url`. Each row comes from `session_row`, which
applies evidence in this order: reviewed special session, pre-window notice, holiday-master
listing, weekend, annual-list conflict, regular weekday. What goes wrong without each guard:

- An empty trading document (any year before 2011) would cache a year of open weekdays. It
  raises `SourceError` instead; an empty clearing document only makes settlement unknown.
  An empty CM or FO trading list inside a nonempty document fails for the same reason.
  An empty clearing segment is omitted, so its weekday settlement status stays unknown;
  returning an empty dictionary for that segment would assert no settlement holidays.
  `NseExchangeCalendarSource.settings()["parser_version"] = 2` invalidates current coverage
  from the older parser, with one exception: `accepts_settings` also reads the same settings
  without `parser_version` (DSC-66). Parser 2 only added the two empty-list rules above, so rows
  from nonempty lists are identical. `accepts_older_rows` refuses the entry if any stored year
  and segment has no trading holiday, or no settlement holiday, because that is what an empty
  list looked like. A stored part of a year without a holiday is refused too, and fetched again.
  Bumping `parser_version` again ends the exception until it is reviewed. Historical reads still reproduce their selected calendar; they do
  not retroactively repair an older source response.
- The trading master listed the 02-Mar-2024 Saturday live session as a holiday, and omits some
  Muhurat weekdays entirely (01-Nov-2024 and seven earlier years). Session-like descriptions
  (`SESSION_WORDS`) become unknown unless a reviewed circular says otherwise, and listed
  Muhurat notices override the master.
- Weekends outside the review window were sometimes live (2012, 2014, 2015, 2020), so they are
  unknown rather than closed. Inside the window, weekends are closed by rule because every
  special-session circular was reviewed.
- A date listed in the annual circular but absent from today's master is `conflicting_evidence`
  unless explained; a silently cancelled holiday is not assumed open.
- Hours come only from `HOURS_RULES` effective dates. Today's market-timings page shows the
  15:40 F&O close introduced on 3-Aug-2026; projecting it, or 09:15-15:30, backwards would be
  wrong. Before 18-Oct-2010 there is no rule and hours are null.
- Circular times of day are unpublished, so `status_available_at`/`hours_available_at` use the
  start of the next India day. `available_at` is the later of the two for open rows with hours.
  Unverified publication stays null and `as_known_at` treats it as unknown.

The evidence module is part of `settings()` through `evidence_version` and the review window,
so editing it invalidates stored coverage instead of mixing old and new interpretations. Extend
the window only after re-running the circular-index audit described in the evidence sample.

`daily_completeness` joins the calendar with bars but never decides that an instrument was
suspended: an open session with no bar after `close_utc + publication_lag` is `missing`, and
a zero-volume bar is the price source's own `reported_no_trade` claim. A bar fetched before the
session closed is `fetched_before_close`; the session-aware cutoff prevents new ones for NSE
keys, but legacy caches can hold them.

**Session-aware cutoff.** `Cache` receives `DataLake._session_close`, which reads
`get_exchange_calendar(day, day)`. A normal price read may fetch the calendar on a miss; an
offline one never does. `FetchFailedError`/`CacheMissError` become a `calendar_unavailable`
warning and the fixed cutoff, because a missing calendar must never block a price fetch. Only
`open` rows with `close_utc` delay anything, and only past `day_complete_at`. Holidays,
unknown days and unreviewed hours keep today's behaviour. The callback runs before the price key
lock, so the nested calendar lock can't deadlock with it. `nse_equity_session` maps only `NSE:`
keys to `CM`.

**Expiry adjustment.** `adjust_expiry` takes a scheduled FO expiry and returns the session it
actually happens on. `EXPIRY_NOTICES` (circular-confirmed, per underlying or `"*"`) win. The
fallback rule is the previous *regular* session. Without the regular-only restriction it would
pick the 18-May-2024 drill Saturday, which NSE explicitly declined (NSE/FAOP/62001), or a
Muhurat day. Without circulars it would miss the one Saturday NSE did use (20-Jan-2024). Unknown
days raise `SessionUnknownError` instead of skipping, and `known_at` filters both calendar rows
and notices.

### NSE corporate actions

`corporate_action_observations`, `corporate_action_notices` and
`corporate_action_observation_log` are one fetched-together group keyed by NSE symbol, with `observation_date` as the date column (like the security master: one
observation per India day, `day_complete_at` midnight, the source refuses any day but today).
What goes wrong without each guard in `sources/nse_corporate_actions.py`:

- NSE returns `[]` for unknown, renamed-away and action-free symbols alike. Without the
  `listing` callback (`DataLake._current_nse_listing`, today's security master) a renamed symbol
  would be cached as "never had an action" and a backtest would silently skip its splits.
- The default query returns only recent rows; `from_date=01-01-1990` and a `to_date` a year
  ahead return the whole history and announced future ex-dates.
- `caBroadcastDate` is always null, and `isin`/`faceVal` are not event-time values (HDFCBANK's
  2023 records show its pre-2011 ISIN with today's face value). They are stored as reported.
  Observed factor matching checks the action's reported ISIN against the ex-date file.
  A mismatch leaves the factor unresolved.
- Records for another symbol reject the response, so a server-side mix-up can't enter a key.
- Announcements are fetched from 120 days before the earliest action date. Only action-related
  categories become rows; the whole response is archived in the receipt.
- The observation log includes the SHA-256 of the exact announcement response in
  `completeness_evidence`. Equal action bytes and notice counts can still hide a different
  announcement response, even when neither response becomes a notice row. The unique
  observation timestamp then rejects the conflicting fetched-together group before publishing.
- Keep `NseCorporateActionSource.settings()` and the two datasets' `version` stable. A change
  makes every stored observation day outdated, and those days can never be fetched again.
  Change parsing in `build_ledger` (bump `PARSER_VERSION`) instead.
- `nse-subject-3` reads what the DSC-47 backfill's 8,739 stored records showed. It changed
  exactly 12 of 3,369 distinct subjects:
  - "Fv Splt Frm Rs 10 To Re 1" is a split (JSWSTEEL, ICIL, KARURVYSYA, SOLARINDS);
  - the misspellings "Divdend" and "Dividned" are dividends (CAMS, NESTLEIND, and KOTAKBANK,
    whose dividend had been silently read as a meeting only). It's a closed list, so
    "division" never matches;
  - "Annual General Meetin" (HFCL, cut off by NSE) is an informational meeting;
  - a bonus of debentures, preference shares or NCRPS (BRITANNIA, COROMANDEL, DRREDDY, NTPC,
    TVSMOTOR, ZEEL) is `non_equity_bonus`, checked *before* the share-bonus ratio, so
    "Bonus Preference Shares 21:1" can never halve past prices. Value leaves the share, so it
    is a capital event that needs reviewed terms in every convention.
- Records on a bond or debenture trade line (series matching `NON_EQUITY_SERIES`, `[HN][0-9A-Z]`;
  IDFC and IDFCFIRSTB have 60 such records) are `not_adjusted` with reason
  `not_equity_trade_line`. Without this, IDFCFIRSTB's bond interest payments were unrecognised
  equity actions and blocked its adjusted prices for 2017 to 2021. The filter runs in the
  ledger build, where the record's series is known, not in `parse_subject`. A debt ISIN type
  (`07`/`08`) counts only off the EQ/BE/BZ series, since a record's ISIN is not an event-time
  fact. Any other series is handled as before, so an unknown series is never dropped.
- A parser bump changes action IDs of reclassified actions (`key_id` and `action_id` hash the
  family), and every adjusted-price pin stops reading (`_equity_versions()` includes
  `PARSER_VERSION`). When version 3 shipped, no approved fact referred to an action ID and the
  Azure lake had no pins.

- `nse-subject-5` (DSC-73) stops treating cash-dividend records that name different kinds
  (interim, final, special) on one ex-date as rival versions of one action. DSC-73 listed 11
  such pairs between 2016 and 2026, all `ambiguous` and blocking total return; those whose
  records name different kinds now add up. Parsing and action IDs are unchanged (the extra
  record already had its own ID), so no approved fact breaks; the bump makes adjusted-price
  pins re-read, since their totals change. Two records naming the same kind, or one naming
  none, stay `ambiguous`. A kind with no amount is a separate dividend that stays unresolved.

Rows hold the original record text and hashes. `build_ledger` parses on read, so a parser fix
(`PARSER_VERSION`) re-reads old observations, which NSE can never serve again. It runs in
three stages so that nothing is merged before its identity is decided:

1. `build_assertions`: one assertion per distinct record hash, with a candidate key of symbol,
   series, effective date and family.
2. `link_assertions`: per key, observations are walked in time order. A record seen again
   continues its chain; one lost record plus one new record in the same observation is a
   correction (`same_key_replacement`); a key with no records withdraws its chains; anything
   else starts a new chain. Chains served alongside another record of the same key are
   `co_present` from the first joint observation, unless each record names cash-dividend
   kinds and no kind is in two of them (`dividend_labels`, a final and a special dividend). The first chain keeps the key's action ID.
   Additional chains add their first record hash. Reviving a withdrawn chain preserves the
   withdrawn state on its previous revision.
3. `canonicalize`: builds revisions, applies approved facts (`corroborates` and
   `contradicts` name assertion IDs), adds facts that stand alone, selects at `known_at` and
   flags unlinked overlaps.

Notice matching needs the record date (or book-closure start) written in a
record-date/book-closure notice, plus the action's purpose word, unless only one action shares
that date. A match dates the announcement. `known_at` uses published corroborating terms or
the first observation of the exact record to determine when its terms were known.

The log has one row per observation even when NSE lists nothing. Each fetched-together member
keeps observations within an India day, using `observed_at` in the unique key. The log rejects
conflicting responses at the same instant as one failed group write. Without the log an empty answer
leaves no row: earlier actions would stay `active`, offline reads couldn't tell "observed,
nothing there" from "never observed", and an action-free symbol would be fetched on every call.
`build_ledger` takes observation times from the log; the lake uses it for freshness and coverage.

`DataLake.get_corporate_action_ledger` reads every stored observation with `Cache.read_stored`,
which skips the range-coverage check: observation days have gaps, and a range read would fail.
It observes again only when the window reaches the latest observation day.

### NSE bhavcopy

`nse_cm_bhavcopy` is a SNAPSHOT dataset keyed by session date, so a read loads one day, not every
session ever stored. A 404 is ambiguous (holiday, not yet published, missing archive), so the
source asks the calendar (`DataLake._cm_session_row`) only after a 404 or for today: `closed`
stores an empty item; `open` or `unknown` fails. Legacy files end on 5-Jul-2024 and UDiFF starts
the same day; `UDIFF_FROM` is 8-Jul-2024, the first session with no legacy file. UDiFF rows
outside `Sgmt == "CM"` are dropped. What goes wrong without each guard:

- Failures are `SourceError` subclasses: `SessionNotFinalError`, `ArchiveMissingError` (with
  the calendar status) and `InvalidArchiveError`. Without them the range query would have to
  parse messages to tell "not yet" from "missing on an open day" from "corrupt".
- Today with no known close and a status other than `closed` is not final until the next
  India day. Before, an unknown or hourless late session (a special session after the review
  window) could be fetched at 18:30 while still trading.
- `_cm_session_row` answers `unknown` for years before 2011 without asking the calendar,
  which has no NSE list for them; otherwise every 404 before 2011 cost two more failed requests.
- A repeated CSV header is rejected: `csv.DictReader` would silently keep the last column.
- `_finite` rejects `inf`/`Infinity`/`nan` text. `pd.to_numeric` accepts them, and an infinite
  price passes every `<`/`>` check, so it would be stored and returned as a traded bar.
  `check_bhavcopy` also rejects non-finite numbers, and `build_bars` turns any already stored
  into NaN with a `non_finite:` flag.
- `check_bhavcopy` rejects negative prices or counts and a positive high below the low (the
  whole session, before storing). Zero/blank close or previous close and out-of-range
  open/close only warn, because NSE publishes them: legacy files write `LAST` 0 for "none"
  (UDiFF leaves it blank) and `T0` rows can close outside their own range. Stored rows keep
  NSE's values; the equity query turns zero placeholders into NaN.
- ISIN and TOTALTRADES appear from 22-Jun-2011; older rows have null `isin`/`trades`. The
  audit (DSC-31 sample) found turnover in rupees in every format and year; don't assume that
  for other NSE products (`sec_bhavdata_full` reports lakhs).

## NSE equity bars are built when reading

`DataLake.get_nse_equity_prices` and `nse_equity_coverage` share `_nse_equity_run`. It plans
every day in the range from the CM calendar, reads or fetches each needed session through the
ordinary `nse_cm_bhavcopy` cache path (same locks, checks, receipts and revisions), matches the
identifiers in each whole-market file (`match_session`), and builds bars and coverage with the
pure functions in `datasets/nse_equity_prices.py`. Nothing new is stored: the bars are a filter
of stored files plus labels, and storing them per symbol would duplicate the archive and need
its own invalidation on every file correction.

- **Planning.** Future days, `closed` days and today-before-final are decided without I/O, for
  live reads only: pinned and `as_of` reads don't clip, matching `Cache.historical`, so a day
  without retained coverage raises instead of reading as "future". Closed days are never
  fetched (decision 37). The calendar is read one year at a time in the same mode as the bars
  (normal, offline, pinned or `as_of`). A failed year is `calendar_unavailable`, a pre-2011
  year `no_nse_calendar`; both add a note. An expired or missing historical calendar raises
  for the price call (`strict=True`) and is reported by the coverage call.
- **Required and expected days.** A weekday that isn't proven closed is *required*: offline,
  pinned and `as_of` reads without its file fail. Without this, an empty lake read offline, or
  any pre-2011 range, came back empty instead of raising. A live 404 is a failure when the
  day is *expected*: calendar `open`, or a weekday whose calendar couldn't be read. It is
  unresolved only when the calendar positively says `unknown` or there is no NSE calendar
  (pre-2011 holidays), because those are the cases a probe can't settle. Unknown weekends are
  read only if stored, unless `probe_unknown_weekends`.
- **Reading.** Up to `max_parallel_fetches` sessions at a time; the NSE client still spaces
  requests. Each read's `_dsc_selection` gives the revision ID, and `Cache.selection_revision`
  its commit time, which becomes `available_at`. Errors are mapped to `file_status`; anything
  not in the lake's error contract still propagates.
- **Failure classes.** `FAILED_STATUSES` raise (as `FetchFailedError`, or `CacheMissError` /
  `HistoryUnavailableError` when all failures are of that kind). `UNRESOLVED_STATUSES` are
  reported and logged, never raised and never filled. A historical miss is unresolved only for
  an unknown weekend the lake never stored (`Cache.has_history`); otherwise it raises, so a
  bar can't silently disappear from a reproduced result.
- **ISIN queries on pre-ISIN files.** `match_session` reports `isin_not_in_file`; the price call
  raises `UnknownIdentityError` in strict mode (and warns otherwise), because those files can't
  show whether the security traded.
- **Identity** is evidence from each file's ISIN only. `by="symbol"` is literal; strict mode
  refuses a symbol with several ISINs and rows without a valid ISIN. The security master is
  not consulted, so today's list can't backdate or filter history.
- **Classification** combines the chosen series with ISIN security type `01` and an `INE`/`IN9`
  prefix. The audited files showed ETFs (`INF`) in series `EQ`, rights entitlements (type 20)
  in `BE` and preference shares (04) in `P1`, so neither rule alone is enough.
- **Flags.** `_continuity_flags` compares each session's bars with the query's previous
  session (same series if present there, else its only row). Grouping by series gave false
  `prev_close_differs` and missed gaps when a stock moved EQ to BE and back, because NSE's
  previous close belongs to the security. It never drops or changes a bar.
- **Pins.** `snapshot_nse_equity_prices` raises `CacheMissError` when no current session file
  is stored in the range (an empty `summary()` used to crash on its object-typed columns). It
  pins the stored session keys with the existing
  `Cache.snapshot` and the calendar with `DataLake.snapshot`, then writes a bundle pin
  (`Cache.bundle_snapshot`) listing both IDs and the sessions. The bundle has `source="bundle"`
  and no datasets, so the generic `get` refuses it. Retention stays per session item.
- **Coverage completeness.** `market_files_complete` also requires no `future` or
  `not_yet_available` day. Those days are neither failed nor unresolved, so without this a
  range ending tomorrow (or today before publication) reported itself complete.
- **Adjustment** goes through `raw_prices_for_adjustment`, which renames to the ledger's
  `NSE:<current symbol>`. It requires every row to be `resolved` with one `instrument_id`:
  in `identity="unresolved"` mode a reused ticker passes the one-query, one-row-per-date
  shape checks, and its two securities would be adjusted as one series. `_check_basis` refuses frames marked `attrs["dsc_frame"] ==
  "nse_equity_prices"` and any price symbol without an exchange prefix (e.g. a `get_bhavcopy`
  frame): such symbols match no factor, and `adjust_prices` would return an unadjusted series
  labelled adjusted. `get_adjusted_prices` likewise refuses caller prices whose symbols aren't
  among `symbols`, since factors are fetched for those only.

### NSE F&O contract files

`nse_fo_contract_master` (key `file_date`) and `nse_fo_session_contracts` (key `session`) are
SNAPSHOT datasets like `nse_cm_bhavcopy`: one whole-market file per date, reused by every
contract. Both sources share one `NseHttp`, so the two files keep NSE's spacing between them.
What goes wrong without each guard in `sources/nse_fo_contracts.py`:

- The master named D is generated at the end of D and applies to the *next* session (it has no
  contract expiring on D; its newest start date is the next session; NSE circulars say to load
  it before trading). Reading the master dated S for session S would apply terms one session
  early, e.g. the RELIANCE bonus lot of 500 on 25-Oct-2024 instead of 28-Oct.
- The archive was found from 5-Feb-2024 only; the source refuses earlier dates without a
  request (`ArchiveMissingError(calendar_status="before_archive")`). Otherwise every pre-2024
  query would cost a 404 per day and could look like an open-day failure.
- Timestamps are seconds since 1980-01-01 00:00 *India* time. Using the Unix epoch, or UTC,
  shifts dates; the expiry stamp's 14:30 is not a trading cutoff, so only its date is kept.
- `_int` rejects `inf`, `nan`, decimals and exponents; `int(float(...))` would turn `1.5` into a
  lot of 1. Strikes go through `strike_paise` (exact `Decimal`), so binary noise can't create a
  new contract.
- Futures carry `StrkPric=-1`/`OptnTp=XX` in the master and a zero strike with `XX` (or blanks)
  in bhavcopies; anything else is rejected rather than turned into a strike-0 option. The zero
  is matched as plain digits with an all-zero fraction (`_zero_strike`): some legacy files
  (28-Aug-2019, 12-May-2021, 13-Feb-2023) write every number with seven decimals, and matching
  only `0` and `0.00` rejected every future in them, so each whole day was lost. `-0`,
  exponents and any non-zero value still reject the file.
- `DelFlg=Y` rows carry no identity; other instruments (FUTIVX in 2015) are out of scope. Both
  are counted in the receipt's completeness evidence instead of silently vanishing.
- The master's `CorpAdjstmnt` stayed `N` through the RELIANCE bonus and `Mltplr` is blank, so
  neither is evidence. `PrtdToTrad` is stored raw as `prtd_to_trad`: sampled files show the
  opposite of its name (bhavcopy contracts mostly 0), so nothing reads it as tradability.
- Trading symbols aren't parsed: weekly options use `NIFTY24N0719150CE` (year, month code,
  day, strike), which a monthly-style parser misreads as strike 719150.
- `check_contract_master` rejects two tokens for one contract. A warning-only check would let
  a later token silently win in the merge.
- UDiFF bhavcopies exist from 1-Jan-2024 (`SESSION_UDIFF_FROM`), earlier than the CM switch.
  Using the CM date would lose six months of session lots and tokens. The UDiFF URL for
  29-Dec-2023 is 404, but that day's legacy file exists and is the one requested.
- The session file stores NSE's raw prices too (version 2). Prices and turnover go through
  `_finite`, so `inf`/`nan` or non-numeric text rejects the file (an infinite price would pass
  every comparison check); exponents are accepted, as `pd.to_numeric` does. Counts go through
  `_count` (blank is null): digits, optionally with a fraction of only zeros. Every 2005 file
  writes untraded rows' counts as `0.0` (26,562 rows in June-December 2005), and refusing them
  rejected the whole day, so every contract that day was lost. `5.5`, `1e3`, `+5`, `1.` and
  `.0` still reject the file, so a fraction of a contract never becomes a whole number. Identity
  fields (tokens, lots, ticks, strikes in paise, timestamps) keep the strict `_int`. These are
  parser failures (`InvalidArchiveError`): nothing is stored, and the refused bytes and the
  failed check go to `_rejected/` (see "Data checks").
- Most 2005 legacy files spell the header `OPTIONTYPE` instead of `OPTION_TYP`
  (`LEGACY_ALIASES`, an exact rename; a file with both rejects), and a few (e.g. 20-Jul-2005)
  mark futures `FF` instead of `XX` (`LEGACY_FUTURE_SIDES`, futures with no strike only). Without
  them 129 of 146 sampled 2005 files were rejected outright. UDiFF files accept neither.
- `check_session_prices` rejects only finite values that can't be real (negative prices,
  turnover, volume, trades or open interest; a positive high below the low); `change_in_oi` may
  be negative. It does not warn about NSE conventions found in real files: untraded rows (63% of
  rows in Feb-2024) have zero open/high/low and a carried-forward close, deep out-of-the-money
  options settle at 0 before expiry, and expiring options carry the underlying's price or 0 in
  the settlement field. Warning on them would log on every session.
- Legacy turnover (`VAL_INLAKH`) is in lakhs, UDiFF (`TtlTrfVal`) in rupees; volume is
  contracts and open interest underlying units in both. Stored values keep the file's unit;
  converting at parse time would make a units mistake require re-downloading every file.

## F&O specifications are built when reading

`DataLake._fo_run` plans each day like `_nse_equity_run` (closed days never fetched; weekdays
not proven closed are required; unknown weekends only probed on request) and reads the
session's bhavcopy plus the master of P(S), the previous open FO session from the calendar.
A master is attached to S only when the calendar shows S open or S's own file is valid. The
run keeps each day's raw file parts so `known_at` can rebuild observations from only the files
known by then (`_known_observations`). `merge_observations` joins the two files on
`contract_id`; `build_specs` gives each field a status; `find_amendments` compares one token's
consecutive observations. Nothing is stored: the specs are a function of retained files and
`FO_EVIDENCE_VERSION`, so a parser or evidence fix re-reads old files instead of needing them
re-downloaded.

- **Identity.** `contract_key` uses only published terms, so lot/tick/token changes keep it and
  expiry/strike changes give a new key. Underlying IDs are attributes, not part of the key:
  making a stock contract's ID depend on a CM-file lookup would change the ID whenever that
  file was unavailable. Two different underlyings can't share an NSE symbol while a contract
  with a given expiry is listed, so the symbol is enough inside the key.
- **Aliases and reuse.** Tokens are reused across years. A token whose old contract hadn't
  expired, with the same underlying, instrument and side, is an identity amendment candidate;
  anything else is a reuse and is never linked. Same-session pairs are conflicts, not changes;
  `merge_observations` flags every row of a token claimed by two contracts (`token_conflict`).
- **Evidence only explains.** Lot revisions, adjustments and weekday rules cross-check observed
  values (`lot_evidence`, `conflict_with_reviewed_circular`, `expiry_rule_status`). They never
  derive a missing lot or expiry. Only the latest lot revision in force is consulted: the April
  2024 rule would otherwise "expect" 25 for NIFTY weeklies that the November 2024 rule set to 75.
- **Expiry conflicts.** An actual-expiry field that differs, a token naming two contracts, a
  disagreeing reviewed rule or a closed expiry day all null the last trading date
  (`expiry_conflict`). Without this, a contradictory contract still looked safe to trade to a
  confirmed close.
- **Amendment validation.** An expiry change is `reviewed` only when the new date is the
  circular's weekday, or that weekday moved back over days the FO calendar proves closed;
  otherwise `contradicts_reviewed_circular`. Matching on the date window alone labelled any
  nearby re-dating as reviewed. The new date must also not be a closed day, a future must stay
  in its month, and `fo_contract_coverage` passes the specs' `expiry_conflict` per contract and
  session (`_expiry_conflicts`), so an amendment is never `reviewed` for a date the
  specifications reject. A weekday-only check accepted a Wednesday in the next month or on a
  holiday. Deferred circulars (NSE/FAOP/66938) never explain anything.
- **Knowledge time.** `get_fo_contract_specs(known_at=...)` defaults to `replay="observed"`:
  it passes the cutoff as `as_of` into `_fo_run`, including its calendar and CM underlying
  reads. A caller's earlier `as_of` is allowed; a later one, pin override or refresh is refused.
  `_fo_run` masks calendar evidence at that cutoff before using it to choose the prior master.
  When the cutoff precedes the verified session close, observed specs plan no session file
  or same-day CM join. This lets the prior master supply terms from the session open.
  `_known_observations` additionally hides the prior master before the session open and session
  files committed after the cutoff, and `build_specs` filters circulars by publication.
  `replay="assume_original"` explicitly preserves the legacy diagnostic assumption that the
  selected master's bytes were public at the open. It is not strict replay: a later correction
  must never be backdated merely because the original master was meant to be loaded before
  trading. The result's `replay` attribute distinguishes these modes when a cutoff is present.
- **Reproducibility.** `snapshot_fo_contracts` bundles per-file pins (masters from 14 days
  before `start`), the CM files, the FO calendar and `FO_EVIDENCE_VERSION`; another version
  refuses to read. Pinned and `as_of` reads raise `HistoryUnavailableError` when a dependency
  the pin lists (or the lake has history for) has expired, including the CM file behind an
  underlying ID and the calendar behind expiry checks (`_fo_expiry_calendar(strict=True)`).
  Catching those errors as "unavailable" made a reproduced spec silently lose identity.
  `reference_day` is the pin's creation day (or the `as_of` day), not the clock's, so
  "future expiry" labels don't change on re-reads.
- **Cost.** `find_amendments` converts the frame to records once and walks consecutive rows;
  one `to_dict` per token group made a whole-market day take five minutes instead of ten
  seconds.

## F&O prices are built when reading

`DataLake.get_fo_prices` and `fo_price_coverage` share `_fo_price_run`. It calls `_fo_run`
with `masters=False` unless specs are requested, projects the run's sessions table to the
equity `SESSION_COLUMNS` (`_fo_price_sessions`, adding hours from the run's FO calendar rows)
and builds bars from the session-file rows in `run["parts"]` with `build_fo_bars`. Nothing new
is stored, for the reason in decision 38.

- **Masters.** `masters=False` plans no master job and marks every master `not_requested`,
  which is in neither the failed nor the unresolved set. Without it a price-only read before
  5-Feb-2024 logged `fo_coverage_unresolved` for masters it never needed, and an offline read
  raised for an unstored master. `parts[day]` keeps its four-item shape with `None` masters,
  because `_parts_in_order` and `_known_observations` unpack it.
  It also omits the 14-day prior-session calendar lookback. Raw prices need only their own
  dates; at a year boundary the lookback otherwise made an unnecessary prior-year holiday
  request and added irrelevant calendar-unavailable notes.
- **Evidence version.** `require_evidence_version=False` skips the pin's `FO_EVIDENCE_VERSION`
  check for price-only reads: raw bars don't depend on reviewed circulars, so a later review
  must not expire every price pin. `with_specs=True` enforces it.
- **Identity.** Range queries accept contract IDs and keys only; tokens and trading symbols are
  dated aliases. A requested contract is unknown only if no session-file row lists it and at
  least one session file was valid: a closed-only or unresolved range can't prove a typo, and a
  master-only contract has no price. Coverage reports it `not_observed` instead. The error
  names five contracts and counts the rest; listing all of a 280-contract option chain made a
  93 KB message.
- **Frames from `find_fo_contracts`.** Rows with `in_session_file` False are optional, not
  required (decision 62). Requiring them made the natural `contracts=find_fo_contracts(...)`
  call raise on any expiry day.
- **Another underlying.** A contract whose underlying is known (key, `FoContract`, frame
  column) outside `underlying` raises `ValueError` before any read. A bare ID that no kept
  row matches is looked up in the stored files (`_fo_listed_elsewhere`, error path only,
  offline or in the run's pinned mode), because the run kept only the requested underlyings
  and "no session file lists it" was false.
- **Untraded rows.** Zero contracts traded means NaN open/high/low/close/last
  (`stale_price_dropped:` flags), because NSE carries the previous close forward on those rows.
  Keeping it would show a trade that didn't happen.
- **Zeros.** Traded-price and underlying-price zeros are markers. A zero settlement is a
  marker for futures and in an expiring option's field, but a value for options before expiry
  (deep out of the money); see decision 55.
- **Expiring options.** NSE puts the underlying's settlement price (or 0 in 2015) in an
  expiring option's settlement field. It goes to `underlying_settlement_price`; reading it as
  the option's settlement would value a worthless out-of-the-money option at the index level.
- **Units.** `FO_UNITS` names each format's units. Raw counts keep the file's unit in `*_raw`
  columns;   `*_contracts` columns are always contracts, null unless `session_lot` divides exactly
  (flagged `unit_unresolved:` only when a lot was published; legacy files have none, and
  flagging every legacy row made "no flags" mean "no pre-2024 history"). A single column with an `oi_unit` label would let a roll rule
  compare contracts with shares. Real long-dated NIFTY options kept open interest in the old lot
  of 25 after the lot became 50, so exact division is checked, not assumed.
- **Specs.** `with_specs=True` merges `run["observations"]` with the bars' (contract, session)
  pairs and runs `build_specs` once per session (`_fo_specs_by_session`) with that session's
  `session_open` and CM underlyings, after one `_fo_expiry_calendar` for the whole range.
  Calling `get_fo_contract_specs` per day would repeat the run for every session. Empty bars
  (a weekend-only range) join typed empty specs, because the run's empty observations have an
  untyped `session_date` that `merge` refuses; and `merge` drops `attrs`, so the join copies
  the bars' metadata back.
- **Old versions.** `RevisionStore.read` raises `IncompatibleVersionError` (a `ValueError`, for
  existing callers) when a retained revision has another dataset version. `_fo_read` maps it to
  `history_unavailable`, so a DSC-32 pin of version-1 session files raises
  `HistoryUnavailableError` for prices and specs (and coverage reports it) instead of a bare
  `ValueError` from deep in the cache.
- **Messages.** `_fo_run(coverage_call=...)` makes `fo_coverage_unresolved` name the report
  that explains the call (`fo_price_coverage` for prices). An offline miss on a key with
  committed history says the file is stored under another version or settings: after the
  version bump, "not stored" sent users looking for files that were there.
- **Adjustment.** `_check_basis` refuses `attrs["dsc_frame"] == "nse_fo_prices"` as well as F&O
  columns, so bars reshaped to look like equity prices can't be equity-adjusted.
- **Observed cutoff.** `get_fo_prices(known_at=...)` selects retained revisions at or before
  the cutoff and checks session completion. Null `session_close_utc` raises
  `SourceAvailabilityUnknownError`; a null comparison previously evaluated false and silently
  erased valid bars. A known later close still excludes an incomplete session. Observed price
  and spec runs set `_fo_run(allow_reviewed_gaps=False)`: today's gap approvals cannot exempt
  a missing historical vintage. Other reads keep their existing gap reporting and pin rules.

## Futures rolls are built when reading

`get_fo_roll_map` and `get_continuous_futures` call `_fo_roll_inputs`, then the pure builders
in `datasets/fo_rolls.py`.

- **Inputs.** `_fo_roll_inputs` refuses a bad underlying or a start before `ROLLS_FROM`,
  returns nothing when the FO calendar proves the whole range closed (a weekend reads no
  warm-up), refuses `as_of`, checks a pin's `roll_version` and that it covers the warm-up,
  then runs one `_fo_run` from `start - ROLL_WARMUP_DAYS` with masters, the evidence version
  and `instruments=FUTURES` on. Bars are the futures rows of that run, joined with per-session
  terms (`_fo_join_specs`, no CM lookups); the calendar is `_fo_expiry_calendar`; amendments
  are `_fo_amendments` over the run's futures observations, exactly as `fo_contract_coverage`
  builds them. `RollInputs.sessions` carries every valid session file's lineage and
  `unresolved_days` the days with no file and no proof of closure.
- **Memory.** `_fo_run` narrows each file to the asked-for symbols (and instruments) inside the
  read worker. Holding every whole-market file until the run ended made a 40-session NIFTY roll
  call peak at 4.4 GiB; it now peaks near 1 GiB (the parallel reads) and grows ~2 MB a
  session.
- **State machine** (`_simulate`). Rows are every valid session (from `RollInputs.sessions`),
  so a session that doesn't list the underlying is a break, not a skipped day. Per session D
  with previous session S: candidates are S's
  futures with expiry on or after D, carried through reviewed exact re-datings on D; the
  start-of-session holding is the previous row's `held_after`, its re-dated successor, or a
  break. A held nearest future is decided by `_decide` (the window from `_Calendar.window`,
  then the OI crossover, whose prior relation is keyed to the target contract); a trigger
  latches the target from S's candidates, and a latch without a target takes one as soon as S
  lists exactly one; `_pending` names why it can't trade at D's settlement. Entries and restarts use `_entry_pick`. `canonical`
  turns on after the first expiry session processed.
  An unverified interval before D or before its decision file S resets OI comparison memory:
  D uses S's OI, so the gap check must follow that one-session lag. Clearing only on the
  first session after a gap let the next row compare across the same gap and roll incorrectly.
- **PnL and series** (`_pnl`, `_continuous`) run over the same rows; the reference price is
  carried across re-datings and reset by rolls, entries and closed positions. Warm-up rows are
  computed (they supply the first returned row's reference) and then dropped.
- **Calendar windows.** `_Calendar.window(D, expiry)` counts days after D: open and published
  by M counts in both bounds, closed in neither, anything else only in the max. A missing row
  marks the row `provisional`; a row with no publication time marks
  `no_publication_evidence`. The `_Window` also carries the evidence and SHA-256 of the days
  it counted as proven and the latest calendar receipt, which go into the row's lineage and
  `available_at`.
- **Lot.** `_lot` uses the verified `units_per_contract`, never a lot whose evidence conflicts,
  else the session file's lot; legacy rows have none, so `contracts_held` is null there.
- **Warnings** are logged by the lake calls, not the pure builders: `fo_roll_provisional` and
  `fo_fractional_contracts`, once per call.
- **Traps.** The warm-up must contain an expiry, or rows stay `query_start` (45 days covers
  the longest gap between monthly expiries, re-datings included). A pin made with the query's
  own `start` misses the warm-up and is refused with the start it needs. Re-dated contracts
  get a new `contract_id`; without the amendment link they look like a held contract that
  vanished.

The builders enforce session ordering on selected archive vintages, not historical byte
availability. Every frame is labelled `replay="retrospective"` and `point_in_time_safe=False`;
the calendar's `point_in_time` basis describes its published session-count evidence only.
`available_at` records when all selected inputs reached this lake. A pin proves reproduction,
not a historical opportunity to trade at the model's settlement. `ROLL_VERSION` is `"3"`.

## The equity temporal model

`temporal.py` names the timestamps every derived equity row keeps apart. None stands in for
another:

| Column | Meaning | Used by |
| --- | --- | --- |
| `effective_at` (`ex_date`, `date`) | When the event or session happened | the adjustment itself |
| `source_available_at`, `source_availability_basis` | When it became public; null means unknown | ledger/factor `known_at`, publication diagnostics |
| `lake_committed_at` (`available_at` on bars) | When this lake stored the input | `as_of`, `snapshot_id`, observed `known_at` replay |
| `reviewed_at`, `approved_at` | Evidence governance | nothing time-related |
| `factor_available_at` | Latest availability of the action, any reference and reviewed terms | `known_at` on factors |

In source-publication diagnostics, an unknown public time raises
`SourceAvailabilityUnknownError` (or flags the row), because substituting the download time
would make an old backtest depend on when this installation happened to fetch. NSE doesn't
publish a time per bhavcopy, so a session file's public time comes only from an approved
`publication_rule` fact (`EquityEvidence.publication_time`); outside its window it is unknown.
The current rule (`nse_cm_bhavcopy_publication_auto_signoff`, next India day after the session,
1994-11-03 to 2099-12-31) is an owner's auto sign-off, not exchange evidence; see
`dsc-evidences/README.md`.
Canonical raw equity replay defaults to observed lake knowledge instead: `known_at` selects
retained archive commits and exposes `replay_available_at`, while `source_available_at` stays
unknown. F&O raw prices and default contract-spec replay also select retained commits. Only
explicit `replay="assume_original"` uses the publication diagnostic assumptions on potentially
later archive bytes. Observed factor calls select retained ledger and reference revisions.
The standalone ledger keeps its source-publication model. Canonical observed equity prices
support raw prices only.
A reviewed fact is public from its documents' publication (`published_at`, or 00:00 India time
on the day after `published_on`), never from when someone reviewed or approved it.

## Reviewed evidence

`evidence/manifest.py` parses the archive in `dsc-evidences/` (repository root; see its
README for roles and workflow). A manifest has four append-only lists: documents (retrieval
metadata and SHA-256; the bytes are in Git LFS), facts (kind, state, payload and citations
with exact excerpts), approvals (bound to a fact's digest) and revocations.

- **States.** `lead` is diagnostic only. An approved `known_gap` blocks coverage. An approved
  `fact` may take effect. Anything unapproved or revoked is inert and only reported.
  `EquityEvidence.facts(kind)` returns only facts that may take effect, so callers can't
  accidentally apply a lead.
- **Why approvals are separate records.** A fact is never edited; an approval names the
  digest it approved. An approval stored on the fact would let a later edit inherit it.
- **Packaging.** `python -m dsc_datalake.evidence.repo package` writes a redacted copy into
  `evidence/equity/<digest>.json` and points `index.json` at it. Old digests are never
  removed (CI checks this), so a pin can always load the manifest it was made with. Excerpts
  of facts that aren't `public` are replaced by their hash, and approvals are re-pointed to
  the redacted digest; `source_manifest_digest` links back to the archive's own copy.
- **Validation is structural.** ISIN check digits, date order, cited documents, excerpt
  hashes, overlapping aliases, URL hygiene, and method rules for price terms. It cannot tell
  whether a fact is true; that is what review and approval are for.
- **`source_file_gap`** (known_gap only) names one provider file missing for a session known
  to be open: 30-Mar-2021's F&O bhavcopy is a 404 at every NSE archive URL, while that day's
  CM bhavcopy, F&O settlement prices and F&O market-activity zip exist. A `session` known_gap
  would be wrong here: it says the session itself is uncertain and blocks every segment. The
  payload names the provider, the dataset (only `nse_fo_session_contracts` today) and its
  segment, the key date and every probed URL with its 404. `_fo_read` relabels a *missing*
  file (a live 404 on an open day, offline `not_stored`, `as_of` history, a pin) as
  `provider_gap_reviewed`; never `invalid_file`, `incomplete_download` or `fetch_failed`, and a
  file NSE publishes later is still fetched and stored. F&O pins record `evidence_digest` and
  the gaps they applied (`reviewed_gaps`), and a pinned read applies exactly those, so a pin
  made before a gap was approved keeps its `not_in_snapshot`. `FO_EVIDENCE_VERSION` isn't
  bumped, so existing F&O pins keep reading. `market_files_complete` stays strict;
  `market_files_complete_except_reviewed_gaps` is the flag a "clean pass" (DSC-45) checks.
  The packaged 30-Mar-2021 evidence is unapproved. With the open calendar and the bhavcopy
  missing it therefore remains `archive_missing_open`. The alternate market-activity and
  open-interest reports do not supply the bhavcopy's rows. The exact-date regression uses
  the retained holiday rules and synthetic archive responses.

## Index membership and the accepted sample

`datasets/index_membership.py` holds the `historical_universe` dataset and the pure `members`
function. An interval's newest version by `available_at` wins, so `known_at` filtering happens
before versions are chosen. The dataset is deliberately not in `add_built_in_datasets`: it has no
verified source, and a callable dataset that always fails would look onboarded.

`datasets/accepted_sample.py` holds the acceptance gate and the loader for
`accepted_sample.json`, which isn't packaged until someone accepts a sample. The gate is checked
against the evidence digest the sample names, so later manifests don't break a frozen sample.

## Canonical equity prices: identity, lineage, coverage and pins

`get_equity_prices` is built on read from the same session files as `get_nse_equity_prices`;
`datasets/equity_prices.py` holds its pure steps and `DataLake` wires them together.

- **Aliases before matching.** Files before 22-Jun-2011 have no ISIN, so
  `equity_identity.identity_aliases` turns approved `identity_alias` facts into dated
  `(symbol, series) -> ISIN` intervals, and `match_session` fills the ISIN of matching rows
  *before* the identity checks run (`identity_basis="approved_alias"`, `identity_fact_id`).
  An alias never implies a session: a pre-2011 day without a holiday master stays
  `no_nse_calendar` unless an approved `session` fact makes it `open_reviewed` or
  `closed_reviewed` (a closed one isn't fetched). Two aliases claiming one ISIN on one day,
  or two session facts that disagree, raise `AmbiguousIdentityError`.
- **Lineage.** `security_lineage` facts join ISINs (union-find); a `lineage_id` is a UUID5 of
  the sorted member ISINs, so it is stable whichever fact is read first, and an ISIN in no
  fact is its own lineage (its `instrument_id`). A symbol whose ISIN changes is one security
  only within one lineage; otherwise `check_identity` still raises. Factors carry
  `lineage_id`, and the price call marks a factor of another lineage `identity_mismatch`.
- **One row per (query, date).** Series priority picks the row; two candidates of the same
  priority raise rather than pick one silently.
- **Incomplete results warn, they don't raise** (`datasets/equity_warnings.py`, DSC-67 and
  DSC-72). One mistyped or renamed symbol must not break a 500-stock call. Renames are checked
  with `_check_rename(cache="offline")`, so a warning never downloads session files; a changed
  ISIN drops the rename (a ticker can be reused), and an uncheckable one is labelled. An
  unreadable rename list only loses the hint. The old-action-list check compares the last day
  in the observation log with the last bar or anchor, and skips pins, whose list is fixed.
- **Request-horizon coverage.** A row dated `d` adjusted to anchor `A` depends on every event
  in `(d, A]`, so coverage is judged per row, not per series (`equity_coverage.row_coverage`).
  `verified` needs an approved `action_coverage` window over `[d, A]` for the row's lineage,
  citing an approved `action_census` that covers the convention's families and years, and no
  unresolved factor or failed/unresolved session in `(d, A]`. No coverage fact gives
  `exchange_ledger_only`; anything short gives `unverified`. `NSE_LEDGER_FLOOR` is only
  informational: the NSE feed reaching back is not proof it is complete.
- **Factor context.** `get_adjustment_factors` merges approved `price_adjustment_terms` with
  caller terms (`merge_terms` raises on disagreement), then `add_factor_context` sets
  `lineage_id`, pre/post-event instruments, `reference_available_at` and
  `factor_available_at`. With observed replay the reference time comes from its selected lake
  commit and the action time from the selected ledger. The publication rule still applies in
  source-publication diagnostics.
- **Composite pins.** `snapshot_adjusted_equity_prices` bundles the session-file pin (with
  calendar), the corporate-action observation pin, the evidence manifest digest and the digest
  of each fact used, the parser/factor/coverage/identity versions, the convention, the anchor
  and a digest of caller terms. Reading it checks each of these and raises
  `HistoryUnavailableError` naming the first mismatch. Facts are checked only when the pin
  used some, so an evidence change that touched nothing the read depended on can't expire a
  raw pin. Reference closes come from the pinned session files.

## Corporate-action factors are computed when reading

Factors are derived from stored evidence on each call, never stored, for the same reason as
dividend adjustment below: cumulative factors depend on the anchor, and per-event factors depend
on the parser and on reference files. Outputs carry `factor_version` and `parser_version`.

- A dividend factor needs a raw reference price; the ex-date bhavcopy's `prev_close` is NSE's
  unadjusted last close. `1 - D/P` is then basis-free and can multiply any price series.
- `adjust_prices` refuses anything but `raw` and `provider_adjusted`, frames with `adj_`
  columns or contradicting `attrs["price_basis"]`, and F&O columns. On `provider_adjusted`
  prices share factors are skipped and counted; reviewed capital factors are refused because
  Yahoo applies its own (see the reconciliation sample).
- Unresolved events the convention needs raise `UnresolvedAdjustmentError` unless the caller
  asks to flag them. A silent skip would produce a plausible but discontinuous series.

## Dividend adjustment is done when reading

`adjust="total_return"` is an `after_read` step, not stored data. Total-return prices are pinned
to the last day, so every new dividend changes every earlier adjusted price. Storing them would
mean rewriting history on every dividend. Instead, stored prices stay split-adjusted only and the
adjustment is computed on each read from stored corporate actions.

The formula: for a dividend D with ex-date t, every price before t is multiplied by
`1 - D / close on the trading day before t`. A dividend on the first day of the window, after the
last day, or bigger than the previous close moves nothing (the last one is logged).

The price hook reads corporate actions through `ReadRequest.read_related`, selecting the exact
group revisions already used for prices. This preserves consistency on refresh and historical
reads, with no second fetch.

## Storage

The cache only talks to the `Storage` interface. Paths are relative and use `/`. There are two
backends, `LocalStorage` and `AzureBlobStorage`; adding S3 means writing one class with the same
methods and running `tests/test_storage_contract.py` against it. Things a backend must keep true:

- `write_bytes`, `write_table` and `write_json` must never let a reader see a half-written file, and
  `write_json` must replace in one step (the commit point above).
- `read_json` returns `None` for a missing file; `read_bytes`/`read_table` raise
  `FileNotFoundError` (the cache turns that into `DataIntegrityError` or a retry); `delete_*`
  never fail on missing things.
- Other failures are `OSError`s. Retention cleanup catches `OSError` after a commit and defers
  it, so a backend raising something else would report a committed write as failed.
- `list_files`/`list_folders` give direct children only, sorted.
- `lock(name)` must work across every process that shares the storage, and across threads in
  one process. No code takes the same lock twice in one thread, and neither backend supports
  that: a second `FileLock` object on the same file, like a second lease, waits.

`LocalStorage._full_path` refuses paths that escape the root. `_replace_file` retries
`os.replace` a few times because Windows refuses it for a moment while a virus scanner has the
file open.
On Windows, `Path.resolve()` can return the extended `\\?\` namespace after a parallel worker
creates an ancestor. Containment compares both resolved paths with that namespace removed,
including the equivalent UNC form, then uses the extended path for I/O. Symlinks/junctions
are resolved before comparison; string-prefix containment would allow an escape. Comparing
one extended spelling with one ordinary spelling falsely rejected valid concurrent reads.

`DataLake.__init__` picks the backend: `storage=` wins, then `root=` (which also clears
`settings.azure`), then `Settings.azure`, then `settings.root`. With `storage=` or `root=` it
calls `Settings.from_environment(azure=False)`, so broken Azure settings can't block a lake
whose storage is already chosen. `settings.env_files()` lists the files to read:
`DSC_DATALAKE_ENV_FILE` alone if set, else `PROJECT_FOLDER/.env` and then `find_dotenv(usecwd=True)`
(deduplicated). `PROJECT_FOLDER` is `data-lake/`, found from `settings.py`'s own path and
recognised by its `pyproject.toml`; it is None for an installed wheel. `read_environment`
reads them with `dotenv_values`, later files winning, and overlays `os.environ`, without
changing `os.environ`. `Settings.env_files` records them for `storage_selected`.
`AzureSettings.from_values` returns None only when no `DSC_DATALAKE_AZURE_*` value is set;
anything partial raises, as does a connection string without `AccountName` and a key or SAS
(key names in any case, as the SDK reads them; `UseDevelopmentStorage=true` means Azurite),
and so does `AzureBlobStorage.check` (one list call) for a missing container, refused or
malformed credentials, or an unreachable account. Secrets are `repr=False` fields.

### Azure Blob Storage

`AzureBlobStorage` (optional `azure` extra, imported only when used) maps the contract like this:

- **Atomic writes.** One `upload_blob(overwrite=True)` per file. Blob uploads are
  all-or-nothing (large ones commit their block list in one step), so the head-pointer commit
  works without a rename. `write_table` serialises to bytes first.
- **Errors.** `_azure_errors` turns `ResourceNotFoundError` into `FileNotFoundError` and every
  other `AzureError` into `AzureStorageError(OSError)`, so the cache's handling is unchanged.
  A 403 whose code says the credential lacks the permission is `AzurePermissionError`, also a
  `PermissionError`, as a read-only disk raises. Other 403s (expired or badly signed SAS,
  firewall) stay plain `AzureStorageError`. `Cache._lock` turns a `PermissionError` on taking
  the lock into `ReadOnlyLakeError`, which is why every write must take the lock first.
- **Listing.** `walk_blobs` with a `/` delimiter. With a hierarchical namespace (Data Lake
  Storage Gen2) folders are blobs themselves, marked `hdi_isfolder=true`; they're listed as
  folders, as an empty folder is on disk, never as files. A folder can't be deleted before its
  contents there, so `delete_folder` deletes deepest first, then the folder's own marker.
- **Locks.** A lease on `_locks/<name>.lock` (created on first use). Leases last at most 60 s;
  a daemon thread renews every 20 s. A lease Azure says is gone (404/409/412) is lost at once;
  other errors are retried until the lease could have expired. A lost lease logs
  `storage_lock_lost` and raises `LockLostError` on exit; the work under the lock can't be
  interrupted safely, so this reports rather than prevents. Waiting polls every ~0.5 s with
  jitter and raises `filelock.Timeout`, as `LocalStorage` does.
  A first-use race can create and lease the blob between another worker's initial 404 and
  create. The create then returns `LeaseIdMissing` (409/412), not `BlobAlreadyExists`.
  `_create_lock_blob` treats only that specific lease response as an existing blob and retries
  acquisition; permission and unrelated precondition errors still raise. It never overwrites
  or breaks a holder's lease. Thread tests collect futures and require every worker to finish;
  checking only for overlapping workers previously let crashed workers produce a false pass.
- **Retries and logs.** The SDK's retry is shortened (`_RETRY`: 4 tries, 3 s to 17 s back-off)
  so a wrong account fails in seconds, not minutes. Its per-request INFO logger is set to
  WARNING unless the caller set a level.

`revisions.read` downloads each data file once and parses the hashed bytes, rather than
`read_bytes` for the hash and `read_table` again; on Blob that halves read traffic. Staging still
reads a new file back to hash it, because `test_safety.py` interrupts `write_table` itself.

`copy_storage` (in `storage/copy.py`) walks the source with `list_files`/`list_folders`, skips
`_locks/` and `.*.tmp`, copies everything else in a thread pool, then every `_head.json`.
Heads last means a reader of the target never resolves a manifest whose files are missing; the
hashes in the manifests then prove the copy on the first read. It first refuses a target with
any lake file (`FileExistsError`) unless `overwrite=True`: the copied heads would replace the
target's, so a target holding newer versions would silently roll back.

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

## The backfill script

`scripts/backfill_nse_fo.py` is a client of the public API, not part of the package. It
calls `get`, `get_exchange_calendar`, `nse_symbol_lineage` and `get_corporate_action_ledger`,
so every file goes through the same checks, locks, receipts and revisions as any read, and it
adds no caching rules of its own. What is easy to break:

- **What's stored comes from a storage listing**, never from a read: a key counts as stored
  when `<dataset>/<source>/<key>/` holds a `data-*.parquet`, and its size adds that folder
  and `_revisions/<group>/<source>/<key>/`. `blob_sizes` reaches into `LocalStorage.root`
  and the Azure container and prefix, so a new storage backend or a layout change must update
  it. See decision 113.
- **The universe is read from the F&O files themselves** (`fo_sessions_seen.json`), not
  from a current list: today's list leaves out every stock that has since left F&O. Legacy
  turnover is in lakh and UDiFF in rupees (`TURNOVER_TO_INR`).
- **Renames are looked up at each stock's last F&O session in the range**, as
  `get_equity_prices` looks them up at the last bar. `get_corporate_action_ledger(...,
  follow_renames=True)` looks after the window's end, which for a window ending yesterday
  finds no historical rename. Stocks are grouped by that day, so one lookup reads the
  security master and rename list once for the whole group; a failed lookup keeps the
  published symbols.
- **A reviewed provider gap is requested again on every run** (NSE may publish the file
  later), but its failure is reported apart and doesn't set the exit status. A bad or cut-off
  file on that day is still a failure, as in `fo_price_coverage`.

## Tests

- `uv run pytest` runs the unit tests. They never touch the network. `uv run pytest -m live`
  runs only the live tests: `test_yahoo_live.py` against real Yahoo and
  `test_nse_equity_live.py` against the real NSE archives.
- `tests/conftest.py` has `FakeClock` (defaults to Friday 10 January 2025, 20:00 India time) and
  `make_lake`, which builds a lake in a temporary folder **without** the built-in datasets.
- `tests/fake_source.py` has small datasets (`daily_values`, `continuous_values`, the
  `paired_values`/`paired_events` group, the `fruit_prices` snapshot) and `FakeSource`, which
  records every request in `calls` so tests can assert exactly what was fetched. Its attributes
  (`multiplier`, `failures`, `unknown_keys`, `first_day`, ...) make it misbehave on demand.
- `test_safety.py` holds one test per safety rule in the README. A new safety rule needs a test
  there.
- `test_nse_replay_audit.py` exercises observed cutoffs, corrected master/CM joins, missing
  completion evidence, empty trading lists, reviewed-gap isolation, bounded retention,
  token/ticker reuse, option settlements and OI gaps through the public lake API. Its market
  records are synthetic; passing it is not live-source acceptance.
- `tests/nse_calendar_fixtures.py` has the real 2024 trading/clearing holiday-master rows and
  `master_json`, which encodes rows like NSE does. `test_exchange_calendar.py` calls
  `session_row` directly for single-day rules and uses a monkeypatched `_download` for cache tests.
- `tests/corporate_action_fixtures.py` builds NSE-shaped action/announcement JSON, legacy and
  UDiFF bhavcopy zips and `FakeHttp` (answers by URL prefix, records calls).
  `test_adjustment_factors.py` holds the hand-checkable numbers for every convention;
  `test_corporate_actions.py` covers parsing, revisions, timing, sources and cache behaviour.
- `examples/corporate_actions_reconciliation.py` is the live reconciliation that wrote
  `docs/evidence/dsc-30-corporate-actions-sample.json`; it is not run by `pytest`.
- `tests/nse_equity_fixtures.py` builds synthetic legacy/UDiFF session files (valid ISIN check
  digits via `make_isin`), `CalendarFiles` (recorded holiday masters for 2024, small 2025 and
  2018 lists, empty documents otherwise) and `equity_lake`, a lake with the real calendar and
  bhavcopy sources over `FakeHttp`. `test_nse_equity_prices.py` uses them; the rows are made
  up, not NSE records. `test_nse_equity_live.py` is the opt-in live check (`-m live`), and
  `examples/nse_equity_prices_reconciliation.py` wrote
  `docs/evidence/dsc-31-nse-equity-prices-sample.json` from real files.
- `tests/nse_fo_fixtures.py` writes F&O files in NSE's real layouts (the master's exact
  150-column header) with made-up rows; several mirror real events (BANKNIFTY token 36611,
  the April 2024 NIFTY lot change, the RELIANCE bonus). `fo_lake` wires the calendar, F&O and
  CM bhavcopy sources over `FakeHttp`. `test_nse_fo_contracts.py` covers identity, parsers,
  specs, amendments, knowledge time, failures, caching, pins and calculations;
  `test_nse_fo_live.py` is the opt-in live check and
  `examples/nse_fo_contracts_reconciliation.py` wrote
  `docs/evidence/dsc-32-fo-contracts-sample.json`. `Contract` also carries the session file's
  price fields as text (defaults reproduce the original fixed values; `""` writes a blank), and
  `calendar_with_2023()` adds a small 2023 holiday list for the legacy-to-UDiFF switch without
  changing tests that expect 2023 to be `calendar_unavailable`.
- `test_nse_fo_prices.py` covers parsing, checks, compatibility with DSC-32, pure bars,
  price-only runs, selection, specs, coverage, pins and old versions; its rows mirror what the
  live probe found. `test_nse_fo_prices_live.py` is the opt-in live check and
  `examples/nse_fo_prices_reconciliation.py` wrote `docs/evidence/dsc-33-fo-prices-sample.json`.
- `test_fo_rolls.py` pins every roll rule on synthetic bars (`roll_bars`, `roll_calendar`,
  `Leg`, `redating` in `nse_fo_fixtures.py`), which keeps hundreds of sessions fast, then runs
  the lake calls on synthetic NSE files over one shared module lake (`SharedLake`; serving the
  45-day warm-up for every test was ~10 s each). Tests that count downloads or delete a file
  get their own lake. `test_fo_rolls_live.py` is the opt-in live check and
  `examples/nse_fo_rolls_reconciliation.py` wrote `docs/evidence/dsc-33-fo-rolls-sample.json`.
- `test_storage_contract.py` runs the Storage contract against `LocalStorage` and
  `AzureBlobStorage`; `test_azure_blob_storage.py` covers sign-in, checks, prefixes, leases
  (renewal, a crashed holder, a lost lease), whole lakes, `copy_storage` and F&O bars on Blob.
  Both use Azurite and are skipped unless `DSC_DATALAKE_TEST_AZURITE` is `1` (Azurite on
  `127.0.0.1:10000`, e.g. `npx azurite-blob --inMemoryPersistence --skipApiVersionCheck`) or a
  connection string; each test gets its own container. A real account's connection string
  works there too (it creates and deletes `t<random>` containers). CI starts Azurite with npx.
  `storage_backends.py` has the helpers; lock tests use a child process that gets its settings
  through an environment variable, never argv. `conftest.pytest_configure` blanks
  `DSC_DATALAKE_ENV_FILE`, removes `DSC_DATALAKE_AZURE_*` and sets `settings.PROJECT_FOLDER` to
  None before collection, so no fixture of any scope (module-scoped ones run before
  function-scoped autouse fixtures) can read a developer's `.env`; `pytest_unconfigure`
  restores them. It saves the real values in `storage_backends.REAL_STORAGE_SETTINGS` first,
  and only `test_azure_live.py` (`-m live`) uses them, under `<prefix>/_dsc_test/<random>/`,
  deleted afterwards.
- `test_backfill_nse_fo.py` loads the script by path (`scripts/` isn't a package) and runs
  `run()` on `fo_lake` over a week of synthetic files: storing, reruns, a lost run file, a
  failed day, a reviewed gap, `--estimate-only`. The rename and corporate-action steps use
  small stand-in lakes.
- Lint and format: `uv run ruff check . && uv run ruff format --check .` (line length 100).

## Decisions

Short records of choices that aren't obvious from the code. Newest last. Add to this list when
you make a choice a future reader might otherwise undo.

1. **Read-through cache, one item per key.** Each key is stored, locked and fetched on its own, so
   one failing symbol never blocks the others and parallel fetches are simple.
2. **The cache entry is the commit point (replaced by decision 13).** Data files are immutable and uniquely named; only the
   entry is replaced. This gives crash safety without a database.
3. **No trading calendar in the cache (narrowed by decision 18).** Empty answers are stored as
   real "no data". See [Freshness and time](#freshness-and-time).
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
    (Its corporate actions are now a secondary comparison; see decisions 26-33.)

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

13. **One atomic head per source/key/group.** Replaces decision 2's per-item publication.
    Prices/actions stage independently but become visible together. Receipts record original
    adapter responses and explicit completeness claims before validation; only valid responses
    enter a committed manifest.
14. **Two versions only (until 0.4.0).** Replaced by decision 132: every version is kept.
15. **Local knowledge time is conservative.** Historical availability starts at commit/receipt
    time, or a later verified publication time. Legacy adoption cannot reconstruct earlier
    knowledge. Related-read callbacks pin actions to the prices' exact group revisions.
16. **Monthly immutable partitions.** Reuse unaffected files between versions. This bounds
    write amplification without pretending reads are predicate-pushed or intraday-aware.

17. **Reference observation dates are not alias-history claims.** NSE current lists can fill
    only today's requested observation. Preserve dated observations and unresolved original
    change files, but refuse missing historical days, guessed issuer links and implicit ISIN
    continuity. The daily-only price scope does not collapse effective and knowledge time.

18. **The calendar is evidence, not a cache rule (narrowed by decisions 21 and 37).** `exchange_calendar`
    is a separate dataset read by callers and `daily_completeness`. `Cache` does not skip days
    by it, because a wrong or unknown calendar row must never stop a source from being asked.
19. **Unknown beats a guess.** Missing calendar evidence is `unknown`, never closed or open.
    Exceptions come from hand-reviewed circulars with recorded hashes for a stated window,
    because NSE publishes no machine-readable feed of special sessions or hour changes. Beyond
    that window weekends and Muhurat days stay unknown until someone re-audits and bumps
    `EVIDENCE_VERSION`.
20. **NSE publication time is separate from lake commit time.** `known_at` filters by circular
    dates (`*_available_at`); `as_of` selects the lake's own revisions. Neither substitutes for
    the other, and neither infers a publication time from a session date.
21. **Sessions may delay completeness, never advance it.** Datasets opt in with
    `session_segment`. The day is complete only after both `day_complete_at` and the session
    close plus `publication_lag`. A closed day still waits for the fixed cutoff, so a wrong
    holiday row can't cause an early empty answer to be stored. Calendar failures fall back to
    the fixed cutoff.
22. **Expiry uses circulars first, then the previous regular session.** NSE treated two
    Saturday special sessions differently, so no rule over special sessions is safe. The rule
    answer is labelled as derived; scheduled expiry dates stay the caller's (DSC-32) concern.
23. **Event timing uses the next session that opens after publication.** `next_session` maps
    intraday releases to the following session too, because a daily strategy can't trade a
    close it didn't know about beforehand. Session hours published after the event don't stop
    a session counting, but they're reported as unknown under `known_at`.
24. **Unverified ownership is logged, not enforced.** `governance_unverified` fires once per
    process per dataset at registration, and the calendar warns about rows it can't vouch for.
    Raising instead would make every dataset unusable until owners and rights are assigned. The
    warnings keep the gap visible without blocking research. The once-per-process set makes
    the governance event order-dependent in tests, so exact event-list assertions filter it.
25. **The reviewed window grows backward year by year.** 2019-2023 was added with a second,
    wider subject pass and a zero-difference reconciliation against the live holiday masters.
    A cancelled annual-list holiday (28-Jun-2023) is a `LateOpening`, not a conflict, and
    instrument-only extensions (Gold ETF sessions) keep regular hours with a note.

26. **Corporate actions are stored as raw observations and parsed on read.** NSE only serves
    today's view, so a stored observation is irreplaceable. Parsing at fetch time would put
    the parser in `settings()`, and a parser fix would then invalidate data no one can fetch
    again. `PARSER_VERSION` and `FACTOR_VERSION` version the interpretation instead.
27. **Event revisions are facts; dataset revisions are retention.** Corrections and
    withdrawals are derived from every stored observation day in the current revision, so they
    survive even `prune`, which ends pins.
28. **Observe again only when the window reaches the latest observation.** A full-history
    response makes an older window complete enough for the lake's knowledge; refetching on
    every read would be a hidden daily refresh. Corrections need a later window or
    `cache="refresh"`. Rejected: per-ex-date-range caching, which misses events announced
    outside the window and can't see a correction to an old ex-date.
29. **Availability comes from record-date notices or reviewed documents, never an ex-date or
    a download.** A notice proves the event was announced, not when terms were first known, so
    "revised" subjects and later revisions have an unknown public time. Board-meeting notices
    are not matched: their text doesn't name a record date, and guessing would leak future
    knowledge. Until `nse-subject-2` the lake's first observation stood in for an unknown time,
    which made a backtest's answer depend on when this installation happened to download.
    Seeing a record on NSE still proves it was public by then, so `known_at` uses it only as
    that upper bound.
30. **Rights, demergers and mergers need reviewed terms.** NSE's subject gives a ratio and
    premium at best, not partly-paid status or discovered prices. The lake ships no reviewed
    terms; `ReviewedTerms` requires a hashed document so a factor can always be traced.
31. **Dividend references come from the ex-date bhavcopy.** One file per session gives every
    symbol's raw previous close, so one download serves all instruments with that ex-date.
    Its ISIN is dated evidence for identity, unlike the record's `isin` or today's list.
32. **Yahoo is `provider_adjusted`, not just split-adjusted.** Reconciliation showed Yahoo
    applies its own factors to rights issues and demergers. So on Yahoo prices the lake adds
    dividends only, refuses reviewed capital factors and still flags unresolved capital events.
33. **Empty corporate-action answers need a current listing.** Today's security master is
    used only to prove a symbol is listed today, never for past identity. A renamed symbol
    fails instead of being cached as having no actions.

34. **Observations are logged separately from records.** An empty answer is an observation
    too; deriving observation times from record rows lost it (QA found withdrawals missed and
    empty histories failing offline). One log row per observation fixes both.
35. **A withdrawal after the ex-date is unresolved, not inactive.** An executed split can't
    be un-done; NSE dropping it is more likely a data problem than a cancellation, and treating
    it as inactive would silently change the price basis.
36. **Holdings stop at an unprovable share change.** Carrying the old share count past a
    rights issue, merger or unreadable share event made later dividends look supported but
    wrong. The count becomes unknown and every later row is unresolved.

37. **Range queries skip calendar-closed days (narrows decision 18 for this query only).**
    Asking NSE for every weekend and holiday would cost about 115 extra requests a year just
    to store empty items. Closed rows come from NSE's masters and reviewed circulars, and
    session-like holiday rows are already `unknown`, so they are still fetched. `Cache` itself
    still never skips days, and `get_bhavcopy` still asks for any day it is given.
38. **Official bars are computed on read from session files, not stored per symbol.** A
    per-symbol copy would duplicate the archive, double the retention and correction work, and
    could disagree with the file it came from. The filter costs about 20 ms per session read.
39. **Literal symbols by default, strict identity by default.** A ticker is what NSE printed
    that day; following renames needs ISIN evidence, so it's `by="isin"`. Raising on a symbol
    with several ISINs (and on rows without one) makes a reused ticker or an ISIN change a
    visible decision; `identity="unresolved"` returns them labelled instead.
40. **Unknown weekends are not probed by default.** Before 2019 every weekend is `unknown`;
    probing them would cost two requests per week on every call (a 404 can't be stored as
    "closed"). They are reported unresolved instead, and the flag opts in.
41. **`available_at` is the lake's commit time.** NSE doesn't publish a time per file, and a
    session close is not proof the file was out. Commit time is conservative and matches what
    `as_of` selects.
42. **One bundle pin for files plus calendar.** A pinned bar read must not reinterpret days
    with today's calendar. A bundle references the existing per-source pins rather than adding
    a cross-source pin format to `Cache.snapshot`, and each part keeps its own retention.
43. **Zero placeholders become NaN in bars, not in storage.** Stored files stay byte-for-byte
    traceable to NSE; the query layer refuses to present a 0 as a tradable price.

44. **F&O terms come from dated files, circulars only cross-check.** A circular's rule needs
    interpretation (which maturities, which end of day); the files record what NSE actually
    loaded. Deriving lots from rules would have given FINNIFTY weeklies the wrong lot in 2024.
45. **A session's terms come from the previous session's master.** That is the file NSE says
    to load before trading; the same-dated master already holds the next session's terms.
46. **Contract identity is published terms, not underlying IDs.** Expiry and strike changes
    are new contracts linked by evidence; lot and token changes are not. Merging re-dated
    contracts would rewrite which contract a historical trade was in.
47. **Only identity columns of the F&O bhavcopy are stored (replaced by decision 54).** Prices
    belong to the later derivative-price dataset; storing them here would onboard them without
    their checks.
48. **Calculations refuse instead of defaulting.** `fo_notional` and friends raise on any
    unresolved lot, value per point or tick, and `requires_delivery` raises on unresolved
    settlement. A default of 1 or today's lot would look plausible and be wrong.
49. **Pinned dependencies fail loudly.** An expired CM bhavcopy or calendar behind a pinned or
    `as_of` spec raises `HistoryUnavailableError`; reporting it as "unavailable" dropped the
    underlying identity or expiry checks from a supposedly reproduced result.
50. **Contradictory expiry evidence nulls the last trading date, and amendments must match the
    circular's weekday.** Both were found by independent review: a confirmed close was given
    for a contract whose own files disagreed, and a wrong re-dating was labelled reviewed.
51. **The value-per-point rule is open-ended after the review horizon.** Failing closed after
    `REVIEWED_THROUGH` made every current contract's calculations raise the day after a release
    and required a code release to move the window. The rule changes only by circular, so it
    keeps applying with its own status (`contract_value_rule_unreviewed_since_window`) and a
    once-per-lake `fo_evidence_review_stale` warning, as the calendar does with
    `calendar_review_stale`. Lots, ticks and settlement still come from each day's files.
52. **A token the two files disagree on resolves from neither.** Resolving only the master's
    token picked a side of a conflict; both values now raise `AmbiguousIdentityError` and the
    spec nulls the token.
53. **Amendments reuse the specification verdict.** The amendment report and the specs judged
    expiry dates separately and disagreed (a holiday or wrong-month re-dating was `reviewed` in
    one and a conflict in the other). The report now defers to the specs' `expiry_conflict`.

54. **F&O prices are stored in the session file, with their checks (replaces decision 47).**
    Prices come from the same file as identity; a second dataset would download every
    bhavcopy twice, and snapshot datasets can't be fetched together. `Dataset.version` 2
    re-downloads older items once; `IDENTITY_VERSION` is unchanged so contract IDs are too.
    Rejected: a separate price dataset (double downloads) and teaching the cache to group
    snapshot datasets (a core change for one file).
55. **A zero settlement is a value only for an option before expiry.** It looks natural to
    accept zero only for an option expiring worthless, but real files show the opposite:
    expiring options never carry a premium in that field, while deep out-of-the-money options
    settle at 0 before expiry in every sampled year, many of them traded at 0.05-4.05. A zero
    futures settlement can't be real, so it is NaN and warned.
56. **An expiring option's settlement field is the underlying's price.** Every expiring option
    in 2024 files equals the underlying price there (0 in 2015). It is reported as
    `underlying_settlement_price`, never as the option's settlement.
57. **Raw and contract-normalised counts are separate columns.** `*_raw` keeps the file's unit,
    `*_contracts` is always contracts or null. One column labelled by unit lets a consumer
    compare mixed units without noticing; the roll rules in the second DSC-33 delivery need
    comparable open interest and must not fall back to raw values.
58. **Price-only reads skip masters and the evidence version.** Raw bars need neither; asking
    for masters cost a download per session and reported unrelated gaps, and enforcing the
    evidence version would expire price pins on every circular review. `with_specs` restores
    both.
59. **`with_specs` builds terms per session in one run.** A lot change must show on the session
    it took effect, and looping the single-day spec call would repeat the calendar, master and
    CM reads per day.
60. **A pin of an older dataset version is unavailable history.** It can't reproduce today's
    columns; `HistoryUnavailableError` is what pinned callers already handle, where a bare
    `ValueError` looked like a bad argument.
61. **A contract is unknown only after a valid session file.** Closed or unresolved days can't
    prove an identifier wrong, so the price call returns empty there; contracts seen only in a
    master are not price contracts.
62. **Master-only rows of a contracts frame are optional, not dropped.** A contract that was
    only in the master on the `find_fo_contracts` date may be in a later session file of the
    range; dropping it would hide those bars, and requiring it made the call raise. Its bars
    are returned where a file lists them and its absence is never an error.
63. **Roll maps and continuous series are computed on read, versioned by `ROLL_VERSION`.**
    They depend on the rule, the calendar evidence and the amendment report, all of which can
    be re-reviewed; storing them would freeze one interpretation. Every row and pin carries
    the version, and a pin made under another version (or before rolls existed) refuses.
64. **"N sessions before expiry" counts sessions as NSE had published them.** The window uses
    the FO calendar through `as_known_at` at 00:00 India time on the decision day; a day not
    proven closed counts as a possible session, so a roll waits until at most N sessions
    *provably* remain. Counting weekdays would ignore holidays; using today's revised holiday
    list would let a later-declared holiday move an earlier roll. Rows whose window passes
    the lake's calendar are `provisional`. 2015-2018 have no publication times (DSC-42).
65. **The open-interest crossover compares `open_interest_contracts` and needs a prior
    less-than-or-equal.** Decision 57 stands: no fallback to raw units. A lead with no
    resolved comparison before it is not a crossover, so the rule fires on an actual crossing
    (see 76 for what resets the comparison). Contract counts
    mislead across lot revisions (January 2025); that limit is documented, not patched.
66. **Decisions and targets come only from the previous session's file.** The roll session's
    bhavcopy is published after its close; letting it name the target (a contract listed only
    that day) or decide the trigger would use post-close information. It only prices the
    switch.
67. **A canonical warm-up makes rows independent of `start`.** After an expiry the holding is
    the nearest future whatever path led there, so 45 days of warm-up always reach one; without
    it, overlapping calls disagreed about contracts, rolls and PnL on the same date.
68. **Exposure is constant in underlying units; non-whole contracts are warned, never
    rounded.** Rounding would change the exposure the PnL reports; NSE itself keeps units
    across index lot conversions. Whole contracts per leg would make exposure jump at every
    roll into another lot.
69. **Continuous prices are forward-anchored per stretch.** Back-adjusting from the end lets
    later rolls change earlier levels (future information). Offsets and factors, defined on
    the holding after each settlement, let a caller back-adjust knowingly. Missing prices stay
    null; a break starts a new stretch.
70. **Continuous series and PnL are index futures only.** Stock futures change price and lot
    (or only price, for extraordinary dividends) on NSE's corporate-action adjustments; only
    the RELIANCE bonus is reviewed, so a series would show moves that never happened (DSC-43).
71. **Roll calls always read masters and check the evidence version.** Re-datings are linked
    only through the same `_fo_amendments` path as `fo_contract_coverage` (session plus master
    observations, the spec conflicts), so no second, weaker amendment rule exists.
72. **Failed files raise; identity breaks restart on explicit rows.** A partial series over a
    failed file would look complete. An absent contract, failed roll or missing successor is a
    restart row with null PnL, never a silent jump.
73. **Rolls start at 2015-01-01.** Legacy unit conventions before 2015 are unaudited (DSC-33
    evidence), so neither the range nor the warm-up reads earlier.
74. **Counts written as whole decimals are accepted; the 2005 header and futures-side spellings
    are exact aliases.** Every 2005 file wrote untraded counts as `0.0` and most spelled
    `OPTION_TYP` as `OPTIONTYPE`; rejecting either lost whole days. Fractions, exponents and a
    file with both header spellings still reject.
75. **Every valid session is a roll row, listed or not.** Skipping a session whose file lacks
    the underlying made the next decision use the session before it and bridged PnL across
    it (QA). It is now an `underlying_not_listed` break, and days with no file and no proof of
    closure are counted (`unverified_days_before`) and name the PnL gap.
76. **The OI crossover needs two consecutive resolved comparisons of the same target.** A
    "less than or equal" seen for one target and a "greater" for the next is not a crossover,
    nor is one across a session with no target, two targets with one expiry or a missing
    count: QA showed a target that vanished and came back above the held contract firing a
    roll. Any such session resets the comparison (re-datings carry it over).
77. **A roll waiting for a successor takes one when S lists it.** A latch with no target used
    to wait until the held contract expired and failed, even after a successor appeared.
78. **Roll calls refuse `as_of`.** `as_of` reproduces stored files, not the roll rules or the
    reviewed evidence of the time, so a later library could silently answer differently.
    Pins record both versions and refuse a mismatch; they are the reproduction path.
79. **`pnl_inr` is an exact `Decimal` column; `units` is bounded for sanity.** A float column
    can't promise paise at every size (QA), so `pnl_inr` is `decimal128(38, 2)` computed from
    the published prices and rounded to the paisa once. `units` is capped at 100,000,000 so it
    and `contracts_held` stay safe numbers; the cap is not what makes INR exact.
80. **`_fo_run` narrows files in the read workers.** Whole-market frames held until the end of
    a run made memory linear in the range (QA measured 4.4 GiB); narrowing on read is exact,
    since every later step filtered the same way.
81. **Roll rows carry their calendar evidence.** A session window rests on calendar rows as much
    as on session files, so their evidence, hash and lake receipt are in the row's lineage and
    `available_at`.
82. **`ROLL_VERSION` is `"2"`.** The QA fixes changed rows, columns, rules and the INR type; a
    pin made under `"1"` would otherwise be read with today's rules without saying so.
83. **Integer columns never pass through floats.** `exact_int64` builds Int64 from the values
    themselves, and the roll frames are built from object columns: a frame built from dicts,
    or an Int64 to Float64 round trip, rounded counts above 2**53 and wrapped 2**63 - 1
    negative. Bars convert open interest to contracts with integer `//` and `%`. The parser
    rejects counts beyond int64 instead of letting them wrap.
84. **An underlying listed in the warm-up is known.** Identity was checked from `start` only,
    so an underlying that disappeared on `start` raised `UnknownIdentityError` while an
    earlier start returned `underlying_not_listed` breaks for the same sessions (QA). Only
    an underlying no valid file lists from the warm-up start to `end` is unknown. Rows that
    returned before are unchanged, so `ROLL_VERSION` stays `"2"`.
85. **`get_equity_prices` is a new call; the default isn't switched here.** Changing what
    `get_stock_prices` returns would silently change existing research. The new contract
    ships first; the switch is a separate, versioned step.
86. **Coverage is per row over its request horizon.** A series-level "covered" flag would call
    a 2005 row verified because 2020 was reviewed. Each row names why it isn't verified.
87. **Approved aliases resolve rows; they never prove sessions.** An alias says what a ticker
    was, not that NSE traded that day; sessions need their own facts.
88. **Lineage IDs come from member ISINs.** A sequence number would change with fact order;
    a UUID5 of sorted members doesn't.
89. **Pins check every input they depend on.** Data, evidence facts, rule versions,
    convention, anchor and caller terms all change adjusted output; a pin that silently
    re-read any of them today would not be a pin.
90. **Yahoo defects are fingerprinted, not dated.** A quarantine keyed only on symbol and date
    would keep dropping a row after Yahoo fixed it. Matching the bad values means a correction
    turns the quarantine off by itself and is reported for re-review. The version bump to 2
    makes every installation refetch once, so no row stored before the rule escapes it.
91. **Reconciliation recomputes, it does not reread.** The DSC-44 report rebuilds every dividend
    and bonus factor from the ex-date file and checks the cumulative product, instead of
    comparing `get_equity_prices` with itself. The accepted window it reports comes only from
    approved coverage, census and identity facts, so it stays empty until those are approved,
    however well the arithmetic matches.
92. **The deprecated `get_stock_prices` keeps the adjusted meaning, and refuses loudly.** Its
    old `adjust="none"` was Yahoo's split-adjusted series, so the alias asks for
    `split_adjusted` rather than handing old callers raw closes under the same name; the
    coverage gate then raises instead of returning unverified adjustments. Yahoo-only inputs
    (BSE symbols, `quarantine`, `as_of`, Yahoo pins) raise `MigrationError` naming
    `get_yahoo_prices` instead of being ignored. The package moves to 0.2.0 because the
    default changed. This step is not meant to merge before the evidence approvals exist:
    until then every adjusted call through the alias raises by default.
93. **Every adjusted read is gated, not only the new one (QA).** `get_adjusted_prices` with
    Yahoo or caller-supplied prices now labels `action_coverage` with the same rules and
    raises by default. Gating only `get_equity_prices` left the ticket's own reproduction
    (2,347 early RELIANCE rows marked total_return with no actions) unchanged. The pure
    `adjust_prices` has no evidence and stays unlabelled; it is a building block.
94. **The coverage horizon runs between the row and the anchor in either order.** With an
    early `anchor`, later rows depend on factors and coverage after the anchor; checking only
    `(d, A]` called them verified across an unresolved rights issue. `COVERAGE_VERSION` is
    `coverage-2`, so older adjusted pins no longer reproduce, as they shouldn't.
95. **`verify` fails on a missing document only when something effective cites it.** Leads
    can be recorded before their bytes reach LFS without breaking CI, but they are listed as
    pending and can't be approved: the first approval citing a missing document fails.
96. **The alias warns with FutureWarning.** `DeprecationWarning` is hidden outside
    `__main__`, and the alias changes `close`, `symbol` and the row key, so the warning has to
    reach library callers.
97. **Holder events are dated rows, never a share-count factor.** A rights issue doesn't
    change the parent count on its ex-date; what the holder ends up with depends on what they
    did, so `holding_entitlements` needs an explicit `rights_policy` as well as reviewed
    `PortfolioEntitlementTerms`. Each receipt, payment, allotment and conversion is its own
    row naming its instrument, so cash and new instruments are visible instead of folded into
    one ratio. Anything the terms can't prove (missing subscription dates, a bonus while partly
    paid shares are outstanding) blocks the count rather than estimating it. Price terms and
    holder terms are separate types, and each side refuses the other's.
98. **Partly paid units are outstanding from allotment, and a conversion counts from the next
    ex-date (QA).** Without a conversion event the units never stop being outstanding, so a
    later bonus blocks the count instead of being applied to the parent alone. Units converted
    on an ex-date weren't held at the previous close, so they don't get that entitlement.
99. **Azure Blob Storage, not Azure Files (DSC-46).** A mounted file share would have let
    `LocalStorage` run unchanged, but `filelock` isn't dependable across machines on SMB/NFS,
    rename atomicity depends on client caching, every small JSON read becomes a chatty
    round trip, and SMB's port 445 is often blocked. A blob upload is atomic, a lease is a
    cross-machine lock, and Parquet in Blob is readable by other tools.
100. **Unusable Azure settings never fall back to disk.** Only the complete absence of
    `DSC_DATALAKE_AZURE_*` values selects the folder. A silent fallback after a typo, an
    expired SAS or an outage would write a second, diverging lake and hide it. For the same
    reason the lake never creates a container.
101. **Leases of 60 s renewed in the background, not infinite leases.** An infinite lease held
    by a crashed process stays until someone breaks it by hand; a renewed 60 s lease frees
    itself within a minute. The cost is that a holder cut off for longer can lose the lock while
    working; that is reported (`LockLostError`) rather than prevented, because aborting a commit
    half-way is worse.
102. **`.env` is read without changing `os.environ`.** Loading it into the process would leak
    secrets to child processes and other libraries, and make tests depend on import order.
    Real variables win so a deployment can override a checked-out file.
103. **Hierarchical-namespace folder markers count as folders.** On Data Lake Storage Gen2 a
    folder is a blob that stays after its files are deleted. Listing it as a folder matches an
    empty folder on disk; listing it as a file would put a fake file in every listing.
104. **`data-lake/.env` is read from any working folder (QA).** Searching only upwards from
    the working folder meant a notebook in `dsc-core/tmp/` found no `.env` and quietly used
    `~/lake-data` while code in `data-lake/` used Azure: the two diverging lakes decision 100
    exists to prevent. The nearest file is still read after it, so a closer `.env` can
    override single values, and `storage_selected` names the files so a surprise is visible.
105. **`copy_storage` refuses a non-empty target (QA).** Head pointers are copied like any
    other file, so copying an older lake over a newer one replaced the newer heads without a
    word. Merging versions isn't something a file copy can decide; `overwrite=True` is the
    explicit way to say the source wins.
106. **The test guard runs in `pytest_configure`, not an autouse fixture (QA).** Module-scoped
    fixtures are set up before function-scoped autouse ones, so they read the real `.env`;
    one calling plain `DataLake()` would have written to the real container.
107. **A futures strike is zero by value, not by spelling (DSC-47).** Three legacy F&O files
    write every number with seven decimals; matching only `0`/`0.00` threw away three whole
    days. Skipping the "bad" rows instead would have dropped every future on those days.
108. **Refused bytes are kept, by content hash (DSC-47).** Six backfill files failed with no
    trace of why, and two causes were then misdiagnosed. The cost is a little storage; the
    hash name keeps retries from multiplying it.
109. **A cut-off archive is `incomplete_download`, not `invalid_file` (DSC-47).** One status
    can't mean both "this file is wrong" and "this copy was cut off": the second must be
    retried, the first must not.
110. **A missing provider file can be reviewed, not filled (DSC-47).** Approved
    `source_file_gap` evidence can support `provider_gap_reviewed` and
    `market_files_complete_except_reviewed_gaps`. The 30-Mar-2021 candidate is unapproved,
    and the market-activity report (traded contracts only) was not ingested as a partial day.
111. **Renames are followed only through ISIN-verified hops, and pins replay them (DSC-47).**
    The rename list has no identifiers and NSE reuses tickers. Factors keep the requested
    symbol so they still join the caller's prices. Version 0.3.0: new statuses, a new
    dataset, `nse-subject-3` and `LINEAGE_VERSION` change behaviour, and every adjusted pin
    made before must be re-made (the Azure lake had none).
112. **The rename lookup fails safe (DSC-47 review).** Prices of a stock that was never
    renamed must not depend on whether NSE's rename list is stored or reachable. Without
    this, offline reads of merged-away stocks broke the moment 0.3.0 was installed.
113. **Contract-spec cutoffs select archived vintages.** The previous assumption that any
    selected prior master was public at the session open leaked later tick/lot corrections.
    Observed replay selects every file join by lake commit; source-time diagnostics require
    `replay="assume_original"`. Missing observed history cannot be excused by current gap facts.
114. **Unknown completion is an error, not an empty result.** Null F&O session hours previously
    dropped every known-at bar through a false timestamp comparison. Raise the existing
    availability error with affected dates; never invent a close or weaken retained selection.
115. **Unverified days reset OI memory.** A potentially missing session breaks consecutive
    comparisons, including calendar-unknown weekends. Check the gap before the decision file
    as well as before execution, because the OI input is lagged. `ROLL_VERSION` 3 expires older roll pins.
    Roll outputs explicitly state their retrospective archive model; settlement execution and
    historical source-byte availability remain unverified.
116. **A leased lock blob already exists.** Azure can report `LeaseIdMissing` to a concurrent
    create instead of `BlobAlreadyExists`; retry normal lease acquisition for that code only.
    Disabling overwrite and preserving the existing lease keeps mutual exclusion intact.
117. **Corporate-action observations have an intraday key.** The three fetched-together tables
    append observations so corrections and withdrawals survive later same-day refreshes. The
    earlier format remains readable. Rows already removed by a prior refresh need retained
    evidence to recover.
118. **Publication evidence must cover the fields it releases.** A record-date notice dates
    an announcement. The exact action terms require a corroborating publication or an observed
    record, and a capital-event factor needs its own reviewed terms publication. The ledger
    parser and factor version changes invalidate older adjusted equity pins.
119. **Backtest checks run on the selected, published OHLC.** Copy fields before zero
    markers and carried prices are normalized. Apply the gate after query selection, so a
    different equity series or contract cannot affect eligibility. Strict reads fail on
    unverified files, including approved provider gaps. Settlement remains valuation-only.
    The optional columns use retained raw file values, so no stored schema or pin changes.
120. **A historical closure depends on the selected calendar.** A stored empty bhavcopy
    carries no price coverage. If a newer calendar revision says the session is open,
    historical equity and F&O price reads report missing history. An earlier cutoff with
    the closed calendar still returns an empty frame.
121. **Observed factor references use the selected bhavcopy commit.** A refresh can change
    `prev_close` after a cutoff. Select both the ledger and reference vintages before computing
    the factor, and use the reference file's commit for availability. Canonical diagnostic
    adjusted reads still use the explicit source-publication path.
122. **Observed closures and trades can conflict.** Check the whole-market retained bhavcopy
    revisions no later than the selected calendar/file cutoff. Positive volume contradicts a
    closure even if a retained closure marker is newer or a query would filter out those trades.
    The conflict identifies the segment, date and archive hash. A genuinely closed day needs
    no bhavcopy. Expired revisions cannot supply either prices or a detected conflict.
123. **Price eligibility ends after the effective expiry.** For both futures and options, use
    the actual expiry from the bhavcopy when present and its published expiry otherwise.
    Diagnostic bars keep the raw values and label post-expiry rows.
124. **Observed factors bind the action and prices to the same issuer and include both commits.**
    Match the reported ISIN per action and refuse an ambiguous match. A ticker reused by a
    different issuer cannot provide the reference. Missing or invalid reference prices cannot
    apply a factor. `factors-4` invalidates older adjusted-price pins because the validity
    rules changed. The action timestamp is bounded by the selected group manifest's commit,
    which can be later than its first observation.
125. **Same-time corporate-action replies must agree on announcement bytes.** The action
    digest and counts alone cannot identify the response. The log stores the announcement
    digest in its existing evidence text so historical observations stay readable. An old
    log without the digest cannot establish an identical retry at exactly the same timestamp.
126. **A price jump the action list can't explain is an unresolved event (DSC-74).** The ledger
    trusts NSE's list, so an event NSE omits (CCAVENUE, 19-Oct-2026) left a false tenfold gain
    marked `verified`. `price_jumps.unexplained_jumps` adds an unresolved factor row for it,
    so raising, breaks, coverage and pins need no second path, and no factor is inferred. A
    large move alone never counts, because DHFL, YESBANK and ZEEL really fell; the sign is a
    restated previous close or a changed ISIN. The thresholds and the real moves behind them are
    in the module. A jump is seen only between two bars of one read: not at its first bar, not
    beyond its last bar with a later `anchor`, and not for caller-supplied prices.
    `COVERAGE_VERSION` is `coverage-3`, so older adjusted pins no longer reproduce.
127. **Unreviewed coverage warns, known problems raise (DSC-69).** With no approved
    coverage every adjusted call raised, so every caller passed `"flag"` and stopped seeing
    `unverified` rows too. The default `on_unverified_coverage="warn"` returns
    `exchange_ledger_only` rows labelled, with a warning, and still raises for `unverified`
    ones. `"raise"` keeps the strict gate of decisions 92 and 93. No evidence was approved to
    get here. A skipped action list is `unverified`: its prices were never adjusted.
128. **Prices can show that an unreviewed weekend was closed, but never verify it.** The
    reviewed circular window is 2019 to 19-Oct-2026, so every other weekend was
    `unverified_session` and default reads raised for most of history. An unchanged previous
    close is evidence that nothing traded, per stock (`weekends_closed_by_price`); it only
    lifts the row to `exchange_ledger_only`, because a session at an unchanged price looks the same.
129. **An unlisted bonus gets a warning, not a block.** On 102 applied split and bonus dates
    in the lake NSE restated the previous close on none, and a bonus keeps its ISIN, so it
    can't be told from a crash. `unlisted_gaps` marks moves of 25% or more for a person.
130. **Checks made only to warn never fail a read.** Any error is logged as
    `warning_check_failed`, and the warning says that the check couldn't be made.
131. **The backfill learns what's stored from a storage listing, not from reads.** Asking
    `get(..., cache="offline")` would read about 16 GB of F&O files to find out they are
    there, about as slow as fetching them, and the size estimate needs bytes per key anyway.
    The price is that the script knows the folder layout; see
    [The backfill script](#the-backfill-script).
132. **Every version is kept, and time is applied in one place.** A backtest at 10 November must
    not see a correction of 20 November, for any dataset. Two versions can't promise that, so
    nothing is deleted on write. `lake.at()` swaps the storage under the whole library instead of
    adding a cutoff to each call: a forgotten parameter would be silent lookahead.
133. **A lost original raises.** Where an older version was deleted, the oldest kept one is known
    to be a later correction. Returning it with a label would still put it in a backtest.
134. **`first_download` is labelled, not refused.** Ten years of files were downloaded in October
    2026, and nothing available shows what NSE changed before that. Refusing them would leave no
    history at all, so each row says which assumption it rests on.
135. **One bad stock is excluded by name only when allowed.** `max_excluded` defaults to 0 and
    `require_ready` refuses a run that left out a requested stock, so no caller loses a stock
    without asking. The limit also stops a systemic fault from passing as many bad stocks.
136. **The daily price check flags; it doesn't raise (#35).** With `on_unresolved="raise"`,
    one stock (CCAVENUE's unlinked ISIN change) failed the joint read for all, and the check
    fell back to a read per stock: about 4.5 minutes each, a day for 323. Flagged stocks are
    caught by `continuity_break` or a blocking `coverage_reason`. A read that still fails is
    halved down to the failing stocks. An unresolved event with no ex-date could put any row
    on the wrong basis, so it breaks every row (`unresolved_factor:unknown_ex_date`);
    `factors-5` and `coverage-4` invalidate older adjusted pins.
137. **A renamed stock is checked by its ISIN.** The first live run left out four stocks
    renamed inside the window (INFIBEAM to CCAVENUE, GUJGASLTD to GUJENERGY, ICICIPRULI to
    ICICILIFE, LTIM to LTM): read by symbol, their history began at the rename. A stock whose
    symbol read falls short is read again by the ISIN of its newest row. If that history is
    begins on the first session and still ends under the stock's symbol, the stock is ready.
    A read by ISIN doesn't flag an ISIN change or a late start, so the first-session test is
    what keeps a rename with an ISIN change (CCAVENUE) out, linked or not. A ready stock is
    listed in `RefreshStatus.isins` and also pinned in `isin_snapshot_id`, because a pin
    doesn't record how it was read; `snapshot_id` still holds every stock by symbol, so it is
    never missing. `read_ready_prices` reads both. A storage or connection failure of the ISIN
    read blocks the run like any other. Run records ignore fields added by newer code; deploy
    a watch machine before or with the job, since older code refuses the new fields. Known
    gap, already on main: when the stored files show a rename changed the ISIN and no link is
    approved, `other_symbols` treats the new ISIN as a new security, so the symbol read isn't
    flagged short and the stock is ready from the rename only, with a "first row" warning.

## Pilot preflight

`scripts/dsc45_pilot_preflight.py` reads retained daily F&O inventories. It
validates the input shape, records input hashes, rejects conflicting overlays
and stock/index conflicts, and keeps the original inventory unchanged. The
observations come from FUTSTK or OPTSTK rows. They are not dated stable
security identities or a complete expected session calendar. A reviewed
calendar can be provided separately for missing-session comparison. The
preflight does not validate raw prices, adjustments, or snapshot replay,
and cannot pass the full pilot.

## Planned next

S3 storage behind `Storage` (reuse `test_storage_contract.py`); managed-identity sign-in and a
local read cache for `AzureBlobStorage`; an API layer; more datasets (mutual fund NAVs and scheme list,
broker transactions, historical universes so official NSE bars can be selected without
survivorship bias); reviewed rights/demerger terms; reviewed stock-futures corporate-action
adjustments so continuous series cover stock futures (DSC-43) and point-in-time 2015-2018
calendar evidence (DSC-42), with older contract masters, stock lot revisions and settlement
schedules if they can be sourced;
an MCP server for agents. Fetching remains on demand. When one of
these lands, move it from here into the sections above.

## Kalshi native minute adapter

The [Kalshi design](kalshi-design.md) captures the decision and source contract. Unlike an equity
session dataset, a completed Kalshi UTC date groups by the start of a native minute and can
contain its terminal 00:00 candle on the following date. The physical cache remains date-range
and partitions by market key; Kalshi adds no minute-wide generalization to the core cache.
The two Kalshi datasets are one fetched-together group. Metadata observations must not be
interpreted as market facts available as of the queried candle date. See `datasets/kalshi.py` for
Arrow schemas and identity keys and `sources/kalshi.py` for schema normalization, routing,
fixture transport, and portable storage. Reserved subtree detection in `copy_storage`
runs before any copy, upholding the permission boundary even for parent-level migration.

### Crypto source and capture limits

The opt-in crypto factory in sources/crypto.py registers datasets/crypto.py with standard per-key revisions, without enabling new built-ins. It uses fixed public endpoint origins, blocks redirects, and rejects short dense grids or empty sparse captures. A completed day is UTC midnight plus five minutes. Provider history is not availability at bar-close. See [crypto pilot](crypto.md) for schemas, execution, and provider caveats.
