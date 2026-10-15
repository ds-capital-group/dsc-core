# DSC-19: select LEAN with a native process boundary

Decision date: 15 October 2026. **Select LEAN** commit
154e50720c430c14c83669d2ba7f9b715f0e76d2, Apache-2.0, .NET SDK 10.0.402.
Use Python orchestration with a native C# algorithm and local serialized
targets/instructions/results. Embedded Python callbacks are unqualified.

This is a synthetic engine/adapter decision. Production wrapper and Indian
real-data handoff remain open.

## Actual comparison

Ubuntu 26.04 x86-64 / WSL2, Python 3.12.14, pandas 3.0.6, NumPy 2.5.4 and
PyArrow 26.0.0. Each of 11 cases was run twice per candidate. Summaries contain
native ledgers, independent expected values, repeat hashes and measured metadata.

| Economic oracle | Backtrader 1.9.78.123 | vectorbt 1.1.2 | LEAN native |
| --- | --- | --- | --- |
| Fixed-share buy/hold | Pass | Pass | Pass |
| Next-open round-trip | Pass | Pass | Pass |
| Affordable two-asset rebalance | Pass | Pass | Pass |
| 1% artificial execution fee | Pass | Pass | Pass |
| Unaffordable opening gap | Pass | Pass | Pass |
| Capped partial, carried remainder | Pass | Remainder dropped | Pass with fill hook |
| Missing symbol session | Pass | Pass with explicit mapping | Pass |
| Raw 2-for-1 split | No action integration | No action integration | Pass, native factors |
| Raw cash dividend | No action integration | No action integration | Pass, native factors |
| Submission-time cash reservation | Fails chosen policy | Fails chosen policy | Pass, cash account |
| Partial fills plus percentage fees | Pass | Remainder dropped | Pass with actual-fill fee |

Backtrader matches 8/11, vectorbt 6/11 and LEAN native 11/11.
All repeated normalized outputs are identical. A separate buy/hold smoke ran twice
inside a Linux network namespace with networking unavailable and also passed
(recorded in evidence/offline-smoke.json). This does not imply the rejected
engines cannot be extended.

Hand checks: initial cash 1,000, buy 5 @100, sell 5 @120 -> 1,100;
1% artificial fees -> 1,089. Common rebalance ends at 1 A, 11 B, cash 440,
NAV 1,065. Split ends with 10 shares, cash 500, NAV 1,100; dividend ends with
cash 510, NAV 1,000 under the ex-date cash assumption. LEAN's actual fixture
account is USD; these are unit-neutral arithmetic checks, not an INR certification.

The initial LEAN margin default filled an unaffordable gap. Explicit cash account
selection was required. The original larger rebalance also exposed a meaningful
policy difference: buy 5 B at known 45 costs 225 against existing cash 200, so
submission fails before a sale can supply funds. This original case is preserved.
The common rebalance buys only 3 B, affordable without anticipated sale proceeds.

## Why this engine and transport

LEAN supplied raw action-driven holdings/cash and a native order/account lifecycle
without replacing its broker. Local identities/factors, explicit cash configuration
and supported fill hooks passed the oracles. Python can produce targets/instructions
while the backend owns state/execution. Its source engine runs without a paid
hosted service or the paid-organization CLI.

Embedded Python **did not qualify**: CPython 3.12.14 with pandas 3 produced the
buy/hold ledger and then aborted during shutdown with “GIL must always be released”
in Py.GILState.Finalize. Native runs exit 0 without interpreter initialization.
No engine patch or suppressed process failure was used. A separate 3.11.16 probe
also aborted, but lacked embedded pandas dependencies and is not a successful-ledger comparison.

The first wrapper should accept causal, versioned target streams and reject
arbitrary stateful Python callbacks until a state/callback protocol is qualified.
If that cannot satisfy DSC-20, reopen this decision. A production optimizer remains
a separate target producer.

## Alternatives and installation

Backtrader is easier to install. Its market orders, gap rejection, percentage fees
and carried partials worked with pandas 3. Installed wheel: GPLv3+; latest PyPI
release: April 2023. Default matching ignores volume. Bare local feeds lack action
processing and its submission-cash policy differed. Covering the required lifecycle
would add custom broker/account work.

