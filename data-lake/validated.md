# What is validated for production

Generated 2026-12-15 by `scripts/write_validated.py` from the lake as stored, with `dsc_datalake` 0.5.0. Don't edit by hand: rerun the scripts ([how](#how-this-is-made)). Anything not listed as signed off isn't.

**Usage rights are not settled.** NSE's terms restrict automated collection and use for simulation (DSC-75). These sign-offs are about whether the data is correct, not whether it may be used.

## Signed off

| Data | Signed off | Sessions passed | Other sessions |
| --- | --- | --- | --- |
| Equity daily files (`nse_cm_bhavcopy`): raw OHLC, volume, ISIN | 2016-11-01 to 2026-11-27 | 2498 | missing 449 |
| F&O daily files (`nse_fo_session_contracts`): every contract, raw prices, OI | 2016-10-26 to 2026-11-27 | 2513 | missing 434, known_gap 1 |
| F&O contract masters (`nse_fo_contract_master`): lot, tick, settlement terms | 2024-02-05 to 2026-11-27 | 698 | none |

**Reads end at 2026-11-06.** `get_equity_prices`, `get_fo_prices` and `lake.at()` need the exchange calendar, which is stored only to 2026-11-06. Files after that passed their checks, but reads that reach them fail until the calendar is extended (DSC-72).

Every stored session was read and checked, not a sample. A session passes when its file
is whole and agrees with itself and its neighbours:

- prices are positive, and open and close lie within the day's low and high;
- turnover divided by volume lies within the day's range (columns or units not mixed);
- the previous close NSE prints equals the close stored for the session before (no
  missing or stale session); NSE restates it only on corporate-action days;
