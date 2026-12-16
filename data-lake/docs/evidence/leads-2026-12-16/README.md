# Evidence leads, 2026-12-16

These files are leads for sign-off, not evidence. Nothing here changes what the library returns.
They were gathered from official sources on 2026-12-16 by reading each page or PDF through the
web, without a byte-exact copy, so none of them has a SHA-256 yet. To turn a lead into evidence,
someone with access to the sources (today, the Claude Code session that runs the VM) has to:

1. Download each document listed under `documents`, check it is the same document, and archive
   it with `python -m dsc_datalake.evidence.repo ingest` (see `dsc-evidences/README.md`).
2. Re-extract every `excerpt` verbatim from the stored file. The excerpts here came through a
   web reader and may differ in spacing or wording, so they must not be hashed as they are.
3. Append the facts to `dsc-evidences/manifests/equity.json` as `lead` or `fact`, then approve
   only what meets the approval rule.

## What each file covers

| File | Covers | State |
| --- | --- | --- |
| `demergers.json` | 21 demergers among F&O stocks, 2016-11-01 to 2026-12-16, with 37 documents. | NSE published no F&O adjustment factor for any of them: contracts were expired on the last cum date and relaunched. The proposed facts use `method: exchange_price_discovery` with `price_factor: null`, like the existing `ril_jfsl_demerger_2023`. Each factor still has to be derived from stored bhavcopies (ex-date discovered price over cum-date close), cited through an in-house note under the stored-datasets rule. |
| `blocked-stocks.json` | Terms for stocks the scan reported as blocked: HCC and INOXWIND rights, HINDUNILVR, VEDL and GUJENERGY demergers, CCAVENUE consolidation. 31 documents, 6 proposed facts. | Rights terms are complete (`terp`); reuse `sebi_master_circular_derivatives_annexure_b_2026_05` as methodology. CCAVENUE's new ISIN (INE483S01038) has no official document yet. `not_found` lists the gaps. |
| `nifty50-membership.json` | NIFTY 50 changes from 2016-11-01 to 2026-12-16: 28 notices, 27 that apply, and a reconstructed baseline of 51 securities. | The baseline is reconstructed, not read from a dated list. An independent open dataset (`nifty50-crosscheck-marketcalls.md`) has the same baseline and every change, except it dates the Vedanta/HDFC Life swap 9 Jul 2020 where the NSE notice says 31 Jul; keep 31 Jul. That supports the baseline only indirectly: a direct check against the archived official constituent files is still open. Some symbol changes have no retrieved notice (see `gaps`). |
| `nifty50-crosscheck-marketcalls.md` | Comparison of the NIFTY 50 lead with github.com/marketcalls/india-index-pit-universe (MIT, build of 30 Nov 2026). | Not evidence: an outside reconstruction, useful as a cross-check only. |
| `calendar.json` | The four circulars behind PR #38, which extends the calendar review to 2026-12-16. | Hash the four files and fill them into `nse_calendar_evidence.py` on that PR. |

## Overlap with other work

The VM scan and the unblock list (`qa-unblock-list`) belong to the Claude Code session. If the
list shows a stock as already resolved, drop its lead here rather than ingesting a duplicate.
