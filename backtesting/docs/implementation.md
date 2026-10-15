# How the evaluation works

fixtures.py defines synthetic prices, actions and fixed order intents.
The common rebalance sizes come from known close/NAV: initially 4 A + 8 B,
then target 1 A + 11 B. The larger 13-B target remains separately as
cash_reservation: its buy exceeds existing submission-time cash even though a
pending sale could fund it later.

Backtrader uses non-cheat market orders, PandasData and its fixed-size filler.
vectorbt uses fixed quantities shifted to the next existing symbol bar, shared
cash, sell-before-buy ordering and whole-share granularity. The probe does not
manufacture a pending-order queue after a native partial fill.

run_lean.py writes the same economic inputs into native local files. The C# bridge
submits after the closing observation and uses native MarketOnOpen orders.
Raw factor-file events drive the split/dividend probes. The cap is a supported
fill-model extension, not a replacement broker. Fixture fees are not a real tariff.

Comparison is at **session** level: LEAN receives two one-minute observations per
US session; Python candidates receive one OHLCV bar. Intraday timestamps, auctions,
Indian historical calendars and information availability are not certified.
The split_unhandled / dividend_unhandled names describe the bare Python feeds;
LEAN receives those declared events through native factor files and passes them.

common.validate independently reconstructs shares/cash from fills and declared
simple actions, checks every session, mark-to-market identities and hand-calculated
terminal values, and rejects a fill without an earlier decision. This oracle
does not perform matching. Dividend fixtures assume immediate ex-date cash;
entitlement/pay-date accounting remains DSC-22/23.

compare.verify requires complete inputs and verifies hashes, repeats, recalculated
pass/fail and the exact known capability-failure sets. Raw candidate reports retain
failed probes; the comparison gate determines overall qualification.

evidence contains actual observations, expected values and measurements. Tests
inject wrong intermediate cash/timing, omitted actions, incomplete records and
nondeterminism. Engine regeneration is explicit and separate from fast tests.

## Reproducibility limits

Candidate versions/transitives/hashes are pinned in separate uv locks. LEAN source,
SDK and transport are in selected-engine.json. Bootstrap refuses to reset a
different or modified cached checkout. Runtime dependency-manifest and bridge-source
hashes are recorded. Source builds resolve upstream NuGet dependencies: compare
that manifest hash on a future clean reproduction. This is not a fully vendored
toolchain archive.

Native repetitions use fresh processes and output files. Python repeats reuse
modules/JIT within a process. Their toy timings have different scopes and cannot
rank production throughput. No provider/broker credentials are needed.

The embedded-Python diagnostic must fail on its shutdown abort; do not ignore
exit codes. The production target protocol, availability guards, state-dependent
strategy support, settlement model and public result schema are later work.

Research must consume immutable, content-hashed exports. The lake's offline cache
and dataset version are insufficient, and split-adjusted Yahoo prices cannot be
relabelled raw executable prices.
