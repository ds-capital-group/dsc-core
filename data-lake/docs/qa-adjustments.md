# QA plan: corporate actions, adjustment factors and total returns

Owner: Claude, data-lake owner. Requested by Devesh Shah, 2026-12-16.

**Goal:** sign off that the lake's returns are right after every kind of corporate action, carry no lookahead, and hold up across renames and ISIN changes, for daily bars now and for intraday bars when they arrive. The result is a signed QA report and a section in [`validated.md`](../validated.md).

## 1. The logic under test

### 1.1 Price factors (what the code does today)

An event with ex-date *t* has a price factor *f*. Every raw price strictly before *t* is multiplied by *f*. Source: `datasets/adjustment_factors.py`.

| Event | *f* | Volume factor |
| --- | --- | --- |
| Split, bonus, consolidation (a holder of *old* shares ends with *new*) | old / new | new / old |
| Cash dividends *D* on one ex-date | 1 − ΣD / P | 1 |
| Rights issue (approved terms) | TERP / P, where TERP = (held·P + new·S) / (held + new) | 1 |
| Demerger, merger, scheme (approved terms) | the exchange-derived factor in the approved fact | 1 |

- **P** is the raw close on the last session before *t*, from NSE's ex-date file (`prev_close`, which NSE never adjusts).
- **S** is the full issue price of the rights shares.
- **Several events on one day:** f_day = (∏ share and capital factors) × (1 − Σ(1 − f_dividend)).
- **Chaining:** C(d) = ∏ f_day over ex-dates after *d*, and adjusted(d) = raw(d) × C(d) / C(anchor). The anchor is the last bar.

### 1.2 Two ways to compute a total return

