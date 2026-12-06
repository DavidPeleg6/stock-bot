# ops/build_obsidian.py

Generates the Obsidian notes under `<vault>/stock-network/` from project data. Idempotent; run any time:

    python -X utf8 ops/build_obsidian.py [--no-backup] [--dry-run] [--vault PATH]

What it does
1. Backs up `stock-network/` plus the four root 0-byte files to `<vault>/_backup_stocknet_<timestamp>/` (skip with `--no-backup`), and merges `_backup_stocknet` and `stock-network/_archive` into `.obsidian/app.json` `userIgnoreFilters`.
2. Archives (moves, never deletes) company notes whose ticker is not in the universe or the graph, and the 0-byte root files, to `stock-network/_archive/`.
3. Writes `companies/<TICKER>.md` for the 100 universe tickers (full note) and for graph counterparties outside the universe (short "linked company" note).
4. Writes `TECH100.md`, `Current plan.md`, `monthly_recommendations/<month>.md` copies (+ README index), and fixes the dashboard link to the README.
5. Prints a summary including unresolved `[[links]]` (ignoring `_archive` and `_backup*`).

Managed blocks: `<!-- stocknet:begin NAME -->` ... `<!-- stocknet:end NAME -->` (NAME = header, relationships, classical, signals, footer; frontmatter uses `# stocknet:begin frontmatter` YAML comments). Only these are replaced on refresh; text outside (e.g. `## Stocky notes`, `## Earlier deep analysis`) is kept. An old unmarked note is migrated: its `## Deep Analysis` section is kept verbatim as "Earlier deep analysis", the rest dropped.

Inputs: universe.json, status.json, graph.json (edges + expansion_candidates), sec_signals/events/news.json, monthly_recommendations/current.json and `<month>.md`, engine/output/features_*.csv, tech100_index.json, expansion_cache/plan.json, and optionally `raw_data/fundamentals/<T>.json` and `raw_data/classical/<T>.json`. Missing or partial fundamentals/classical files render as "pending" text; re-run after they finish. Fundamentals schema read: `fiscal_years` + aligned `annual`/`ratios` lists, `ttm`, `scores.piotroski`, `scores.altman_z`, `valuation` (multiples, `dcf`, `reverse_dcf_implied_growth`), `peers`, `flags`. Classical narrative keys: classical_view, confidence, summary, business_model, profitability, growth, balance_sheet, cash_flow_quality, valuation, moat, risks, bull_case, bear_case, verdict (any may be str, list or dict).
