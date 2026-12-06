---
tags: [stock-bot, setup]
updated: 2026-12-06
---
# Schedules

Back to [[Stock bot setup]]. Times are local (UTC+2 on the original machine).

| When | Job | Runs on | Calls |
|---|---|---|---|
| every 20 min | Enrichment keep-alive (5 notes per run) | Hermes, stocky profile, agent | `stock-analysis` skill |
| daily 06:00 | Daily correction of Stocky's data | Claude scheduled task | `ops/enrichment_audit.py` + Sonnet subagents |
| Tue-Sat 07:00 | Daily data, alerts, tracking | Hermes, default profile, script | `ops/cron_entry.py daily` |
| Mon-Fri 17:30 and 21:30 | Intraday alert (silent when quiet) | Hermes, default, script | `cron_entry.py intraday` |
| Mon 08:00 | Weekly signals + link discovery | Hermes, default, script | `cron_entry.py weekly` |
| Wed 03:00 | Universe expansion, +100 toward 1,000, then radar swaps | Claude scheduled task | collectors + Sonnet subagents |
| Wed 03:00 (paused) | Old expansion wave | Hermes, default, script | `cron_entry.py expand` |
| Sun 03:00 | Obsidian vault backup | Hermes, stocky, script | `stocky_vault_backup.py` |
| 25th 09:00 | Link maintenance + new-ticker research | Hermes, default, script | `cron_entry.py relationships` |
| 1st 08:00 | Monthly close → learn → recommend | Hermes, stocky, script | `cron_entry.py monthly` |
| 2026-12-10 08:00 | One-off funding-day re-plan | Hermes, default, script | `cron_entry.py replan` |

Script-only Hermes jobs (`--no-agent`) deliver the script's stdout as the message, so the reports come
from `ops/cron_entry.py`, not from the local model.

Recreate them on a new machine with `setup/create_hermes_jobs.py` (see [[Rebuild from scratch]]).
