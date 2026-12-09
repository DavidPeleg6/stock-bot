# engine

## Stocky v6 (live since 2026-12-09; v5 retired)

The model no longer gives one conviction score. Each month it answers ~5 resolvable questions per name (ret_up, beat_spy,
tail_up/tail_dn beyond one implied sigma, eps_beat when earnings fall in the month, pt_rev_up), each next to a market-implied
reference q declared first. The signal is the gap (pooled p - q) x payoff x agreement, residualized against momentum, ret_1m,
target_revision and analyst_upside. Forecasters compete in a scored tournament. The portfolio still rebalances once a month.

| Module | Role |
|---|---|
| `llm_client.py` | One entry point per forecaster slot (`forecasters.json`): `claude_cli` (claude -p, prompt on stdin, `--output-format json`, resolved model id captured) or `agy` (Gemini via agy_client, spaced with Stocky's agy lock). Per-slot daily caps in `logs/llm_usage_<date>.json`; a provider usage limit pauses that slot 30 min and is not counted against the cap. |
| `forecasters.json` | Slots: claude-opus (cap 300/day), claude-sonnet (150), gemini-neon (120); pooling and tournament settings; samples_per_slot 2. |
| `market_implied.py` | q per question: option-chain implied move / call-spread digitals (sanity-checked against a normal model), 63d hist vol fallback, trailing EPS beat rate (default 0.72), trailing PT-revision rate (default 0.5). `--snapshot` = daily point-in-time ATM IV / straddle history (`raw_data/options/history.jsonl`). |
| `forecast_ledger.py` | `raw_data/forecasts/`: questions_<M>.json, append-only hash-chained ledger.jsonl, resolutions.jsonl, scores_<M>.json, pooled_<M>.json, narratives_<M>.jsonl (thesis/catalyst/risk from the forecast answers), flips_<M>.json. CLI `--generate --month M`, `--resolve`, `--score`, `--gap`, `--reask`, `--verify`. Rows count (live) only if created before the first US open after the window start. |
| `tournament.py` | Weights per slot version (`slot@model_id`; a new model behind an alias enters on probation): skill = 1 - Brier/Brier_q on shared questions (120 d), exp(25 x skill), probation 0.5x, challenger cap 25% until 200 resolved, max 15 pts move per update, bench at skill < -0.05 (n >= 60), Platt calibration once n >= 200. |
| `ripple.py` | Daily events (alerts > 5%, 8-K 5.02/1.01/1.02, earnings) -> 2-hop graph neighbourhood -> Opus prediction of 20-day excess return and priced fraction -> decaying unpriced residual (`raw_data/ripple/`). Scored by sign hit and rank IC by hop. |
| `neglect.py` | `raw_data/neglect.json`: under-covered names (few analysts, no options, no SEC data, complex segments; ADV60 >= $5M). |

Flow: last weekday of month 18:00 (`cron_entry.py forecast`) generates next month's ledger for the forecast set
(top 30 composite + 15 ripple + 10 neglect + holdings) -> on the 1st `run_monthly.py` resolves, scores, updates the tournament,
catches up forecasts if missing, then `recommend.py` runs the v6 path: model_config v6 weights (forecast_gap 0.25,
ripple_residual 0.05, llm_conviction 0), only names with a live forecast are funded, hold band top 20, BL view confidence
0.3 + 0.5 x min(1, |gap|/sigma_h). No separate LLM review call. If a month has no forecasts (nor a `<M>-pilot`), recommend uses
`fallback_weights` (pure quant), makes no LLM call and flags `forecast_ledger_missing`. Daily: ripple, resolution, options snapshot,
blind re-ask of holdings on the first trading day after the 15th (flip -> daily report; paper book v6_blind_exit sells).
Paper books (code only): momentum_top12, engine_no_ai, gap_only, v6_blind_exit, ew_universe, main_with_stops, sleeves_30_70,
long_short_130_30; 15 bps per side on traded weight. Kill rules: model_config `v6_kill_criteria`, applied by learn.py.
v5 code backup: `engine/backup_v5_20261209/`.

## v5 reference (below; superseded where it conflicts with v6)

Stages 3-6 of the stock-network bot: a SIMULATED $30,000 / 7-stock monthly portfolio recommender. All LLM reasoning goes through `agy` (Gemini + web search) via `agy_client.py`. Run with `PYTHONIOENCODING=utf-8`.

| Script | Role |
|---|---|
| `run_monthly.py` | Run on the 1st: `track --close` last month -> `learn` -> `archive` -> `recommend` -> `archive`. Learner failure never blocks recommend. Prints the month's markdown report. |
| `run_daily.py` | `track` the active plan (no-op if none) + refresh ledger. |
| `recommend.py` | Stage 3. Only component that allocates money. features -> composite -> top 15 -> ONE agy call -> greedy 7 with correlation penalty -> Black-Litterman (Ledoit-Wolf, idzorek) max-Sharpe sized (bounds 5-25%) -> whole shares. Writes `monthly_recommendations/YYYY-MM.json`, `.md`, `current.json`. Flags: `--month --asof --no-llm --force --out-dir --config`. |
| `features.py` | z-scored signals (winsorized +-3): analyst_upside, momentum_12_1, customer_spillover (Cohen-Frazzini), quality; earnings flag (events.json) and insider bonus (sec_signals.json), both optional. CSV in `engine/output/features_<date>.csv`. |
| `sizing.py` | BL / EfficientFrontier helpers (equal-weight fallback). |
| `report.py` | Deterministic plan sections: portfolio_summary, rating_matrix, top_buys/avoid, risk_flags, watchlist, markdown. |
| `track.py` | Stage 4. Mark-to-market from price_data.json (+ intraday.json if newer); idempotent per date; `--close` finalizes using closes through the month's last trading day -> `YYYY-MM.tracking.json`. |
| `learn.py` | Stage 5. Attribution, per-signal Spearman IC across the 30-stock universe, auto-evaluated hypothesis tests, ONE agy call (root causes via web search). Writes `monthly_learner/YYYY-MM.json` and applies bounded adjustments to `model_config.json` (weights move <= +-0.05, floor 0.05, renormalized; IC-driven, 30% blend of LLM proposal; cautions/vetoes expire <= 60d, max 2 vetoes; learner_views feed BL next month). |
| `archive.py` | Stage 6. `monthly_learner/index.json`, `monthly_recommendations/ledger.json` (equity curve from $30,000). |
| `backtest.py` | 12-month walk-forward, price-only signals; writes `engine/output/backtest.json`. |
| `model_config.json` | Model state (weights, bounds, corr_penalty, cautions). History copies in `model_config_history/`. |

Dry runs: add `--out-dir <tmp> --config <tmp>/model_config.json` to recommend/track/learn/run_monthly so nothing touches the real dirs.
Optional inputs: `raw_data/events.json`, `raw_data/sec_signals.json`. agy raw prompts/outputs: `engine/logs/`.
Caveats: llm_conviction is mapped to z-units (x2) before weighting; features for past `--asof` use today's analyst/fundamental snapshots (`snapshot_lookahead` flag in plan).
