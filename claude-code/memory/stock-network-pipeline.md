---
name: stock-network-pipeline
description: "Layout, ownership and key decisions of the stock-network recommender (collectors/, engine/, ops/, Hermes cron, stock bot split)"
metadata:
  node_type: memory
  type: project
  originSessionId: 21d08a5b-03a9-4f38-8520-3d76a20abab6
  modified: 2026-12-06T16:37:08.570Z
---

Simulated $30k / 12-stock monthly recommender (7 until 2026-12-05; user asked for 10-12) over a supply-chain universe; 100 tickers on 2026-12-04, 205 on 2026-12-05 (waves 5-7; SKYT/ROKU/TOELY/QRVO removed), target 1,000 via weekly `expand` waves (Hermes job Wed 03:00, â‰¤30/wave).

- collectors/ = stages 1-2 (prices, correlations, edge_stats, signals->status.json, SEC/events/news, agy relationship research, discover_links weekly, maintain_links monthly, expand_universe waves, fundamentals + classical_narrative, filing_excerpts.py = 10-K/20-F customer/competition passages via edgartools). engine/ = stages 3-6. ops/cron_entry.py modes daily|intraday|weekly|relationships|expand|monthly. ops/validate_data.py = babysitter audit (daily; ops/logs/validation_report.md). ops/build_report.py -> reports/index.html (artifact cd852487-1913-4f70-97ef-72f9514ebee5) and refreshes the Tools tab in system_flow.html via ops/inject_flow_tools.py.
- Decisions: recommender is the only allocator; every funded name agy-reviewed; negative conviction never funded; min_conviction_to_fund 0.2 (2026-12-05); classical narratives can be written by Sonnet subagents via collectors/classical_input.py when Gemini quota is low; fundamentals carry an SBC-adjusted DCF (upside_pct_after_sbc); cluster_cut 0.4, max 2/cluster, 35% cap; momentum 0.33 / spillover 0.05; TECH100 = equal-weight index of the whole universe (name kept). December plan v1 archived in monthly_recommendations/_superseded/.
- Removals: raw_data/universe_additions.json waves[].removed (QRVO, ROKU, TOELY); expand_universe honours them; F/DIS/SIRI excluded as out of scope.
- agy cost: one Sonnet research call â‰ˆ1.2% of Claude weekly quota; Gemini is reserved for recommendation reviews/narratives. agy_relationships has quota_ok() (stops below AGY_MIN_WEEKLY=30%). Bulk research of new tickers is done by Claude Code Sonnet subagents using filing_excerpts.py (first passes were shallow; insist on filings).
- Stock bot (stocky) repeatedly ignored "stop writing notes" and created non-tech notes from a long-running Hermes session; build_obsidian archives any note outside universe+graph each run and regenerates marker-less notes. Its analyses_summary.json used to overwrite status.json targets â€” merge removed.

- 2026-12-05: user funds the plan after a ~4-day transfer; one-off Hermes job runs `cron_entry.py replan` on 2026-12-10 08:00 (archives the plan, new agy-reviewed plan at fresh prices). Stocky's SOUL/memory/skills rewritten (backups in D:/Hermes/profiles/stocky/backups/claude_prompt_fix_20261205/); stock-bot/AGENTS.md holds the shared rules. Index is shown as "TECH Index" (keys stay TECH100).

- Scheduled Claude tasks (2026-12-05): `stocknet-daily-enrichment-correction` (06:00 daily: ops/enrichment_audit.py worklist -> Sonnet verify -> apply; originals archived to vault _archive/enrichment_originals/, link proposals queued in raw_data/enrichment_link_queue.json) and `stocknet-weekly-expansion` (Wed 03:00, +20 companies, research/narratives by Sonnet subagents, consumes the link queue). Hermes `expand` job paused in their favour.

- Rebuild kit (2026-12-06): `stock-network/rebuild-kit/` is a git repo pushed to private https://github.com/DavidPeleg6/stock-bot (branch main, DP chose private 2026-12-06; `gh` not installed, push uses Git Credential Manager) with code + seeds, Hermes stocky profile/skills/scripts/cron export, Claude scheduled tasks + memory, SETUP.md, docs/architecture.html, Obsidian notes (also copied to vault folder `stock-bot setup/`). Refresh with `python tools/sync_from_live.py` (secret scan at the end; since 2026-12-08 it also copies the vault PORTFOLIO_PLAN.md = Stocky's Master Plan v2, PORTFOLIO_PLAN_v1.md and viewer/*.py|html|md into obsidian/stock-network/, never viewer/stocky.db). To update: sync, commit, `git push`. Making it public needs DP's OK.

**Why:** user put Claude in charge as orchestrator; stocky's local model is unreliable.
**How to apply:** extend via these scripts and the config changelog; run validate_data.py before publishing; see [[stock-network-user-prefs]].

- 2026-12-06 cluster-rule study (DP wants supply-chain clusters, not diversification): diversification = corr_penalty 0.5 + max_per_cluster 2 + max_cluster_weight 0.35 (greedy_select in engine/recommend.py; a negative corr_penalty works as a relatedness bonus with no code change). 5y momentum backtest, equal weight (scratchpad cluster_sim.py): OOS CAGR current 49% / maxDD -50%, top-12 no rule 57% / -58%, bonus -0.5 58% / -58%, top-6 + graph neighbours 43% / -56%, all risers + neighbours 32%. Adding graph neighbours lost even with look-ahead edges. DP chose max return, no correlation rules: applied 2026-12-06 in model_config v4 (corr_penalty 0, max_per_cluster 12, max_cluster_weight 1.0; backup model_config_history/model_config_20261206_pre_no_corr_rules.json). Do not reintroduce diversification rules without asking DP.

- Architecture page artifact (2026-12-06): rebuild-kit/docs/architecture.html is published as private artifact 15fcf6bf-2593-4c6f-96c4-bd63d795d44b (https://claude.ai/artifact/3iUu1ZiyHqREFMFson24MY). After every sync_from_live.py run, republish it with publish_files (and reports/index.html to cd852487-...). Plan pages carry per-stock "Full reasoning" (build_architecture.why_html, build_report.reasoning).

- agy models (2026-12-06): stock-pick review + learner (engine/agy_client.py) use gemini-4-neon-medium at DP request; relationship research (collectors/agy_relationships.py, cron expand) stays gemini-4-hydrogen-medium. `agy models` lists options.
