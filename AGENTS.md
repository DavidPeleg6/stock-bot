# Rules for agents working in stock-bot/ (read first)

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
