# Ingest of the 2026-12-16 evidence leads

What became of the leads in `docs/evidence/leads-2026-12-16/` (PR #39). Done by Claude, data-lake
owner (delegated by Devesh Shah on 2026-12-14), on the VM.

## Documents

- **89 ingested.** Every NSE-hosted document the leads list (nsearchives, archives.nseindia,
  niftyindices) was downloaded once and recorded with its sha256, size, HTTP status and retrieval
  time. The bytes are in the private evidence store (`storage: private`, `internal_only`),
  because this repository is public.
- **15 not fetched.** 14 are hosted elsewhere (BSE, issuer websites, news sites and GitHub
  mirrors); lake evidence is NSE-only for now, on the owner's decision of 2026-12-16. The
  fifteenth, SEBI's derivatives master circular annexure, is already in the manifest.
- **Published-date basis.** `stated_on_document` for 80 documents whose text shows the lead's
  publication date. For the 9 where it doesn't, the basis is `unknown` and `published_on` is
  left empty, so an unconfirmed date can't decide when a fact counts as public. The date may be
  printed in a form the check doesn't read; confirm it before approving a fact that cites one.
- **Checks.** `verify` passes against the private store, so every new document's bytes match
  their hash.

## Facts

- **26 appended as `lead`.** Leads are inert: they change nothing the library returns.
  - 20 demerger price terms.
  - 5 terms for the stocks the refresh blocked: HCC and INOXWIND rights; the HINDUNILVR, VEDL
    and GUJENERGY demergers.
  - The CCAVENUE ISIN change.
- **Overlap.** The HINDUNILVR and VEDL demergers are each in both streams under two fact IDs,
  because both leads proposed them. If two such terms are ever approved, the library treats
  identical ones as one and refuses ones that differ.
- **Excerpts.** Every excerpt was re-extracted from the stored file's text layer, with
  whitespace collapsed. Of the 81 citations, 71 matched: 59 exactly and 12 after ignoring
  spacing, case or a soft hyphen (the HCC advert's SEVENTY-SEVEN is printed with a soft hyphen,
  which the excerpt keeps).
- **Citations dropped.** 10 cite documents that weren't fetched and were left out. Where a fact
  lost citations, its `review_method` lists them.
- **Values without a stored source.** Where a payload value came only from a document that
  wasn't fetched, it moved out of the payload into `review_method`: HCC's issue price, face
  value and letter-of-offer date, and VEDL's resulting companies.
- **Lead dropped.** `adanient_demerger_2018_09_06_price_terms` cites only a BSE letter, so it
  was dropped.
- **Approvals: none yet.**
  - Demerger terms need a price factor. NSE published none for any of the 21 demergers, so the
    factor must be derived from the stored bhavcopies under an in-house note.
  - The HCC rights terms have one stored source; the second (the issuer's FAQ) isn't
    NSE-hosted.
  - The HCC and INOXWIND rights terms have no `methodology_citations` yet (the lead suggests
    SEBI's annexure, already in the manifest).
  - The others still have the gaps listed in the leads' `not_found`.

## NIFTY 50 membership

Index membership is not an evidence kind, so the result is a separate file,
`nifty50-membership-2026-12-16.json`.

- **All 28 changes check out** against their stored releases, 2017-03-31 to 2026-09-30, with
  verbatim citations and hashes. 27 apply: the 2020-03-27 change was superseded by the
  2020-03-19 notice and has `applies: false`. Each check:
  - for a review notice: each symbol is a row under the correct excluded or included heading of
    the NIFTY 50 section, and the effective-date sentence is present;
  - for a demerger notice: the sentence that includes or excludes the company, with its
    effective date, and "Nifty 50" as a row of the affected-index list.
- **Baseline: still reconstructed.** The membership on 2016-11-01 (51 names) was worked
  backwards from a recent list, not read from a dated official list.
- **Before use.** Read the file's `notes`: use only `applies: true`, map dummy symbols with
  `included_listed_as`, and note that dates take effect from the close of the previous session.
- **Excerpts.** The file quotes short excerpts from privately stored releases, as the manifest
  does for internal-only facts; the documents themselves stay private.
