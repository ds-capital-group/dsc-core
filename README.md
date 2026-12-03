# DSC Core

DSC Core currently contains [`dsc_datalake`](data-lake/), a Python library that reads
market data from local or Azure storage and fetches missing observations from a configured
source. The project does not include a web UI, trade execution service, or a public dataset.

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

## Read more

- [Data-lake setup and API examples](data-lake/README.md)
- [Usage and cache modes](data-lake/docs/usage.md)
- [Dataset catalogue and permitted-use gates](data-lake/docs/catalogue.md)
- [Release checklist](OPEN_SOURCE_READINESS.md)

Real-source examples are separate from the synthetic quickstart and may download and store
third-party data. Verify your source rights before running them, especially for commercial
use, cloud retention or redistribution. Use `cache="offline"` when a read must not fetch data.
