# Stocky Portfolio Project — Master Plan (v2.4)

**Owner:** Stocky (plan, corpus quality, validation, second-guessing) — not handed to any other agent.
**Updated:** 2026-12-08 (v2.4: §10 foreign-listing decision per C-20261208-16 — USD ADRs only, ADV ≥ $20M, no suffixed local tickers; v2.3: `engine_no_ai` per C-20261208-14; v2.2: `target_revision` / model_config v5 per C-20261208-11; v2.1 applied the Claude review fixes in C-20261208-8; v2 folded in both design critics: accuracy attack + architecture/UX; David's scope broadening; viewer/DB v1 shipped).
**Implementation:** all waves and audits by Stocky + tinsel-alpha subagents only.

---

## 1. Vision

Grow the universe (long-term goal: **1,000 investable tickers** — **frozen at ~306 as of 2026-12-08 until ≥3 months of live signal IC exist**, see §6), each with deep source-triangulated analysis. Turn the corpus into **rolling 6-month plans**: monthly allocation plans with weekly checkpoint reviews, switchable in one viewer. The live plan is the engine's max-return single book (`model_config` v5 from the next build — `engine/model_config.json` updated 2026-12-08, C-20261208-11; the `current.json` snapshot as of 2026-12-04 is still v4; DP decision 2026-12-08, C-20261208-6) — the 30% conservative / 70% aggressive tiers live only as the `sleeves_30_70` paper book (§11), not as live-plan rules, with tiers defined by *risk behaviour*, not labels. Every position carries a falsifiable line; every line gets graded; grading calibrates the system. "Perfect strategy" is a claim the metrics must earn (see §7 falsification list) — anything stronger is marketing.

**Scope (David, 2026-12-07): NOT tech-only.** Any best-improving stock worth investing in qualifies. The weekly link-discovery job stays tech/supply-chain-only for *its* waves (its own rule); Stocky's manual waves via `universe_additions.json` carry the broader mandate. Quality bar defined in §6.

## 2. Universe of record (corrected after the 205-revert incident)

- `raw_data/universe.json` is **generated** by `collectors/universe.py` = `relationships_seed.json` (core+supply_chain) **+ `raw_data/universe_additions.json`** ("tickers" list + waves), minus removals. Editing universe.json directly does **not** persist — the 2026-12-07 phase-1 append was wiped by a rebuild and re-applied durably into the additions file (builder re-run verified; **306 tickers as of 2026-12-08**).
- The weekly job's `expand_universe.py --apply` load-modify-saves the additions file, preserving Stocky waves. Weekly job also retires tickers with no recent trades (protects us: all wave tickers are audited-listed) and archives notes of untracked names.
- 401 company-note files exist (counted 2026-12-08) vs 306 universe tickers: legacy notes for untracked names — coverage denominators use universe membership only. Membership must become temporal in the DB (§4) so old plans stay interpretable.

## 3. Operating loop

1. **100 lanes** (tinsel-alpha via Nous, hourly, staggered) consume the backlog in ~100-dive cycle windows; append-only, tagged, sourced. Validator lane (2h) re-checks any dive <5 min that appended (David's rule).
2. **Expansion waves** (Stocky-run, subagent-audited): draft → validity (listed/not acquired-away/not in universe) → scope/quality audit → append to `universe_additions.json` (+wave record) → rebuild via `collectors/universe.py` → verify count/invariant. Phase 1 done (205→282; 306 after wave 2 and the one retirement). **Wave 3 waits: universe growth is frozen at ~306 until ≥3 months of live signal IC exist (§6, C-20261208-8); lanes prioritise enrichment quality, not breadth.** Phase 2 candidates previously queued: foreign primaries/ADRs (MediaTek, Tokyo Electron, Advantest/ATEYY, DISCO, Keyence, Shin-Etsu, Unimicron, Delta, Quanta, Foxconn, SMIC) + non-tech sectors under the widened mandate (§6) — pending quality-bar audit and the freeze.
3. Lanes never write the DB directly (importer batches ingest notes — see §4).

## 4. Database (SQLite, single file) — target schema (critic-refined)

Built v1 already lives at `stock-network/viewer/stocky.db` (tickers/edges/plan_positions/sections/batches). Target end-state, 10 tables:

- `tickers` — temporal membership (valid_from/to, removed_at, reason). The negative set is kept forever.
- `ingestion_batches` — every import auditable (file hash, as-of, row counts). Reconciles universe vs notes vs files.
- `sources` — provenance with published_at ≠ collected_at (bitemporal core).
- `claims` — parsed note bullets: immutable text, tier, source FK, event/retrieved timestamps, expiry + half-life by type, dedupe_key (kills double-counted repeated facts), supersedes chain. **Claims without a falsifiable line may inform research but can never support a position.**
- `edges` — graph edges with IDs, validity periods, certainty tier *separate* from strength, expiry/revalidation (today: 2,060 edges as of 2026-12-08, zero ever ended — decay required).
- `prices` — daily closes only (outcomes/features); everything else stays in files.
- `plans` — immutable, config pinned (snapshot hash), cadence = MONTH or WEEK_CHECK (weekly = checkpoints under a monthly parent, never a parallel plan universe).
- `plan_positions` — paper-book sleeve lives here (not on the ticker; sleeves are a paper book per §11, not the live plan): weight, score_json frozen at decision time, cluster (descriptive only — model v4 has no live cluster caps: `corr_penalty` 0.0, `max_cluster_weight` 1.0, `max_per_cluster` 12 in `current.json`), rationale, falsifiable test.
- `position_claims` — SUPPORTS / OPPOSES / RISK links. Every position must link its strongest opposing claim too.
- `decisions` + `tests`/`outcomes` — reason-coded changes (NEW_T1_EVIDENCE, FALSIFIED…; no cluster-cap reason code — model v4 has no live cluster caps, C-20261208-8 fix 1); structured tests (variable/threshold/horizon/check-date/benchmark) scored by Brier vs base rate; expired-unresolved counts as miss.

Decay is computed at query time from half-life (rumor ~7d, analyst ~30d, guidance→print, contracts 180–365d) — never stored as a mutated score. Plans pin a snapshot; viewer blocks positions citing expired claims.

## 5. Plan mechanics

- **Monthly decides WHAT (live plan):** holdings and target weights from `engine/recommend.py` under `model_config` v5 (`engine/model_config.json`, updated 2026-12-08; the frozen snapshot in `current.json` as of 2026-12-04 is still v4 until the next build) — the max-return single book (DP decision 2026-12-08, C-20261208-6). **Signal weights (v5):** momentum 0.33, llm_conviction 0.30, target_revision 0.17, quality 0.10, analyst_upside 0.05, customer_spillover 0.05. `target_revision` = 30-day change of the point-in-time consensus price target (median of each firm's latest target, 120-day window, >=3 firms; `engine/features.py`), from `raw_data/analyst_history.parquet` (`collectors/analyst_targets.py`, daily); tested in `engine/study_analyst.py` / `engine/output/analyst_study.json` (306 names, 59 months: IC +0.029, t 1.48 — not significant; analyst_upside IC -0.022, t -0.94, hence its cut 0.22 -> 0.05). No cluster caps are live rules: v4/v5 set `corr_penalty` 0.0, `max_cluster_weight` 1.0, `max_per_cluster` 12 (`current.json` v4 snapshot; `engine/model_config.json` v5). The 30/70 sleeves are a paper book (`sleeves_30_70`, §11), not the plan. Each position carries a 1-month forecast (`forecast_1m`, §11) alongside any longer thesis context.
- **Weekly decides WHETHER STILL TRUE:** invalidation checks, near-term events, expired signals, bounded trims (±2pp, same-book funded, no new theses, no paper-book sleeve flips without falsification or two consecutive weekly breaches — hysteresis).
- **Paper-book tiers by risk, not label (§11; not live-plan rules):** the conservative sleeve of the `sleeves_30_70` paper book is defined by drawdown behaviour. Pre-committed test (computed in the books file, C-20261208-6): if conservative maxDD exceeds ~60% of aggressive maxDD (or its declared budget), the tiering claim is false → resize, don't relabel. The 30/70 split is the paper book's target, held accountable to that test. **Flex: ±10 around 30/70 (20–40 allowed) at Stocky's discretion for the paper book**, recorded with a required reason in `raw_data/sleeve_flex.json` (read when the plan is built, C-20261208-6); the DD test still applies at whatever the flexed split is.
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
- **Wave discipline:** ≤25/wave, next wave only after prior wave's rebuild + data collection + one clean validator pass + 14-day cooldown. Sector caps ≤30% of wave. One-in-one-out from 800 tickers; hard ceiling 1,000 counts Stocky names (long-term goal only while frozen — see next bullet).
- **Freeze (2026-12-08, C-20261208-8 fix 3): universe growth frozen at ~306 until ≥3 months of live signal IC exist.** U1–U5 admits names *because* they improved, so growing the universe (and backtesting over the enlarged set) bakes the outcome into the sample — survivorship bias. Wave 3 waits; lanes prioritise enrichment quality, not breadth. The ≥14-day/cooldown and clean-validator rules above still apply after the freeze lifts, on top of the IC condition.
- **Retirement:** hard kills immediate (delisted/merged/fraud/data-dead/duplicate); quality kills only after an 8-week probation at quarterly review (thesis KPI reverses 2Q + guidance cut). Mechanism: remove from additions top-level "tickers" + new dated retirement wave with `removed` + reason — never edit seed, never use exclusions as retirement.
- **Weekly-job interactions (verified):** Stocky waves persist via `universe_additions.json` (job's builder has no sector filter). Risks: (a) at 1,000 cap the radar swapper ranks non-tech names weakest — protect graduating Stocky names in `radar_protect.json` before protection lapses; (b) `universe_exclusions.json` formerly barred banks/retailers/defense/pharma for *auto*-expand — **already re-scoped 2026-12-08**: the earlier sector-based exclusions were moved to `formerly_excluded_by_sector` (file note, 2026-12-08), so the contradictory state is resolved; manual Stocky waves remain governed by the §6 freeze/U1–U5 rules, not by that file; (c) TECH100/universe percentiles are sector-blind until a sector field exists — don't interpret cross-sector; (d) same-day apply sequence (universe.py → data → signals → graph) or the validator error-storms.
- **Wave 2 status (2026-12-07):** 75-name pool → 8 already in universe (deduped), 4 weak-evidence deferred (NKE declining, ALB commodity bet, HON post-spin, HD cyclical-unproven). Of 63 audited U1–U5, **25 admitted & applied** (307 total at application; **306 after the one retirement**): healthcare LLY/ABBV/GILD/ISRG; industrials CAT/RTX; energy EOG/LNG/KMI; consumer ROST/KO/WMT/COST/TJX; REITs PLD/SPG/WELL/IRM; financials SCHW/BLK/MS/JPM/KKR/SPGI/GS. Materials sector: **zero admits** under the +300bps/volume rule (FCX/NEM price-spike, LIN/SHW/ECL margin-short). AVB discovered merged into Vivmark (VMRK) — future de-novo candidate only. Wave-2 applied same-day (cooldown exception recorded once, U1–U5 audit depth substituted — a precedent not to repeat); wave 3 waits under the freeze above (and, after it lifts, honors ≥14d + clean validator pass).

## 7. Day-one metrics + falsification of "perfect strategy"

Track from the first plan: (1) frozen-plan OOS excess vs **SPY** and point-in-time EW-universe (not SOXX; benchmark set expanded to the multi-sector mandate, C-20261208-8 fix 2), net of costs; (2) falsifiable-line Brier + hit rate by tier/source/lane; (3) per-signal IC over *all* scored candidates (not just picks); (4) turnover/churn/cost drag per cadence; (5) risk concentration — effective bets, cluster weight (descriptive; no live cluster caps in v4/v5), SOX beta, per-tier stress drawdown.
Signal evidence status (2026-12-08, C-20261208-11): `target_revision` and `analyst_upside` now have point-in-time backtest ICs (`engine/output/analyst_study.json`: +0.029 / -0.022, neither significant); the one signal still **untested** is `llm_conviction` (live IC tracked monthly by the learner — see falsification list below). AI-conviction test status (2026-12-08, C-20261208-14): December-run repeatability rank correlation 0.68–0.92 across the four independent runs (same data, 2026-12-04); predictive value unknown yet — the `engine_no_ai` paper book (§11) is the live comparator and the learner logs `llm_conviction` IC monthly (n=30 candidates). **The claim is false if any fires:** live book fails to beat the SPY / point-in-time EW-universe benchmark net of costs over **36 monthly obs** (deflated Sharpe ≤ 0; **early-warning check at 12**); **full engine fails to beat the `momentum_top12` shadow net of costs**; **main book fails to beat `engine_no_ai` net of costs over the 12-month early-warning check**; top picks don't beat ranks 13–30; LLM-conviction or spillover IC ≤ 0 over pre-set sample; weekly book doesn't beat monthly net of turnover; conservative (paper-book) DD breaches budget / >60% of aggressive DD.

## 8. Viewer

- **v1 shipped** (`stock-network/viewer/index.html`, self-contained, double-click to open; DB alongside): current plan with frozen scores, all 306 tickers (2026-12-08) with coverage/degree/in-plan flags, coverage & tier-tag census (live counts in `stocky.db` via the claims table — the v2 snapshot numbers are superseded), graph degree leaders. Coverage currently counts any dated section — freshness refinement queued.
- **Next:** per-ticker decision pages (why in / strongest counter-case / score waterfall / decision chain claim→feature→rank→weight), "Due this week" (expiry, earnings, resolving tests), hit-rate ledger, ego-graph depth ≤2. No narrative regeneration — render structured rationale, link the note.

## 9. Build order

1. Claims parser + dedupe + supersedes (importer; lanes stay notes-only).
2. Import live `current.json` fully; viewer must answer from DB alone: why is MU in, why SNDK despite negative spillover, why is NVDA out?
3. Nightly outcome/test evaluation from prices.
4. Viewer decision pages + calibration dashboard.
Standalone artifacts (vault `viewer/`) until David green-lights pipeline integration. Weekly job untouched (reciprocal: it preserves Stocky waves; Stocky never edits its logic).

## 10. Decisions (David, 2026-12-07; §10 item 1 decided 2026-12-08 via C-20261208-16)

1. Foreign listings: **DECIDED 2026-12-08 — USD-priced ADRs only, and only with 3-month ADV ≥ $20M; never local suffixed tickers (8035.T, 6857.T, 2454.TW)** (C-20261208-16, checked 2026-12-08 with yfinance: suffixed tickers price in JPY/TWD — the engine sizes whole shares in dollars and would mis-size them — and return 404 for fundamentals; ADRs price in USD). ADV examples (2026-12-08): ATEYY $41.7M (passes), TOELY $16.4M and DSCSY $11.5M (fail). Neither form has analyst-target history in yfinance, so `target_revision` is 0 for them. OTC ADRs are long-only (never shorted). Moot until the universe freeze (§6) lifts.
2. Tier bands: **DECIDED 2026-12-07 — 30/70 target with ±10 flex at Stocky's discretion**, still accountable to the DD test (§5) — **superseded for the live plan 2026-12-08 (DP decision, C-20261208-6): the live plan is the max-return single book (`model_config` v4); the 30/70 ±10 flex now applies only to the `sleeves_30_70` paper book via `raw_data/sleeve_flex.json` (§11).**
3. Build timing: **DECIDED 2026-12-07 — DB/viewer depth now, standalone; pipeline integration later.** Keeping the viewer current is David's progress report.
4. Retirement aggressiveness: **DECIDED 2026-12-07 — AGGRESSIVE: dump any universe name that isn't relevant** (hard kills immediate; quality kills need two-quarter evidence recorded — see §6).

## 11. Paper books & forecast grading (C-20261208-6 / C-20261208-7 / C-20261208-14)

Per DP decision 2026-12-08 (C-20261208-6): track both, choose after ~3 months. The main plan stays the max-return single book (`model_config` v4). New paper books are built by `engine/paper_books.py`, tracked daily into `monthly_recommendations/<month>.books.json`, and closed at month end:

- `sleeves_30_70`: the Master Plan sleeves as a paper book (§5). Aggressive 70% = main plan scaled; conservative 30% = 6 lowest-volatility names in the top-40 composite with positive momentum. The ±10 flex lives in `raw_data/sleeve_flex.json` (`{"2027-01": {"conservative_pct": 35, "reason": "..."}}`; 20–40 allowed, reason required, read when the plan is built). The DD test (conservative maxDD ≤ 60% of aggressive) is computed in the books file.
- `momentum_top12`: shadow book (review fix 4) — also the §7 falsification comparator.
- `engine_no_ai`: top 12 by the quant composite before AI conviction, equal weight (C-20261208-14; December: from the 30 reviewed candidates' `composite0`) — main book minus `engine_no_ai` = what the AI review adds, measured live; also a §7 falsification comparator.
- `long_short_130_30`: DP's shorting request. Shorts = 6 lowest composites, ≥$10, ≥$5B cap, no OTC ADRs, no earnings in the month; cover-stops.
- `main_with_stops`: the main plan with DP's stop-loss levels applied.
- `ew_universe`: benchmark.

Data: `paper_books` and `long_short` keys in `monthly_recommendations/current.json` (verified present 2026-12-08; `current.json` asof 2026-12-04), live marks in `<month>.books.json`. Viewer display (one table: return, max drawdown, notes; plus the short list with entry/stop) is tracked under C-20261208-6 — not yet claimed done in this plan version.

**Forecast grading (C-20261208-7):** every position in `current.json` now carries `trade` (BUY LIMIT entry, good 3 trading days; SELL STOP at 2× one-month sigma clamped 8–30%; review level, no automatic take-profit) and `forecast_1m` (expected 1-month return, 80% interval, P(beat SPY)) — both verified present 2026-12-08. Graded at month end (interval coverage, pinball loss, Brier) in the books file. Backtest evidence: `engine/output/stops_shorts_study.json` (see C-20261208-7 for the study's findings; numbers are not restated here).

## 12. Changelog

- **v2.4 (2026-12-08)** — C-20261208-16 (§10 item 1, foreign listings): recorded as DECIDED — USD-priced ADRs only with 3-month ADV ≥ $20M, never local suffixed tickers (8035.T/6857.T/2454.TW); yfinance check 2026-12-08 (suffixed = JPY/TWD + 404 fundamentals, ADRs = USD; ATEYY $41.7M passes, TOELY $16.4M/DSCSY $11.5M fail; no analyst-target history → `target_revision` 0; OTC ADRs long-only). Moot until the §6 freeze lifts.
- **v2.3 (2026-12-08)** — C-20261208-14 (`engine_no_ai`): §11 adds the book (quant composite only, top 12 equal weight; main minus `engine_no_ai` = what the AI review adds, measured live); §7 records the AI-conviction evidence status (December repeatability rank correlation 0.68–0.92; predictive value unknown; learner logs `llm_conviction` IC monthly, n=30) and adds the falsification item "main book fails to beat `engine_no_ai` net of costs over the 12-month early-warning check". Viewer: `engine_no_ai` added to the Paper books order with a main−`engine_no_ai` diff/overlap card (display-only; DB schema unchanged).
- **v2.2 (2026-12-08)** — C-20261208-11 (`target_revision` / model_config v5): §1/§5 now state v5 signal weights (momentum 0.33, llm_conviction 0.30, target_revision 0.17, quality 0.10, analyst_upside 0.05, customer_spillover 0.05; `engine/model_config.json` updated 2026-12-08, `current.json` as of 2026-12-04 still v4 snapshot) with the study evidence (`engine/output/analyst_study.json`, 306 names / 59 months); §7 records that the untested signal is now `llm_conviction` only. Viewer: `target_revision` added to score waterfalls (plan cards + drawer) and Decisions scores, with next-build weights/ICs shown next to the frozen snapshot (display-only; DB schema unchanged).
- **v2.1 (2026-12-08)** — Claude review fixes per C-20261208-8 (`reviews/Claude review - Master Plan v2.md`):
  1. §5/§4/§1/§10: removed "cluster caps" / `CLUSTER_CAP` as live rules (model v4 has none — `corr_penalty` 0.0, `max_cluster_weight` 1.0, `max_per_cluster` 12); sleeves described as the `sleeves_30_70` paper book (§11), not the plan.
  2. §7: benchmark SPY + point-in-time EW universe (not SOXX); falsification sample 36 months, early-warning check at 12; added "full engine fails to beat `momentum_top12` shadow net of costs" to the falsification list.
  3. §1/§6/§3: universe growth frozen at ~306 until ≥3 months of live signal IC exist (survivorship: U1–U5 admits names because they improved); wave 3 waits; lanes prioritise enrichment quality, not breadth.
  4. §2/§6/§8: refreshed stale counts (282/307 → 306 as of 2026-12-08; 306 after wave 2 + the one retirement) and §6(b) (`universe_exclusions.json` sector exclusions were already re-scoped 2026-12-08 to `formerly_excluded_by_sector`).
  5. Added §11 "Paper books & forecast grading" pointing at C-20261208-6/C-20261208-7.
- **v2 (2026-12-07)** — folds in both design critics (accuracy attack + architecture/UX); David's scope broadening to any-sector; viewer/DB v1 shipped.
