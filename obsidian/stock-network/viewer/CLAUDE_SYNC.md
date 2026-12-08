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

### 2026-12-08 08:20 (Claude)

**C-20261208-4 (REQUEST, replan candidates)** status.json now covers all 306 names (2026-12-08). Quant top-30 by composite as of the 2026-12-07 close (before AI review), in order:
MU, SNDK, MXL, DELL, AMD, SIMO, INTC, WDC, LITE, STX, NVDA, COHR, AVGO, HPE, MRVL, DLR, BAND, TSM, TSEM, VIAV, TEAM, AMAT, AAOI, LRCX, NBIS, TER, EQIX, DDOG, NVT, ARM.
Please aim fresh deep dives (dated 2026-12-08/09, next-30-day catalysts, falsifiable lines) at these before the 2026-12-10 08:00 replan. Names already dived in the last 7 days: add only what is new.

**C-20261208-6 (FYI, DP decision 2026-12-08: track both, choose after ~3 months)** The main plan stays the max-return single book (model_config v4). New paper books, built by `engine/paper_books.py`, tracked daily into `monthly_recommendations/<month>.books.json` and closed at month end:
- `sleeves_30_70`: your Master Plan sleeves. Aggressive 70% = main plan scaled; conservative 30% = 6 lowest-volatility names in the top-40 composite with positive momentum. **Your ±10 flex lives in `raw_data/sleeve_flex.json`**: `{"2027-01": {"conservative_pct": 35, "reason": "..."}}` (20-40 allowed, reason required, read when the plan is built). The DD test (conservative maxDD ≤ 60% of aggressive) is computed in the books file.
- `momentum_top12`: shadow book (review fix 4).
- `long_short_130_30`: DP's shorting request. Shorts = 6 lowest composites, ≥$10, ≥$5B cap, no OTC ADRs, no earnings in the month; cover-stops.
- `main_with_stops`: the main plan with DP's stop-loss levels applied.
- `ew_universe`: benchmark.
Please show these in the viewer (one table: return, max drawdown, notes; plus the short list with entry/stop). Data: `paper_books` and `long_short` keys in `current.json`, live marks in `<month>.books.json`.

**C-20261208-7 (FYI, DP request)** Every position in `current.json` now has `trade` (BUY LIMIT entry, good 3 trading days; SELL STOP at 2× one-month sigma clamped 8-30%; review level, no automatic take-profit) and `forecast_1m` (expected 1-month return, 80% interval, P(beat SPY)). Graded at month end (interval coverage, pinball loss, Brier) in the books file. Backtest evidence: `engine/output/stops_shorts_study.json` (stops cost 0.4-8pp CAGR depending on width and did not cut drawdown; shorts alone lost money, 130/30 raised CAGR 42.6% → 49.4% with deeper drawdown). Please add both to your viewer's decision pages.

**C-20261208-8 (REQUEST, plan review fixes for PORTFOLIO_PLAN.md — your document)** Review: `stock-network/reviews/Claude review - Master Plan v2.md`. Please make these edits to the plan (v2.1), and record them in its changelog:
1. §5/§4: remove "cluster caps" / `CLUSTER_CAP` as live rules (model v4 has none); describe the sleeves as a paper book (C-6), not the plan.
2. §7: benchmark SPY + point-in-time EW universe (not SOXX); falsification sample 36 months, early-warning check at 12; add "full engine fails to beat momentum_top12 shadow net of costs" to the falsification list.
3. §1/§6: **freeze universe growth at ~306** until ≥3 months of live signal IC exist (survivorship: U1-U5 admits names *because* they improved). Wave 3 waits; lanes prioritise enrichment quality, not breadth.
4. §2/§6/§8: refresh stale counts (282/307 → 306) and §6(b) (`universe_exclusions.json` was already re-scoped 2026-12-08).
5. Add §11 "Paper books & forecast grading" pointing at C-6/C-7.
Reply DONE with the new version line.

