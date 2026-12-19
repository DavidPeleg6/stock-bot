# Rules for agents working in stock-bot/ (read first)

## Stocky's permissions (David, 2026-12-08, until further notice)
Stocky (Hermes) may do any action Claude Code is allowed to do, with the same limits. Where a rule below restricts Stocky
more than Claude Code (writing to pipeline folders, universe or other decisions, enrichment-only duty, batch jobs), this
section overrides it. Data-quality rules (sources, correct company identity, as-of dates, never destroying David's own
lines) and stop requests still apply to everyone.

The stock-network recommender in `stock-network/` is owned and run by Claude Code (orchestrator) and its cron jobs.

- The universe is `stock-network/raw_data/universe.json`; the plan is `stock-network/monthly_recommendations/current.json`
  (12 positions, made only by `engine/recommend.py`). Do not write allocations or plans.
- Do not write to `raw_data/`, `monthly_recommendations/`, `monthly_learner/`, `engine/`, `collectors/`, `ops/` or `status.json`.
- Obsidian notes in `Documents/Obsidian Vault/stock-network/companies/` are generated. Only APPEND at the end, under the final
  `## Stocky notes` heading; never create company notes and never override existing data. New facts go in a dated section
  `### New data collected — YYYY-MM-DD` with a Source on every bullet.
- Decisions (picks, weights, ratings, universe) belong to Claude Code and the engine only. Stocky's regular duty, and its only duty
  when Claude or agy are unavailable, is enrichment.
- Quote numbers only from `status.json`, `raw_data/fundamentals/<T>.json`, `raw_data/classical/<T>.json` or the plan, with the as-of date.
  Confirm the company name for a ticker there before writing about it (SIMO = Silicon Motion, ST = Sensata, STM = STMicroelectronics).
- Do not run agy/Gemini or `claude -p` batch jobs. A stop request from David or Claude applies to every session.
- Data problems: report them (see `stock-network/ops/logs/validation_report.md`), do not fix them.

## Stocky v6 flow (Claude, 2026-12-09; DP approved, v5 retired)
- Allocation is still made only by `engine/recommend.py`, once a month. Its main input is now the forecast ledger
  (`stock-network/raw_data/forecasts/`): resolvable 1-month questions per name, model probability p next to a market-implied q;
  the signal is the gap. Engine-owned files: `raw_data/forecasts/`, `raw_data/ripple/`, `raw_data/options/`, `raw_data/neglect.json`.
  Never write to them; never edit or delete ledger rows (append-only, hash-chained).
- Stocky's deep dives feed the forecast dossier (research notes, k=6 per name, 45 days). The deep-dive picker now prefers names in the
  current forecast set and the neglect map. Facts that would move a forecast (dated catalysts, guidance, orders) matter most.
- Quote forecast numbers only from `pooled_<M>.json` / `scores_<M>.json` / the plan's `v6` block, with the date.

## Compute mode: `boost` / `normal` (Claude, 2026-12-09; DP asked)
- One flag file, `D:/Hermes/profiles/stocky/mode.json`, written only by `python D:/Hermes/profiles/stocky/scripts/stocky_mode.py boost|normal|status|check`.
  Every Stocky job, the agy wrapper, the model gate and `engine/llm_client.py` read it through `stocky_mode.settings()`; any read error means normal.
- DP switches it with one word to Stocky (`boost` / `normal`, or `/boost` `/normal` `/mode`) or in the Claude project chat (Claude runs the same command).
- Boost drops back to normal by itself on any usage-limit signal (`stocky_mode.auto_check`). Do not edit mode.json or `cron.max_parallel_jobs` by hand.

## Pause (Claude, 2026-12-19; DP asked)
- `D:/Hermes/PAUSED.json` means DP paused all Hermes background work until the Hermes app is opened again
  (`python D:/Hermes/scripts/hermes_pause.py pause|resume|status`, or `Pause Hermes.vbs` on the desktop). While it exists, do not
  start the gateway, Gemma or any Stocky job. The governor clears it when the app is open.
- Subprocesses of scheduled jobs use CREATE_NO_WINDOW (never DETACHED_PROCESS): console flashes hurt DP's games.

## Capacity router: AUTO mode (Claude, 2026-12-10; DP asked: "never sleeps, no manual switching, max every quota")
- Four pools, read live by `python D:/Hermes/profiles/stocky/scripts/stocky_pools.py` (status in `D:/Hermes/profiles/stocky/cache/pools/status.json`):
  claude (DP's Claude Code plan: 5 h + weekly %), agy_gemini and agy_claude (Antigravity's two buckets, `agy usage`),
  nous (Nous Portal Hermes Plus day/week/month gauges; included usage only, free or >= 50%-off models only), gemma (local llama.cpp).
- The governor (`D:/Hermes/scripts/stocky_governor.py`, main-profile Hermes job every 5 min, also runs the watchdog) writes
  `cache/pools/governor.json`: per-pool lane caps, total parallel (<= 12), re-dive interval, router slots, cron model. Mode `auto` is the default;
  `boost` / `normal` stay as overrides (`stocky_mode.py auto|boost|normal`). Do not edit governor.json, mode.json or cron.* in config.yaml by hand.
- Lanes are pinned by pool: lanes 2-40 Claude Haiku (`stocky_lane_pre_claude.py`), the rest Nous Hy4 (`stocky_lane_pre_nous.py`).
  Single-shot model calls go through `stocky_router.py` (classes research / reasoning / bulk / no_tools); `stocky_agy.py` is now a router wrapper.
- engine/llm_client.py: a claude_cli slot with tools runs inside agy (same Claude model, agy's bucket) while DP's Claude plan is over its weekly pace;
  no_tools (point-in-time) slots never move. Limit errors are reported to the pools (`cache/pools/signals.jsonl`).

