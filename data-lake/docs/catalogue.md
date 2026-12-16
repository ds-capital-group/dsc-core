# Dataset catalogue and onboarding standard

The packaged `src/dsc_datalake/catalogue.json` is the machine-readable source of truth.
Read it with `from dsc_datalake import load_registry`. Loading it makes no network calls
and does not add unimplemented datasets to `DataLake`. JSON null means unknown, not accepted.

| Dataset ID | Ticket | Readiness | Dataset-specific acceptance |
| --- | --- | --- | --- |
| `security_master` | DSC-27 | Limited | Test ticker reuse, symbol changes, multiple share classes, issuer versus listing joins and delisted names. |
| `nse_symbol_changes` | DSC-47 | Limited | Chains (LTI to LTIM to LTM), reused tickers, ISIN-changed renames and renames before 22-Jun-2011 are labelled, never followed without ISIN proof. |
| `exchange_calendar` | DSC-28 | Limited | Test trading versus settlement holidays, exceptional closures, weekend/Muhurat sessions, changed hours, India date-to-UTC conversion, publication/as-of timing, cache reuse, unavailable coverage and revision retention; DST only for non-India venues. |
| `historical_universe` | DSC-29 | Proposed | Preserve additions, deletions and delistings; demonstrate historical membership without current-constituent substitution. |
| `stock_corporate_actions` | DSC-30 | Limited | Reconcile splits, dividends and other supported actions; distinguish announcement and ex-date; prohibit double adjustment. Yahoo; now the secondary comparison. |
| `corporate_action_observations` | DSC-30 | Limited | Same as above, plus renamed/reused symbols, ambiguity, duplicates, corrections, cancellations, missing dates, after-close availability, cache reuse, failures, snapshot/as_of and retention. |
| `corporate_action_observation_log` | DSC-30 | Limited | One row per observation, including empty ones; empty re-observations withdraw actions and empty histories are covered offline. |
| `corporate_action_notices` | DSC-30 | Limited | Match record-date/book-closure notices by stated date and purpose; never infer publication from an ex-date. |
| `nse_cm_bhavcopy` | DSC-30 | Limited | Raw reference closes for factors; legacy and UDiFF formats; never cache a missing file on an open or unknown session. |
| `stock_daily_prices` | DSC-31 | Limited | Reconcile a pinned bar sample and raw/adjusted basis; report gaps, delisting limits and supported granularity. Yahoo, `provider_adjusted`; not exchange raw. |
| `nse_equity_daily_prices` | DSC-31 | Limited | Official raw NSE bars from bhavcopy sessions: reconcile across the legacy/UDiFF switch, a corporate-action date, a rename and a delisted security; report session, instrument and identity gaps. A query over `nse_cm_bhavcopy`, not a stored dataset. |
| `nse_fo_contract_master` | DSC-32 | Limited | Parse NSE's end-of-day contract master; reconcile lot and token with the next session's bhavcopy and dated circulars; never cache a missing file on an open or unknown FO session. |
| `nse_fo_session_contracts` | DSC-32 | Limited | Contract identity and raw daily prices (schema v2, DSC-33) from legacy and UDiFF F&O bhavcopies; UDiFF lot and token; values stored as published. |
| `futures_specifications` | DSC-32 | Limited | Validate contract value and tick PnL, specification changes, delivery cutoffs and expiry calendars. A query over the F&O files, not a stored dataset. |
| `futures_prices` | DSC-33 | Limited | Retain daily actual contracts; version roll rules; reconcile roll-date PnL with multipliers and causal roll decisions. Daily bars of the actual contracts; rolls are `futures_roll_mappings`. A query over `nse_fo_session_contracts`, not a stored dataset. |
| `futures_roll_mappings` | DSC-33 | Limited | Causal roll maps (N sessions before expiry; open-interest crossover in contracts), continuous series and per-leg settlement PnL at constant underlying units; reviewed re-datings linked; theoretical rebalances, never executable. Index futures only for series and PnL (stock: DSC-43). A query, not a stored dataset. |
| `options_specifications` | DSC-32 | Limited | Verify expiry/strike/side, historical lot/tick changes and settlement terms. A query over the F&O files, not a stored dataset. |
| `options_prices` | DSC-33 | Limited | Reconcile daily active/expired calls and puts; distinguish traded premium, settlement and missing/untraded contracts. A query over `nse_fo_session_contracts`, not a stored dataset. |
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
timestamps. Intraday/tick feeds and intraday resampling are deferred. The DSC-33 daily F&O
bars and the futures roll mappings are delivered as queries over the stored session files.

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
| `nse_symbol_changes` | Unassigned | Unverified. Public NSE file; firm-use and redistribution rights not accepted. | A rename NSE adds is seen only when someone reads the list again; an old observation can't name it. |
| `exchange_calendar` | Unassigned | Unverified. Public NSE holiday lists and circulars; no displayed charge; redistribution rights not accepted. | A newly announced holiday, special session or hours change is never reviewed. Dates after the review horizon stay unverified, so a backtest could trade on a closed day or at wrong hours. |
| `corporate_action_observations`, `corporate_action_notices`, `corporate_action_observation_log`, `nse_cm_bhavcopy` | Unassigned | Unverified, and restricted by NSE's terms (below). | Nobody reviews rights/demerger terms, so those events stay unresolved; nobody re-observes symbols, so corrections are found only when someone happens to ask. |
| `nse_equity_daily_prices` | Unassigned | Unverified, and restricted by NSE's terms (below). Public download of the archives does not establish permission for automated collection, backtesting (simulation) or redistribution. | Nobody re-runs the reconciliation or widens the audited window; NSE file corrections are only picked up by a deliberate `cache="refresh"`. |
| `nse_fo_contract_master`, `nse_fo_session_contracts`, `futures_specifications`, `options_specifications` | Unassigned | Unverified, and restricted by NSE's terms (below). | Nobody reviews new lot revisions, expiry changes or corporate-action adjustment circulars, so later amendments show as `unexplained` and FINNIFTY/MIDCPNIFTY/NIFTYNXT50 expiry rules stay unchecked. |

