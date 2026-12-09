# engine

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
