---
name: keep-docs-up-to-date
description: Keeps the data-lake (dsc_datalake) documentation in step with the code. Use after any change under data-lake/ that affects behaviour, the public API, datasets, sources, storage, settings, log events, safety rules or design, and before finishing a task in data-lake/. Also use when starting work in data-lake/ to load the context that the code alone doesn't show.
---

# Keep the data-lake docs up to date

The docs are how the next person or agent learns what this module does and why. Code shows
*what*; the docs must carry *how to use it* and *why it's built this way*. Treat a doc update as
part of the change, not a follow-up.

## Before you start

Read `docs/implementation.md` before changing anything in `src/`. It lists the rules that are
easy to break by accident (the cache entry as the commit point, the source error contract,
continuous ranges and history checks, datasets fetched together). If your change goes against one
of them, say so to the user instead of quietly working around it.

## The documents

| File | Audience | Holds |
| --- | --- | --- |
| `README.md` | Everyone, first visit | Setup, quick start, main ideas, safety rules, settings, file map. Short. |
| `docs/usage.md` | People and agents *using* the library from outside | Every public call, its options and return shape, the datasets, errors, log events, where data lives, known limits. No internals. |
| `docs/implementation.md` | People and agents *changing* the library | How the pieces fit, the `get` flow, invariants, why each non-obvious choice was made, source-specific traps, how tests are set up, and the numbered **Decisions** list. |

Paths are relative to `data-lake/`.

## After every change

Go through this list and update whatever your change touched:

- [ ] **Public API** (anything in `dsc_datalake.__all__`, `DataLake` methods, arguments, defaults,
      return columns, errors raised): `docs/usage.md`, and the README if it's shown there.
- [ ] **Datasets** (new dataset, columns, keys, options, timing): `docs/usage.md` dataset section
      and the README table.
- [ ] **Sources** (new source, error mapping, rate limits, quirks you had to handle):
      `docs/implementation.md` under "Sources and errors". Every workaround for a source's
      behaviour gets a line saying what goes wrong without it.
- [ ] **Settings or environment variables**: the tables in `docs/usage.md` and the README, and
      the docstring at the top of `settings.py`.
- [ ] **Log events** (added, renamed, level changed): the lists in `docs/usage.md` and the README.
- [ ] **Caching, storage, locking or safety behaviour**: the matching section of
      `docs/implementation.md`. A new safety rule also goes in the README's safety list and needs
      a test in `tests/test_safety.py`.
- [ ] **A design choice a reader could reasonably undo** (a trade-off, a rejected alternative, a
      "this looks wrong but is on purpose"): add a numbered entry to **Decisions** in
      `docs/implementation.md`. Never renumber old entries; if one is reversed, say so in a new
      entry and mark the old one as replaced.
- [ ] **File moved, added or renamed**: the file table in `docs/implementation.md` and the file
      map in the README.
- [ ] **Something from "Planned next" or "Known limits" is done**: move it into the right section.
- [ ] **NSE datasets, storage layout or the calls the backfill uses changed**: update
      `scripts/backfill_nse_fo.py`, its tests and its docs (see `AGENTS.md` for the triggers).

If the change truly affects none of these (a pure refactor, a test-only change), no doc update is
needed. Say so in your summary to the user.

## What belongs where

- Put it in **usage** if a caller needs it to use the library correctly without reading `src/`.
- Put it in **implementation** if it explains *why*, or warns about something a future change
  could break.
- Leave it out if it only restates what a function name and signature already say.
- Don't put it in either if it's a step-by-step diary of your session. Write the conclusion, not
  the history.

## How to write

- Match the existing style: plain English, short sentences, concrete examples, no jargon where a
  plain word works. The code's docstrings use the same voice.
- Write each fact in one place where you can; link to it from elsewhere instead of copying.
  The README is the exception: it keeps a short version of the key facts on purpose.
- Name real things: files, functions, fields, log events, so readers can search for them.
- Don't use dates or "recently"; describe how things are.

## Check before you finish

1. Every name you mention in the docs still exists: `rg -n "<name>" src tests`.
2. Code examples in the docs still run against the current API.
3. Links between `README.md`, `docs/usage.md` and `docs/implementation.md` still resolve.
4. Tell the user which docs you updated, or why none needed updating.
