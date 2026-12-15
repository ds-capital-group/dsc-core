# Running the lake: the daily job, its watch, alerts, backups and moving

This is the runbook for whoever operates the lake. The lake's owner is Claude ([ownership plan](ownership-plan.md)).
What is signed off for production is in [`validated.md`](../validated.md).

**Not scheduled yet.** NSE's terms restrict automated collection. Nothing below runs on a schedule until the NSE usage rights are settled (DSC-75).

## The daily job

`python -m dsc_datalake.daily_job` has two commands. It runs `refresh_daily` and `require_ready`
([usage](usage.md)) and decides when to alert.

| Command | Where | When (India time) | Credential |
| --- | --- | --- | --- |
| `refresh` | the job machine | every 30 minutes, 18:30 to 07:30, every day | the only write credential |
| `watch` | a different machine | 07:45 every day | read-only (DSC-71) |

Both read one settings file, for example `job.json`:

```json
{"symbols": ["NSE:RELIANCE", "NSE:TCS"], "start": "2024-01-01", "max_excluded": 2}
```

- `symbols` and `start` are what forecasts need. `start` is how far back the run checks history.
- `max_excluded` is how many stocks may be left out, each named in an alert, when only they have a problem.
- `convention` defaults to `split_adjusted`.
- Unknown settings are refused, so a typo can't be silently ignored.

Example crontab on a machine set to India time (any scheduler works):

```text
*/30 18-23,0-7 * * *  cd /srv/dsc && uv run python -m dsc_datalake.daily_job refresh --config job.json --state state
45 7 * * *            cd /srv/dsc && uv run python -m dsc_datalake.daily_job watch --config job.json --state state
```

In the crontab, the refresh line also starts at 18:00 and runs until 07:59. That is harmless: before the session's file is final the job holds quietly, and once a session is ready each rerun returns at once.

### When it alerts

| Situation | Alert |
| --- | --- |
| Session ready | One line: `Data lake ready for <date>: N stocks[; left out ...]`. No line means something is wrong. |
| NSE hasn't published the file yet | Nothing until the deadline (07:30 the next morning): NSE is often late. |
| Still not ready at the deadline | `NOT READY for <date>: forecasts are blocked. <why>` |
| A data problem (bad file, unresolved action, ISIN change) | At once: waiting won't fix it. |
| A stock left out | At once, with the reason. Forecasts get it only through `allow_excluded=True`. |
| The job or its machine died | The watch, at 07:45: `Watch: NOT READY for <date> ...` |
| The job itself crashed | `Daily job refresh failed: ...`, exit status 2 |

- **Each line is sent once.** `--state` remembers what was sent for 30 days, so reruns don't repeat it.
- **Exit status:** 0 when ready, 1 when not, 2 when the command failed. A scheduler that alerts on a nonzero exit is a third line of defence.

### Where alerts go

Alerts go to every sink configured:

- stderr;
- `<state>/alerts.log`;
- a Slack incoming webhook, when `DSC_ALERT_WEBHOOK` is set.

The webhook URL is a secret, so it lives only in the environment, never in a file in this repository. If one sink fails, the others still get the line.

## Backups

On a different provider or disk from the lake:

```python
from dsc_datalake.storage.mirror import mirror_storage, verify_lake
mirror_storage(lake.storage, backup)                     # copies what's new; deletes nothing
assert verify_lake(backup, against=lake.storage).ok      # every file of every version, by hash
```

- **History is never lost.** A backup keeps old versions even after the lake has pruned them.
- **Restricted files stay put.** Kalshi's restricted files are never copied.
- **Schedule.** Run it weekly, and restore-test a past run during the weekly audit.

## Moving the lake

Use this when the cloud account goes away or a provider changes. Nothing but the storage settings depends on where the lake is.

1. **Stop writes.** Stop the `refresh` schedule. Forecasts can keep reading.
2. **Copy.** Run `mirror_storage(old, new)` from the live lake. If the lake is gone, copy from the latest backup instead.
3. **Prove the copy.** Run `verify_lake(new, against=old)`. It must be `ok`, with the same version count as the old lake.
4. **Point everything at the new place:**
   - for a folder on a disk: `DSC_DATALAKE_ROOT`;
   - for Azure: `DSC_DATALAKE_AZURE_*`;
   - for another cloud: a `Storage` class for it (one file, like `storage/azure_blob_storage.py`).
   - Then issue a new read-only credential for readers.
5. **Check reads.** Run a test read:
   - `lake.at(<a past moment>).get_equity_prices(...)` must equal the same read from the old place;
   - `require_ready` must pass for the latest session.
6. **Restart** the `refresh` schedule, and the `watch` with the new read-only credential.
7. **Record the move** in `validated.md`'s backup section by regenerating it.
