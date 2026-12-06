---
tags: [stock-bot, setup]
updated: 2026-12-06
---
# Rebuild from scratch

Back to [[Stock bot setup]]. Full guide: `SETUP.md` in the [[Rebuild kit]].

1. Install Python 3.12, Obsidian, the Claude desktop app, Hermes Agent (set `HERMES_HOME`), agy, Git.
2. Clone the kit, copy `.env.example` to `.env`, fill in paths and `SEC_IDENTITY`.
3. Copy `stock-network/` and `AGENTS.md` into place; copy the Hermes wrapper scripts into `%HERMES_HOME%\scripts` and the stocky profile's `scripts`.
4. `python setup\patch_paths.py --env .env --target <STOCKBOT_ROOT>` (dry run first).
5. `pip install -r stock-network\requirements.txt`.
6. `python setup\bootstrap.py --root <STOCKBOT_ROOT>\stock-network --no-llm` for the first data build (1-2 h), then again without `--no-llm` once agy is signed in.
7. Hermes: create profile `stocky`, copy SOUL, memories, the two skills, merge `config.example.yaml`; then `python setup\create_hermes_jobs.py --apply`.
8. Claude: recreate the two scheduled tasks from `claude-code/scheduled-tasks/` with the times in [[Schedules]]; copy the project memory files.
9. Verify: `cron_entry.py daily` prints a report, Stocky answers from `current.json`, the 06:00 task writes its log.
