# Notes for agents working in data-lake

- Before changing code in `src/`, read [`docs/implementation.md`](docs/implementation.md). It
  explains the design and the rules that are easy to break by accident.
- [`docs/usage.md`](docs/usage.md) describes the library from a caller's point of view.
- Keep both up to date with every change. Follow
  [`.agents/skills/keep-docs-up-to-date/SKILL.md`](.agents/skills/keep-docs-up-to-date/SKILL.md)
  before you finish a task here.
- Run `uv run pytest` and `uv run ruff check . && uv run ruff format --check .` from this folder.
