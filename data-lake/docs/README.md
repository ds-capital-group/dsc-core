# data-lake docs

| Document | Read it if you want to |
| --- | --- |
| [`usage.md`](usage.md) | Use `dsc_datalake` from your own code: every call, its options, what comes back, and what can go wrong. |
| [`implementation.md`](implementation.md) | Change the library: how it is built, and why it is built that way. Covers the decisions and traps that the code alone doesn't make obvious. |
| [`catalogue.md`](catalogue.md) | Check a dataset's readiness, acceptance checks, ownership and permitted use. |
| [`nse-replay-audit.md`](nse-replay-audit.md) | Review the independent NSE replay defects, fixtures, evidence limits and staging gates. |
| [`evidence/`](evidence/) | Live samples and reconciliations behind the catalogue entries, with source file hashes. |

The [folder README](../README.md) is the short version: setup, a quick start and the main ideas.

These documents are kept up to date with the code. If you change how the library behaves or how
it is built, update them in the same change. Agents follow
[`.agents/skills/keep-docs-up-to-date`](../.agents/skills/keep-docs-up-to-date/SKILL.md) for this.
