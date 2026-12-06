# collectors

Stages 1-2 of the stock-network bot. All scripts run standalone from anywhere (`python collectors/<name>.py`), are idempotent, and write JSON atomically.

| Script | Inputs | Outputs | Schedule |
|---|---|---|---|
| `universe.py` | `raw_data/relationships.json`, optional `raw_data/universe_additions.json` | `raw_data/universe.json` | before every run |
| `agy_relationships.py` | `universe.json`, `prompts/relationships.txt` | `raw_data/agy_research/relationships/<T>.json` | once per NEW ticker (initial build; only never-researched tickers; `--refresh-older-than DAYS` forces a refresh) |
| `maintain_links.py` | `agy_research/relationships/*.json` (existing edges, compact) | `agy_research/maintenance/<date>/batch_<n>.json`, cumulative `agy_research/link_updates.json` (ended/new/strengthened/weakened) | monthly (small: 1 agy call per 3 tickers) |
| `discover_links.py` | `graph.json`, `price_data.json` | `agy_research/discovery/<date>/batch_<n>.json`, `discovered_links.json` (origin `discovery`), `discovery_rejections.json` (pairs judged none, not re-asked for 90 days) | weekly (the bigger job: top 24 unlinked pairs, 4 agy calls; `run_weekly.py` runs it before build_graph, `--skip-discovery` to skip) |
| `refresh_prices.py` | `universe.json` (yfinance) | `raw_data/price_data.json`, `raw_data/ohlcv/<T>.csv`, `raw_data/intraday.json` | daily (and intraday, any time) |
| `correlations.py` | `price_data.json` | `raw_data/correlations.json`, `corr_matrix.json`, `history/corr_matrix_<date>.json`, `corr_shifts.json` | weekly (cheap; daily ok) |
| `edge_stats.py` | `price_data.json`, `relationships.json`, optional `graph_edges_extra.json`, `graph.json` | `raw_data/edge_stats.json` (key `FROM->TO`) | daily/weekly |
| `signals.py` | yfinance `Ticker.info`, `price_data.json`, `analyses_summary.json` | `status.json` (project root) | weekly (`--force`); daily only if >6 days old |
| `build_graph.py` | `relationships_seed.json`, `agy_research/relationships/*.json`, `discovered_links.json`, `link_updates.json`, `status.json`, `edge_stats.json` | `raw_data/graph.json` (stage 3 input; edges with `status:"ended"` are moved to `ended_edges`), rewrites `raw_data/relationships.json` | daily/weekly |
| `daily_alert.py` | `ohlcv/*.csv`, `intraday.json`, `graph.json`, `monthly_recommendations/*.json` | `raw_data/alerts/<date>.json` + markdown on stdout | daily |
| `expand_universe.py` | `graph.json` `expansion_candidates`, yfinance `Ticker.info` (cached `expansion_cache.json`), `universe.json`, `universe_additions.json` | `raw_data/expansion_plan.json` (dry run); with `--apply` appends to `universe_additions.json` (`{"tickers","waves"}`) | per wave, manual (then universe -> agy_relationships -> refresh_prices -> signals --force -> build_graph) |
| `run_daily.py` | all of the above | `raw_data/last_daily_run.json` | daily, after US close |
| `run_weekly.py` | all of the above (signals forced) | `raw_data/last_weekly_run.json` | weekly (e.g. Sat) |

Notes: `relationships_seed.json` is the original hand-built edge list (copy of the first `relationships.json`); `build_graph.py` always merges agy research on top of it. Originals of the pre-rebuild files are in `raw_data/_backup_20261204/`.

## SEC / events / news collectors

| Script | Inputs | Outputs | Schedule |
|---|---|---|---|
| `sec_events.py` | `universe.json`, SEC EDGAR via edgartools | `raw_data/sec_signals.json` (per ticker: `insider` 90d Form 4 open-market P/S counts, $ and `cluster_buy` (>=3 distinct buyers); `customer_concentration` snippets (>=10% customers) from latest 10-K; `recent_8k` 60d with items and flags 5.02/1.01/1.02; `last_10k`/`last_10q`; `flags`), cache in `raw_data/sec_cache/` | weekly |
| `sec_events.py --events` | `universe.json`, yfinance | `raw_data/events.json` (`next_earnings`, `days_to_earnings`, `last_earnings`, `eps_surprise_pct`, `ex_dividend`; top-level `upcoming_7d`) | daily |
| `news.py` | `universe.json`, yfinance `Ticker.news` | `raw_data/news.json` (last 7 days, <=10 per ticker, deduped across tickers; no sentiment) | daily |

Notes: set SEC identity with env `SEC_IDENTITY` (default is a generic bot string). Foreign 20-F filers (TSM, ASML, ASX, ...) get `filer_type: foreign_20F` with empty insider/8-K/concentration. Form 4 and 10-K parses are cached by accession number, so reruns are fast. Both daily and weekly pipelines run these steps before `build_graph`; failures are logged and do not stop the pipeline.

## Classical (fundamental) analysis

| Script | Inputs | Outputs | Schedule |
|---|---|---|---|
| `fundamentals.py` | `universe.json`, yfinance statements (annual + quarterly) and `.info` | `raw_data/fundamentals/<T>.json` (`ticker, as_of, currency, financial_currency, fx_to_usd, profile, fiscal_years, annual, annual_aux, ttm, ratios, scores, valuation, peers, flags, data_gaps`) and `_summary.json` (one row per ticker with headline numbers + percentiles) | weekly or after earnings (deterministic, no LLM; `--peers-only` recomputes percentiles/medians, `--tickers`, `--skip-fresh-hours`) |
| `classical_narrative.py` | `fundamentals/<T>.json`, `prompts/classical.txt` | `raw_data/classical/<T>.json` (`ticker, as_of, classical_view, confidence, summary, business_model, profitability, growth, balance_sheet, cash_flow_quality, valuation, moat, risks, bull_case, bear_case, verdict`), raw output in `classical/_raw/` | after `fundamentals.py`; 4 tickers per agy call, 4 calls in parallel (25 calls for 100); skips tickers whose classical file is newer than their fundamentals file unless `--force` |

Notes: statement values are in `financial_currency` (raw units); the `valuation` block is in USD (FX via yfinance `<CCY>USD=X`, noted in `data_gaps`). Per-share DCF divides by market cap / price, so ADR ratios (TSM, ASX, UMC, SONY...) are handled. DCF is a crude 2-stage FCF model (WACC from CAPM with rf 4.5%, ERP 5%, beta clipped 0.8-2.0; terminal growth 3%; SBC not deducted) and `reverse_dcf_implied_growth` is the 10-year FCF growth that justifies today's EV. Percentiles are ranks within the 100-ticker universe; peer medians use the yfinance industry (sector fallback). Altman Z uses the manufacturing formula and is not meaningful for asset-light software. The narrative is classical analysis only and deliberately ignores momentum and supply-chain signals.
