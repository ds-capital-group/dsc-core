# DSC Core

**A reproducible market-data layer for quantitative research.**

Exchange files and vendor APIs disagree on identifiers, formats, and which dates are available. A one-off download also makes it hard to reproduce a backtest after the source changes. DSC Core's Python library, [`dsc_datalake`](data-lake/), gives research code one interface: read from a local or Azure-backed Parquet cache, reuse cached coverage, fetch gaps where supported, and pin eligible datasets to retained revisions for offline replay.

## What's covered

| Area | Scope |
| --- | --- |
| **Indian equities** | Official, unadjusted NSE daily bars, plus dated security identities, calendars, and corporate-action evidence. Yahoo Finance provider-adjusted NSE/BSE equity prices are a separate dataset. |
| **NSE futures and options** | Official daily index and stock F&O bars, including expired contracts, dated contract specifications where evidenced, and continuous **index** futures with documented roll rules. |
| **Other markets** | Opt-in Kalshi market data and crypto adapters for Binance, Bybit, and Deribit. Crypto options coverage is source-dependent and observed-only where available, not a complete chain or quotes history. See the [catalogue](data-lake/docs/catalogue.md) and [crypto guide](data-lake/docs/crypto.md). |

A pinned lake revision answers “which copy did this run use?” It does not prove when the market first knew a value. Supported NSE reads can enforce a `known_at` cutoff and fail when the necessary timing evidence is missing; that is not a blanket point-in-time guarantee across feeds. This is a library, not a trading engine, hosted UI, public dataset, or grant of vendor data rights.

## Try it with synthetic data

Requires Python 3.12+ and [uv](https://docs.astral.sh/uv/). From the repository root:

```sh
cd data-lake
uv sync --locked
uv run --locked python examples/synthetic_quickstart.py
```

The first command may download Python packages. After installation, the example runs offline
with no accounts, credentials, market data, or configured caches. It creates a temporary
Parquet-backed lake and removes it afterwards.

```text
DSC Core | synthetic, local-only cache demo
First read:       2 rows; source fetch 2024-01-02 to 2024-01-03
Expanded read:    3 rows; source fetch 2024-01-04 only
Offline replay:   3 identical rows; no source fetch
Synthetic closes: 101.0, 102.0, 103.0
```

The library may warn that the synthetic dataset is not in its governance registry.
That is expected: this example does not register or approve any vendor feed.

## Release status

This repository is private and has no open-source code license. The release checklist separates code readiness from permission to publish code, evidence, or third-party datasets.

## Read more

- [Data-lake setup and API examples](data-lake/README.md)
- [Usage and cache modes](data-lake/docs/usage.md)
- [Dataset catalogue and permitted-use gates](data-lake/docs/catalogue.md)
- [Release checklist](OPEN_SOURCE_READINESS.md)

Real-source examples are separate from the synthetic quickstart and may download and store
third-party data. Verify your source rights before running them, especially for commercial
use, cloud retention or redistribution. Use `cache="offline"` when a read must not fetch data.
