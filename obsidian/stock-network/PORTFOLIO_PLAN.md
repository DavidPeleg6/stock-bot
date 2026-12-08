# Stocky Portfolio Project — Master Plan (v2)

**Owner:** Stocky (plan, corpus quality, validation, second-guessing) — not handed to any other agent.
**Updated:** 2026-12-07 (v2 folds in both design critics: accuracy attack + architecture/UX; David's scope broadening; viewer/DB v1 shipped).
**Implementation:** all waves and audits by Stocky + tinsel-alpha subagents only.

---

## 1. Vision

Grow the universe to **1,000 investable tickers**, each with deep source-triangulated analysis. Turn the corpus into **rolling 6-month plans**: monthly allocation plans with weekly checkpoint reviews, switchable in one viewer. Every plan two-tiered — **30% conservative / 70% aggressive** — with tiers defined by *risk behaviour*, not labels. Every position carries a falsifiable line; every line gets graded; grading calibrates the system. "Perfect strategy" is a claim the metrics must earn (see §7 falsification list) — anything stronger is marketing.

**Scope (David, 2026-12-07): NOT tech-only.** Any best-improving stock worth investing in qualifies. The weekly link-discovery job stays tech/supply-chain-only for *its* waves (its own rule); Stocky's manual waves via `universe_additions.json` carry the broader mandate. Quality bar defined in §6.

## 2. Universe of record (corrected after the 205-revert incident)

- `raw_data/universe.json` is **generated** by `collectors/universe.py` = `relationships_seed.json` (core+supply_chain) **+ `raw_data/universe_additions.json`** ("tickers" list + waves), minus removals. Editing universe.json directly does **not** persist — the 2026-12-07 phase-1 append was wiped by a rebuild and re-applied durably into the additions file (builder re-run verified: **282 tickers**).
- The weekly job's `expand_universe.py --apply` load-modify-saves the additions file, preserving Stocky waves. Weekly job also retires tickers with no recent trades (protects us: all wave tickers are audited-listed) and archives notes of untracked names.
- 315 company notes exist vs 282 universe tickers: legacy notes for untracked names — coverage denominators use universe membership only. Membership must become temporal in the DB (§4) so old plans stay interpretable.

## 3. Operating loop

1. **100 lanes** (tinsel-alpha via Nous, hourly, staggered) consume the backlog in ~100-dive cycle windows; append-only, tagged, sourced. Validator lane (2h) re-checks any dive <5 min that appended (David's rule).
2. **Expansion waves** (Stocky-run, subagent-audited): draft → validity (listed/not acquired-away/not in universe) → scope/quality audit → append to `universe_additions.json` (+wave record) → rebuild via `collectors/universe.py` → verify count/invariant. Phase 1 done (205→282). Phase 2 candidates: foreign primaries/ADRs (MediaTek, Tokyo Electron, Advantest/ATEYY, DISCO, Keyence, Shin-Etsu, Unimicron, Delta, Quanta, Foxconn, SMIC) + non-tech sectors under the widened mandate (§6) — pending quality-bar audit.
3. Lanes never write the DB directly (importer batches ingest notes — see §4).

## 4. Database (SQLite, single file) — target schema (critic-refined)

Built v1 already lives at `stock-network/viewer/stocky.db` (tickers/edges/plan_positions/sections/batches). Target end-state, 10 tables:

- `tickers` — temporal membership (valid_from/to, removed_at, reason). The negative set is kept forever.
- `ingestion_batches` — every import auditable (file hash, as-of, row counts). Reconciles universe vs notes vs files.
- `sources` — provenance with published_at ≠ collected_at (bitemporal core).
- `claims` — parsed note bullets: immutable text, tier, source FK, event/retrieved timestamps, expiry + half-life by type, dedupe_key (kills double-counted repeated facts), supersedes chain. **Claims without a falsifiable line may inform research but can never support a position.**
- `edges` — graph edges with IDs, validity periods, certainty tier *separate* from strength, expiry/revalidation (today: 2,043 edges, zero ever ended — decay required).
- `prices` — daily closes only (outcomes/features); everything else stays in files.
- `plans` — immutable, config pinned (snapshot hash), cadence = MONTH or WEEK_CHECK (weekly = checkpoints under a monthly parent, never a parallel plan universe).
- `plan_positions` — sleeve lives here (not on the ticker): weight, score_json frozen at decision time, cluster, rationale, falsifiable test.
- `position_claims` — SUPPORTS / OPPOSES / RISK links. Every position must link its strongest opposing claim too.
- `decisions` + `tests`/`outcomes` — reason-coded changes (NEW_T1_EVIDENCE, FALSIFIED, CLUSTER_CAP…); structured tests (variable/threshold/horizon/check-date/benchmark) scored by Brier vs base rate; expired-unresolved counts as miss.

Decay is computed at query time from half-life (rumor ~7d, analyst ~30d, guidance→print, contracts 180–365d) — never stored as a mutated score. Plans pin a snapshot; viewer blocks positions citing expired claims.

## 5. Plan mechanics

- **Monthly decides WHAT:** holdings, 30/70 sleeve split, target weights, cluster caps, 6-month thesis.
- **Weekly decides WHETHER STILL TRUE:** invalidation checks, near-term events, expired signals, bounded trims (±2pp, same-sleeve funded, no new theses, no sleeve flips without falsification or two consecutive weekly breaches — hysteresis).
- **Tiers by risk, not label:** conservative sleeve is defined by drawdown behaviour. Pre-committed test: if conservative maxDD exceeds ~60% of aggressive maxDD (or its declared budget), the tiering claim is false → resize, don't relabel. 30/70 is David's target split held accountable to that test, with cash as an explicit position when breadth deteriorates. **Flex (David, 2026-12-07): ±10 around 30/70 at Stocky's discretion**, recorded with reason in the decision log; the DD test still applies at whatever the flexed split is.
- **Signal firewall:** T3/T4/UNRESOLVED never size positions; T2 requires two independent *primary* domains (unique domains, not syndicated repeats); T1 = primary filing/release only. Every sizing claim: claim_id → URL → retrieved_at.
- **Turnover budget** (propose ≤15%/mo ex-invalidations); weekly-vs-monthly books race as permanent paper portfolios.

## 6. Expansion quality bar (widened scope)

Any sector qualifies; the bar does not drop. Every candidate must pass **U1–U5** (audited against dated SEC filings/earnings releases ≤2 quarters old):
- **U1** ≥2 improvement families improving YoY (growth / profitability / cash conversion / balance sheet / forward visibility), none materially deteriorating.
- **U2** Sustained: primary KPI beats same quarter prior year in the latest **2** reported quarters.
- **U3** Not one-off-driven (acquisition/commodity/reserve-release explaining >80% of the delta = FAIL).
- **U4** Retrievable evidence: exact baseline↔current values recorded, sourced to a dated filing. Price action and headlines never count.
- **U5** Forward leg (guidance/backlog/approval/contract ≥2 quarters) + valuation vs own 5-yr median recorded; FAIL if >90th percentile *and* decelerating. Grade A (2 hard KPIs + corroboration) for exceptions; Grade B minimum standard.
- Floors: major-exchange listing, cap ≥$5B, 3-mo ADV ≥$20M (small-cap/OTC lanes need Grade A + caps on share of wave). One issuer = one line (dual-class/ADR dedupe by CIK; >0.90 incumbent correlation = duplicate).
- **Wave discipline:** ≤25/wave, next wave only after prior wave's rebuild + data collection + one clean validator pass + 14-day cooldown. Sector caps ≤30% of wave. One-in-one-out from 800 tickers; hard ceiling 1,000 counts Stocky names.
- **Retirement:** hard kills immediate (delisted/merged/fraud/data-dead/duplicate); quality kills only after an 8-week probation at quarterly review (thesis KPI reverses 2Q + guidance cut). Mechanism: remove from additions top-level "tickers" + new dated retirement wave with `removed` + reason — never edit seed, never use exclusions as retirement.
- **Weekly-job interactions (verified):** Stocky waves persist via `universe_additions.json` (job's builder has no sector filter). Risks: (a) at 1,000 cap the radar swapper ranks non-tech names weakest — protect graduating Stocky names in `radar_protect.json` before protection lapses; (b) `universe_exclusions.json` permanently bars banks/retailers/defense/pharma for *auto*-expand — manual waves bypass it but create contradictory state; re-scoping that file needs David's explicit amendment; (c) TECH100/universe percentiles are sector-blind until a sector field exists — don't interpret cross-sector; (d) same-day apply sequence (universe.py → data → signals → graph) or the validator error-storms.
- **Wave 2 status (2026-12-07):** 75-name pool → 8 already in universe (deduped), 4 weak-evidence deferred (NKE declining, ALB commodity bet, HON post-spin, HD cyclical-unproven). Of 63 audited U1–U5, **25 admitted & applied** (307 total): healthcare LLY/ABBV/GILD/ISRG; industrials CAT/RTX; energy EOG/LNG/KMI; consumer ROST/KO/WMT/COST/TJX; REITs PLD/SPG/WELL/IRM; financials SCHW/BLK/MS/JPM/KKR/SPGI/GS. Materials sector: **zero admits** under the +300bps/volume rule (FCX/NEM price-spike, LIN/SHW/ECL margin-short). AVB discovered merged into Vivmark (VMRK) — future de-novo candidate only. Wave-2 applied same-day (cooldown exception recorded: U1–U5 audit depth substituted); wave 3 honors ≥14d + clean validator pass.

## 7. Day-one metrics + falsification of "perfect strategy"

Track from the first plan: (1) frozen-plan OOS excess vs point-in-time EW-universe *and* SOXX, net of costs; (2) falsifiable-line Brier + hit rate by tier/source/lane; (3) per-signal IC over *all* scored candidates (not just picks); (4) turnover/churn/cost drag per cadence; (5) risk concentration — effective bets, cluster weight, SOX beta, per-tier stress drawdown.
**The claim is false if any fires:** live book fails to beat EW-universe net of costs over ≥12 monthly obs (deflated Sharpe ≤ 0); top picks don't beat ranks 13–30; LLM-conviction or spillover IC ≤ 0 over pre-set sample; weekly book doesn't beat monthly net of turnover; conservative DD breaches budget / >60% of aggressive DD.

## 8. Viewer

- **v1 shipped** (`stock-network/viewer/index.html`, self-contained, double-click to open; DB alongside): current plan with frozen scores, all 282 tickers with coverage/degree/in-plan flags, coverage & tier-tag census (CONFIRMED 1,183 · REPORTED 467 · UNRESOLVED 162 · UNCONFIRMED 20 corpus-wide), graph degree leaders. Coverage currently counts any dated section — freshness refinement queued.
- **Next:** per-ticker decision pages (why in / strongest counter-case / score waterfall / decision chain claim→feature→rank→weight), "Due this week" (expiry, earnings, resolving tests), hit-rate ledger, ego-graph depth ≤2. No narrative regeneration — render structured rationale, link the note.

## 9. Build order

1. Claims parser + dedupe + supersedes (importer; lanes stay notes-only).
2. Import live `current.json` fully; viewer must answer from DB alone: why is MU in, why SNDK despite negative spillover, why is NVDA out?
3. Nightly outcome/test evaluation from prices.
4. Viewer decision pages + calibration dashboard.
Standalone artifacts (vault `viewer/`) until David green-lights pipeline integration. Weekly job untouched (reciprocal: it preserves Stocky waves; Stocky never edits its logic).

## 10. Decisions (David, 2026-12-07) — one still open

1. Foreign suffixed tickers vs ADR forms (collector compatibility check). *(still open)*
2. Tier bands: **DECIDED 2026-12-07 — 30/70 target with ±10 flex at Stocky's discretion**, still accountable to the DD test (§5).
3. Build timing: **DECIDED 2026-12-07 — DB/viewer depth now, standalone; pipeline integration later.** Keeping the viewer current is David's progress report.
4. Retirement aggressiveness: **DECIDED 2026-12-07 — AGGRESSIVE: dump any universe name that isn't relevant** (hard kills immediate; quality kills need two-quarter evidence recorded — see §6).
