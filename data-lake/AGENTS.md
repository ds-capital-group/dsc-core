# Notes for agents working in data-lake

- Before changing code in `src/`, read [`docs/implementation.md`](docs/implementation.md). It
  explains the design and the rules that are easy to break by accident.
- [`docs/usage.md`](docs/usage.md) describes the library from a caller's point of view.
- Keep both up to date with every change. Follow
  [`.agents/skills/keep-docs-up-to-date/SKILL.md`](.agents/skills/keep-docs-up-to-date/SKILL.md)
  before you finish a task here.
- Keep [`scripts/backfill_nse_fo.py`](scripts/backfill_nse_fo.py) in step with the library.
  It bulk-loads every NSE dataset the lake serves from whole-market files, so update it, its
  tests (`tests/test_backfill_nse_fo.py`) and its docs
  ([usage](docs/usage.md#backfilling-years-of-nse-files),
  [implementation](docs/implementation.md#the-backfill-script)) when a change:
  - adds or removes an NSE dataset, or changes what a read needs stored (a new file per
    session, a new archive start date, a new dependency such as the rename list);
  - renames a dataset or source, or changes the storage folder layout (`take_inventory` and
    `blob_sizes` read it directly) or adds a storage backend;
  - changes a key format, a failure status or error type, the evidence it reads
    (`source_file_gap`), or the API it calls (`get`, `get_exchange_calendar`,
    `nse_symbol_lineage`, `get_corporate_action_ledger`).
  If a change needs none of these, say so in your summary.
- Run `uv run pytest` and `uv run ruff check . && uv run ruff format --check .` from this folder.
