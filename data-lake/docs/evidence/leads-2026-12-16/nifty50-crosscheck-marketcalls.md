# NIFTY 50 lead file vs the marketcalls point-in-time dataset (16 Dec 2026)

Compared `nifty50-membership.json` (our lead file, PR 39) with
github.com/marketcalls/india-index-pit-universe (MIT, build of 30 Nov 2026),
files `broad/changes/NIFTY50.csv` and `broad/intervals/NIFTY50.csv`, read from
raw.githubusercontent.com on 16 Dec 2026. This is an independent reconstruction,
not official NSE Indices data.

## Result

- **Baseline 2016-11-01:** identical. Both have 51 lines (50 companies plus
  the Tata Motors DVR), same symbols.
- **Changes 2016-11-01 to 2026-11-30:** every add and remove matches on symbol
  and effective date, except:
  1. **Vedanta out, HDFC Life in.** Ours: effective 2020-07-31. Theirs:
     2020-07-09. Same source notice (ind_prs02072020_1, dated 2 Jul 2020).
     The notice says "effective from July 31, 2020 (close of July 30, 2020)"
     (re-read 16 Dec via WebFetch), and press coverage at the time says
     HDFC Life joins from 31 Jul. **Ours is right; theirs has an error.**
  2. **Jio Financial dummy, 2023-07-20.** Ours names it JIOFIN, theirs
     DUMMYREL (current_symbol JIOFIN). Naming only.
  3. Our superseded Feb 2020 Yes Bank entry (2020-03-27) shows as a
     difference in a raw compare; both files use 2020-03-19 for membership.
- **Dated official lists:** their reconstruction is checked against Wayback
  captures of the official constituent file, with MATCH on 2016-03-10 and
  2017-10-16 (and a stale-file match on 2017-03-16). Since our list equals theirs
  at 2016-11-01 and on every change in that window, our baseline agrees with
  those two official lists through their reconstruction. I couldn't open
  the Wayback captures myself (web.archive.org is blocked from this cloud
  session), so this is indirect, not a direct check.

## Suggested use

- Treat the baseline gap in `nifty50-membership.json` ("cross-check against a
  dated holdings list") as closed by indirect evidence, or have the local
  session (which can reach web.archive.org) fetch the two captures for a
  direct check.
- Keep 2020-07-31 for Vedanta/HDFC Life.

Compare script: /tmp/scripts/cmp.py in the vendor-comparison thread's container
(not kept); logic = members on 2016-11-01 from intervals, then group adds and
removes by (effective_date, action) and diff the symbol sets.
