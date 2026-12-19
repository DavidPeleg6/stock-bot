# Setting up the stock bot from scratch

This guide rebuilds the whole system on a clean Windows 11 machine. The original machine's paths are
used as examples; `setup/patch_paths.py` rewrites them to yours.

| Thing | Original location |
|---|---|
| Project | `C:\Users\David\Desktop\stock-bot\stock-network` |
| Python | `C:\Users\David\AppData\Local\Programs\Python\Python312\python.exe` (3.12.8) |
| Obsidian vault | `C:\Users\David\Documents\Obsidian Vault` |
| Hermes home | `D:\Hermes` (env var `HERMES_HOME`), profile `stocky` |
| agy CLI | `C:\Users\David\AppData\Local\agy\bin\agy.exe` |
| Claude scheduled tasks | `%USERPROFILE%\.claude\scheduled-tasks\` |

Budget about half a day: 30 minutes of installs, 1-2 hours for the first data build, the rest checking.

---

## 1. Install the tools

1. **Python 3.12** from python.org (tick "Add to PATH"), or `winget install Python.Python.3.12`.
2. **Obsidian** (`winget install Obsidian.Obsidian`). Create or open a vault, e.g. `Documents\Obsidian Vault`.
3. **Claude desktop app** with Claude Code (Code tab). Sign in. Scheduled tasks need the app running.
4. **Hermes Agent** (Nous Research). The original came from the Microsoft Store package
   `NousResearchInc.HermesAgent` (v0.23.5); the docs also give a PowerShell installer,
   `iex (irm https://hermes-agent.nousresearch.com/install.ps1)`. Set the home folder before first run:
   ```powershell
   [Environment]::SetEnvironmentVariable("HERMES_HOME", "D:\Hermes", "User")
   ```
5. **agy** (Antigravity CLI, Gemini). Install it, sign in, then check `agy usage` shows a weekly quota.
   The pipeline calls it as `agy -p ... --model <model>`: `gemini-4-neon-medium` for the stock-pick review and learner (engine/agy_client.py), `gemini-4-hydrogen-medium` for relationship research (collectors/agy_relationships.py).
6. **Git** (`winget install Git.Git`) if you will clone this kit from GitHub.

## 2. Put the files in place

```powershell
git clone <this repo> C:\src\stock-bot-kit
cd C:\src\stock-bot-kit
copy .env.example .env      # then edit .env: paths, SEC_IDENTITY, dashboard URL
```

Copy the folders to their homes:

| From the kit | To |
|---|---|
| `AGENTS.md` | `<STOCKBOT_ROOT>\AGENTS.md` |
| `stock-network\` | `<STOCKBOT_ROOT>\stock-network\` |
| `hermes\profiles\stocky\scripts\*.py` | `%HERMES_HOME%\scripts\` **and** `%HERMES_HOME%\profiles\stocky\scripts\` |
| `claude-code\scheduled-tasks\<task>\SKILL.md` | `%USERPROFILE%\.claude\scheduled-tasks\<task>\SKILL.md` (step 6) |

Then rewrite the hardcoded paths in the installed copies (dry run first):

```powershell
python setup\patch_paths.py --env .env --target <STOCKBOT_ROOT> --dry-run
python setup\patch_paths.py --env .env --target <STOCKBOT_ROOT>
python setup\patch_paths.py --env .env --target $env:HERMES_HOME\scripts
```

Set the runtime variables from `.env` as user environment variables (at least `SEC_IDENTITY`; the rest
have defaults):

```powershell
[Environment]::SetEnvironmentVariable("SEC_IDENTITY", "StockNetwork Research Bot you@example.com", "User")
```

## 3. Python packages

```powershell
python -m pip install -r <STOCKBOT_ROOT>\stock-network\requirements.txt
```

## 4. First data build

```powershell
python C:\src\stock-bot-kit\setup\bootstrap.py --root <STOCKBOT_ROOT>\stock-network --no-llm   # without agy
python C:\src\stock-bot-kit\setup\bootstrap.py --root <STOCKBOT_ROOT>\stock-network            # with the agy review
```

`bootstrap.py` runs, in order: `collectors/run_weekly.py --skip-discovery` (universe, prices,
correlations, edge stats, signals → `status.json`, SEC filings, earnings events, news, graph),
`edge_stats.py` + `build_graph.py` again, `fundamentals.py`, `classical_narrative.py` (agy; only
tickers without a shipped narrative), `engine/tech100.py`, `engine/recommend.py --month <this month>`,
`engine/run_daily.py`, `ops/validate_data.py`, `ops/build_obsidian.py`, `ops/build_report.py`.

Check: `monthly_recommendations/current.json` has 12 positions, `reports/index.html` opens,
`ops/logs/validation_report.md` has no ERROR lines you cannot explain, and the vault has
`stock-network/companies/<TICKER>.md` notes.

## 5. Hermes: the `stocky` profile and its cron jobs

1. Create the profile: `hermes profile create stocky` (or start Hermes once and add it in the app).
2. Copy into `%HERMES_HOME%\profiles\stocky\`: `SOUL.md`, `profile.yaml`, `memories\MEMORY.md`,
   `memories\USER.md`, `skills\research\stock-analysis\SKILL.md`, `skills\note-taking\obsidian\SKILL.md`
   (the last one replaces the bundled skill; it adds the vault exception at the top).
3. Merge `config.example.yaml` into the profile's `config.yaml` (the keys that matter: `model` = local
   llama.cpp `Qwen3.6-35B-A3B-UD-Q4_K_M` at `http://127.0.0.1:18434/v1` via Hermes' local runtime,
   `terminal.timeout: 4800`, `tool_output` limits, the MoA block if you use OpenRouter / Codex, and the
   dashboard block). Fill the `<...>` placeholders; put API keys in the profile `.env`, never in YAML.
