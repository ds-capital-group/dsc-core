# Calendar circular review, 2026-10-19 to 2026-12-16

This extends the exchange-calendar exception review (`EXCEPTIONS_REVIEWED_THROUGH`) from
2026-10-19 to 2026-12-16 and bumps `EVIDENCE_VERSION` to `2026-12-16.1`.

## Method

On 2026-12-16 the NSE circulars page (www.nseindia.in, Resources > Exchange Communication >
Circulars) was read with the department filter set to Capital Market and then to Futures &
Options, over the last three months (16 Sep to 16 Dec 2026). Every subject was read, not only
keyword matches. Circulars that could change a session were opened.

## What changes a session

| Day | Segment | Circular | Finding |
| --- | --- | --- | --- |
| 2026-11-08 (Sun) | CM | NSE/CMTR/76941, 19 Oct 2026 | Muhurat session. Pre-open 14:05-14:20, normal market 14:20 to 15:15 for closing-auction stocks and 15:30 for the rest, closing auction 15:15-15:35, post-close 15:50-16:00. Trades settle normally. Announced in the annual list NSE/CMTR/71775. |
| 2026-11-08 (Sun) | FO | NSE/FAOP/76940, 19 Oct 2026 | Muhurat session. Pre-open 14:05-14:20, normal market 14:20-15:40, trade modification to 15:50. Announced in NSE/FAOP/71777. |
| From 2026-12-07 | CM | NSE/CMTR/77754, 3 Dec 2026 | Revised closing-auction modalities go live on 7 Dec. Mock timings: normal market closes 15:30, auction 15:31-15:40 with random close. The operating guideline is NSE/CMTR/77355 (6 Nov, zip), not opened. |
| From 2026-12-07 | FO | NSE/FAOP/77753, 3 Dec 2026 | Revised FO trading modalities go live on 7 Dec; mock normal market closes 15:45. The operating guideline is NSE/FAOP/77356 (6 Nov, zip), not opened. |

## Nothing else found

No late holiday, cancelled holiday, closure or live weekend session in either segment. The
Saturday sessions in the window were all mock trading. No 2027 holiday list was published by
16 Dec 2026.

## Hashes

The review read the four circulars through the web. Their SHA-256 values were then taken from
the files downloaded from `https://nsearchives.nseindia.com/content/circulars/`, with the
timings above checked against each file, and are recorded in `nse_calendar_evidence.py`.

## After merging

The version bump makes the stored calendar stale for every year. Refill it once, with a normal
(not offline) `get_exchange_calendar` read from 2011 to today, on the machine that runs the
refresh. Until then, offline reads of earlier years fail with a cache miss.