**NSE's own terms restrict this use.** Read on 19-Oct-2026 (page hashes in
[the DSC-30 sample](evidence/dsc-30-corporate-actions-sample.json)):

- The [Terms of Use](https://www.nseindia.com/static/nse-terms-of-use) prohibit "any systematic
  or automated data collection activities (including scraping, data mining, data extraction and
  data harvesting)", reproduction or redistribution without prior written permission, and use
  "for any gaming, virtual trading or simulation activities".
- The [copyright policy](https://www.nseindia.com/static/nse-copyright) allows download "for
  personal, non-commercial or educational purpose" with acknowledgement.
- The [data policy](https://www.nseindia.com/static/market-data/nse-data-policy) licenses
  commercial market data through NSE Data and forbids subscribers to redistribute.

This applies to every NSE source in the lake, including the existing calendar and security
master. On-demand, cached, identified requests reduce load but don't make automated collection
or backtest (simulation) use permitted. The lake doesn't bypass anything: no cookies, browser
impersonation or retry around a 401/403. Whether this use is allowed, or needs an NSE Data
licence, is an owner decision that is **not made**.

**Corporate-action maintenance an owner must take on:** review and record `ReviewedTerms`
(with document hashes) for rights issues, demergers and mergers that matter to research;
decide when symbols are re-observed to pick up corrections; re-run
`examples/corporate_actions_reconciliation.py` and review its differences.

**F&O evidence maintenance an owner must take on:** review new F&O circulars (lot revisions,
expiry-day changes, corporate-action contract adjustments), add them to
`sources/nse_fo_evidence.py` with their hashes, move `REVIEWED_THROUGH` and bump
`FO_EVIDENCE_VERSION`; re-run `examples/nse_fo_contracts_reconciliation.py`.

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
| `fo_evidence_review_stale` | F&O specs cover sessions after `REVIEWED_THROUGH` in `sources/nse_fo_evidence.py`: the value-per-point rule still applies, but new lot, expiry or contract-value circulars haven't been reviewed. |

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

Yahoo daily prices/actions, NSE security observations, the NSE exchange calendar, NSE
corporate-action evidence, NSE bhavcopy files, official NSE equity bars built from them and the
NSE F&O contract files with the specifications built from them are callable; the other entries
are specifications. `historical_universe` has a schema, checks and a query function
(`index_membership.members`) for caller-supplied events, but no source or data, so it stays
Proposed. Current symbols
are not stable instrument IDs. `fetched_at` is receipt time, not publication time.
`Dataset.version` is a schema/semantic compatibility version, not a historical revision ID.
The library supports response receipts, atomic group manifests, monthly partitions and
`snapshot_id`/`as_of` reads with every version kept. Historical knowledge is local
and conservative; provider publication history, identities, coverage and reconciliation still
need dataset acceptance. Pins work until their group revision is pruned.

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
in full for 2019-01-01 to 2026-12-16 (2019-2023 with a second, wider subject pass; 2026-10-19 to 2026-12-16 read subject by subject, see [the 2026-12-16 review](evidence/calendar-review-2026-12-16.md)). Inside that window, annual lists reconcile exactly with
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

## DSC-30 corporate-action slice

An auditable ledger from official NSE records: each symbol's corporate-action list and its
action-related announcements, observed at most once per India day on demand and stored as raw
records with hashes. The ledger (issuer-level actions, security-level entitlements, revisions,
withdrawals, availability) and the factors are derived on read under `PARSER_VERSION` and
`FACTOR_VERSION`. Dividend references and ex-date ISINs come from the official CM bhavcopy of
the ex-date session; prices are never overwritten. Conventions, price basis and portfolio
accounting are described in [the usage guide](usage.md#corporate-actions-and-adjustment-factors).

**What the sample shows** ([evidence](evidence/dsc-30-corporate-actions-sample.json)): four
symbols (RELIANCE, HDFCBANK, TATASTEEL, ITC), ex-dates 2005-05-12 to 2026-06-19, factors for
2017-2026 against 56 bhavcopy files. Every split/bonus factor matches NSE's ex-date close over
previous close within the day's market move. HDFCBANK's Yahoo closes convert back to NSE raw
closes exactly. For the other three, all Yahoo differences come from rights issues and demergers
that Yahoo adjusts with its own factors and the ledger leaves unresolved. A renamed symbol
(TATAMOTORS) fails without coverage; an action-free current listing (ETERNAL) is accepted.

**Technical and data gaps:** coverage is only what was requested; NSE serves history under the
current symbol only and gives no publication time on action records, no payment dates and no
event-time ISIN or face value. Rights, demergers, mergers, capital reductions, delistings and
percent dividends need reviewed terms (none are recorded). Availability before the lake's first
observation relies on record-date/book-closure notices matched by text. BSE filings and issuer
documents were not reconciled. F&O contract adjustments are out of scope.

**Ownership and permitted-use gaps** are separate and unresolved: no owner, and NSE's terms
restrict automated collection and simulation use ([above](#ownership-and-permitted-use)).

Readiness stays Limited for all four entries.

## DSC-31 official NSE equity bars slice

`get_nse_equity_prices` returns official, unadjusted NSE CM daily bars for symbols, ISINs or
lake instrument IDs over a date range, built on read from the shared `nse_cm_bhavcopy` session
files (one download per session, reused by every instrument). `nse_equity_coverage` reports
each day's calendar status and file outcome, each instrument's presence, identity status and
first/last observed dates. `snapshot_nse_equity_prices` pins the session files and the CM
calendar together. Columns, policies and errors are in
[the usage guide](usage.md#official-nse-daily-equity-prices).

**What the sample shows** ([evidence](evidence/dsc-31-nse-equity-prices-sample.json)), from
real NSE and Yahoo records downloaded on 19-Oct-2026:

- 17 query sessions from 10-Jul-2023 to 9-Apr-2025. RELIANCE, TCS, INFY and HDFCBANK on
  3-9 Jul 2024 (three legacy and two UDiFF sessions): every price, volume and trade count
  equals NSE's separately published `sec_bhavdata_full` report, and turnover matches its
  lakh figures within their 0.01-lakh rounding. Every close and volume equals Yahoo's after
  undoing Yahoo's own split factors (24 closes, 24 volumes). On 5-Jul-2024, the one session in
  both formats, all 2,775 rows agree except one `LAST` written as `0` (legacy) versus blank
  (UDiFF).
- RELIANCE's 1:1 bonus (ex 28-Oct-2024): raw previous close 2,655.70, ex-date close 1,334.35,
  flagged `large_move` and left unadjusted; the existing factor engine gives a split-adjusted
  1,327.85 for 25-Oct.
- ZOMATO to ETERNAL (NSE `symbolchange.csv`, effective 9-Apr-2025): `by="isin"` follows
  INE758T01015 across the change; the literal symbols stop and start on the right sessions.
- HDFC (INE001A01036): present in valid files to 12-Jul-2023, absent from 13-Jul-2023 while
  HDFCBANK continues; reported as absent, not as a delisting date.
- A 12-file audit from 2005 to 2026: ISIN and trade counts start on 22-Jun-2011, turnover is
  rupees in every year and format, and no audited file had zero-volume rows. Across all 27
  stored files, the only open/close-outside-range rows were three `T0` (T+0) rows.

The same NSE publisher produced both the bhavcopy and `sec_bhavdata_full`, so that check is
consistency between NSE products, not independent proof. Yahoo is independent but applies its
own adjustments. Another parse of the same zip would prove nothing and is not counted.

**Technical and data gaps:** coverage is only what was requested; 2015 to today is a target
for further auditing (about 2,900 sessions), not a verified claim. Equity classification reads
ISIN digits, not a verified instrument master. Bars before 22-Jun-2011 have no ISIN. Calendar
evidence before 2019 leaves weekends unknown (not probed by default), and before 2011 every day
is unknown. NSE's publication time per file is not recorded, so `available_at` is the lake's
commit time. Identity checks only see the requested range, and there is no historical universe.

**Ownership and permitted-use gaps** are unresolved: no owner, and NSE's terms restrict
automated collection and simulation use ([above](#ownership-and-permitted-use)); being able to
download the archives does not grant those rights. Readiness stays Limited.

## DSC-32 F&O contract specifications slice

`find_fo_contracts`, `resolve_fo_contract`, `get_fo_contract_specs`, `fo_contract_coverage` and
`snapshot_fo_contracts` give NSE index and stock futures and options terms per session, from
two stored whole-market files per session (the previous session's contract master and the
session's F&O bhavcopy) and hand-reviewed, hash-pinned circulars. Columns, statuses and
policies are in [the usage guide](usage.md#nse-futures-and-options-contracts).

**What the sample shows** ([evidence](evidence/dsc-32-fo-contracts-sample.json)): the NIFTY
and BANKNIFTY futures pilot and a RELIANCE future, call and put resolve fully on 25-Oct-2024;
the BANKNIFTY re-dating (Feb/Mar 2024), the NIFTY April 2024 lot change and the RELIANCE 1:1
bonus are detected token by token with exact boundaries and linked to their circulars; a
reused token stays two contracts; the Tuesday-expiry rule and a holiday-moved 2026 schedule
match; a 2015 legacy session gives identity and prices but no terms. In six sessions every bhavcopy contract
matched its prior master's lot and token, and all 16 circular hashes matched on download.

**Technical and data gaps:** no contract master before 5-Feb-2024 was found, so earlier lot,
tick and settlement are unresolved; UDiFF session lots start 1-Jan-2024. Weekly option cycles,
FINNIFTY/MIDCPNIFTY/NIFTYNXT50 expiry rules, stock lot revisions and most stock adjustments are
not reviewed. Final settlement dates, delivery schedules, margins and the 2026 closing-auction
expiry cutoffs are not ingested. `PrtdToTrad` semantics are unverified. Only sampled sessions
were audited.

**Ownership and permitted-use gaps** are unresolved as for every NSE source
([above](#ownership-and-permitted-use)). Readiness stays Limited for all four entries.

## DSC-33 F&O daily prices slice

`get_fo_prices`, `fo_price_coverage` and `snapshot_fo_contracts` pins give official daily
bars for NSE index and stock futures and options, including expired contracts, from the stored
session bhavcopies (`nse_fo_session_contracts`, schema v2). Columns and policies are in
[the usage guide](usage.md#nse-futures-and-options-daily-prices).

**What the sample shows** ([evidence](evidence/dsc-33-fo-prices-sample.json)): on 28 and
29-Feb-2024 NSE's legacy and UDiFF files list the same contracts with identical prices,
settlement, contracts traded and open interest; UDiFF turnover is legacy turnover x 100,000;
open interest is in underlying units. The NIFTY October 2024 future reads through its expiry
with lot 25 proven each session; its 24500 call and put show the underlying's settlement price
in the option's settlement field on expiry; the April 2024 NIFTY lot change and the October
2024 RELIANCE bonus show on the right sessions; deep out-of-the-money options carry settlement 0
before expiry in every sampled year; every sampled June week 2015-2026 has its files; a
restarted lake and a pin read the same bars.

**Technical and data gaps:** a sample only; legacy units before 2015 unaudited; open interest
in contracts needs a session lot (UDiFF, from 2024); option turnover is notional; final
settlement prices beyond the expiry-session field are not ingested.

**Ownership and permitted-use gaps** are unresolved as for every NSE source. Readiness stays
Limited for `futures_prices` and `options_prices`.

### `futures_roll_mappings` (DSC-33)

Built on read from the futures rows of the session files, each session's prior contract
master, the FO calendar as published by each decision day and the reviewed amendment report.
A decision for session D uses only the previous session's file; D's file prices the switch.
The [rolls sample](evidence/dsc-33-fo-rolls-sample.json) recomputes every case from the raw NSE
CSVs: the NIFTY October to November 2024 rolls with per-leg PnL equal to raw settlements and to
`fo_notional`, the October 2024 and January 2025 open-interest crossovers, a 25-lot into 75-lot
roll, the April 2024 lot conversion, the BANKNIFTY re-datings of 29-Feb-2024 and 1-Jan-2025, a
2015 legacy roll, 2018 against 2019 windows, start and end invariance, an offline restart and a
pinned read.

**Gaps:** theoretical settlement rebalances only (no fills, costs, margin or delivery);
continuous series and PnL for index futures only until stock-futures adjustments are reviewed
([DSC-43](https://linear.app/devesh-shah/issue/DSC-43)); 2015-2018 session counts are
conservative until calendar publication evidence exists
([DSC-42](https://linear.app/devesh-shah/issue/DSC-42)); open-interest rolls before 2024 fall
back to the expiry rule. Readiness stays Limited.

### Kalshi market observations and minute candles (Limited)

The native Kalshi path is separate from NSE and is not loaded by default. It has synthetic
fixture validation only and no claim of historical coverage, production provider reconciliation
or case-wide usage rights. Live capture requires API and destination-storage permission under the
[Kalshi Developer Agreement](https://kalshi-public-docs.s3.amazonaws.com/Kalshi-Developer-Agreement.pdf)
and any applicable written permission. See the [adapter design](kalshi-design.md).
