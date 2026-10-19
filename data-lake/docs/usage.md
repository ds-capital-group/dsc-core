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

A new lake knows Yahoo daily prices/actions, the NSE equity security-master observations and the
NSE exchange calendar. Pass `add_built_in_datasets=False` if you only want your own.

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
  fetched-together partners. An expired pin raises `HistoryUnavailableError`.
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

### `lake.get_stock_prices(symbols, start, end, *, adjust="none", cache="normal", on_error="raise", snapshot_id=None, as_of=None)`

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
- `delete` publishes a tombstone for the dataset and its partners. Current reads miss; the
  immediately previous version remains readable until the next committed change expires it.
  This is not a permanent privacy erasure operation.
- `summary` has the columns `key, stored_from, stored_to, rows, last_fetched_at, is_current`.
  `is_current` is False when the data was stored by an older dataset version or with different
  source settings; the next `get` will fetch it again.

## Versions, snapshots and receipts

```python
# Normal fetching remains just in time.
lake.get_stock_prices("TCS", "2024-01-01", "2024-12-31")

# A pin captures currently stored keys and their fetched-together partners without a download.
pin = lake.snapshot("stock_daily_prices", keys="TCS")
info = lake.snapshot_info(pin)
prices = lake.get_stock_prices("TCS", "2024-01-01", "2024-12-31", snapshot_id=pin)

versions = lake.history("stock_daily_prices", keys="TCS")
recorded_at = versions.iloc[0]["published_at"]
same_prices = lake.get_stock_prices("TCS", "2024-01-01", "2024-12-31", as_of=recorded_at)
receipts = lake.receipts("stock_daily_prices", keys="TCS")
lake.prune("stock_daily_prices", keys="TCS")  # retry interrupted retention cleanup
```

- `snapshot(dataset, keys)` returns a 32-character snapshot ID. All requested keys are locked
  in a stable order during capture. No missing keys are fetched. Capture after preparing the
  cache, then run the research query against the pin; a separate earlier live query may have
  observed another version if someone refreshed concurrently.
- `snapshot_info(id)` returns pin metadata, including source, datasets, creation time and
  per-key group revision references. Metadata can remain after its data expires.
- `history(dataset, keys)` returns a DataFrame with `key, revision_id, published_at, reason,
  rows, receipts`, current first for each key. These are **group revisions**, not snapshot pin IDs.
- `receipts(dataset, keys)` returns a list of dictionaries containing source URI (without URL
  credentials/query/fragment), parser version, source settings, requested range/keys, received
  and verified publication timestamps, original row counts, completeness claim/evidence and
  content hashes. `payload_folder` is relative to the storage root; `payload_retained` says
  whether the archived payload files are still present. A receipt is not proof of acceptance:
  responses failing validation can have receipts but never enter a published data version.
- `prune(dataset, keys)` retries cleanup under the key lock. Successful writes already prune
  automatically. Cleanup failure after commit is logged and does not roll back published data.

**Retention is fixed: current plus one previous revision per source/key/fetched-together group.**
Each successful range fill, refresh or deletion is a commit; multiple gap fills can create
multiple revisions during one request. Unchanged monthly partitions are shared, not copied.
Older data files and original response payloads are removed after a successful publication;
pinning never extends retention. Metadata and rejected-row diagnostics remain for auditing.
Expired pins/as-of requests raise `HistoryUnavailableError` rather than downloading a substitute.
A process crash, file lock or disk error can defer physical cleanup until a subsequent successful
write or `prune`; expired versions are still inaccessible through the query API.

**Upgrading:** restart notebook kernels and other clients together before writing to an upgraded
cache. Old library processes do not understand group manifests and must not share the data root
with the new writer. Legacy caches are adopted automatically; do not hand-edit their files.

**Knowledge time is conservative.** A version is usable historically only after its local commit
and receipt time, and no earlier than a verified provider publication timestamp if supplied.
This does not manufacture provider publication history. Yahoo's verified publication time stays
unknown; downloading a 2020 bar today does not make it available to a 2020 historical query.
Legacy caches can be read without a download; pinning or the next write adopts them at the
current time, without backdating historical availability. There is no pre-migration history.
Historical reads reject incompatible `Dataset.version` values. An unchanged version must keep
the same schema, keys and transformation semantics; bump it when those change.

Related datasets publish through one atomic manifest. Dividend adjustment reads actions from
the exact revisions that produced the prices, including for live reads. If heavy concurrent
updates expire a revision before a related read, the operation fails instead of mixing versions.
Atomicity is per source/key/group, not a transaction across the whole lake or several providers.

The archive always includes the adapter's tables before normalization/checks. Adapters may
also supply `FetchResult.raw_payload`, `raw_media_type`, `source_uri`, `published_at` and
`completeness_evidence`. Yahoo archives a serialized yfinance history DataFrame; it does not
claim to retain Yahoo's original HTTP response bytes. `complete=False` rejects a response
without publishing coverage. The default True preserves the successful-response source contract;
it does not certify a complete exchange session. An empty successful answer can establish
no-data coverage, with missing completeness evidence still visible in its receipt.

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

Snapshot/as_of selection uses the existing no-fetch historical API and current-plus-previous
retention. Local knowledge starts at commit/receipt time. Earlier data revisions/pins expire,
while distinct dated observations in the current state remain ordinary dataset facts.
Raw payloads outside the two-version window are pruned even when their hashes remain on rows.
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

**Joining to prices is manual.** `get_stock_prices` still uses Yahoo tickers. To price a
resolved security, pass `f"{identity.exchange}:{identity.symbol}"` for the same date. A renamed
stock may have its whole Yahoo history under the new ticker, so check the dates you get back.

