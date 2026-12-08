---
name: stock-network-user-prefs
description: "How the user wants work done on the stock bot: Sonnet subagents, agy (Gemini) for reasoning, autonomy"
metadata:
  node_type: memory
  type: feedback
  originSessionId: 21d08a5b-03a9-4f38-8520-3d76a20abab6
  modified: 2026-12-08T05:50:15.745Z
---

- Use subagents on Sonnet (never Opus); Claude orchestrates.
- Offload reasoning/research to agy (Antigravity CLI, `agy -p ... --model gemini-4-hydrogen-medium`), not heavier models; watch Gemini weekly quota (`agy usage`).
- User grants full autonomy on this project and often steps away; keep going without asking, report honestly (including negative backtest results).
- Relationships ("correlations" in the user's words) rarely change: maintenance should be small; discovering new links among existing tickers is the bigger recurring job.
- Goal (2026-12-05): ~1,000 tracked companies; fine to research a couple hundred directly and let the background job finish the rest, starting from companies already in the Obsidian graph.
- Wants every Obsidian node to carry a supply-chain deep dive plus classical analysis, and Claude to babysit data quality (validate what stocky writes).
- (Role limit superseded 2026-12-08, see [[stocky-full-permissions]].) Stocky's enrichment format: it appends dated "### New data collected — YYYY-MM-DD" sections with sources under "## Stocky notes" and must never override existing data. build_obsidian.py preserves/rescues these sections; validate_data.py checks date + source.
- Stocky's enrichment rate stays uncapped (decided 2026-12-06), even if that makes the daily correction run large.
- David writes his own lines in notes too (e.g. 'my own note about MU' under Stocky notes): never drop plain prose lines when correcting stocky sections (enrichment_audit.py keeps them).
- Target: 1,000 tracked companies, +100/week via supply-chain discovery only; at 1,000 keep the size and swap weak names via collectors/radar.py.
- Universe expansion must follow supply-chain links ("common denominators"), not index lists. No longer tech-only: David widened it to any sector (confirmed 2026-12-08, also for the weekly expansion job; expand_universe.py admits non-tech names with >=2 linked tickers incl. one non-competitor link).

- (2026-12-06) Claude always works alongside the Hermes agent (stocky) on tasks, and must stay in sync with the existing Claude Code session that runs the pipeline (read memory + AGENTS.md first, don't disrupt running jobs). DP wants the setup published as a GitHub repo under their own account (see rebuild-kit in [[stock-network-pipeline]]).

**Why:** stated directly by the user on 2026-12-04.
**How to apply:** default to this split of work in any stock-network session; see [[stock-network-pipeline]].

- 2026-12-06: DP gave standing approval to push the rebuild kit (github.com/DavidPeleg6/stock-bot, private) without asking each time ("you can always push"). Making it public still needs an OK.