- one row per stock and series, or per contract, all for the right date; valid ISINs;
- the row count is close to that of the sessions around it;
- F&O: no contract after its expiry; the nearest stock future settles within 10% of the
  share (a few distressed stocks really don't). Open interest is checked separately:
  less its change, it must equal the previous session's.

Limits are in `dsc_datalake/validation.py`. A session fails when any check is over its limit; one failing or missing session ends the signed-off range.

Calendar: every NSE open day must have a file. Days the calendar can't settle count only
when a file with rows is stored.

## Exceptions

- **nse_cm_bhavcopy** missing before the signed-off range: 2015-01-01 to 2016-10-28 (449).
- **nse_fo_session_contracts** missing before the signed-off range: 2015-01-01 to 2015-12-31 (246), 2016-01-19 to 2016-10-25 (188).
- **nse_fo_session_contracts** stored before the signed-off range but cut off by the gap after them: 2016-01-01 to 2016-01-18 (12).
- **nse_fo_session_contracts** 2021-03-30: NSE's own file is missing (a 404); recorded as an approved known gap. Reads report the day as `provider_gap_reviewed`.
- **Open interest only**: on 2016-10-26, 2019-07-30, 2019-07-31, 2019-08-01, 2019-08-29, 2021-03-31, 2026-01-12 NSE's open interest less its change doesn't equal the previous session's for more than 3% of contracts. Prices are judged separately and aren't affected. A day after a missing session always shows this; on the others NSE's own figures don't carry over, across the whole market, with the previous file present. Don't use the change in open interest on those days.

## Not signed off

| Data | Why |
| --- | --- |
| Split-adjusted and total-return prices | No stock's corporate actions have been reviewed against issuer documents; NSE's list alone is not proof that nothing is missing. See [Adjusted prices](#adjusted-prices). |
| Corporate actions | As above; each stock's list was first stored in October or November 2026. |
| Exchange calendar | Stored to 2026-11-06. NSE circulars are reviewed 2019-01-01 to 2026-10-19 only; 410 days from 2015-01-03 to 2026-11-01 are `unknown` (mostly weekends outside the review). |
| Anything after the last stored session | Nothing has been stored since; the daily refresh isn't running until NSE rights are settled. |
| Security master, ticker renames, index membership | History is a single recent download or absent. |
| Yahoo, crypto, Kalshi data | Not validated. |

## Adjusted prices

Split-adjusted prices were read for all 349 stocks with a stored action list, 2016-11-01 to 2026-11-06. 263 show no unresolved event, no continuity break and no unexplained price jump; they are usable for research with `on_unverified_coverage="warn"` but are not signed off (see above). The others:

| Stock | Why |
| --- | --- |
| 360ONE | 939 continuity breaks; identity_unresolved |
| AARTIIND | 2 continuity breaks; unresolved_factor |
| ABB | 1 continuity breaks; unresolved_factor |
| ABFRL | 2 continuity breaks; unresolved_factor |
| ADANIENT | 3 continuity breaks; unresolved_factor |
| ADANIPOWER | 2484 continuity breaks; identity_unresolved |
| ANGELONE | 1238 continuity breaks; identity_unresolved |
| APLAPOLLO | 2484 continuity breaks; identity_unresolved |
| ARVIND | 1 continuity breaks; unresolved_factor |
| BAJAJFINSV | 2484 continuity breaks; identity_unresolved |
| BAJFINANCE | 2484 continuity breaks; identity_unresolved |
| BDL | 2137 continuity breaks; identity_unresolved |
| BEL | 2484 continuity breaks; identity_unresolved |
| BEML | 2484 continuity breaks; identity_unresolved |
| BHARTIARTL | 2 continuity breaks; unresolved_factor |
| BRITANNIA | 2484 continuity breaks; identity_unresolved |
| CAMS | 1512 continuity breaks; identity_unresolved |
| CANBK | 2484 continuity breaks; identity_unresolved |
| CANFINHOME | 2484 continuity breaks; identity_unresolved |
| CCAVENUE | 184 continuity breaks; identity_unresolved |
| CESC | 2484 continuity breaks; identity_unresolved |
| CHOLAFIN | 2484 continuity breaks; identity_unresolved |
| COCHINSHIP | 2289 continuity breaks; identity_unresolved |
| COFORGE | 1543 continuity breaks; identity_unresolved |
| CONCOR | 2484 continuity breaks; identity_unresolved |
| DIXON | 2265 continuity breaks; identity_unresolved |
| DRREDDY | 2484 continuity breaks; identity_unresolved |
| EICHERMOT | 2484 continuity breaks; identity_unresolved |
| FORCEMOT | 1 large moves with no listed action |
| GRASIM | 2 continuity breaks; unresolved_factor |
| GUJENERGY | 1 continuity breaks; unresolved_factor |
| HAL | 2134 continuity breaks; identity_unresolved |
| HCC | 3 continuity breaks; unresolved_factor |
| HDFCBANK | 2484 continuity breaks; identity_unresolved |
| HINDUNILVR | 1 continuity breaks; unresolved_factor |
| ICIL | 2484 continuity breaks; identity_unresolved |
| IDEA | 1 continuity breaks; unresolved_factor |
| IEX | 2242 continuity breaks; identity_unresolved |
| IGL | 2484 continuity breaks; identity_unresolved |
| IIFL | 3 continuity breaks; unresolved_factor |
| INDHOTEL | 2 continuity breaks; unresolved_factor |
| INOXWIND | 1 continuity breaks; unresolved_factor |
| INTELLECT | 1 continuity breaks; unresolved_factor |
| IPCALAB | 2484 continuity breaks; identity_unresolved |
| IRB | 2484 continuity breaks; identity_unresolved |
| IRCTC | 1756 continuity breaks; identity_unresolved |
| ITC | 1 continuity breaks; unresolved_factor |
| JSWSTEEL | 2484 continuity breaks; identity_unresolved |
| JUBLFOOD | 2484 continuity breaks; identity_unresolved |
| KARURVYSYA | 2484 continuity breaks; identity_unresolved |
| KOTAKBANK | 2484 continuity breaks; identity_unresolved |
| LAURUSLABS | 2451 continuity breaks; identity_unresolved |
| M&MFIN | 2 continuity breaks; unresolved_factor |
| MAZDOCK | 1507 continuity breaks; identity_unresolved |
| MCX | 2484 continuity breaks; identity_unresolved |
| NAUKRI | 2484 continuity breaks; identity_unresolved |
| NAVINFLUOR | 2484 continuity breaks; identity_unresolved |
| NBCC | 2484 continuity breaks; identity_unresolved |
| NESTLEIND | 2484 continuity breaks; identity_unresolved |
| NMDC | 1 continuity breaks; unresolved_factor |
| NUVAMA | 773 continuity breaks; identity_unresolved |
| PCJEWELLER | 2484 continuity breaks; identity_unresolved |
| PEL | 3 continuity breaks; unresolved_factor |
| PERSISTENT | 2484 continuity breaks; identity_unresolved |
| PGEL | 2484 continuity breaks; identity_unresolved |
| PNBHOUSING | 1 continuity breaks; unresolved_factor |
| PPLPHARMA | 1 continuity breaks; unresolved_factor |
| RAYMOND | 2 continuity breaks; unresolved_factor |
| RELCAPITAL | 1 continuity breaks; unresolved_factor |
| RELIANCE | 2 continuity breaks; unresolved_factor |
| SHRIRAMFIN | 963 continuity breaks; identity_unresolved |
| SIEMENS | 1 continuity breaks; unresolved_factor |
| SINTEX | 1 continuity breaks; unresolved_factor |
| SOUTHBANK | 2 continuity breaks; unresolved_factor |
| STAR | 2 continuity breaks; unresolved_factor |
| SUZLON | 1 continuity breaks; unresolved_factor |
| TATACHEM | 1 continuity breaks; unresolved_factor |
| TATACOMM | 1 continuity breaks; unresolved_factor |
| TATACONSUM | 1 continuity breaks; unresolved_factor |
| TATASTEEL | 2484 continuity breaks; identity_unresolved |
| TVSMOTOR | 1 continuity breaks; unresolved_factor |
| UPL | 1 continuity breaks; unresolved_factor |
| VBL | 2479 continuity breaks; identity_unresolved |
| VEDL | 1 continuity breaks; unresolved_factor |
| WOCKPHARMA | 1 continuity breaks; unresolved_factor |
| YESBANK | 2484 continuity breaks; identity_unresolved |

## No lookahead

Use `lake.at(moment)` for backtests (see `docs/usage.md`). Every stored price file and action list has one version, first downloaded between 28-Oct-2026 and 28-Nov-2026, so before then every row is `first_download`: the file as NSE served it then, assumed to be what was first published. No later correction exists to leak. Sessions count from the next India day, corporate actions from their ex-date. The calendar's first stored version was deleted by the two-version rule before 0.5.0; its rows carry their own publication dates, so later evidence is still hidden.

## Backup

A full copy outside Azure was made on 2026-12-14 and verified with `verify_lake`: 6063 versions, 6888 data files, 10.5 GB, every hash matching. The restricted Kalshi files (2520) are not copied. The copy was then used as a lake (`DataLake(root=...)`) for the adjusted-price and no-lookahead checks above, so a move to any disk works.

## Who signed it off and how

| | |
| --- | --- |
| Signed off by | Claude, data-lake owner (delegated by Devesh Shah on 2026-12-14) |
| Lake read on | 2026-12-14: 5710 stored sessions, every one read in full, read-only |
| Checking code | `dsc_datalake/validation.py`, `scripts/validate_lake.py` and this script at commit `ae3af67` |
| Independent review | A separate Claude agent reviewed the checking and no-lookahead code on 2026-12-15 (ds-capital-group/dsc-core#23); every finding it raised about correctness was fixed and tested before merge |

How: every stored daily file was read and checked on its own and against the session before it (below). The calendar decides which days must have a file; a day NSE never published counts only through an approved evidence record (two official sources agreeing). Adjusted prices were read for every stock with an action list, through the same `get_equity_prices` call production uses. Each sign-off is a pull request, so `git log -p validated.md` is the history of what was signed off when.

## How this is made

```bash
uv run python scripts/validate_lake.py measurements.jsonl --workers 4  # add --root for a copy
uv run python scripts/write_validated.py measurements.jsonl validated.md
```

The first reads every stored session once (about 25 minutes near the storage); the second only reads the calendar and the recorded gaps.
