# Running the lake: the daily job, its watch, alerts, backups and moving

This is the runbook for whoever operates the lake. The lake's owner is Claude ([ownership plan](ownership-plan.md)).
What is signed off for production is in [`validated.md`](../validated.md).

**Live since 2026-12-16.** Devesh lifted the pause on NSE collection on 2026-12-15. The question of NSE's usage rights (DSC-75) stays open but no longer blocks collection. The refresh runs on the Azure VM `dsc-data-lake` (resource group `DSC`, Central US):

- **Code:** a detached checkout of `main` at `~/dsc-lake-prod`; deploy by checking out the new `main` and running `uv sync`.
- **Settings:** `~/dsc-lake-ops/job.json` lists 323 stocks, checking history from 2025-12-01. These are the 349 stocks of the sign-off rescan minus 26 that no longer trade (merged, delisted or renamed before the window). Older history is covered by the separate sign-off rescan.
- **Command:** `~/dsc-lake-ops/refresh.sh`, run by the VM's crontab. The VM's clock is UTC, so 18:30–07:30 India time is 13:00–02:00 UTC:

  ```text
  */30 13-23,0-1 * * *  $HOME/dsc-lake-ops/refresh.sh >> $HOME/dsc-lake-ops/cron.log 2>&1
  0 2 * * *             $HOME/dsc-lake-ops/refresh.sh >> $HOME/dsc-lake-ops/cron.log 2>&1
  ```

  A run that finds the day already done exits at once. So does a run that starts while another is still going (a non-waiting lock on `state/refresh.lock`).
- **First run:** started by hand, 2026-12-16 07:30–11:09 UTC, for the 2026-12-15 session. It took 3 h 40 min, mostly refreshing every stock's corporate-action list from NSE for the first time. 316 stocks were ready. Seven were left out: CCAVENUE, GUJENERGY, ICICILIFE and LTM because they traded under another symbol for part of the window, so their history is incomplete, and HCC, HINDUNILVR and VEDL because each has a corporate action whose factor isn't resolved yet.
- **State:** `~/dsc-lake-ops/state`.
- **Not set up yet:** the watch (it needs a second machine and the read-only credential, DSC-71) and the Slack webhook. Until then, alerts go to stderr and `state/alerts.log` only.
- **NSE hosts:** NSE blocks automated clients on `www.nseindia.com` and retired `betanseapi.nseindia.com`. The lake reads NSE's API from `www.nseindia.in` and its files from `nsearchives.nseindia.com`.

## The daily job

`python -m dsc_datalake.daily_job` has two commands. It runs `refresh_daily` and `require_ready`
([usage](usage.md)) and decides when to alert.

| Command | Where | When (India time) | Credential |
| --- | --- | --- | --- |
| `refresh` | the job machine | every 30 minutes, 18:30 to 07:30, every day | the only write credential |
| `watch` | a different machine | 08:30 every day | read-only (DSC-71) |

Both read one settings file, for example `job.json`:

```json
{"symbols": ["NSE:RELIANCE", "NSE:TCS"], "start": "2024-01-01", "max_excluded": 2}
```

- `symbols` and `start` are what forecasts need. `start` is how far back the run checks history.
- `max_excluded` is how many stocks may be left out, each named in an alert, when only they have a problem.
- `convention` defaults to `split_adjusted`.
- Unknown settings are refused, so a typo can't be silently ignored.