vectorbt installed with pandas 3 and is convenient for vectorized research.
Installed 1.1.2 includes Commons Clause alongside Apache 2.0, not plain Apache.
Shared cash, sequencing and causal price shifts need explicit configuration.
The simple from_orders interface does not carry remainders or supply an action
lifecycle. A separate order/action layer is unattractive for the first backend.

LEAN requires SDK/runtime dependencies and a native bridge. Docker Desktop offered
no usable daemon; direct build succeeded. The original source build took about
58 seconds after download/restore and emitted upstream warnings. Incremental
bootstrap and our bridge build complete cleanly. The tested route used no cloud
subscription, API token, market-data purchase or live connection.

## Measurements and limits

Reports preserve import, first/repeated invocation and peak RSS where measured.
The panel is five sessions and one/two symbols. Python repeats reuse a process;
LEAN repeats start fresh processes and use two observations versus one daily bar.
These measure setup/dispatch overhead, **not** comparable production throughput,
live capacity or zero-cache disk performance. vectorbt's final run uses an empty
private Numba cache then an in-process warm repeat. Larger scaling work is deferred;
speed did not override correctness.

Measured examples (seconds; RSS rounded to MiB across the full candidate process):

| Candidate | Buy/hold first | Buy/hold repeat | Rebalance first | Rebalance repeat | Peak RSS |
| --- | ---: | ---: | ---: | ---: | ---: |
| Backtrader | 0.2774 | 0.0029 | 0.0045 | 0.0054 | 143 MiB |
| vectorbt, private initially empty JIT cache | 9.4875 | 0.0167 | 2.1148 | 0.0168 | 555 MiB |
| LEAN native, separate process per attempt | 2.0211 | 2.0202 | 3.0247 | 2.7250 | 291 MiB |

The first two rows exclude their separate module import time (0.10s and 2.53s);
LEAN includes process startup. Peak RSS is process-wide, not per-case. These
scope differences prevent a throughput ranking from this table.
## Handoff gates

- DSC-18/26–31: immutable inputs, raw Indian data, identities, calendars, dated
  membership, actions and coverage. No real provider feed was used.
- DSC-20: causal target-stream schema, availability, capabilities and transport.
- DSC-21: public Python API, native-process adapter, failure/timeout behavior and
  normalized results. This experiment is not the production package.
- DSC-22/23: historical Indian delivery fees, T+1/settled holdings/cash, dividend
  entitlement/pay-date receivables, action edge cases, liquidity and leakage tests.
- DSC-24/25: chronological research/reporting. Ignore five-session native Sharpe/
  capacity statistics; no strategy-performance claim is made.

Keep DSC-19 in review while the change and outstanding real-data dependency are
reviewed; synthetic qualification does not close DSC-18.

## Primary references

[Backtrader orders](https://www.backtrader.com/docu/order-creation-execution/order-creation-execution/),
[volume fillers](https://www.backtrader.com/docu/filler/),
[repository/license](https://github.com/mementum/backtrader),
[release history](https://pypi.org/project/backtrader/).

[vectorbt portfolio API](https://vectorbt.dev/api/portfolio/base/),
[license](https://github.com/polakowo/vectorbt/blob/master/LICENSE.md),
[release](https://pypi.org/project/vectorbt/).

[Pinned LEAN source](https://github.com/QuantConnect/Lean/tree/154e50720c430c14c83669d2ba7f9b715f0e76d2),
[license](https://github.com/QuantConnect/Lean/blob/154e50720c430c14c83669d2ba7f9b715f0e76d2/LICENSE),
[source/dev-container setup](https://github.com/QuantConnect/Lean/blob/154e50720c430c14c83669d2ba7f9b715f0e76d2/.vscode/readme.md),
[CLI requirements](https://www.quantconnect.com/docs/v2/lean-cli/key-concepts/getting-started).

Local Study Guide §15 supplied independent-oracle/control discipline; §§4–8 and
12–13 supplied forecast/target/execution separation. Teaching notebook weight
loops were not copied into production accounting.
