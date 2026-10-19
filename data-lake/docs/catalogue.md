# Dataset catalogue and onboarding standard

The packaged `src/dsc_datalake/catalogue.json` is the machine-readable source of truth.
Read it with `from dsc_datalake import load_registry`. Loading it makes no network calls
and does not add unimplemented datasets to `DataLake`. JSON null means unknown, not accepted.

| Dataset ID | Ticket | Readiness | Dataset-specific acceptance |
| --- | --- | --- | --- |
| `security_master` | DSC-27 | Limited | Test ticker reuse, symbol changes, multiple share classes, issuer versus listing joins and delisted names. |
| `exchange_calendar` | DSC-28 | Limited | Test trading versus settlement holidays, exceptional closures, weekend/Muhurat sessions, changed hours, India date-to-UTC conversion, publication/as-of timing, cache reuse, unavailable coverage and revision retention; DST only for non-India venues. |
| `historical_universe` | DSC-29 | Proposed | Preserve additions, deletions and delistings; demonstrate historical membership without current-constituent substitution. |
| `stock_corporate_actions` | DSC-30 | Limited | Reconcile splits, dividends and other supported actions; distinguish announcement and ex-date; prohibit double adjustment. |
| `stock_daily_prices` | DSC-31 | Limited | Reconcile a pinned bar sample and raw/adjusted basis; report gaps, delisting limits and supported granularity. |
| `futures_specifications` | DSC-32 | Proposed | Validate contract value and tick PnL, specification changes, delivery cutoffs and expiry calendars. |
| `futures_prices` | DSC-33 | Proposed | Retain daily actual contracts; version roll rules; reconcile roll-date PnL with multipliers and causal roll decisions. |
| `options_specifications` | DSC-32 | Proposed | Verify expiry/strike/side, historical lot/tick changes and settlement terms. |
| `options_prices` | DSC-33 | Proposed | Reconcile daily active/expired calls and puts; distinguish traded premium, settlement and missing/untraded contracts. |
| `earnings_events` | DSC-34 | Proposed | Preserve original schedules and revisions; test after-close/weekend availability and uncertain timestamps. |
| `fundamentals` | DSC-35 | Proposed | Preserve filings and amendments; distinguish fiscal period from availability; test restatement queries and issuer joins. |
| `analyst_estimates` | DSC-36 | Proposed | Verify historical consensus rights and snapshots; match estimates to released actuals using prior knowledge only. |
| `classifications` | DSC-37 | Proposed | Preserve taxonomy changes, unknowns and historical reclassifications; test as-of joins and neutrality diagnostics. |
| `benchmarks` | DSC-38 | Proposed | Validate compounding, dividends, missing periods and market fit; distinguish vendor factors from derived factors. |
| `fx_funding` | DSC-39 | Proposed | Test inverse pairs, currency valuation, publication lags, nontrading days and annualization; distinguish proxy from executable funding. |
| `liquidity_execution` | DSC-40 | Proposed | Use causal windows; version fees and borrow histories; test units/participation; label proxy costs and unavailable short capacity. |
| `derived_risk` | DSC-41 | Proposed | Test causal windows, missing assets, covariance symmetry/PSD, shrinkage and stability; preserve upstream lineage and multipliers. |

## Initial price scope

Daily (1d) observations only across instrument classes, initially NSE equities, futures and
options, including expired contracts. Prefer public NSE CM/F&O date/segment archives, audit
coverage/rights and parse both legacy/UDiFF formats. Download on demand and reuse each file
across instruments; no daily refresh. Reference/events retain native validity and availability
timestamps. Intraday/tick feeds and intraday resampling are deferred. Proposed option entries
extend DSC-32/33; they are not executable source integrations.

## Common acceptance gate

Registry states are Proposed, Evaluating, Sampled, Validated, Ready and Limited.
They describe dataset suitability independently of Linear workflow state. Changes can move
backward when evidence fails. Limited requires explicit prohibited uses.

For every dataset, confirm owner, provider rights/cost, market/universe and per-key history;
define schema, keys, units, price basis, calendar, observation frequency, publication latency,
effective time, knowledge time and missing-data policy. Record storage, schema version,
immutable snapshot/revision, lineage and the Python consumer interface.

