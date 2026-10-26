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
| Owner | **Not named yet** | Accountable for the archive; approves licence basis and redistribution. |
| Approvers | **Not named yet** | Append approval and revocation records. Listed in `.github/CODEOWNERS`. |
| Reviewers | Anyone with write access | Ingest documents and append facts as `lead`, `known_gap` or `fact`. |

Until an owner and approvers are named and `.github/CODEOWNERS` is activated, no approval can
be merged, so every fact is inert: the library behaves as if this archive were empty, apart
from reporting the pending records.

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
  `approved_at`, which are governance only.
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