Example crontab on a machine set to India time (any scheduler works; the VM's UTC crontab is above):

```text
*/30 18-23,0-7 * * *  cd /srv/dsc && uv run python -m dsc_datalake.daily_job refresh --config job.json --state state
30 8 * * *            cd /srv/dsc && uv run python -m dsc_datalake.daily_job watch --config job.json --state watch-state
```

In this example crontab, the refresh line also starts at 18:00 and runs until 07:59. That is harmless: before the session's file is final the job holds quietly, and once a session is ready each rerun returns at once.

- **Overlapping runs:** if one run is still going when the next starts, the new run exits at once.
- **Why the watch runs at 08:30:** it leaves the 07:30 attempt time to finish.
- **Separate state folders:** the watch keeps its own `--state` folder, normally on its own machine.

### When it alerts

| Situation | Alert |
| --- | --- |
| Session ready | One line: `Data lake ready for <date>: N stocks[; left out ...]`. No line means something is wrong. |
| NSE hasn't published the file yet | Nothing until the deadline (07:30 the next morning): NSE is often late. |
| Still not ready at the deadline | `NOT READY for <date>: forecasts are blocked. <why>` |
| A data problem (bad file, unresolved action, ISIN change) | At once: waiting won't fix it. |
| A stock left out | At once, with the reason. Forecasts get it only through `allow_excluded=True`. |
| The job or its machine died | The watch, at 08:30: `Watch: NOT READY for <date> ...` |
| The job itself crashed | `Daily job refresh failed: ...`, exit status 2 |

- **Repeats:** a line already sent is sent again only after 12 hours, so a lasting problem reminds twice a day without flooding. Request IDs and timestamps inside error text don't make a line count as new.
- **Delivery failures:** a line that a sink failed to take is tried again on the next run.
- **Broken state file:** if the state file is unreadable, it is set aside and alerts still go out.
- **Exit status:** 0 when ready, 1 when not ready yet (normal every evening while NSE is late), 2 when the command failed. If the scheduler alerts on exit status, alert on 2 only.

### Where alerts go

Alerts go to every sink configured:

- stderr;
- `<state>/alerts.log`;
- a Slack incoming webhook, when `DSC_ALERT_WEBHOOK` is set.

The webhook URL is a secret. It lives only in the environment, never in a file in this repository, and it is blanked out of any error text before that text is logged. If one sink fails, the others still get the line.

## Backups

On a different provider or disk from the lake:

```python
from dsc_datalake.storage.mirror import mirror_storage, verify_lake

mirror_storage(lake.storage, backup)  # copies what's new; deletes nothing
assert verify_lake(backup, against=lake.storage).ok  # every file of every version, by hash
```

- **History is never lost.** A backup keeps old versions even after the lake has pruned them.
- **Restricted files stay put.** Kalshi's restricted files are never copied.
- **Schedule.** Run it weekly, and restore-test a past run during the weekly audit.

## Moving the lake

Use this when the cloud account goes away or a provider changes. The data depends on nothing but the storage settings. One exception: the restricted Kalshi files are never copied by these tools. Their licence decides where they may go, so move them by hand or leave them.

1. **Stop writes.** Stop the `refresh` schedule. Forecasts can keep reading.
2. **Copy.** Run `mirror_storage(old, new)` from the live lake. If the lake is gone, copy from the latest backup instead (`mirror_storage(backup, new)`).
3. **Prove the copy:**
   - `verify_lake(new, against=<what you copied from>)` must be `ok`;
   - `verify_lake(new).versions` must equal `verify_lake(<what you copied from>).versions`.
4. **Point everything at the new place:**
   - for a folder on a disk: `DSC_DATALAKE_ROOT`;
   - for Azure: `DSC_DATALAKE_AZURE_*`.
   - Another cloud needs a `Storage` class for it (one file, like `storage/azure_blob_storage.py`) and a setting in `settings.py` that selects it. That is a code change made by pull request, because `DataLake()` and the daily job build their storage from settings.
   - Then issue a new read-only credential for readers.
5. **Check reads.** Run a test read:
   - `lake.at(<a past moment>).get_equity_prices(...)` must equal the same read from the old place or the backup;
   - `require_ready` must pass for the latest session.
6. **Restart** the `refresh` schedule, and the `watch` with the new read-only credential.
7. **Record the move** in `validated.md`'s backup section by regenerating it.