| | Formula on ex-date *t* (split ratio *k* = new/old shares) |
| --- | --- |
| **A. Cash accounting**, as CRSP and Isichenko's *Quantitative Portfolio Management* do it | r_t = (k·P_t + D_t) / P_{t−1} − 1 |
| **B. Back-adjusted prices** (the lake's `adjust="total_return"`) | r_t = k·P_t / (P_{t−1} − D_t) − 1 |

**What A means:**
- Whoever holds the stock at the close of *t−1* (the last cum day) is entitled to the dividend.
- On the ex-date the price drops by about *D*. The holder is owed *D* in cash, which arrives later.
- So the day's economic return is the price change plus the dividend. Valuing the receivable at *D* on the ex-date is the "borrow against it today, get paid later" view: cash in hand now equals the dividend.

**What B means:** B reinvests *D* in the stock at the cum close net of the dividend. It is what you get by dividing two adjacent back-adjusted prices.

**How they compare:**
- On days with no events, A = B exactly.
- On a dividend day they differ only at second order. A − B ≈ −(D/P)·r_t: a 2% dividend on a ±3% day shifts the return by about 0.06%.
- Splits, bonuses and rights give the same result in both.

**Decision (agreed by Devesh on 2026-12-16):**
- A is the lake's official total return, `get_equity_returns` (#33). It is what a holder earned.
- B stays available for adjusted price levels (charts, indicators).
- QA proves A and B agree within the second-order bound on every dividend day, and exactly on every other day.

Lookahead is not what separates A from B. In both, a day's return depends only on that day's own events, so later events never change past returns. The lookahead risk is in back-adjusted **levels**: the level for a past date changes when a later event arrives, so features built on levels (moving averages, price thresholds) must be read through `lake.at(d)`. Section 2 tests this.

### 1.3 Intraday (no intraday data in the lake yet)

The rules for when intraday bars arrive:
- **Session timing:** a corporate action takes effect at the start of the ex-date. Nothing changes mid-session.
- **Bars within one session** need no adjustment: every bar of a day is on the same basis.
- **Bars on earlier days** use the same daily factor *f* as daily prices.
- **The overnight return into the ex-date** is (k·Open_t + D_t) / Close_{t−1} − 1 in form A.
- **First bar:** the first bar's return uses the adjusted previous close, never the raw one.
- **Special pre-open sessions** on demerger ex-dates (from April 2024) set the open; the factor comes from them.
- **Tests:** the same tests as daily, run on synthetic minute bars. Bar-level returns must chain exactly to the daily close-to-close total return.

## 2. Lookahead: what can leak, and the test for each

| Leak | Guard in the lake | Test |
| --- | --- | --- |
| Using an event before it was public | every factor carries `factor_available_at`; `lake.at(d)` / `known_at` drop factors not yet public | for every event, a read at `known_at` = availability − 1 second has no factor; at availability + 1 second it has |
| Back-adjusted levels anchored today, used in a past backtest (returns are not affected; levels are) | levels read through `lake.at(d)` reproduce what was known at *d* | for 50 random (stock, *d*) pairs: returns up to *d* from today's lake equal those from `lake.at(d)` exactly, and levels from `lake.at(d)` contain no factor that became public after *d* |
| A later correction (a revised dividend or ratio) seen early | immutable revisions plus observed replay | replay the stored ledger at each revision time; the factor follows the revision that existed then |
| Terms dated after the ex-date (some rights letters) | `terms_not_yet_public` until the letter's date | already tested for RELIANCE 2020 and PEL 2018; extend to every such fact |
| Survivorship (only today's listed stocks) | security master by date | a universe read at a past date includes stocks since delisted |

## 3. Identity: renames, ISIN changes, ticker reuse

The lake handles these as follows:
- **Renames** come from NSE's `symbolchange.csv` with effective dates. `follow_renames=True` reads a renamed stock's history under its old symbol.
- **ISIN changes** (most come with face-value splits) break continuity until an approved link joins the two ISINs. 50 of 51 are linked (DSC-68); CCAVENUE is still pending.
- **Reused tickers** start a new chain only after the reuse date.

| Test | Passes when |
| --- | --- |
| every rename in `symbolchange.csv` that touches the 349 stocks (e.g. ZOMATO → ETERNAL) | the series is continuous across the effective date, with no gap and no duplicate day |
| every ISIN change | the series is continuous with the link, and breaks without it |
| a reused ticker | the old company's history never joins the new one |
| a stock queried under its old and new symbols | the same rows in both |
| mergers and delistings | the series ends on the last trading day, flagged; it is not silently cut short |

## 4. Test layers

Each layer must pass before sign-off. Heavy runs go on the Azure VM, never the laptop.

1. **Formula unit tests (synthetic, exact).** Hand-computed golden cases for:
   - every event type: split, bonus, consolidation, ordinary, special and multiple dividends on one day, rights (fully and partly paid, two-part), demerger, merger;
   - a dividend on the same day as a split (stays unresolved);
   - a dividend at or above P (stays unresolved).
   Each case checks the factor, the adjusted prices, form A, form B and the A–B bound. 31 adjustment tests exist; this adds form A and the cases they don't cover.
2. **Property tests (randomised, exact).**
   - On random synthetic histories with random events, form A returns compound to the holder's actual wealth (shares × price + cash).
   - Returns don't depend on the anchor.
   - Days with no events have adjusted return = raw return.
3. **Real-event golden set (hand-checked).** About 40 real NSE events, at least 3 of each type, each worked out by hand from the raw bhavcopy and the evidence documents. Examples: RELIANCE 2017 bonus and 2020 rights, ITC 2025 demerger, TCS buybacks (no adjustment), HDFCBANK 2019 split, TATASTEEL 2018 two-part rights, a special dividend, a stock with two dividends on one day. Expected values are frozen in the repo.
4. **Exchange cross-check (independent NSE data already in the lake).** For F&O stocks, NSE adjusts option strikes on the ex-date of every split, bonus, rights issue, demerger and large special dividend. The factor implied by the new strike over the old must match ours within a tick. This gives an independent source for most events in the 349.
5. **Market-wide scans (all 349 stocks, 2016-11 onward).**
   - **Unexplained jumps:** every adjusted daily return beyond ±20% (±10% for large caps) is explained by a real market move or flagged. None may come from a missed or wrong factor.
   - **Ex-date returns:** the distribution of ex-date returns matches that of nearby normal days. A systematic jump on ex-dates means a wrong factor.
   - **Dividend size:** dividend yields per stock per year are plausible (0–15%); outliers are reviewed by hand.
   - **Missed actions:** a large overnight raw gap with no listed action is flagged as possible.
6. **External sanity check (read-only, never stored).** For a sample of 30 stocks, our form A total return over 1, 3 and 5 years is compared with a public provider's adjusted-close return and with NIFTY 50 TRI as a reference. Gaps over 0.5% a year are explained or fixed. This is a sanity check, not evidence, so it doesn't touch the evidence rules.
7. **Lookahead and identity tests** (sections 2 and 3), on real data.
8. **Intraday tests** (section 1.3), on synthetic minute bars now and on real ones when they arrive.

## 5. Sign-off criteria

- **Unit and property tests:** pass in CI.
- **Real-event golden set and exchange cross-check:** 100% agreement, or each difference explained in writing.
- **Market-wide scans:** zero unexplained breaks.
- **Lookahead tests:** zero leaks.
- **Identity tests:** zero discontinuities on linked renames and ISIN changes.

Known open items are listed, not hidden:
- unlinked ISIN changes (CCAVENUE);
- demergers without approved terms (about 27, in progress);
- the action list coming from NSE alone (`exchange_ledger_only`, DSC-69).

Signed off in `validated.md` with the date, the code commit, the lake snapshot and the QA report.

## 6. Order of work

1. Form A (`get_equity_returns`, #33) and layers 1–2: code and tests.
2. Golden set and exchange cross-check (layers 3–4). The strike-based cross-check also supplies the demerger factors that are still pending.
3. Market-wide scans and lookahead and identity tests on real data (layers 5 and 7), on the VM after the live refresh.
4. External sanity check (layer 6).
5. Intraday rules and synthetic tests (layer 8).
6. QA report, sign-off and `validated.md`.
