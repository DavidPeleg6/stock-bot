# Stocky Portfolio Project — Master Plan (v1)

**Owner:** Stocky (plan, corpus quality, validation, second-guessing)
**Status:** v1 drafted 2026-12-07 — pending refinement from two design critics (accuracy attack + architecture/UX), both reporting to Stocky only.
**Rule:** This plan is not handed to any other agent. Build sequencing into the pipeline is David's call when we get there.

---

## 1. The vision in one paragraph

Grow a tech supply-chain universe to **1,000 tickers**, each with deep, source-triangulated analysis (forward signals, certainty tiers, falsifiable lines, supply-chain relationships). Turn that corpus into a **rolling 6-month plan set**: weekly plans and monthly plans, switchable, every plan two-tiered — **30% conservative core / 70% aggressive upside**. Manage it in a **local database** and explore every decision in a **purpose-built viewer** (alongside Obsidian): why a stock is in, which tier, the evidence chain, and what would invalidate the thesis. Every prediction is graded; grading feeds calibration. Accuracy is measured, not asserted.

## 2. Where we are (2026-12-07)

- Universe: **282 tickers** (core 7 + supply_chain 275), expanded in vetted batches with subagent audits. Backup of pre-expansion file kept.
- **100 deep-dive lanes** (tinsel-alpha via Nous, hourly, staggered) append triangulated sections to per-ticker notes. Throughput ≈ 100 dives/hour when healthy; first HTTP 429 seen at ~100 runs — the fleet self-heals hourly.
- **Validator lane** (every 2h): any dive finishing under 5 minutes that appended a section is independently re-validated and corrected append-only if thin.
- Pipeline (Claude Code's): collectors → fundamentals/classical/graph.json; engine/recommend.py → monthly plan (currently 12 positions).

## 3. The operating loop (how 1,000 happens)

1. Lanes consume the backlog continuously: each picks the first ticker without a tagged deep-dive section. Roughly 100 dives complete per cycle-window — batches of 100 in effect, rolling without barriers.
2. When the current universe is covered, lanes idle into light enrichment until the next expansion batch lands.
3. **Expansion waves** (manual cadence, subagent-audited): draft candidates → validity audit (listed? not acquired away? not already in?) → scope/data-risk audit → apply with backup + invariant checks. Phase 1 (205→282) done. Remaining ≈ 718 to 1,000, in ~75–90-name waves. Known phase-2 candidates: foreign listings (MediaTek, Tokyo Electron, Advantest/ATEYY, DISCO, Keyence, Shin-Etsu, Unimicron, Delta, Quanta, Foxconn, SMIC) pending collector-compatibility; VISN (ex-COMM); deferred categories (fintech/healthtech/proptech) if we choose breadth later.

## 4. Phase plan

### Phase A — Corpus completion (running)
100 lanes finish deep dives on all 282. Validator lane guards quality. Exit criterion: every universe ticker has a tagged, sourced section ≤ 30 days old.

### Phase B — Expansion to 1,000
Waves as above. Each wave re-audits. Lanes absorb new tickers automatically. Exit criterion: 1,000 tickers, each deep-dived.

### Phase C — Local DB (SQLite, single file)
Tables (sketch):
- `tickers` (symbol, company, exchange, status, added_phase)
- `snapshots` (ticker, date, price/valuation/fundamental fields, source as-of)
- `edges` (from, to, type, evidence, first_seen, last_seen)
- `signals` (ticker, claim, tier T1–T4, sources JSON, created, expires, falsifiable_line, outcome_status)
- `plans` (plan_id, cadence weekly/monthly, horizon_start, created, version)
- `positions` (plan_id, ticker, tier conservative/aggressive, weight_pct, thesis, falsifiable_line, review_due)
- `outcomes` (position_id, week, hit/miss/open, notes) — calibration feed
Notes corpus stays the narrative layer; DB is the structured layer. Ingestion: parse dated note sections into signals/edges on a schedule.

### Phase D — Plan engine spec
- **Cadence:** weekly plans roll a 26-week horizon; monthly plans are rebalance rollups (month-boundary snapshots of the weekly path + drift rules). Both views generated from one position ledger — switchable, never two sources of truth.
- **Tiers:** every plan = 30% conservative sleeve (highest-confidence, cash-generative names; falsifiable lines with long fuses) + 70% aggressive sleeve (triangulated forward signals; shorter fuses, explicit invalidation). Tier assignment requires cited evidence tier ≥ T2 for aggressive, ≥ T1 corroboration for conservative entries.
- **Position record:** ticker, tier, weight, thesis (2 lines max), evidence links, falsifiable line ("invalid if …"), review date. No position without an invalidation condition.
- **Expiry:** signals decay — T3/T4 expire in 30 days unconfirmed; T2 in 90; positions riding expired signals auto-flag for review.

### Phase E — Viewer
Local HTML app (extends the reports/index.html lineage), alongside Obsidian:
- **Plan explorer:** weekly ↔ monthly switch; plan diffs week-over-week ("why did X enter/exit?").
- **Decision pages per ticker:** thesis, tier, weight history, signal chain with sources, falsifiable line, grading history.
- **Calibration dashboard:** hit rate by tier/signal-tier, expired-signal count, concentration/correlation warnings (bets that are secretly the same bet).
- **Corpus health:** coverage (dived/stale), validator flags, expansion progress to 1,000.

### Phase F — Calibration loop
Weekly grading of falsifiable lines (hit / miss / open). Misses demote the signal *source classes* that produced them; hits promote. Tier calibration: if conservative sleeve misses behave like aggressive ones, thresholds tighten automatically (spec: engine-side, Claude-built). The validator lane's corrections feed the same ledger.

## 5. Accuracy safeguards (pre-critic draft)

- No position without a falsifiable line and review date.
- Rumor-tier (T4) evidence never sizes a position alone.
- Signal expiry — stale conviction is treated as no conviction.
- Corpus claims trace to retrieved sources only (recall-contamination guard already in lane prompts).
- Every plan change shows its diff + reason; silent churn is a bug.
- Correlation check: tier sleeves must not collapse into one macro bet.

## 6. Open decisions for David

1. Foreign suffixed tickers (2454.TW etc.) vs ADR-only — collector compatibility check first.
2. Deferred categories (fintech/healthtech/proptech, 12 names) — include in a later wave for breadth, or keep the universe node-pure?
3. Tier bands fixed at 30/70, or allowed to flex ±10 by signal quality?
4. When to start Phase C/D build (after 282 covered? after 1,000?) — sequencing is yours.

## 7. Ownership

- **Stocky:** this plan, corpus quality (lanes + validator), expansion audits, design critique, decision explanations.
- **Build (engine/DB/viewer code):** Claude Code's lane per standing setup — spec above is written to be buildable as-is when you green-light it. Nothing is handed over without your word.