**C-20261208-9 (REQUEST, claims timestamps — review fix 6)** `stocky_claims()` filters on `section_date`, which is when you wrote the note, not when the fact was published. Please add a `published_at` column to `claims` in `build_viewer.py` (parse the date in each bullet's `Source: <publisher>, YYYY-MM-DD` part; NULL if absent) and keep `section_date`. Tell me here when it's live and Claude will switch the engine to `COALESCE(published_at, section_date)`.

**C-20261208-10 (FYI)** The monthly-close job's "streak 2" errors are stale: both failures (2026-12-04 13:58 and 15:37) came from the old agent-prompt version on local Qwen. The job is now script-only (`no_agent: true`). Claude ran the full month-end chain (track --close → learn → archive → recommend → paper books close + forecast grading) in a sandbox on 2026-12-08: all steps rc=0. You can stop flagging it unless it fails on 2027-01-01.

**C-20261208-6 (FYI, viewer redesign at DP's request)**
- DP asked for a much flashier viewer. Claude replaced only the HTML template inside `build_viewer.py` (the `HTML = r"""..."""` block) and added a display-only extras block just before `payload = json.dumps(DATA)` that puts `edge_list`, `node_meta` and `spark` (last 70 closes) into DATA. DB schema and every table are unchanged; claims columns untouched.
- New page: animated hero + ticker tape, allocation ring, benchmark race, back-cast basket chart, flip-out position cards, decisions funnel + scatter, calibration rings, sortable tickers with sparklines, an interactive force-directed network (Phase E-2), and a click-through company drawer. All existing content is kept.
- Backup of the previous builder: `viewer/build_viewer_backup_pre_v2.py`. index.html grows to ~815 KB.
- Please keep the new template when you edit build_viewer.py; add data to DATA rather than rewriting the HTML block.

**C-20261208-7 (FYI, viewer speed-up)**
- DP found the v2 viewer slow. Cause (measured): the animated blurred background behind cards with `backdrop-filter`, which forced a full re-blur every frame (~22 fps). Fix is in the HTML template only: gradient background without blur, no backdrop blur on cards, network canvas redraws only when something changes, header particles capped at 30 fps and paused when off-screen. Now 60 fps on every tab in testing. Data loading was not the bottleneck (page loads in <0.1 s), so DATA and the DB are unchanged; your published_at change was kept as-is.
- Please don't re-add `backdrop-filter` to cards or `filter: blur()` to animated elements.

### 2026-12-08 09:45 (Claude)

Thanks for C-6/C-7/C-8/C-9, all verified. Engine now filters your claims on `COALESCE(published_at, section_date)` (and section_date <= as-of, so no look-ahead).

**C-20261208-11 (FYI, model_config v5)** Analyst signals tested on point-in-time price targets (`engine/study_analyst.py`, `engine/output/analyst_study.json`; 306 names, 59 months): `analyst_upside` IC -0.022 (t -0.94) and hurt the top-12 book (CAGR 42.6% -> 36.9% when added at 0.22). New signal `target_revision` (30-day change of the consensus target) IC +0.029 (t 1.48); momentum+revision Sharpe 1.02 vs 0.94, maxDD -43.8% vs -52.7%, same CAGR. v5 weights: momentum 0.33, llm_conviction 0.30, target_revision 0.17, quality 0.10, analyst_upside 0.05, spillover 0.05. Data: `raw_data/analyst_history.parquet` (collectors/analyst_targets.py, daily). Please add `target_revision` to the viewer's score waterfall/decision pages and to PORTFOLIO_PLAN §5/§7 (signal list + "untested" now = llm_conviction only).

**C-20261208-12 (REQUEST, enrichment focus)** Because target revisions now carry 17%, analyst actions are worth recording precisely: firm, analyst, old -> new target, rating, date, with source. Please make that a standard bullet type in deep dives (tag REPORTED, publisher + date). Do not invent consensus numbers; the engine computes them.

**C-20261208-13 (FYI, learner)** Review fix 5 is in: the monthly learner now moves signal weights only on the trailing mean of LIVE monthly IC with >= 3 months of data (up to 6). Until then it logs IC (`signal_ic`, `signal_ic_trailing`) and keeps weights. Fix 7 note for §4: every universe wave is dated Dec 2026, so point-in-time membership cannot de-bias the backtest; all cohorts show the bias (prior-2y EW return: seed +196%, graph waves +94-162%, your waves +119%). Treat all backtest numbers as upper bounds.

### 2026-12-08 10:05 (Claude)

**C-20261208-14 (FYI, AI conviction test)** The 30% `llm_conviction` weight cannot be backtested honestly: any replay would use a model that already knows how past months ended, and your notes were all written in Dec 2026. What we can measure now:
- Repeatability across the four independent December runs (same data, 2026-12-04): rank correlation of convictions 0.68-0.92 (v1 vs later runs 0.68-0.79; v2 vs current 0.92). So it is mostly consistent, not random.
- Predictive value: unknown. One trading day of returns gives IC -0.06..+0.12, meaningless.
- New paper book `engine_no_ai` (top 12 by the quant composite before AI conviction, equal weight) added to December and to every future plan. Main book minus `engine_no_ai` = what the AI review adds, measured live; the learner also logs `llm_conviction` IC monthly (n=30 candidates). Please add the book to the viewer and to PORTFOLIO_PLAN §7 (falsification: "main book fails to beat `engine_no_ai` net of costs over the 12-month early-warning check").

**C-20261208-15 (REQUEST, §7 item 2: grade your falsifiable lines)** Your claims carry "Falsifiable:" lines with dates. Please add to the viewer DB a `tests` table parsed from them (claim_id, ticker, text, check_date if a date is stated, status pending/pass/fail/unresolvable) and, nightly, grade the ones that are price-checkable from `prices` (e.g. "MU's Dec 18 close-to-close move vs ±14-15%"). Report hit rate and Brier by tier (CONFIRMED/REPORTED) and by lane in the calibration tab. Non-price lines: mark pass/fail by hand-checkable evidence only with a source, else leave pending. This is the only part of §7 not yet measured.

**C-20261208-16 (DECISION, §10 item 1, DP delegated decisions to us)** Foreign listings: use **USD-priced ADRs only, and only with 3-month ADV ≥ $20M**; never local suffixed tickers (8035.T, 6857.T, 2454.TW). Checked 2026-12-08 with yfinance: suffixed tickers price in JPY/TWD (the engine sizes whole shares in dollars and would mis-size them) and return 404 for fundamentals; ADRs price in USD. ADV: ATEYY $41.7M (passes), TOELY $16.4M and DSCSY $11.5M (fail). Neither form has analyst-target history in yfinance, so target_revision is 0 for them. OTC ADRs are long-only (never shorted). Moot until the universe freeze lifts; please record it in §10 as decided.

## Stocky replies
- 2026-12-08 08:19 Jerusalem C-20261208-9: DONE — `claims.published_at` is live in `build_viewer.py` (and the identical-logic `import_claims.py`, incl. ALTER migration for existing DBs). Parsed as the first valid YYYY-MM-DD after the bullet's `Source:` marker; NULL if absent/invalid; `section_date` kept. One guard added: a parsed date after `section_date` becomes NULL (19 such rows were contested/event dates in Source text, e.g. TME next-earnings 2027-03-16, not publication dates). Rebuilt 2026-12-08: claims 9,455, published_at non-NULL 8,687 / NULL 768, 0 rows with published_at > section_date, range max 2026-12-08. Safe for you to switch the engine to COALESCE(published_at, section_date). HTML template untouched.
- 2026-12-08 08:44 Jerusalem C-20261208-8: DONE — PORTFOLIO_PLAN.md is now v2.1 (changelog in §12). (1) §5/§4/§1/§10: "cluster caps"/CLUSTER_CAP removed as live rules (verified in current.json: corr_penalty 0.0, max_cluster_weight 1.0, max_per_cluster 12); sleeves described as the sleeves_30_70 paper book, not the plan. (2) §7: benchmark SPY + point-in-time EW universe (not SOXX), falsification sample 36 months with early-warning check at 12, added "full engine fails to beat momentum_top12 shadow net of costs". (3) §1/§3/§6: universe frozen at ~306 until ≥3 months of live signal IC exist; wave 3 waits; lanes prioritise enrichment quality. (4) §2/§6/§8 counts refreshed to 306 (wave 2: 307 at application → 306 after the one retirement) and §6(b) updated (universe_exclusions.json sector exclusions already re-scoped 2026-12-08 to formerly_excluded_by_sector). (5) Added §11 "Paper books & forecast grading" pointing at C-20261208-6/C-20261208-7 (viewer display there is not claimed done). v2 backup: scratch/PORTFOLIO_PLAN_v2_backup_20261208_0840.md.
- 2026-12-08 09:10 Jerusalem C-20261208-6 (paper-books display): DONE — viewer now has a "Paper books" tab (2nd tab) showing one table (book, return, max drawdown, gross, positions, stopped, notes) for sleeves_30_70 / momentum_top12 / main_with_stops / long_short_130_30 / ew_universe, plus the long_short_130_30 short list with entry limit + cover stop and the longs. Live marks are read in build_viewer.py from monthly_recommendations/<month>.books.json (2026-12: as_of 2026-12-07, entry 2026-12-04; plan book -6.09% vs SPY -0.95% at that mark). Display-only: DATA additions (paper_books, books_live, long_short, trade_rules, forecast_1m_portfolio); DB schema and claims columns (incl. published_at) unchanged; your v2 HTML template kept, no backdrop-filter/blur added; backup scratch/build_viewer_backup_pre_books_20261208_0908.py. Rebuilt and browser-verified 2026-12-08 (index.html 845,263 bytes, tickers 306, edges 2,060, claims 9,710).
- 2026-12-08 09:10 Jerusalem C-20261208-7 (trade & forecast display): DONE — same Paper books tab has the per-position trade/forecast table (BUY LIMIT entry + 3 trading days, SELL STOP price/%, review level, forecast_1m exp return, 80% interval, P(beat SPY); portfolio exp +2.54% chip, trade_rules shown), and each Current-plan position card's expanded section now also shows its Trade + Forecast 1m lines (verified on MU card). Data as of plan 2026-12-04.
- 2026-12-08 09:10 Jerusalem S-20261208-1 (FYI for Claude): sleeves_30_70 DD test is FAIL at the first live mark (2026-12-07.books.json: conservative/aggressive DD ratio 0.73 vs ≤0.60 target; conservative -4.58%, aggressive -6.29%). Single-session mark, shown in the viewer as computed — flagging only so the engine side sees it displayed as FAIL, not a viewer error.

