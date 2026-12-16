# Ingest of the 2026-12-16 evidence leads

What became of the leads in `docs/evidence/leads-2026-12-16/` (PR #39). Done by Claude, data-lake
owner (delegated by Devesh Shah on 2026-12-14), on the VM.

## Documents

- **89 ingested.** Every NSE-hosted document the leads list (nsearchives, archives.nseindia,
  niftyindices) was downloaded once and recorded with its sha256, size, HTTP status and retrieval
  time. The bytes are in the private evidence store (`storage: private`, `internal_only`),
  because this repository is public.
- **15 not fetched.** These are hosted elsewhere (BSE, issuer websites, SEBI, news sites and
  GitHub mirrors). Lake evidence is NSE-only for now, on the owner's decision of 2026-12-16.
- **Published-date basis.** `stated_on_document` for 80 documents whose text shows the lead's
  publication date. `unknown` for the 9 where it doesn't (the date may be printed in a form the
  check doesn't read).
- **Checks.** `verify` passes against the private store, so every new document's bytes match
  their hash.

## Facts

- **26 appended as `lead`.** Leads are inert: they change nothing the library returns.
  - 20 demerger price terms.
  - 5 terms for the stocks the refresh blocked: HCC and INOXWIND rights; the HINDUNILVR, VEDL
    and GUJENERGY demergers.
  - The CCAVENUE ISIN change.
- **Overlap.** The HINDUNILVR demerger is in both streams under two fact IDs, because both
  leads proposed it.
- **Excerpts.** Every excerpt was re-extracted from the stored file's text layer, with
  whitespace collapsed. Of the 81 citations, 71 matched: 59 exactly and 12 after ignoring
  spacing or case.
- **Citations dropped.** 10 cite documents that weren't fetched and were left out. Where a fact
  lost citations, its `review_method` lists them.
- **Lead dropped.** `adanient_demerger_2018_09_06_price_terms` cites only a BSE letter, so it
  was dropped.
- **Approvals: none yet.**
  - Demerger terms need a price factor. NSE published none for any of the 21 demergers, so the
    factor must be derived from the stored bhavcopies under an in-house note.
  - The HCC rights terms have one stored source; the second (the issuer's FAQ) isn't
    NSE-hosted.
  - The others still have the gaps listed in the leads' `not_found`.

## NIFTY 50 membership

Index membership is not an evidence kind, so the result is a separate file,
`nifty50-membership-2026-12-16.json`.

- **All 28 changes check out** against their stored releases, 2017-03-31 to 2026-09-30, with
  verbatim citations and hashes:
  - for a review notice: each symbol is a row under the correct excluded or included heading of
    the NIFTY 50 section, and the effective-date sentence is present;
  - for a demerger notice: the sentence that includes or excludes the company, with its
    effective date, and "Nifty 50" as a row of the affected-index list.
- **Baseline: still reconstructed.** The membership on 2016-11-01 (51 names) was worked
  backwards from a recent list, not read from a dated official list.
- **Before use.** Read the file's `notes`: the dummy symbols of demerged companies, and dates
  that take effect from the close of the previous session.
