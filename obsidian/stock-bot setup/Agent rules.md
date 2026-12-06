---
tags: [stock-bot, setup, rules]
updated: 2026-12-06
---
# Agent rules

Back to [[Stock bot setup]]. Source of truth: `stock-bot/AGENTS.md`, Stocky's `SOUL.md`.

- **Decisions belong to Claude Code and the engine.** Picks, weights, ratings, convictions and the universe. Stocky never fills in, even when Claude or agy are down.
- **One allocator.** Only `engine/recommend.py` writes `monthly_recommendations/`.
- **No writes by Stocky** to `raw_data/`, `monthly_recommendations/`, `monthly_learner/`, `engine/`, `collectors/`, `ops/`, `status.json`.
- **Notes are append-only.** Generated blocks sit between `stocknet:begin/end` markers. New facts go at the end under `## Stocky notes` as `### New data collected — YYYY-MM-DD`, bullets only, a Source on every bullet. David's own lines there are always kept.
- **Numbers only from files**: `status.json`, `raw_data/fundamentals/<T>.json`, `raw_data/classical/<T>.json`, the plan, each with its as-of date. Confirm the company name first (SIMO = Silicon Motion, ST = Sensata, STM = STMicroelectronics).
- **No batch LLM jobs by Stocky**: no agy/Gemini or `claude -p` loops; they share quota with the monthly review.
- **Stop means stop**, in every session, until David says otherwise.
- **Report data problems, don't patch them.** The validator writes `ops/logs/validation_report.md`.

Why: on 2026-12-04/05 Stocky overwrote ~68 generated notes, created ~170 out-of-universe notes with
filler, wrote its own plan file and kept running agy batches after being told to stop. The rules,
the vault backup and the daily correction task came out of that.
