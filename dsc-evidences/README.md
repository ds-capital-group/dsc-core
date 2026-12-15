# dsc-evidences

The archive of reviewed evidence that `dsc_datalake` applies on top of source data: dated
identity aliases, missing corporate actions, capital-event terms, closed sessions, provider
defects and the bhavcopy publication rule. Temporary QA folders are leads, not evidence; only
records here, once approved, can change what the library returns.

| Path | What it holds |
| --- | --- |
| `documents/<sha256>` | Original bytes of each primary document, in Git LFS, named by hash. |
| `manifests/equity.json` | The records: documents, facts, approvals and revocations. |

The record model and validation rules are in
[`data-lake/src/dsc_datalake/evidence/manifest.py`](../data-lake/src/dsc_datalake/evidence/manifest.py);
the tooling is `python -m dsc_datalake.evidence.repo` (run from `data-lake/`).

## Roles

| Role | Who | Can |
| --- | --- | --- |
| Owner | Devesh Shah (@devesh2003) | Accountable for the archive; approves licence basis and redistribution. |
| Approvers | Devesh Shah (@devesh2003) | Append approval and revocation records. Listed in `.github/CODEOWNERS`. |
| Delegated approver | Claude, the data-lake owner (delegated by Devesh Shah on 2026-12-14) | Append an approval only when two independent official documents agree (for a missing file: the provider's own 404s plus a second NSE report), or, from 2026-12-15, when two independent NSE datasets already stored in the lake agree (e.g. the corporate-action list and the daily price files). In that case the fact cites an in-house review note that states each check and names every stored NSE file by the SHA-256 of the bytes NSE served. Recorded as `approved_by: "Claude (...)"`, never in the owner's name; `owner` stays Devesh Shah. Anything weaker stays unapproved. |
| Reviewers | Anyone with write access | Ingest documents and append facts as `lead`, `known_gap` or `fact`. |

A fact without an approval record is inert: the library ignores it apart from reporting it.

## Rules

- **Append-only.** No existing document, fact, approval or revocation is ever edited or
  removed. CI (`.github/workflows/evidence.yml`) rejects such a change, and also rejects any
  edit to an already packaged manifest in the library. To withdraw a fact, append a
  revocation (`revokes`, `reason`, `approved_by`, `approved_at`).
- **Approval is a separate record**, bound to the fact's digest. Editing a fact is impossible,
  so an approval can never silently cover different content.
- **States.** `lead` never has a runtime effect. An approved `known_gap` blocks coverage over
  its window. An approved `fact` may resolve identity, an action, terms or a session.
- **Times.** A fact's public availability comes from its documents (`published_at`, or
  `published_on` counted from 00:00 India time on the next day), never from `reviewed_at` or
  `approved_at`, which are governance only. A fact whose in-house note was written later than
  the NSE files it checks states `source_available_at` in its payload instead: the moment the
  last of those files was public (for a session file, 00:00 India time on the next day), with
  `source_availability_basis` naming the rule.
- **Redistribution.** `public` excerpts ship in the library. For `internal_only` and
  `not_assessed` facts the packaged copy keeps only the excerpt's hash and the archive
  reference; the bytes and text stay here.
- **Retention and backup.** The Git host keeps full history; keep a mirror of this repository
  including LFS objects (`git lfs fetch --all`). Nothing is ever pruned.

## Workflow

```bash
cd data-lake
# 1. Archive a document (records URL without query, retrieval time, status, type, size, hash).
uv run python -m dsc_datalake.evidence.repo ingest ../dsc-evidences path/to/file.pdf \
    --document-id issuer_dividend_history --url https://... --title "..." \
    --publisher "Reliance Industries Limited" --content-type application/pdf \
    --published-on 2024-05-01 --published-basis stated_on_document
# 2. Append facts (and, by an approver, approvals) to manifests/equity.json by pull request.
# 3. Check and package into the library.
uv run python -m dsc_datalake.evidence.repo verify ../dsc-evidences
uv run python -m dsc_datalake.evidence.repo package ../dsc-evidences src/dsc_datalake/evidence/equity
```

Git LFS must be installed (`git lfs install`) before committing anything under `documents/`;
without it the bytes would be committed as ordinary blobs.

## Bhavcopy publication rule (auto sign-off)

NSE doesn't publish a time for each CM bhavcopy file, and no NSE document we have states one.
On the owner's instruction the rule is **signed off automatically, not proven**:
`nse_cm_bhavcopy_publication_auto_signoff` treats a session's file as public from 00:00 India
time on the next day, for sessions from 1994-11-03 to 2099-12-31. Its approval has
`approved_by: auto_signoff` and owner Devesh Shah. It cites an in-house note
(`dsc_bhavcopy_publication_auto_signoff`), which is committed as a plain file rather than through
LFS (see `.gitattributes`).

NSE normally posts the file on the evening of the session, so the rule is conservative on a
normal day. It is wrong on any day NSE posted after midnight, and nothing here detects that.
If an NSE document or archived posting times turn up, append an evidence-backed rule and
revoke this one.

## ISIN links (DSC-68)

50 `security_lineage` facts link a stock's old and new ISIN across a face-value split or an ISIN
change, so prices join across it. Each was checked mechanically against NSE's action list and every
whole-market CM bhavcopy 20 sessions either side, and cites its row in the review note
`dsc_isin_change_review_20261215`. CCAVENUE's 2026 consolidation is not linked: NSE's action list
misses it, so it waits for the company's filing.

## Current records (RELIANCE, DSC-44)

Nine documents from the 2026-10-26 RELIANCE QA review are recorded in the manifest. Their bytes
are **not committed yet**, because Git LFS isn't installed where they were ingested. `verify`
lists them as `pending` and still passes, because only inert records cite them. A missing
document fails `verify` as soon as an approved fact or known gap cites it, so none of these
records can be approved until the bytes are committed through LFS. None of them is approved,
so none takes effect. The approved records are the bhavcopy publication rule above, the 2021-03-30 F&O file gap, and the ISIN links below.

| Records | State | What would make it a fact |
| --- | --- | --- |
| Nine dividends 1996-2004 (`ril_dividend_*`) | lead | An exchange or issuer record of each ex-date (the issuer table gives year and amount only) |
| 1997 1:1 bonus (`ril_bonus_1997`) | lead | An exchange record of the ex-date (the annual report gives the record date) |
| 2006 demerger (`ril_demerger_2006`) | lead | Review of the circular as an action record |
| 2006 demerger price terms | known_gap | The special-session VWAP or an NSE index adjustment notice |
| 28-Jul-2005 closed (`nse_cm_closed_2005_07_28`) | fact | Approval only |
| 2020 rights terms (`ril_rights_2020_terms`) | lead | Methodology evidence for the price method (partly paid issue) |
| 2023 JFSL demerger terms (`ril_jfsl_demerger_2023`) | lead | NSE's special-session notice and result |

No identity alias, lineage, coverage or census record exists yet, so the accepted RELIANCE
window is **empty**: every adjusted row is `exchange_ledger_only`, and pre-2011 rows have no
approved identity.