4. Recreate the cron jobs (dry run prints the commands):
   ```powershell
   python setup\create_hermes_jobs.py
   python setup\create_hermes_jobs.py --apply
   hermes cron list ; hermes -p stocky cron list ; hermes cron status
   ```
   Result: six script-only jobs (`--no-agent`, the script's stdout is the delivered message) plus
   Stocky's agent jobs (deep-dive lanes, validator, supervisor). Each agent job runs a plain-code
   pre-step first, which does the routine work and skips the model when nothing is due:

   | Job | Profile | Schedule (local) | Runs |
   |---|---|---|---|
   | Daily Data + Alerts + Tracking | default | 07:00 Tue-Sat | `cron_entry.py daily` |
   | Intraday Alert | default | 17:30 and 21:30 Mon-Fri | `cron_entry.py intraday` (silent when nothing moved) |
   | Weekly Signals + Link Discovery | default | Mon 08:00 | `cron_entry.py weekly` |
   | Monthly Link Maintenance + Research | default | 25th 09:00 | `cron_entry.py relationships` |
   | Universe Expansion Wave | default | Wed 03:00, **paused** | `cron_entry.py expand` (replaced by the Claude task) |
   | Monthly Close → Learn → Recommend | stocky | 1st 08:00 | `cron_entry.py monthly` |
   | Weekly Obsidian vault backup | stocky | Sun 03:00 | `stocky_vault_backup.py` |
   | Deep-dive enrichment lanes | stocky | hourly, staggered | `stocky_lane_pre.py` (picks + claims a ticker, 7-day rule, adds collected data) -> agent writes bullets via `stocky_dd_append.py` (lint + TF-IDF dedupe) |
   | Deep-dive validator | stocky | every 2 h | `stocky_validate_gate.py` (model only for thin sections) |
   | 20-min supervisor | stocky | every 20 min | `stocky_supervisor_gate.py` (fleet, viewer, log in code; model for sync items, retirements, DB depth) |

   `--deliver origin` sends output back where the job was created; change it to `telegram`, `discord`
   or `local` to suit your setup. The vault backup writes to `%HERMES_HOME%\backups\obsidian_vault`.

## 6. Claude Code: scheduled tasks and memory

1. In the Claude desktop app, Code tab, open `<STOCKBOT_ROOT>\stock-network` as the folder.
2. Create two scheduled tasks (Scheduled → New, or ask Claude to create them), each pointed at that
   folder, with the prompt from the kit's SKILL.md and the schedule from `schedules.json`:
   - `stocknet-daily-enrichment-correction`: every day 06:00
   - `stocknet-weekly-expansion`: Wednesday 03:00
3. Project memory: copy `claude-code\memory\*.md` to
   `%USERPROFILE%\.claude\projects\<folder-slug>\memory\` where the slug is the project path with
   `:` and `\` replaced by `-` (for the original: `C--Users-David-Desktop-stock-bot-stock-network`).
4. Optional: the flow-diagram preview server is `.claude\launch.json` (`python -m http.server 8765`).

## 7. Verify end to end

- `python ops\cron_entry.py intraday` prints nothing on a quiet day; `python ops\cron_entry.py daily`
  prints the alert block and the portfolio line.
- `hermes cron run <daily job id>` delivers the same report through Hermes.
- Ask Stocky "what is in the current plan?": it should cite `current.json` and its as-of date.
- Run the daily correction task once by hand from the app; it should write
  `ops/logs/enrichment_correction_<date>.md`.
- After a week: `%HERMES_HOME%\backups\obsidian_vault` has a zip and the backup report shows no
  unexpected deletions.

## 8. Rules that keep it healthy

Read `AGENTS.md`. In short: only `engine/recommend.py` allocates; Stocky only appends dated, sourced
sections under `## Stocky notes`; numbers are quoted only from the data files with their as-of date;
data problems are reported, not patched by hand; a stop request from David or Claude applies to every
session.

## 9. Pausing Hermes (2026-12-19)

Closing the Hermes app does not stop its background work: the gateway (started at login) keeps running every
cron job, the local Gemma llama-server and a browser daemon. To pause all of it until the app is opened again:
double-click `Pause Hermes.vbs` on the desktop, or run
`python D:\Hermes\scripts\hermes_pause.py pause` (also `status`, `resume`; copy in
`hermes/default-profile/scripts/hermes_pause.py`). It writes `D:\Hermes\PAUSED.json`, stops the gateway,
Gemma keeper, llama-server and browser daemon, and parks the login launcher target in
`D:\Hermes\gateway-service\paused_startup\` so a reboot does not restart it. Opening the Hermes app starts the
gateway (`gateway ensure` spawns python directly); the governor's first run sees the app, clears the flag and
restores the launcher. Missed jobs catch up once. Claude-side tasks (morning email, Windows "StockBot
auto-push") are not affected. Log: `D:\Hermes\logs\pause.log`.

Child processes of scheduled jobs must not open console windows (they flash and drop game frame rate):
use `creationflags=CREATE_NO_WINDOW`, never `DETACHED_PROCESS`, for subprocesses started from pythonw or
detached parents.

## Keeping the kit current

On the live machine: `python tools\sync_from_live.py`, review `git diff`, commit. The sync ends with a
secret scan and exits non-zero if it finds anything that looks like a credential.
