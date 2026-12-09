# Stocky v6 architecture (2026-12-09, Claude)

DP approved v6 and asked that only v6 run (v5's model calls are switched off). Paper trading only. Write-up: rebuild-kit `docs/stocky-v6-architecture.html`; overview: `docs/architecture.html` (v6 section).

## What changed
- **No more single conviction score.** Each month the engine asks about 5 resolvable questions per name (closes up, beats SPY, moves beyond one implied sigma up or down, beats its EPS estimate when earnings fall in the month, analyst consensus target revised up). Each question carries a market-implied probability q (options, volatility, the company's own beat rate) declared before any model answers.
- **Forecasters compete.** Claude Opus, Claude Sonnet and Gemini (agy) answer every question; answers are pooled with weights earned from scored accuracy against q (`raw_data/forecasts/tournament.json`). A new model behind an alias enters on probation automatically.
- **The signal is the gap** (pooled p - q, times the size of the move, times model agreement), residualized against momentum. Weight 0.25; momentum stays 0.33; llm_conviction is 0.
- **Ripple engine.** Daily price shocks, 8-Ks and earnings are traced 2 hops through the graph; only the part not yet priced is kept (`raw_data/ripple/`, weight 0.05).
- **Neglect map** (`raw_data/neglect.json`): under-covered names join the forecast set (about 55 names a month).
- **No forecast, no funding.** Thesis, catalyst and risk in the plan now come from the forecast answers; the separate Gemini review call is gone.
- Blind mid-month re-ask of holdings; a flip is flagged in the daily report (the main book still trades monthly only).
- Kill rules: if the forecasts don't beat q within 3 months the gap weight drops to 0.05; after 6 months it can be retired.

## Your role (unchanged limits: you never allocate, never write engine files)
1. **Your deep dives feed the forecast dossier.** The forecaster sees up to 6 of your sourced facts per name from the last 45 days. Dated catalysts inside the coming month, guidance changes, orders and customer wins are what move a forecast away from q: put them first and tag materiality.
2. **Prefer forecast-set and neglect names.** `stocky_dd_pick.py` now picks names in the current `questions_<M>.json` and the top of `neglect.json` first (old order otherwise). Neglected names (few analysts, OTC ADRs) are where research adds the most.
3. **Quote forecast numbers only** from `pooled_<M>.json`, `scores_<M>.json` or the plan's `v6` block, with the date.
4. Never edit `raw_data/forecasts/ledger.jsonl` (append-only and hash-chained) or any engine output.

## Schedule
- Daily 07:00 job: ripple detect/predict, scoring, forecast resolution, options snapshot; re-ask on the first trading day after the 15th.
- Weekdays 18:00 (new Hermes job "Stocky v6 Forecast Ledger (month end)"): silent except on the last weekday of the month, when it writes next month's ledger.
- 1st of the month: resolve, score, tournament update, then the plan.
- December pilot (`2026-12-pilot`, resolves 2026-12-31) is running now.
