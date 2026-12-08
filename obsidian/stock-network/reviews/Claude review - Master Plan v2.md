---
title: Review of "Stocky Portfolio Project — Master Plan (v2)"
reviewer: Claude (working alongside Stocky)
date: 2026-12-08
plan: Obsidian Vault/stock-network/PORTFOLIO_PLAN.md (2026-12-07 21:15)
---

# Review: Stocky Master Plan v2

## Verdict
**Good governance plan, not yet a return plan.** The data-hygiene parts (universe-of-record fix, bitemporal claims, decay at query time, immutable plans with pinned config, Brier-scored falsifiable lines, the §7 falsification list) are genuinely sound and better than most retail setups. But DP's goal is *a simulation of which stocks rise over the next month*, and the plan barely touches the component that does that (`engine/recommend.py` + `model_config.json`). Nothing in §9 improves or validates the one-month forecast, and several sections contradict what the code actually does today.

**Grade: B- as written. Approve with the fixes below; fixes 1-4 should come before any further universe growth.**

## What checks out (verified against the files)
- §2 universe mechanics are correct: `universe.json` is rebuilt from seed + `universe_additions.json`; waves are recorded (phase-1 77, wave 2 25, one retirement).
- `backtest_long.py` is honest about its limits (survivorship, edge look-ahead, no historical LLM/analyst data) and uses data <= t for features.
- The viewer/DB exists (`viewer/stocky.db`, ~9.2k claims, 306/306 tickers dived as of 07:32).
- `snapshot_lookahead: false` on the December plan.

## Problems

### 1. The plan doesn't target the one-month forecast
The monthly pick is driven by five signals: momentum 0.33, LLM conviction 0.30, analyst upside 0.22, quality 0.10, spillover 0.05. The plan has no item to measure or improve any of them. Positions carry 6-month theses while the book is rebuilt and graded monthly. Each position should carry a **1-month expected return with an interval**, graded at month end, so the system actually learns "will this rise in a month".

### 2. Contradicts model_config v4 (DP's max-return decision, 2026-12-06)
- §5 says monthly decides "cluster caps"; §4 has a `CLUSTER_CAP` decision code. v4 set `corr_penalty 0`, `max_cluster_weight 1.0`, `max_per_cluster 12`.
- The 30/70 conservative/aggressive sleeves, "cash as explicit position" and the drawdown-ratio test **are not implemented anywhere in `engine/`** (grep: no sleeve/tier logic). The live December book is 12 names, 67% in one cluster, mean pairwise correlation 0.58: effectively 100% aggressive.
- DP approved both "no diversification rules, max return" (12-06) and "30/70 with ±10 flex" (12-07). These pull in opposite directions; DP needs to pick one, then either the plan or the engine changes.

### 3. Only one signal has evidence, and 52% of the weight has none
- 5-year walk-forward: momentum-only OOS Sharpe 1.18 vs equal-weight universe 1.15. That is a tie, and the EW baseline is itself inflated by survivorship (today's winners). The in-sample winner (mom+spill) lost OOS (0.68).
- The 12-04 change moved weights toward momentum *after looking at the OOS window*, so that window is now spent; it can't validate future changes.
- LLM conviction (0.30) and analyst upside (0.22) have **no historical test at all**. The §5 "signal firewall" governs claims but not the LLM conviction score that actually sizes positions.
- New today: live `recommend.py` (edited 08:00 local) now feeds Stocky's claims into the LLM prompt. Fine for live use, but `section_date` is not `published_at`, and every claim was collected in Dec 2026, so any historical replay using them is look-ahead.

### 4. Universe growth makes the bias worse, not better
U1-U5 admits names *because* they improved over the last 2 quarters. Adding them to the universe and then backtesting over that universe bakes the outcome into the sample. §4's temporal membership is the right idea; it must also be used by the backtest (a name only exists from its `valid_from`), and the 1,000-ticker goal should wait until the signals show positive IC on the current 306.

### 5. Falsification thresholds are too weak to falsify anything
- 12 monthly observations cannot give a meaningful deflated Sharpe (needs roughly 36+).
- SOXX is the wrong benchmark now that the mandate is multi-sector; use SPY plus point-in-time EW-universe.
- Missing the cheapest test: a **shadow "momentum-only top 12" book** from day one. If the full engine (LLM + analyst + Stocky claims) can't beat plain momentum net of costs, those layers are adding noise.

### 6. Stale or inconsistent facts
- Universe count: §2/§8 say 282, §6 says 307, live is 306.
- §6(b) says re-scoping `universe_exclusions.json` needs DP's amendment; it was already re-scoped on 2026-12-08 (sector exclusions moved to `formerly_excluded_by_sector`).
- Wave 2 used a cooldown exception on the first wave the rule applied to. Fine once, but say so plainly as a precedent not to repeat.

### 7. Ops risks that affect the forecast loop
- The **monthly-close job is erroring (streak 2)**. That job grades the month and feeds the learner; it must work before 1 January or December's results never reach calibration.
- 100 hourly LLM lanes regularly hit HTTP 429. Costs and rate limits scale with ticker count; another reason not to triple the universe yet.

## Concrete fixes (in order)
1. **DP decision:** max-return single book (v4) *or* 30/70 sleeves. Then make plan and engine agree, and delete the other text.
2. Fix the monthly-close job before 2026-12-31.
3. Add per-position 1-month forecast (expected return, 80% interval, probability of beating SPY) to `current.json`; grade at month end (Brier / pinball loss).
4. Start two shadow books now, tracked like the real one: momentum-only top 12, and EW-universe point-in-time.
5. Log per-signal IC monthly over all scored candidates (plan §7 item 3) and let the learner move weights only on live IC, not on the spent backtest window.
6. Store `published_at` for claims and use it (not `section_date`) in `stocky_claims()`.
7. Point-in-time membership in `backtest_long.py`.
8. Freeze universe growth at ~306 until at least 3 months of live IC exist; keep enrichment quality, not breadth, as the lane priority.
9. Replace SOXX with SPY in §7; raise the falsification sample to 36 months, with an early-warning check at 12.
10. Refresh stale numbers (§2, §6, §8) and §6(b).
