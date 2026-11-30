# Independent NSE replay audit

## Decision

Conditional **go for a second narrow staging capture and raw replay test**, after the calendar
endpoint repair and the gates below are verified. **No-go for research sign-off on strict
historical adjusted equities or executable futures rolls.** Passing parser and replay fixtures
does not establish live archive completeness, historical publication times, or trade execution.

Eight defects were reproduced and fixed in this checkout. A ninth finding is a material
scope limitation: archive-based roll simulations do not prove historical byte availability.
Their output now says so explicitly. No production lake was read or modified by this audit,
no NSE requests were sent by its tests, and nothing was pushed or merged.

The supplied code-only export was described as `ds-capital-group/dsc-core`, branch
`nse-pit-replay`, commit `8bc6db6`. It contained no Git metadata. A local baseline commit was
created solely for generating the review patch; it does not independently authenticate that
upstream commit. Input hashes, test output and the patch are in
[`../audit/nse-replay/`](../audit/nse-replay/).
`review.patch` uses paths relative to this `data-lake` export. From an upstream `dsc-core`
repository root, review it with `git apply --check --directory=data-lake <path-to-review.patch>`.
The reverse-apply check against this checkout passed; no upstream patch was applied.

## Findings and before/after proof

| ID / severity | API, schema or component | Reproduction before the fix | Result after the fix |
| --- | --- | --- | --- |
| A1 — High | `get_fo_prices(known_at=...)`; existing `SourceAvailabilityUnknownError`, unchanged bar columns | An archive-only lake returned two latest rows, one future and one option, but a known-now request succeeded with zero rows. Both closes were null; timestamp comparisons silently excluded them. | Missing retained close evidence raises with affected session dates. A known later close still excludes a not-yet-completed session. No close is invented and no replacement calendar is fetched. |
| A2 — High | `get_fo_contract_specs`; new keyword `replay="observed"` | Capture a 0.05 tick, then correct the prior master to 0.10. A cutoff before the correction returned 0.10. A master first downloaded in 2025 also appeared available at an October 2024 session open. | Default known-at specs select retained master, session, calendar and CM vintages at or before the cutoff. The tick remains 0.05; absent/expired history raises without fetching. Explicit `replay="assume_original"` preserves source-time diagnostics and labels the result. |
| A3 — High | Observed F&O prices/specs; `_fo_run(allow_reviewed_gaps=False)` | With a stored calendar but no session vintage, a current approved provider-gap fact turned a known-at history miss into a successful empty result. | Current gap exemptions cannot excuse missing observed vintages. The same request raises `HistoryUnavailableError`. Latest/offline coverage and pins retain their established reviewed-gap behavior. |
| A4 — High | F&O OI roll state machine; `ROLL_VERSION="3"` | A synthetic December future had 1,000 OI contracts and its January successor 500, then 2,000 on Friday. Monday after two calendar-unknown weekend days incorrectly rolled. A second fixture moving the crossover to Monday exposed a delayed Tuesday roll even after clearing only Monday's memory. | Gaps before execution D **and before its decision file S** reset OI comparison memory. Neither the Monday nor delayed Tuesday case rolls or emits a crossover trigger. Both roll maps and continuous PnL share this state machine. Version-1/2 roll pins refuse; price/spec pins keep their existing compatibility. |
| A5 — High | `NseExchangeCalendarSource`; source setting `parser_version=2` | A nonempty JSON object with `CM: []` or `FO: []` passed validation and committed inferred open weekdays. Empty clearing segments also asserted `settlement_holiday=False` on weekdays. The old guards covered an empty object only. | Empty trading segments fail and publish no calendar revision. Empty clearing segments leave weekday settlement evidence unknown while preserving valid trading evidence. Parser-version settings invalidate older current coverage. Historical pins still reproduce their selected old evidence; they do not repair it. |
| A6 — High | `LocalStorage._full_path`; no public schema change | Concurrent public equity reads resolved an ordinary root against a `\\?\C:\...` child and falsely raised “outside the storage folder.” This caused 64 baseline failures/errors, including shared roll-fixture setup failures. | Compare physically resolved root and child in the same Windows namespace, including UNC normalization, then use extended paths for I/O. Long paths and deterministic namespace-change fixtures pass; traversal remains rejected. |
| A7 — High | Azure lease creation; `AzureStorageError` contract | In Azurite, an already-leased lock blob returned `LeaseIdMissing` during a concurrent create. Workers crashed. The old test still passed because it checked overlaps without requiring every worker to complete. A deterministic create-under-active-lease fixture failed. | Only the specific lease response at 409/412 is treated as an existing lock blob. Normal acquisition waits; the lease is never overwritten or broken. Authentication and unrelated precondition errors still raise. Tests now collect futures and require all results. |
| A8 — Medium | Price-only F&O calendar planning | A 2-Jan-2024 raw-price request unnecessarily fetched an unavailable 2023 holiday list because `_fo_run` always used the prior-master calendar lookback. Both backends reproduced the unnecessary request and warning. | Raw prices consult only their requested dates. The 14-day lookback remains for specification/roll calls that need a prior master. Raw known-now replay is unchanged; the unrelated request and note disappear. |
| A9 — High limitation | Roll metadata and interpretation | Session-ordered calculations on a current or pinned archive could be read as proof that the same OI, masters and prices existed before historical execution. | Frames explicitly carry `replay="retrospective"`, `point_in_time_safe=False`, alongside `executable=False`. This corrects the claim, not the missing historical publication/execution evidence. |