**Don't use it as a universe.** A day's list contains securities listed on that day. It doesn't
show which stocks existed in the past, and a symbol missing from a later list hasn't
necessarily been delisted. Backtests that pick stocks from today's list have survivorship bias.

**Only fix today.** `get_security_master(cache="refresh")` re-downloads today's list. Past days
can't be corrected from this source; a refresh that includes them fails and leaves the stored
data as it was.

**Coverage.** NSE mainboard equities only (series such as `EQ`, `BE`, `BZ`). SME, ETFs, BSE
and derivatives aren't included. NSE's files are public reference data; check NSE's terms
before redistributing them.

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

**What is unknown.** Circulars were reviewed for 2019-01-01 to 2026-10-19. Outside that window,
weekends, Muhurat days and holiday-list rows that describe a session are `unknown`, and
weekday hours carry `hours_basis="standard_rule_unreviewed"`. Known 2011-2018 extended sessions
have no hours. Unplanned outages without a circular are not captured. Years before 2011 have
no NSE list, so asking for them raises `FetchFailedError` and stores nothing.

**Two kinds of time.** `known_at` (also available as the pure helper `as_known_at(frame,
known_at)`) hides NSE evidence published after that moment: those rows become `unknown`, or keep
their status and lose their hours if only the hours came later. A circular is treated as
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
available_at`. You supply the scheduled expiry from the contract specification (for example
"last Tuesday of the month"); the lake does not hold contract specifications.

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
versions; only the current and previous versions can be read.

## Errors

All of these can be imported from `dsc_datalake`.

| Error | When |
| --- | --- |
| `FetchFailedError` | With `on_error="raise"`, some keys couldn't be fetched. `error.failures` maps each key to its error. |
| `HistoryUnavailableError` | A requested pin/key/historical version is absent, deleted or expired. Never causes a download. |
| `DataIntegrityError` | Stored data bytes fail hash verification, or a committed manifest is missing. |
| `UnknownIdentityError` | No proven symbol/ISIN mapping for the requested date and knowledge selection. |
| `AmbiguousIdentityError` | Several identities/series match; reconcile evidence or specify series. |
| `SessionUnknownError` | The calendar has no reviewed evidence for a day an expiry adjustment or next-session lookup depends on. |
| `CacheMissError` | With `cache="offline"`, something asked for isn't stored. |
| `SourceError` | The base class of source failures, found inside `FetchFailedError.failures`. |
| `TemporarySourceError` | A rate limit or network problem. Trying again later may work. Yahoo calls are already retried a few times before this is raised. |
| `UnknownKeyError` | The source doesn't know the key, e.g. a mistyped symbol. |
| `DataCheckError` | The fetched data failed a check, so it wasn't stored. The bad rows are saved under `_rejected/` in the data folder. |
| `ValueError` / `KeyError` / `TypeError` | The call itself is wrong: an unknown dataset, a bad symbol, missing dates, an unknown option. |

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
| INFO | `cache_miss`, `cache_refresh`, `cache_saved`, `cache_deleted`, `cache_outdated`, `cutoff_delayed` |
| WARNING | `fetch_failed`, `history_rewritten`, `cache_out_of_step`, `data_warning`, `skipped`, `calendar_unavailable`, `governance_unverified`, `calendar_review_stale`, `calendar_unverified`, `calendar_unreviewed_change` |
| ERROR | `data_rejected` |

Each record also carries the fields `event`, `dataset`, `key` and `source` (plus `rows`,
`seconds` or `missing` for some events), for anyone who wants to send logs on as JSON.

`governance_unverified` is logged once per process for each dataset whose owner and permitted
use aren't verified in the registry, which is currently every dataset. The three `calendar_*`
warnings say the calendar can't vouch for some rows: dates after the review horizon, unknown
rows, or NSE holiday-list changes nobody has reviewed. See
[Ownership and permitted use](catalogue.md#ownership-and-permitted-use) for what they mean and
how to resolve them.

`data_warning` means the data was kept but looks odd: zero volume, an open or close outside the
day's high-low range, or a close that moved more than 40% in a day. It's worth a look for small
companies, where Yahoo's data can be patchy.

## Where the data lives

```text
~/lake-data/
  <dataset>/<source>/<key folder>/
    _key.json                       key discovery metadata
    data-<YYYY-MM>-<id>.parquet       monthly immutable partitions
  _revisions/<group>/<source>/<key>/
    _head.json                      current and previous commit pointers
    <id>.json                       immutable group version metadata
    receipts/<id>/receipt.json       source provenance and payload hashes
    receipts/<id>/*.parquet          original adapter tables, while retained
    receipts/<id>/original.bin       optional adapter payload, while retained
  _snapshots/<id>.json               immutable pins; metadata only
  _locks/                           lock files
  _rejected/                        rejected-row diagnostics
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
  data until [that is resolved](catalogue.md#ownership-and-permitted-use).
- Yahoo has little data for delisted Indian stocks, so backtests over it look better than reality.
- Dated NSE equity observations support separate identity lookup. Historical rename/issuer/merger evidence and automatic joins to legacy Yahoo prices remain incomplete.
- The exchange calendar covers NSE CM and FO only. Exceptions are reviewed for 2019-01-01 to 2026-10-19; other years leave weekends and special sessions unknown, so their late sessions fall back to the fixed 18:30 price cutoff.
- Data for small companies can be patchy. The warnings point it out but can't fix it.
- v1 stores data only on this computer.
