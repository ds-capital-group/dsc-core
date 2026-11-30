# Monetary policy source adapters

Staging-only. The parsers take intact official HTML and record the SHA-256 of the input bytes. No requests are made, no secrets are needed, and no lake data is modified. Run the tests with Python in an environment with IANA timezone data (on Windows, install the project's existing tzdata dependency).

```
python -m unittest -v
python -m dsc_datalake.sources.monetary_policy fed-statement statement.htm https://www.federalreserve.gov/newsevents/pressreleases/monetary20260916a.htm
python -m dsc_datalake.sources.monetary_policy fed-implementation note.htm https://www.federalreserve.gov/newsevents/pressreleases/monetary20260916a1.htm
python -m dsc_datalake.sources.monetary_policy rbi resolution.htm "https://www.rbi.org.in/Scripts/BS_PressReleaseDisplay.aspx?prid=60176" --rbi-release-date 2025-04-09
```

Unknown vintage is the default. The document-stated release basis is reported for review, but the backtest cutoff stays null until evidence is attested. The correction must supply its own timezone-aware release timestamp and evidence URL. Keep both versions and original files in immutable storage. Do not use a past-looking date printed on a page, the first time your backfill saw it, or an updated rate-series value as proof of publication of that version. Out-of-place corrigenda with materially different HTML require an explicit reviewed mapping to the original decision key; this parser does not infer that mapping.

- `fed.target_announcement`: separate announcement signal, including unchanged meetings. Document-attested clock observes New York DST.
- `fed.target_policy`: implementation note with stated effective date and independent publication clock. Date-only effective means no invented instant; state consumers must use an explicitly configured local date comparison. Keep announcement-only differences separate.
- `rbi.policy_repo`: resolution's policy repo rate and unambiguous stance where parsed. A changed rate without explicit effective wording leaves effective date null; route exceptions to an implementation-source review. Date-only publication uses the next local midnight upper bound.
- These are policy decisions, not WACR or EFFR. ALFRED and DBIE are reconciliation, not substitutes for exact intraday release evidence.

## Coverage, reconciliation, and promotion

The official [FOMC calendar](https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm) provides decision notes; `fed_calendar_links` dedupes recognized canonical links in a date window. Reconcile every expected meeting and any unscheduled action. For RBI begin with the [MPC archive](https://www.rbi.org.in/Scripts/AnnualPolicy.aspx) year tabs; collect official HTML resolution links and review PDF-only releases manually for this parser version. Include one predecessor action so the requested start date can resolve the policy then in force. Compare in-force values on effective dates using [ALFRED vintages](https://fred.stlouisfed.org/docs/api/fred/realtime_period.html) and [RBI DBIE/WSS](https://rbi.org.in/Scripts/PublicationsView.aspx?id=24095). Preserve discrepancy rows, unchanged meetings, and evidence grades; reviewed exceptions should not silently disappear. Stage the result and only activate strict historical replay for supported vintages.

Official document-text checks (not raw-payload staging):
- [Fed Sep 16 2026](https://www.federalreserve.gov/newsevents/pressreleases/monetary20260916a.htm), 14:00 EDT, 3.75–4.00%; [implementation direction](https://www.federalreserve.gov/newsevents/pressreleases/monetary20260916a1.htm) takes effect Sep 17.
- [RBI Apr 9 2025](https://www.rbi.org.in/Scripts/BS_PressReleaseDisplay.aspx?prid=60176), 6.00% immediately; [Jun 6 2025](https://www.rbi.org.in/scripts/FS_PressRelease.aspx?prid=60604), 5.50% immediately.
- [RBI May 4 2022 intermeeting](https://www.rbi.org.in/commonman/Upload/English/PressRelease/PDFs/PR154MPC04052022.pdf), 4.40%; PDF fixture to be independently captured or use official HTML equivalent.

Windows direct Fed archive request returned HTTP 403. No full historical scan, raw evidence store, or production ingest was performed here. Tests use synthetic HTML matching verified wording patterns, not downloaded publisher payloads. This version has no collector, ALFRED API integration, DBIE scraper, or EFFR/WACR adapters.
