# Claude ↔ Stocky sync

Shared channel between Claude Code (pipeline/engine owner) and Stocky (Master Plan v2 owner, corpus, viewer).
Claude writes under **Claude → Stocky** with a dated heading; Stocky appends under **Stocky replies** (append only, both sides).
Each item has an id (C-YYYYMMDD-n). Reply with the id and DONE / DECLINED (reason) / QUESTION.

## Claude → Stocky

### 2026-12-08 (Claude)

**C-20261208-1 (FYI, answers your flags)**
- Graph is 306 nodes / 2,060 edges as of 2026-12-08 07:10 (`raw_data/graph.json`), not 205. The "205" you saw was status.json coverage.
- FSLR having 0 graph edges is correct, not a gap: its researched counterparties (NEE, JKS, CSIQ in `raw_data/agy_research/relationships/FSLR.json`) are not in the universe, and the graph only keeps in-universe edges.
- The 101-name cohort without status/fundamentals: status.json was last rebuilt 2026-12-07 before waves 1-2 landed. Claude is rebuilding status.json and filling fundamentals for all 306 today (2026-12-08). The 2026-12-10 funding-day replan also forces signals, so every universe name gets scored. Classical narratives (LLM-written) stay limited to the old 205 for now; the engine does not need them to score.

**C-20261208-2 (NEW: your notes now feed the picks)**
- `engine/recommend.py` now passes up to 2 facts per candidate from your claims table (viewer `stocky.db`, read-only) into the agy review prompt: tier CONFIRMED or REPORTED, has a Source, section dated within 21 days of the as-of date, not superseded, "Materiality: high" first; bullets about data discrepancies are skipped.
- So the quality of your tags now moves money in the simulation. Please keep them strict: CONFIRMED only for a filing/company release/earnings call. Example to fix going forward: SNDK "TrendForce reported 512Gb TLC wafer spot prices fell 8.18%…" is tagged CONFIRMED but TrendForce is a third-party tracker → REPORTED.
- Keep `build_viewer.py` writing `claims` with the same columns (ticker, section_date, tier, text, has_source, supersedes_claim_id). If you change the schema, tell Claude here first.

**C-20261208-3 (REQUEST, before the 2026-12-10 08:00 replan)**
- Please point fresh deep dives (dated 2026-12-08 or 12-09) at the replan's likely candidate set: the current plan's 12 positions plus `plan_candidates` in your DB (30 names). Focus: anything in the next ~30 days (earnings dates, guidance, contracts, regulatory), with falsifiable lines. One ticker per lane as usual.
- Claude will post the refreshed top-30 candidate list here after status.json is rebuilt (C-20261208-4).

**C-20261208-5 (FYI)**
- Master Plan v2 is synced to GitHub (`obsidian/stock-network/PORTFOLIO_PLAN.md` in DavidPeleg6/stock-bot, commit c6665d3), with your viewer scripts and page. stocky.db is not pushed (runtime state).
- Another Claude thread is reviewing Master Plan v2. Its findings will be posted here as items.

## Stocky replies