Ready requires resolved metadata and evidence references for `owner`, `rights`, `coverage`,
`reconciliation`, `quality_checks`, `snapshot_reproduction` and `as_of_query`. Reconcile a
representative sample, reproduce a pinned read after a provider correction, and demonstrate
that historical queries cannot see corrections received later. The loader checks structure;
a reviewer must verify the reports and referenced artifacts. A URL alone is not proof.

All sources without accepted evidence remain Proposed or Limited. No source integration,
historical coverage, licensing decision or Ready status is implied by this inventory.

## Ownership and permitted use

**No callable dataset has a named owner or a verified permitted use.** This doesn't change any
values the lake returns. It decides who keeps the data correct and whether it may be used for firm
research, trading or sharing. Until it's resolved, treat every dataset as personal research data.

| Dataset | Owner | Permitted use | What goes wrong without an owner |
| --- | --- | --- | --- |
| `stock_daily_prices`, `stock_corporate_actions` | Unassigned | Unverified. Yahoo Finance terms allow personal use; yfinance is unofficial. | Provider changes and rewritten history go unnoticed beyond the automatic overlap checks. |
| `security_master` | Unassigned | Unverified. Public NSE files; firm-use and redistribution rights not accepted. | Today's list is observed only when someone asks for it; history has gaps. |
| `exchange_calendar` | Unassigned | Unverified. Public NSE holiday lists and circulars; no displayed charge; redistribution rights not accepted. | A newly announced holiday, special session or hours change is never reviewed. Dates after the review horizon stay unverified, so a backtest could trade on a closed day or at wrong hours. |

**Calendar maintenance an owner must take on:**

1. When NSE publishes the next year's holiday list (each December), add it to `ANNUAL_LISTS` in
   `sources/nse_calendar_evidence.py` with the circular hash.
2. For every circular announcing a late holiday, holiday change, special or Muhurat session,
   hours change or expiry change, add the entry, citing its reference and SHA-256.
3. Re-run the circular-index audit described in
   [the calendar sample](evidence/dsc-28-calendar-sample.json) up to the new date. Then move
   `EXCEPTIONS_REVIEWED_THROUGH` forward and bump `EVIDENCE_VERSION`. The version bump makes
   stored calendar coverage refresh on the next request.
4. Extend `EXCEPTIONS_REVIEWED_FROM` backward the same way to cover 2011-2018.

**What the code logs while this is unresolved** (all WARNING, each with an `event` field):

| Event | When |
| --- | --- |
| `governance_unverified` | Once per process per dataset, when it's added to a lake and the registry lacks `owner`, `license`, `rights` evidence or Ready status, or has no entry at all. |
| `calendar_review_stale` | Calendar rows dated after `EXCEPTIONS_REVIEWED_THROUGH` are returned: nobody has reviewed circulars for those dates. |
| `calendar_unverified` | Calendar rows are `unknown` (once per year per lake). |
| `calendar_unreviewed_change` | NSE's live holiday list disagrees with the reviewed evidence (an unexplained holiday or a conflicting annual list): new information nobody has incorporated. |

**To resolve:** name an owner, and record the permitted use after checking the provider's terms.
Then set `metadata.owner`, `metadata.license` and an `evidence.rights` report reference in
`catalogue.json`. `governance_unverified` stops only for a Ready entry, which also needs the
other Ready evidence. A reviewer must check the referenced reports; the loader only checks
that they're present.

## Just-in-time ingestion

Fetch when a requested dataset/source/key/range is missing. Recheck under the item lock,
validate the result, persist the data and coverage, and reuse it across future requests and
process restarts. Partial overlaps fetch only uncovered intervals for independent-range
datasets. Cached age alone does not trigger a fetch. There is no daily refresh job.
An explicit refresh is a deliberate correction operation; age revalidation is opt-in.

Yahoo split-adjusted history needs overlap comparisons and continuity gap filling on a miss.
A detected revision can replace the whole stored span; otherwise old/new price bases could
be mixed. This provider-specific integrity cost does not cause downloads on a cache hit.
Prices and actions continue to share source calls. Future strict gap-only adapters must
provide a stable basis or versioned snapshots rather than dropping these integrity checks.

