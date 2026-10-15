# Backtest engine evaluation

DSC-19's reproducible comparison, **not the production backtesting library**.
Selected backend: LEAN at the commit in [selected-engine.json](selected-engine.json),
using a native C# algorithm controlled from Python through local JSON.
See [the decision and measured results](docs/engine-decision.md).

Native engines generate fills/positions/cash. An independent small ledger
reconciles events and hand-calculated expectations; it is not a matching engine.

## Inspect recorded evidence

~~~bash
cd /home/devesh/project/dsc-core/backtesting
uv sync --locked
uv run pytest
uv run ruff check .
uv run ruff format --check .
~~~

Tests inspect checked-in synthetic evidence and deliberately broken controls.
They do not install or rerun engines. Data lake source/dependencies are unchanged.

## Run the Python candidates

Run from this folder. Each project has a separate lock and environment.

~~~bash
uv sync --locked --project experiments/engine_spike/environments/backtrader
uv run --locked --project experiments/engine_spike/environments/backtrader \
  python -m experiments.engine_spike.run --engine backtrader --output runs/backtrader

uv sync --locked --project experiments/engine_spike/environments/vectorbt
uv run --locked --project experiments/engine_spike/environments/vectorbt \
  python -m experiments.engine_spike.run --engine vectorbt --cold-jit --output runs/vectorbt
~~~

Expect recorded oracle failures for actions, submission-time cash reservation
and, in vectorbt's simple interface, carried partial remainders. The comparison
command below rejects unexpected outcomes.

The cold-jit option gives vectorbt an initially empty private Numba cache.
Its repeat runs in the same process after compilation; OS caches are not flushed.
The run verifies CSV and Parquet round trips for the synthetic local input.

## Run the selected LEAN route

Prerequisites: Ubuntu 26.04 x86-64/WSL, git, curl, apt package indexes and dpkg-deb.
First setup needs internet access and several GB of free disk. The bootstrap
downloads the open engine, pinned .NET SDK and pinned ICU package into
~/.cache/dsc-engine-spike. It does not install system packages, patch engine
source, use Docker, authenticate to QuantConnect or buy a subscription.
Other operating systems need equivalent SDK/runtime dependencies; the bootstrap
is specific to the tested environment.

~~~bash
uv run python -m experiments.engine_spike.bootstrap_lean
uv run python -m experiments.engine_spike.run_lean \
  --lean /home/devesh/.cache/dsc-engine-spike/Lean \
  --dotnet /home/devesh/.cache/dsc-engine-spike/dotnet/dotnet \
  --icu /home/devesh/.cache/dsc-engine-spike/icu/usr/lib/x86_64-linux-gnu \
  --output runs/lean-native
~~~

The runner creates synthetic native minute files, identities/factors and isolated
config. Sessions have only opening and closing observations. It selects **cash
account**, **raw prices**, **no fill-forward**, artificial percentage fees and
immediate settlement explicitly. A supported fill hook caps quantity per session
and charges the synthetic fee on each actual partial quantity.

LEAN's US equity calendar/subscription format and USD account qualify mechanics.
They do **not** certify Indian securities, feeds, INR, historical fees, T+1 or
dividend payment-date rules. Real-data handoff remains DSC-18 and onboarding.
Every run must exit successfully and write fresh output; stale files cannot count
as successful runs. Native performance statistics from five sessions are ignored.

## Compare and preserve evidence

~~~bash
uv run python -m experiments.engine_spike.compare \
  --backtrader runs/backtrader/summary.json \
  --vectorbt runs/vectorbt/summary.json \
  --lean runs/lean-native/summary.json \
  --evidence experiments/engine_spike/evidence
uv run pytest
~~~

The gate checks all 11 inputs, input/output hashes, independent per-session
cash/shares/equity reconciliation, no fill without an earlier decision and
identical repeated outputs. Known capability failures are explicit in compare.py.
Unexpected outcomes fail the command. Only small synthetic ledgers and metadata
are checked in; runs, virtual environments, native builds and core dumps are ignored.

## Rejected embedded-Python diagnostic

The run_lean option --mode python loads lean_algorithm.py through LEAN's embedded
interpreter. Here it calculated buy/hold and then aborted in Py.GILState.Finalize
at shutdown on Python 3.12.14 with the locked pandas environment. Use the Backtrader environment to supply pandas for this diagnostic; the command fails on that nonzero exit.
Native C# runs do not initialize that interpreter. Public Python contracts and
the production adapter remain DSC-20/21; arbitrary Python callbacks are not implemented.
