# Data lake ownership plan

Status: **approved by Devesh, 14-Dec-2026**.

Claude owns the data lake: requirements, planning, building, releases and daily operation.
Devesh consumes the data and says what is needed, and doesn't review code or data.
What may be used in production today is in [`validated.md`](../validated.md).

## The promise

No one can promise that market data is always right: NSE publishes late, corrects files and omits
events. The promise is that **production never silently uses data that failed a check**.

- Each session ends as `ready` or `not ready`, with a reason.
- A forecast starts with `require_ready(...)` and stops when the data isn't ready.
- A stock we can't vouch for is left out by name, not served with a guess.
- Every forecast's inputs can be read again later.
- A backtest at a past moment sees only what was known then (`lake.at(moment)`). This covers every
  dataset: one without a rule for what was public when isn't offered for backtests.
- `validated.md` lists which data and dates are signed off. It is generated from measurements, and
  anything it doesn't list isn't signed off.
- The lake can move. A verified copy exists outside the current provider, and nothing but the
  storage settings depends on it.

Targets, to be measured from the first scheduled run:

| Target | Level |
|---|---|
| Ready after a session | 20:00 India time; last retry 07:30 the next morning |
| Sessions ready by 07:30 | 99% a quarter, not counting NSE outages |
| Known-bad data served as ready | 0; each case gets a written cause and a new check |
| Alert after a missed or failed run | Within 60 minutes |

## How to ask for things

| You want to | You do | You get |
|---|---|---|
| Use data | `require_ready(...)`, then `get_equity_prices(...)` with its snapshot | Checked data, or an error that says why not |
| Ask for something | One plain sentence, such as "I need Nifty 50 futures since 2018" | What you'll get, its limits and a date. Work starts unless you object |
| Report bad data | Stock, date and what looks wrong | The stock is blocked first, then investigated |
| Know the state | Nothing | A message when something is wrong, and a short weekly summary |

You are asked only about: spending money, legal or licence matters, new access, deleting data,
and a change that breaks code you already run. Each question comes with a recommendation.

## How decisions are made

Each requirement is argued from two sides before it is built: the **consumer team** (quants and
production forecasts) and the **platform team** (correctness, operations, cost). The result is
recorded on its Linear ticket. These are two roles played by Claude, so they catch blind spots
but aren't independent. A separate agent that didn't write the change reviews each PR.

The first round:

| Question | Consumer team | Platform team | Agreed |
|---|---|---|---|
| One stock is broken. Block everything? | No. 49 good stocks shouldn't wait for one | Partial data gets used without anyone noticing | Market-wide faults block all. A single-stock fault drops that stock and names it, up to a limit, and the forecast must accept it explicitly |
| A value was corrected later. What does a backtest see? | The value of that day | Keeping every version costs storage | Every version is kept. Where the original is already lost, the read fails; where it can't be known, the row says so |
| Corporate actions nobody reviewed? | Warn. We need breadth | A missed bonus looks like a crash | Research gets a warning. Production uses reviewed stocks only |
| 500 stocks or a few? | 500; small samples are biased | We can't review 500 at once | Start with about 50 liquid stocks, labelled as hand-picked, then widen in batches |
| How early? | As soon as the file appears | Files before 18:30 may not be final | Final files only, ready by 20:00. Forecasts run after that |
| NSE corrects an old file? | Give us the fix | Don't change a past result | New version for new runs; old runs keep their copy; a notice lists what changed |
| Who can write to the lake? | Fetch on demand is convenient | One query can change everyone's data | Only the refresh job writes. Everyone else is read-only |

## How it runs

1. **Refresh job** on a small always-on machine, after 18:30 India time on every weekday and announced weekend
   session. Plain code with no AI in it, retried until 07:30. It holds the only write credential.
2. **Independent check** running somewhere else, with a read-only credential. It alerts when the
   job didn't run, so a dead machine is noticed.
3. **Daily review by Claude** on a schedule: reads the result, investigates failures, reviews new
   NSE circulars and corporate actions, and opens fixes. If this step doesn't run, steps 1 and 2
   still protect production.
4. **Weekly audit:** compare a sample with a second source, re-check old files for corrections,
   test restoring a past run, and report storage and cost.

Claude doesn't run between these times. Where step 3 runs, and its account access, is settled in
phase 2.

**Releases.** Every change goes through a PR with tests, a separate review and green CI. Then it
reads the real lake without writing, then goes to the refresh machine. The previous version is kept for
rollback. A change that breaks callers gets a notice and an overlap period.

**When data is wrong:** block, alert, find the cause, fix, run again, add a check that would have
caught it.

## Plan

| Phase | Work | Finished when | Needs NSE rights |
|---|---|---|---|
| 1. Safe base | Backfill script on `main` (DSC-70); read-only credential (DSC-71); drop single bad stocks by name (DSC-76); same-day dividends (DSC-73) | Consumers can't write; one bad stock doesn't stop the rest | No |
| 2. Automation | Job, independent check, alerts and daily review, run on synthetic data (DSC-76) | A failed, late or missing run each raises an alert | No |
| 3. Trusted stocks | ISIN links (DSC-68), CCAVENUE (DSC-74) and action reviews for the first 50 stocks; freeze the sample (DSC-55) | The sample passes its gate | Not for the review; the sample's end date depends on phase 4 |
| 4. Current data | October 2016 gap, rename list, calendar and prices to date (DSC-72, DSC-67, DSC-51) | All datasets end on the same session | **Yes** |
| 5. Live trial | Scheduled runs on real data | 10 sessions in a row ready on time without help | **Yes** |
| 6. Production | Forecasts use it. Then more stocks, index membership (DSC-29) and futures | Targets above are met | **Yes** |

Phases 1 to 3 can start now. Phase 5 takes at least two weeks of trading days.

## If the cloud account goes away

Everything the lake knows is in its files, and the code talks to them through one small interface.

1. A copy outside the provider is refreshed with `mirror_storage` and proved with `verify_lake(copy, against=lake)`,
   which compares every file of every version with its recorded hash.
2. To move, mirror the copy (or the live lake) to the new place, run `verify_lake(new, against=old)` there, and
   change the `DSC_DATALAKE_*` settings. A folder on any machine works today; another cloud needs
   one new `Storage` class that passes `tests/test_storage_contract.py`.
3. The restricted Kalshi files are deliberately kept out of general copies. They have no
   backup.

## What Devesh decided, and what is open

Decided 14-Dec-2026: Claude may merge and deploy data-lake changes after green CI and a review by
a separate agent, and may approve an evidence record when two official documents agree, recorded as
approved by Claude. Anything less stays blocked. Forecasts are assumed to run before the 09:15
open on about 50 liquid stocks.

**Open: NSE rights (DSC-75); blocks phases 4 to 6.** NSE's terms, as read on 19-Oct-2026, restrict
automated collection and commercial use. Recommendation: license the feed from NSE or a vendor.
Claude prepares the comparison; Devesh signs and pays. No new NSE collection runs until then.
