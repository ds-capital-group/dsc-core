# RBI and Fed policy-rate staging

This is a local review bundle, not an installed collector or a production backfill.
Copy src/dsc_datalake and the test into the matching data-lake checkout. The parser
and its fixture tests can also run standalone from the adapters directory.
Run the data-lake tests with the repo's pinned Python environment. Use matching
repo dependencies (PyArrow and timezone data are required).

## Stage a reviewed batch

1. Save each permitted original publisher response as bytes. For each artifact
   run the corresponding adapter command in monetary-policy-sources.md. Store each raw
   file in the evidence directory as SHA256.bin, matching the emitted sha256.
2. Append emitted JSON objects to one UTF-8 JSONL file, one object per line.
   Use a source revision number, not the download order. Keep a separate
   reconciliation checklist for missing meetings and evidence behind attestations.
   An unattested archive is correctly unknown in historical public replay.
3. From the repo's data-lake folder, with its package installed, run:
   python -m dsc_datalake.macro_staging decisions.jsonl evidence local-staging
4. Run the same import again to check idempotence. Files in local-staging/evidence
   are content addressed and policy_facts contains immutable one-edition Parquet
   files. The importer refuses conflicts; inspect failures before resuming the
   batch. It does not upload to Azure. Compact only into a derived view without
   dropping historical editions.
5. Read the Parquet with read_policy and pass rows to select_vintages with a
   decision cutoff, pinned dataset build and explicit public/observed clock.
   Source availability and ready/commit time are distinct. Use local policy
   calendar date for date-only in-force facts, or fail closed in strict instant
   mode. An announcement and an effective state are separate outputs.

Labels and limitations: source adapters take local intact official HTML; they
do not fetch it. No live five-year coverage or original-vintage reconciliation
is claimed. A directly attempted Fed archive download returned HTTP 403. DBIE,
ALFRED, WACR and EFFR ingestion are not implemented. Original/edition evidence
cannot be recreated from latest-only exports. No production writes.

## Verification

Eight standalone parser tests, seven version/Parquet tests and an end-to-end
synthetic CLI staging run, including idempotent reload. Source fixtures are
synthetic. No production data is bundled.
