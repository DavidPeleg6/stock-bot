---
tags: [stock-bot, setup]
updated: 2026-12-06
---
# Architecture

Back to [[Stock bot setup]]. Interactive page (supply-chain network, loop, plan, backtest, schedule, Tools & repos): `docs/architecture.html` in the [[Rebuild kit]], built by `tools/build_architecture.py`. Original flow diagram: `stock-network/system_flow.html`. One-page summary: `docs/setup-overview.html`.

## Actors

| Actor | Does | Never does |
|---|---|---|
| Claude Code | Owns the code in `collectors/`, `engine/`, `ops/`; daily correction and weekly expansion tasks with Sonnet subagents | Trade |
| agy (Gemini) | Plan review, monthly learner, relationship research, classical narratives | Run outside the pipeline scripts |
| Hermes, profile `stocky` | Runs the script-only cron jobs, delivers reports, enriches notes every 20 min, answers questions | Allocate, rate, change the universe, rewrite notes |
| Obsidian | Shows one generated note per company | |

## Stages

1. **Collect**: prices and correlations (yfinance), signals into `status.json`, SEC filings, earnings dates, news.
2. **Relate**: relationship research per company into `raw_data/agy_research/relationships/`, merged into `raw_data/graph.json` (suppliers, customers, competitors, partners).
3. **Recommend**: features (analyst upside, 12-1 momentum, customer spillover, quality) → top 15 → one agy review → 12 picks with a correlation penalty → Black-Litterman sizing → whole shares of $30k. Only `engine/recommend.py` does this.
4. **Track**: daily mark-to-market of `monthly_recommendations/current.json`.
5. **Learn**: month end, per-signal information coefficient plus agy root causes; weights in `engine/model_config.json` move at most ±0.05.
6. **Archive**: ledger and equity curve.

Outputs: the plan, `reports/index.html`, the company notes, and Hermes messages.

## Enrichment loop

Stocky appends `### New data collected — YYYY-MM-DD` sections with a source per bullet under
`## Stocky notes`. At 06:00 Claude verifies each fact, rewrites or drops it (originals archived in the
vault's `_archive/enrichment_originals/`), and queues new supply-chain links in
`raw_data/enrichment_link_queue.json`, which Wednesday's expansion consumes. See [[Schedules]].