A7's service-error interpretation is supported by Microsoft's
[Blob error-code reference](https://learn.microsoft.com/en-us/rest/api/storageservices/blob-service-error-codes)
and [Put Blob lease rules](https://learn.microsoft.com/en-us/rest/api/storageservices/fileservices/put-blob).
The observed failure and retest are against a local emulator; production service behavior was
not measured here.

The main new public-API fixtures are in
[`tests/test_nse_replay_audit.py`](../tests/test_nse_replay_audit.py). They run against both a
temporary local lake and, when configured, temporary Azurite containers. Every market record
in these fixtures is synthetic. The Azure create-under-lease fixture uses the real SDK and
emulator response. Raw red-test logs preserve the failing assertions separately from retests.

## Trace and control coverage

| Area | What was traced and tested | Practical limit |
| --- | --- | --- |
| Public entry points | Canonical `get_equity_prices`, legacy official equity query, `get_fo_prices`, dated contract resolution/specs, coverage, snapshots, rolls and continuous series; source parsers, cache and revision store are exercised. | No GUI, broker, trading, production ingestion or live NSE archive sampling was part of this audit. |
| Source time versus lake time | Raw observed replay chooses exact commits. Equity observed rows expose `lake_committed_at`/`replay_available_at` and leave source time unknown. Specs now choose the same vintage on all joins. | A download today cannot prove exchange availability years ago. The packaged CM next-India-day publication rule is an owner's auto sign-off, not an exchange release timestamp. Publication rules/current reviewed facts do not authenticate original archive versions. |
| Retention and corrections | For equities, futures and options: capture 10, refresh to 10.5, replay 10 at the earlier cutoff, refresh to 10.75, then require the original cutoff to fail. Stock-spec CM identity replay retains the old ISIN and fails after its revision expires. | Only current plus one previous revision per source/key/group is retained. Pins never extend it. Calendar and reference inputs may expire independently. |
| Vintage-aware joins | Corrected prior-master tick and corrected same-session CM ISIN fixtures check exact revision/identity selection. Original source-time tests now explicitly request `assume_original`. Pinned calendar/CM expiry and schema incompatibility remain covered by existing tests. | There is no global transaction across sources. Capture a bundle after ingestion and replay it; do not assume an earlier latest read was the same selection. |
| Equity identity and mappings | Reused ticker with different valid ISINs raises. An ISIN-specific query returns only its own observation. Existing tests cover aliases, series transitions, renamed ticker chains, lineage mismatches and adjusted pins. | Historical universes and comprehensive delisted/relisted issuer mappings are absent. Strict observed raw replay suppresses modern identity overlays; a symbol spanning an ISIN change can intentionally fail. |
| Corporate actions | Existing source/ledger/factor tests cover corrections, withdrawals, unknown notice time, missing reference close, split/dividend basis, unresolved capital events, holding policies and coverage gates. Normal adjusted queries remain separate from strict raw observed replay. | Canonical observed adjusted replay is refused. Ledger/factor `known_at` is a source-publication model; it alone does not select historical reference bytes or contemporaneous governance. `assume_original` diagnostics are unsuitable for strict backtest acceptance. No additional issuer census or live action reconciliation was performed. |
| Contract identity | Expired token 42 resolves to different October/November contracts. Existing tests cover exact strikes, token conflicts, re-datings, strike adjustments and prior-session master applicability. | IDs derive from published symbol/product/expiry/strike/side. No live relisting history or all-issuer contract-lifetime reconciliation was supplied. Current symbol lists cannot supply that evidence. |
| Session boundaries | Empty trading lists fail. Missing hours cannot erase known-at bars. A synthetic 27-Nov-2026 future and option with retained standard hours return unchanged at known-now, proving that the review horizon alone does not cause the reported zero-row symptom. Existing tests cover India/UTC dates, Muhurat sessions, holidays, next-session mapping and delayed completion. | Exceptions are reviewed only through 19-Oct-2026. Later regular hours remain `standard_rule_unreviewed`; weekends and special-session evidence can be unknown. The audit did not extend that window or fabricate a holiday. |
| OI versus settlements | Exact contracts versus underlying-unit normalization is checked. An untraded expiring option has no traded close or premium settlement; its 24,200 underlying settlement stays separate from 250 raw OI units / 10 contracts. Existing roll tests check prior-session OI, no same-session trigger, roll basis excluded from PnL and exact Decimal leg reconciliation. | Legacy OI lacks session lots before 2024. Settlement prices are theoretical valuation inputs, not fills. Stock-future continuous PnL remains refused; delivery schedules, costs, margin and liquidity are not modeled. |
| Missing/corrupt inputs | Failed/open-session files, rejected payloads, missing vintages, hash integrity, incompatible versions, current gap overlays and unavailable calendars are tested. Unknown weekends retain explicit unresolved status. | A reviewed provider gap documents absence; it does not supply prices. Coverage completion never certifies instrument identity, source-release timing or permitted use. |

## Test evidence

The audit installed an isolated `.venv` with `uv`; it did not add pytest to the supplied
crypto-pilot environment. Azurite was installed outside this project, bound to loopback, used
only randomly named temporary test containers, and stopped after verification.

| Run | Exact result |
| --- | --- |
| Unchanged supplied baseline, `uv run pytest --tb=short` | **949 passed, 51 failed, 14 errors, 27 skipped, 16 deselected**, 566.24 s. All failures/errors except the missing repository evidence file were Windows namespace containment failures or resulting fixture setup failures. |
| Initial independent public-API regressions | **4 failed, 6 passed**, 19.15 s: three replay defects plus an independent Windows containment failure. |
| Empty trading-segment regressions | **2 failed**, 1.26 s. |
| Current reviewed gap versus observed history | **1 failed**, 0.87 s. |
| OI regression after fixing the Windows blocker | **1 failed, 15 passed**, 28.54 s; the failure was an actual erroneous roll across an unverified weekend. |
| Initial emulator storage suite | **41 passed, 2 warnings**, 85.19 s. Both warnings were crashed lock-test workers, so this was not accepted as a clean pass. |
| Deterministic Azure create-under-lease regression | **1 failed**, 0.56 s. |
| Public replay audit on both backends plus focused lease/concurrency checks | **44 passed**, 41.31 s, no warnings. |
| Price-only year-boundary regression on both backends | Before: **2 failed**, 2.63 s. After: **2 passed, 40 deselected**, 2.63 s. |
| Delayed OI gap regression against the first fix | **1 failed, 43 deselected**, 28.88 s. The final fix follows the input's one-session lag, and all roll/audit checks are rerun against it. |
| Full suite with emulator enabled and thread exceptions promoted to failures, before the final year-boundary change | **1 failed, 1,088 passed, 16 deselected**, 472.17 s; the sole failure is the missing repository evidence archive. No thread warnings. |
| Full runnable suite after the year-boundary change, before the last OI/clearing refinements | **1,090 passed, 17 deselected**, 745.77 s, no warnings. The single known missing-archive check is explicitly deselected in this rerun, in addition to the 16 live tests. |
| Final affected-path suite after the lag-aware OI refinement | **138 passed**, 329.61 s, no warnings: all `test_fo_rolls.py` and dual-backend `test_nse_replay_audit.py` tests then present. |
| Empty-clearing regression and final calendar suite | Before: **4 failed, 44 deselected**, 17.82 s. After: **68 passed, 44 deselected**, 19.42 s: the complete calendar suite plus the four new dual-backend cases. No warnings. |
| Lint and format | `uv run ruff check .` and `uv run ruff format --check .`: passed at the last recorded check. `git diff --check` also passed. |

The final command is `uv run pytest --tb=short -W error::pytest.PytestUnhandledThreadExceptionWarning`
with `DSC_DATALAKE_TEST_AZURITE=1`. Live tests remain excluded by project configuration.
Version numbers, final counts, durations and artifact hashes are recorded in `results.json`.
The runnable rerun adds `-k 'not test_packaged_reliance_records_stay_inert_until_approved'`;
it does not alter that test or conceal its recorded failure.

One repository evidence check needs the omitted sibling
`dsc-evidences/manifests/equity.json`. Its packaged-manifest structural checks run independently,
but archive/package digest equality cannot be verified from this export. A read-only GitHub
request for that exact path at `8bc6db6` returned 404. The test was not skipped, relaxed, or
made to pass by reconstructing an archive from its package.
The README/usage/implementation relative-link check found 43 valid links and one existing
link to the omitted sibling `.github/workflows/data-lake.yml`; links between those three
documents resolve. Verification ran on Windows/Python 3.14.7, not a Linux host or production Azure.

## Calendar incident and live-data boundary

The coordinating thread reported that the old official holiday URL redirected to
`https://www.nseindia.in/api/holiday-master`, and that both 2026 trading and clearing queries
returned HTTP 200 JSON there. It also reported 3 latest and 3 observed-known-now RELIANCE rows,
6,411 latest NIFTY rows but zero observed-known-now rows for 25–27 November, and
`HistoryUnavailableError` before the retained revisions.

Those are supplied observations, not independent live verification by this audit. The parent
owns the endpoint change; this patch deliberately does not duplicate it or enable redirects,
cookies, challenge bypasses or alternative market-data sources. HTTP 200 alone is not calendar
acceptance: validate segment contents, year, hashes, reviewed exceptions and retained revisions.

A1 reproduces a sufficient mechanism for the NIFTY symptom but does not establish the cause in
the production account. Inspect the exact retained calendar and
`fo_price_coverage(..., as_of=cutoff).sessions` for `session_close_utc`, `available_at`,
`revision_id`, `file_status` and `calendar_status`. Keep an unknown completion distinct from a
genuinely empty contract selection. The new error makes this distinction visible.

## Second staging run gates

1. Apply this patch together with the separately reviewed official-host fix. Confirm the
   exact deployed source hash, `parser_version=2`, `ROLL_VERSION=3`, dependency versions and
   isolated destination. Restart older writers. This audit does not authorize a production run.
2. Use only the already authorized staging source/destination scope. Fetch the trading and
   clearing calendars from the verified official endpoint with redirects still disabled.
   Stop on denial, redirect, invalid/empty trading segment or unknown required session evidence.
   Store receipts and response hashes. Do not infer a full year's dates from an empty response.
3. Capture the agreed narrow CM/FO window. Require coverage for each required session, hashes
   for every file, native instrument/contract identity, correct F&O units, and an explicit list
   of all missing/unresolved inputs. A stale review warning is not a completed circular audit.
4. For each of cash equities, futures and options, record exact row counts and revision IDs.
   At a cutoff after capture, raw observed replay should match captured bytes, or raise a
   named evidence/history error. Zero rows must have a demonstrated selection/closure reason.
   Before ingestion, require `HistoryUnavailableError` with no download.
5. In the disposable staging lake only, correct one file/master/CM identity, prove the old
   cutoff still selects the original, then prove expiration after a second correction. Capture
   calendar/CM dependencies before choosing the cutoff; account for independent retention.
6. Replay pins after restart. Require every worker to finish, no hidden thread exceptions,
   no mixed revisions, no unreported gaps, and no changes to production data. Restore the
   missing repository evidence input before calling archive/package consistency verified.
7. Keep adjusted-equity strict replay, stock-future continuous PnL, and claims of historical
   roll execution out of acceptance. Separate work must establish action census/lineage,
   vintage-safe factor/reference joins, contemporaneous source versions, calendar exceptions,
   final settlement/delivery, and executable prices/costs before those claims can pass.

Stop if any gate fails. A second staging run passing these gates supports a bounded raw
capture/replay claim for its recorded window, not full NSE onboarding sign-off.
