# Evidence leads, 2026-12-17

Leads for the open items in the VM session's unblock list (`qa/unblock-list.json` on branch
`qa-unblock-list`). They are leads, not evidence, and change nothing the library returns. The
same rules as `../leads-2026-12-16/README.md` apply: download each NSE-hosted document, check it,
ingest it, and re-extract every excerpt from the stored file before hashing.

| Unblock-list item | Lead | State |
| --- | --- | --- |
| `b.refresh_blocked` HCC rights, 2025-12-05 | A second NSE-filed advertisement (2025-12-12) whose text layer states the issue price, ₹12.50 (premium ₹11.50, face value ₹1). | Ready to download and ingest. Fills the `issue_price` that `rights_terms_hcc_2025_12_05` lacks. |
| `a.open` CCAVENUE ISIN | NSE circular NSE/CML/76916, reported to announce resumed dealing under INE483S01038 from 2026-10-19. | Reference number only, from a third-party note. Confirm on NSE before using. |
| `c` NIFTY 50 baseline, 2016-11-01 | None found on an NSE host. | Still open. |
| `c` NIFTY Next 50 | Not started in this file. The press releases listed in `../leads-2026-12-16/nifty50-membership.json` also carry NIFTY Next 50 changes, for example the 2016-10-17 release (CAIRN out, HAVELLS in, effective 2016-11-15). | Next. |

Items the list marks "nothing needed" (demergers, renames fixed by #37, LT's fetch, the three rights
issues resolved from F&O files) are left alone.