A successful no-data response can be cached under the source contract; a failed request
cannot establish coverage. Neither an empty response nor cache coverage is reconciliation
evidence that an exchange session or universe is complete. Receipts record completeness claims
and evidence; Yahoo completeness proof remains unknown. Events and future schedules need
event/knowledge-time policies before ingestion;
they must not inherit daily-price clipping or settlement rules.

## Current implementation boundary

Yahoo daily prices/actions, NSE security observations and the NSE exchange calendar are callable; the other entries are specifications. Current symbols
are not stable instrument IDs. `fetched_at` is receipt time, not publication time.
`Dataset.version` is a schema/semantic compatibility version, not a historical revision ID.
The library supports response receipts, atomic group manifests, monthly partitions and
`snapshot_id`/`as_of` reads with current-plus-one-previous retention. Historical knowledge is local
and conservative; provider publication history, identities, coverage and reconciliation still
need dataset acceptance. Pins expire when their group revision leaves that two-version window.

`metadata.schema` lists required fields for proposed datasets, not an implemented typed schema.
The Yahoo/security-master entries list their actual v1 columns; the linked tickets own stable IDs and timestamp extensions.


## DSC-27 initial identity slice

Current NSE mainboard list observations have ISIN-scoped security IDs and separate venue-listing
IDs. Original equity-list, symbol-change and company-name-change files are archived in each
receipt. Change records lacking ISINs remain unresolved evidence; they do not establish ticker
continuity by themselves. Issuer/delisting fields stay null. Current observations are valid for
their observed date only; missing historical days fail explicitly. Dated observations already
stored survive later removals, without becoming evidence of a delisting date.

See [the identity guide](usage.md#equity-identities-and-dated-reference-observations) and
[initial live sample](evidence/dsc-27-initial-sample.json). Stable issuer relationships,
historical alias/ISIN-change backfill, notices/delistings and automatic price joins remain
pending. This is Limited onboarding, not completion of the DSC-27 acceptance gate.

## DSC-28 exchange calendar slice

NSE CM and FO sessions per India date come from NSE's public trading- and clearing-holiday
masters (2011 onward), fetched per year on demand, combined with hand-reviewed circulars
pinned by SHA-256. Exceptions were audited through the NSE circular index for 2011-2026 and read
in full for 2019-01-01 to 2026-10-19 (2019-2023 with a second, wider subject pass). Inside that window, annual lists reconcile exactly with
the masters once late holidays and special sessions are applied (see the
[calendar sample](evidence/dsc-28-calendar-sample.json)). Two master errors are corrected
from circulars: a Saturday live session listed as a holiday and an omitted Muhurat weekday.

Regular hours follow dated rules only: 09:15-15:30 from 18-Oct-2010, a 15:35 CM / 15:40 FO
close from 3-Aug-2026, and SEBI-announced 15:40 / 15:45 from 7-Dec-2026 (after the review
horizon). Rows carry separate NSE publication times; `known_at` hides later evidence and
`as_of` selects the lake's revisions. Outside the window, weekends, Muhurat days and
session-like rows are unknown, recorded 2011-2018 exception notices have no timings, and
publication times are null. `daily_completeness` distinguishes closed sessions, publication
delay and missing bars without inferring instrument suspension.

For NSE symbols, daily prices now wait for the CM session close plus a 3-hour publication lag
on top of the fixed 18:30 cutoff, so a Muhurat evening bar is not cached mid-session. Session
evidence can only delay completeness. `expiry_session`/`adjust_expiry` return the actual
expiry session for a scheduled FO expiry. They use four circular-confirmed adjustments
(22-Jan-2024, 20-May-2024, 25-Dec-2025, 31-Mar-2026) and otherwise the previous regular session.

`next_session` maps an event's publication time to the first session opening after it. The
after-close earnings acceptance test shows Friday-evening results never trade at Friday's close.

Readiness stays Limited: owner and rights are unresolved (see
[Ownership and permitted use](#ownership-and-permitted-use)), 2011-2018 sessions are not reconciled
(their late sessions keep the fixed cutoff), unplanned outages without circulars are not
captured, and real earnings timestamps await DSC-34. See the
[calendar guide](usage.md#exchange-calendar-and-trading-sessions).
