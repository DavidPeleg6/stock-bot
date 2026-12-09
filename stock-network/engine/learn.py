"""Stage 5: learner. Deterministic attribution + per-signal IC, then ONE agy call for root-cause diagnosis.

The learner never allocates money. It outputs bounded `adjustments` (signal-weight nudges, cautions/vetoes with expiry,
learner_views for Black-Litterman) which are applied to model_config.json; the recommender stays the only allocator.
"""
import argparse, json, sys
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
from util import (SIGNALS, BENCHMARKS, load_json, save_json, load_prices, load_config, save_config, log, add_ctx_args, ctx_from)
import agy_client

IC_SCALE = 0.10      # weight delta per unit IC
LLM_BLEND = 0.30     # how much of the LLM-proposed weight change is blended in
MIN_N_IC = 8
MIN_IC_MONTHS = 3    # 2026-12-08 review fix 5: weights move only on >= 3 months of LIVE IC (trailing mean, up to 6 months)
IC_WINDOW = 6


def trailing_ic(ic, prev):
    """Mean of this month's per-signal IC and up to IC_WINDOW-1 prior learner months (live evidence only)."""
    out = {}
    hist = [p.get("signal_ic") or {} for p in prev][-(IC_WINDOW - 1):]
    for s, v in ic.items():
        vals = [h.get(s, {}).get("ic") for h in hist] + [v.get("ic")]
        ns = [h.get(s, {}).get("n", 0) for h in hist] + [v.get("n", 0)]
        vals = [x for x, n in zip(vals, ns) if x is not None and n >= MIN_N_IC]
        out[s] = {"ic": round(float(np.mean(vals)), 4) if vals else None, "months": len(vals),
                  "t_stat": round(float(np.mean(vals) / (np.std(vals, ddof=1) / np.sqrt(len(vals)))), 2) if len(vals) >= 3 and np.std(vals, ddof=1) > 0 else None,
                  "n": min(ns) if vals else 0}
    return out


def spearman(x, y):
    d = pd.concat([pd.Series(x), pd.Series(y)], axis=1).dropna()
    if len(d) < MIN_N_IC or d.iloc[:, 0].nunique() < 2 or d.iloc[:, 1].nunique() < 2:
        return None, len(d)
    return float(d.iloc[:, 0].rank().corr(d.iloc[:, 1].rank())), len(d)


def eval_test(test, rets):
    """rets: {ticker: month return (fraction)}. Returns (result, evidence) or (None, None) if not measurable."""
    if not isinstance(test, dict):
        return None, None
    ops = {">": lambda a, b: a > b, "<": lambda a, b: a < b, ">=": lambda a, b: a >= b, "<=": lambda a, b: a <= b}
    op = test.get("op", ">")
    a = rets.get(test.get("a"))
    if op not in ops or a is None:
        return None, None
    if test.get("type") == "relative_return":
        b = rets.get(test.get("b"))
        if b is None:
            return None, None
        ok = ops[op](a, b)
        return ("confirmed" if ok else "falsified"), f'{test["a"]} {a:+.2%} vs {test["b"]} {b:+.2%}'
    if test.get("type") == "return":
        try:
            v = float(test.get("value", 0))
        except (TypeError, ValueError):
            return None, None
        ok = ops[op](a, v)
        return ("confirmed" if ok else "falsified"), f'{test["a"]} {a:+.2%} vs threshold {v:+.2%}'
    return None, None


def apply_weight_changes(cfg, ic, llm_changes):
    w0 = dict(cfg["signal_weights"])
    cap = cfg.get("max_weight_change", 0.05)
    floor0 = cfg.get("weight_floor", 0.05)
    exempt = set(cfg.get("weight_floor_exempt") or [])
    zero = {s for s in w0 if w0[s] <= 0}          # signals switched off (e.g. v6 llm_conviction, killed signals) stay off
    floor_of = lambda s: 0.0 if (s in exempt or s in zero) else floor0
    delta = {}
    for s in w0:
        d = 0.0
        if ic.get(s, {}).get("ic") is not None and ic[s].get("n", 0) >= MIN_N_IC:
            d += float(np.clip(IC_SCALE * ic[s]["ic"], -cap, cap))
        try:
            d += LLM_BLEND * float(np.clip(float((llm_changes or {}).get(s, 0.0)), -cap, cap))
        except (TypeError, ValueError):
            pass
        delta[s] = float(np.clip(d, -cap, cap))
    w = {s: (0.0 if s in zero else max(floor_of(s), w0[s] + delta[s])) for s in w0}
    for _ in range(100):   # renormalize while keeping each |change| <= cap and weight >= floor
        tot = sum(w.values())
        w = {s: v / tot for s, v in w.items()}
        w = {s: (0.0 if s in zero else float(np.clip(v, max(floor_of(s), w0[s] - cap), w0[s] + cap))) for s, v in w.items()}
        if abs(sum(w.values()) - 1) < 1e-9:
            break
    tot = sum(w.values())
    w = {s: round(v / tot, 4) for s, v in w.items()}
    return w, {s: round(w[s] - w0[s], 4) for s in w0}


def apply_cautions(cfg, new, ref_date):
    cur = [c for c in cfg.get("cautions", []) if str(c.get("expires", "9999")) >= ref_date]
    applied = []
    nv = sum(1 for c in cur if c.get("kind") == "veto")
    for c in new or []:
        t = str(c.get("ticker", "")).upper()
        if not t:
            continue
        kind = "veto" if c.get("kind") == "veto" else "caution"
        if kind == "veto" and nv >= 2:
            kind = "caution"
        days = int(min(max(float(c.get("expires_days", 30) or 30), 7), 60))
        entry = {"ticker": t, "kind": kind, "penalty": float(c.get("penalty", 0.5)), "reason": str(c.get("reason", ""))[:300],
                 "added": ref_date, "expires": str((pd.Timestamp(ref_date) + timedelta(days=days)).date())}
        cur = [x for x in cur if x["ticker"] != t]
        if kind == "veto":
            nv += 1
        cur.append(entry)
        applied.append(entry)
    cfg["cautions"] = cur
    return applied


def v6_diagnostics(month, plan, books, tic, cfg):
    """DP's four retrospective questions, computed deterministically from the forecast ledger before the LLM call,
    plus the v6 kill criteria (A12). Returns (diag, actions) where actions are weight overrides to apply."""
    try:
        import forecast_ledger as FL
        import tournament as TN
    except Exception as e:
        return {"error": repr(e)}, {}
    fm = ((plan.get("v6") or {}).get("forecast_month")) or month
    sc = load_json(FL.FC / f"scores_{fm}.json") or FL.score(fm)
    res = FL.load_resolutions()
    pl = FL.pooled(fm, write=False)
    diag = {"forecast_month": fm, "scores": {"pooled": sc.get("pooled"), "by_version": sc.get("by_version")},
            "tournament": TN.leaderboard(), "ripple": (load_json(Path(__file__).resolve().parent.parent / "raw_data" / "ripple" / "scores.json", {}) or {}).get("stats")}
    held = {p["ticker"] for p in plan.get("positions", [])}
    # 1) missing information: every model sat near q, yet the outcome was extreme (tail resolved YES)
    miss = []
    for qid, x in pl.items():
        o = (res.get(qid) or {}).get("outcome")
        if x["class"] in ("tail_up", "tail_dn") and o == 1 and all(abs(p - x["q"]) < 0.05 for p in x["by_version"].values()):
            miss.append({"ticker": x["ticker"], "class": x["class"], "q": x["q"], "p_pool": x["p_pool"], "held": x["ticker"] in held})
    diag["missing_information"] = miss[:20]
    # 2) wrong strategy: forecasts had skill but the main book lagged gap_only
    pooled = sc.get("pooled") or {}
    gb, mb = books.get("gap_only"), books.get("main_book")
    diag["wrong_strategy"] = bool((pooled.get("skill") or 0) > 0 and gb is not None and mb is not None and mb < gb)
    diag["wrong_strategy_detail"] = {"pooled_skill": pooled.get("skill"), "gap_only_pct": gb, "main_book_pct": mb}
    # 3) hype: tail_up resolved NO where the pool was well above q
    hype = []
    for qid, x in pl.items():
        if x["class"] == "tail_up" and (res.get(qid) or {}).get("outcome") == 0 and x["p_pool"] - x["q"] >= 0.1:
            hype.append({"ticker": x["ticker"], "p_pool": x["p_pool"], "q": x["q"], "held": x["ticker"] in held})
    diag["hype"] = hype[:20]
    # 4) classic vs sentiment: skill by class family
    bc = pooled.get("by_class") or {}
    def fam(cs):
        n = sum((bc.get(c) or {}).get("n", 0) for c in cs)
        if not n:
            return None
        b = sum((bc[c]["brier"]) * bc[c]["n"] for c in cs if c in bc) / n
        bq = sum((bc[c]["brier_q"]) * bc[c]["n"] for c in cs if c in bc) / n
        return {"n": n, "brier": round(b, 5), "brier_q": round(bq, 5), "skill": round(1 - b / bq, 4) if bq else None}
    diag["classic_vs_sentiment"] = {"classic(eps_beat,pt_rev_up)": fam(["eps_beat", "pt_rev_up"]), "price(ret_up,beat_spy)": fam(["ret_up", "beat_spy"])}
    # kill criteria (A12)
    kc = cfg.get("v6_kill_criteria") or {}
    actions, notes = {}, []
    hist = sorted(FL.FC.glob("scores_????-??.json"))
    months = [load_json(h, {}) for h in hist][-6:]
    if kc and len(months) >= 3:
        last3 = [m.get("pooled") or {} for m in months[-3:]]
        imp = [x.get("brier_improvement") for x in last3 if x.get("brier_improvement") is not None]
        ts = [x.get("t_stat_vs_q") for x in last3 if x.get("t_stat_vs_q") is not None]
        if imp and not (np.mean(imp) >= 0.005 and (np.mean(ts) if ts else 0) > 1):
            actions["forecast_gap"] = min(cfg["signal_weights"].get("forecast_gap", 0), 0.05)
            notes.append(f"3-month rule: pooled Brier improvement {np.mean(imp):.4f} (t {np.mean(ts) if ts else None}) -> forecast_gap <= 0.05")
    if kc and len(months) >= 6:
        ic = (tic.get("forecast_gap") or {}).get("ic")
        cum = load_json(FL.FC / "book_cumulative.json", {}) or {}
        lag = (cum.get("momentum_top12") or 0) - (cum.get("gap_only") or 0)
        if (ic is not None and ic <= 0) or lag > 3:
            actions["forecast_gap"] = 0.0
            notes.append(f"6-month rule: gap IC {ic}, gap_only trails momentum_top12 by {lag:.2f} pts -> retire forecast_gap")
    rs = (load_json(Path(__file__).resolve().parent.parent / "raw_data" / "ripple" / "scores.json", {}) or {}).get("stats", {}).get("hop2") or {}
    if kc and rs.get("n", 0) >= 100 and (rs.get("sign_hit_rate") or 0) <= 0.55:
        actions["ripple_residual"] = 0.0
        notes.append(f"ripple rule: hop-2 sign accuracy {rs.get('sign_hit_rate')} on {rs.get('n')} -> ripple_residual 0")
    diag["kill_criteria_notes"] = notes
    return diag, actions


def prior_summaries(ctx, month):
    out = []
    for p in sorted(ctx.learn_dir.glob("????-??.json")):
        if p.stem >= month:
            continue
        r = load_json(p, {})
        out.append({"review_month": r.get("review_month"), "return_pct": (r.get("previous_plan") or {}).get("return_pct"),
                    "alpha_pp": (r.get("previous_plan") or {}).get("alpha_vs_spy_pp"), "lessons_learned": r.get("lessons_learned"),
                    "repeating_patterns": r.get("repeating_patterns"), "signal_ic": r.get("signal_ic")})
    return out


def build_prompt(month, plan, tr, perf, ic, hyp_det, prev, uni_rets, verdict=None, books=None):
    pos = [{"ticker": p["ticker"], "weight": p["actual_weight"], "conviction": p.get("conviction"), "thesis": p.get("thesis"),
            "catalyst": p.get("catalyst"), "risk": p.get("risk"), "composite": p.get("composite"), "scores": {k: p["scores"].get(k) for k in SIGNALS}}
           for p in plan["positions"]]
    ranked = sorted(perf, key=lambda r: r["contribution_pct"])
    body = {"review_month": month, "entry_date": tr["entry_date"], "end_date": tr["end_date"],
            "plan_rationale": plan.get("rationale"), "positions_plan": pos,
            "results": {"return_pct": tr["return_pct"], "spy_pct": tr.get("spy_return_pct"), "alpha_pp": tr.get("alpha_spy_pp"),
                        "tech100_pct": tr.get("tech100_return_pct"), "alpha_vs_tech100_pp": tr.get("alpha_tech100_pp"), "verdict": verdict,
                        "benchmarks_pct": tr.get("benchmarks_pct"), "max_drawdown_pct": tr["max_drawdown_pct"]},
            "attribution": perf, "worst3": [r["ticker"] for r in ranked[:3]], "best3": [r["ticker"] for r in ranked[::-1][:3]],
            "verdict_vs_TECH100": verdict, "signal_ic_across_universe": ic, "hypotheses_auto": hyp_det,
            "universe_month_returns_pct": {t: round(v * 100, 1) for t, v in sorted(uni_rets.items(), key=lambda kv: -kv[1])},
            "model_weights": plan["model_config_snapshot"]["signal_weights"], "previous_learner_summaries": prev,
            "paper_books_pct": books or {}, "plan_data_gaps": plan.get("data_gaps"), "plan_risk_flags": plan.get("risk_flags")}
    txt = json.dumps(body, ensure_ascii=False, separators=(",", ":"))
    instr = f"""You are the post-mortem analyst for a SIMULATED monthly {len(plan["positions"])}-stock portfolio (paper money, no real trades) built on a
supply-chain relationship network grown out from the Magnificent 7, with a quantitative model (signals: {", ".join(plan["model_config_snapshot"]["signal_weights"])};
llm_conviction is the AI review). Shadow paper books run beside the main book (paper_books_pct: momentum-only, 30/70 sleeves, 130/30 long/short,
engine_no_ai, equal-weight universe); compare the main book with them. The month {month} ({tr['entry_date']} to {tr['end_date']}) just closed. DATA below includes the plan, realized results,
attribution, per-signal information coefficients (Spearman across the whole universe, entry-time feature vs realized month return),
auto-evaluated hypotheses, and ALL previous learner summaries.
The bar to beat is TECH100 (equal-weight index of the whole universe), not just SPY: state in historical_insights whether the plan beat TECH100 and why.
TASKS:
1. USE WEB SEARCH to diagnose root causes for the WORST 3 and BEST 3 contributors (news, earnings, guidance, macro, sector moves in that window).
   For each decide: did the causal relationship in the thesis fail, was it macro/sector, company-specific, or was the model wrong?
2. Judge the hypotheses marked "unresolved" in hypotheses_auto (give result confirmed/falsified/unresolved + evidence).
3. Extract 3 lessons, repeating patterns across months (with months_observed count, using previous summaries), and historical insights.
4. HYPE AUDIT: for each position say whether the thesis rested on substance (orders, filings, guidance, measurable supply-chain flow) or on
   hype/narrative (crowded theme, social/media buzz, price momentum alone, analyst target chasing). Did hype names behave differently?
5. CLASSICAL vs SENTIMENT: where did the plan lean too much on classical analysis (analyst targets, DCF, ratios, quality) and miss market
   sentiment, positioning, flows or narrative shifts (or the reverse)? Name tickers and the evidence.
6. MISSING INFORMATION: what information, had we had it at entry, would have changed a decision? Be concrete (which source, which
   collector or research question would have caught it).
7. STRATEGY FLAWS: what in the strategy itself (selection rule, sizing, concentration, timing, universe, stop levels, long/short book) was wrong.
8. SKILL REFINEMENTS: concrete instruction changes for next month's research agents. Targets: "deep_dive_research" (per-company
   enrichment agents), "relationship_research" (supply-chain link discovery), "recommendation_review" (the AI reviewing candidates),
   "universe_expansion" (which companies to add). Each item: what to add/change in the agent's instructions and why.
9. Propose bounded adjustments: weight_changes (signal -> delta in [-0.05,0.05]), cautions for tickers (kind "caution" or "veto", reason,
   expires_days <= 60, penalty 0.3-1.0 z-units for cautions) and learner_views (ticker, view bullish/bearish, confidence 0-1, reason) that
   feed Black-Litterman. You do NOT allocate money; advisory_next_month_text is advice only.
Output ONLY one JSON object with exactly these keys:
{{"good_decisions":[{{"ticker":"","reasoning":""}}],
 "bad_decisions":[{{"ticker":"","reasoning":"original plan reasoning","actual_reason":"what actually drove the move","root_cause":"causal_relationship_failed|macro|company_specific|model_wrong|noise"}}],
 "hypotheses_results":[{{"id":0,"result":"confirmed|falsified|unresolved","evidence":""}}],
 "lessons_learned":["","",""],
 "repeating_patterns":[{{"pattern":"","months_observed":1}}],
 "historical_insights":"",
 "hype_audit":[{{"ticker":"","driver":"substance|hype|mixed","evidence":""}}],
 "classical_vs_sentiment":[{{"ticker":"","leaned_on":"classical|sentiment|balanced","what_was_missed":""}}],
 "missing_information":[{{"item":"","would_have_changed":"","how_to_collect":""}}],
 "strategy_flaws":[{{"flaw":"","evidence":"","fix":""}}],
 "skill_refinements":[{{"target":"deep_dive_research|relationship_research|recommendation_review|universe_expansion","change":"","reason":""}}],
 "adjustments":{{"weight_changes":{{"analyst_upside":0.0}},"cautions":[{{"ticker":"","kind":"caution","penalty":0.5,"reason":"","expires_days":30}}],"learner_views":[{{"ticker":"","view":"bullish","confidence":0.5,"reason":""}}]}},
 "advisory_next_month_text":""}}

DATA:
"""
    return instr + txt


def run(month, ctx, no_llm=False):
    plan = load_json(ctx.plan_path(month))
    tr = load_json(ctx.track_path(month))
    if not plan or not tr:
        raise SystemExit(f"[learn] missing plan or tracking for {month} in {ctx.rec_dir}")
    if not tr.get("finalized"):
        raise SystemExit(f"[learn] tracking for {month} not finalized; run track.py --close first")
    cfg = load_config(ctx.config_path)
    entry, end = pd.Timestamp(tr["entry_date"]), pd.Timestamp(tr["end_date"])
    px = load_prices(end, include_benchmarks=True)
    ff = Path(plan.get("features_file") or ctx.out_dir / f"features_{plan['asof']}.csv")
    if not ff.exists():
        ff = ctx.out_dir / f"features_{plan['asof']}.csv"
    feats = pd.read_csv(ff, index_col=0) if ff.exists() else pd.DataFrame()
    rets = (px.loc[end] / px.loc[entry] - 1).dropna()
    uni_rets = {t: float(rets[t]) for t in feats.index if t in rets.index} if len(feats) else {}
    spy = float(rets.get("SPY", np.nan))
    # TECH100 = equal-weight universe (the bar to beat). Older trackings without it: derive from universe returns.
    t100 = tr.get("tech100_return_pct")
    if t100 is None and uni_rets:
        t100 = float(np.mean(list(uni_rets.values()))) * 100
        tr["tech100_return_pct"] = round(t100, 3)
        tr["alpha_tech100_pp"] = round(tr["return_pct"] - t100, 3)

    # ---- IC per signal
    ic = {}
    for s in SIGNALS + ["composite"]:
        if s in feats.columns:
            x = feats[s]
            if s == "llm_conviction":
                convs = {c["ticker"]: c.get("conviction") for c in plan.get("candidates_considered", []) if c.get("conviction") is not None}
                x = pd.Series(convs)
            v, n = spearman(x, pd.Series(uni_rets))
            ic[s] = {"ic": None if v is None else round(v, 4), "n": n}
        else:
            ic[s] = {"ic": None, "n": 0}

    # ---- attribution
    perf = []
    tpos = {p["ticker"]: p for p in tr["positions"]}
    for p in plan["positions"]:
        t = p["ticker"]
        a = tpos[t]
        r = a["pnl_pct"]
        spy_pct = spy * 100
        perf.append({"ticker": t, "plan_expectation": (f'conviction {p.get("conviction")}; ' if p.get("conviction") is not None else "") +
                     f'composite {p["composite"]}; {p.get("thesis", "")}'[:260],
                     "actual_return": round(r, 2), "vs_spy": round(r - spy_pct, 2),
                     "vs_tech100": None if t100 is None else round(r - t100, 2), "contribution_pct": a["contribution_pct"],
                     "beat_miss": "beat" if r > spy_pct else "miss", "max_drawdown_pct": a["max_drawdown_pct"]})

    # ---- hypothesis auto-evaluation
    hyp = []
    for i, h in enumerate(tr.get("hypotheses", [])):
        res, ev = eval_test(h.get("test"), rets.to_dict())
        hyp.append({"id": i, "ticker": h.get("ticker"), "text": h.get("text"), "check": h.get("check"),
                    "result": res or "unresolved", "evidence": ev, "auto": res is not None})

    prev = prior_summaries(ctx, month)
    at = tr.get("alpha_tech100_pp")
    verdict = None if at is None else (
        f'{month}: plan {tr["return_pct"]:+.2f}% vs TECH100 {tr["tech100_return_pct"]:+.2f}% (equal-weight universe) -> '
        + (f'BEAT TECH100 by {at:+.2f} pp' if at > 0 else f'DID NOT BEAT TECH100 (short by {abs(at):.2f} pp)')
        + f'; vs SPY {tr.get("alpha_spy_pp"):+.2f} pp.')
    report = {
        "review_month": month, "generated_at": datetime.now().isoformat(timespec="seconds"),
        "previous_plan": {"month": month, "entry_date": tr["entry_date"], "end_date": tr["end_date"], "tickers": [p["ticker"] for p in plan["positions"]],
                          "return_pct": tr["return_pct"], "spy_return_pct": tr.get("spy_return_pct"),
                          "alpha_vs_spy_pp": tr.get("alpha_spy_pp"), "tech100_return_pct": tr.get("tech100_return_pct"),
                          "alpha_vs_tech100_pp": tr.get("alpha_tech100_pp"), "beat_tech100": (tr.get("alpha_tech100_pp") or 0) > 0 if tr.get("alpha_tech100_pp") is not None else None, "benchmarks_pct": tr.get("benchmarks_pct"),
                          "max_drawdown_pct": tr["max_drawdown_pct"], "simulated": plan.get("simulated", True)},
        "actual_performance": perf, "signal_ic": ic,
        "universe_month_returns_pct": {t: round(v * 100, 2) for t, v in uni_rets.items()},
        "hypotheses_results": hyp, "good_decisions": [], "bad_decisions": [], "lessons_learned": [],
        "repeating_patterns": [], "historical_insights": "", "adjustments": {"weight_changes": {}, "cautions": [], "learner_views": []},
        "advisory_next_month_text": "", "hype_audit": [], "classical_vs_sentiment": [], "missing_information": [],
        "strategy_flaws": [], "skill_refinements": [], "paper_books_pct": {}, "llm_status": "skipped" if no_llm else "pending",
    }

    bk = load_json(ctx.rec_dir / f"{month}.books.json", {}) or {}
    books = {k: v.get("return_pct") for k, v in (bk.get("books") or {}).items() if isinstance(v, dict)}
    if bk.get("main_book_pct") is not None:
        books["main_book"] = bk.get("main_book_pct")
    report["paper_books_pct"] = books
    # ---- v6 diagnostics (deterministic, before the LLM call) + cumulative paper-book record for the kill rules
    v6diag, v6act = ({}, {})
    if int(cfg.get("version", 0)) >= 6:
        try:
            import forecast_ledger as FL
            cumf = FL.FC / "book_cumulative.json"
            cum = load_json(cumf, {}) or {}
            if month not in (cum.get("_months") or []):
                for k_, v_ in books.items():
                    if isinstance(v_, (int, float)):
                        cum[k_] = round((cum.get(k_) or 0) + v_, 3)
                cum["_months"] = (cum.get("_months") or []) + [month]
                save_json(cumf, cum)
            v6diag, v6act = v6_diagnostics(month, plan, books, trailing_ic(ic, prev), cfg)
        except Exception as e:
            v6diag = {"error": repr(e)[:200]}
    report["v6_diagnostics"] = v6diag
    llm = None
    if not no_llm:
        prompt = build_prompt(month, plan, tr, perf, ic, hyp, prev, uni_rets, verdict, books)
        if v6diag:
            prompt += "\n\nV6_DIAGNOSTICS (computed from the forecast ledger; use them for tasks 4-7):\n" + json.dumps(v6diag, default=str)[:12000]
        llm, info = agy_client.ask_json(prompt, tag=f"learn_{month}", require_keys=["lessons_learned", "adjustments"])
        report["llm_status"] = "ok" if llm else "failed"
        report["llm_info"] = info
    if llm:
        for k in ("good_decisions", "bad_decisions", "lessons_learned", "repeating_patterns", "historical_insights", "advisory_next_month_text",
                  "hype_audit", "classical_vs_sentiment", "missing_information", "strategy_flaws", "skill_refinements"):
            if llm.get(k) is not None:
                report[k] = llm[k]
        if isinstance(report["lessons_learned"], list):
            report["lessons_learned"] = [str(x) for x in report["lessons_learned"]][:3]
        by_id = {h.get("id"): h for h in llm.get("hypotheses_results") or [] if isinstance(h, dict)}
        for h in report["hypotheses_results"]:
            if not h["auto"] and h["id"] in by_id:
                h["result"] = by_id[h["id"]].get("result", "unresolved")
                h["evidence"] = by_id[h["id"]].get("evidence")
        adj = llm.get("adjustments") or {}
    else:
        adj = {}

    # ---- apply adjustments to model_config (bounded)
    tic = trailing_ic(ic, prev)
    report["signal_ic_trailing"] = tic
    months = min((v["months"] for v in tic.values() if v["ic"] is not None), default=0)
    if months >= MIN_IC_MONTHS:
        new_w, dw = apply_weight_changes(cfg, tic, adj.get("weight_changes"))
    else:   # not enough live evidence yet: log IC, keep weights (LLM-proposed changes are recorded, not applied)
        new_w, dw = dict(cfg["signal_weights"]), {s_: 0.0 for s_ in cfg["signal_weights"]}
        report["weights_frozen_reason"] = f"only {months} month(s) of live IC; weights move after {MIN_IC_MONTHS}"
    ref_date = tr["end_date"]
    applied_c = apply_cautions(cfg, adj.get("cautions"), ref_date)
    lv = []
    for v in adj.get("learner_views") or []:
        if isinstance(v, dict) and v.get("ticker") and v.get("view") in ("bullish", "bearish"):
            try:
                c = float(np.clip(float(v.get("confidence", 0.5)), 0.05, 0.95))
            except (TypeError, ValueError):
                c = 0.5
            lv.append({"ticker": str(v["ticker"]).upper(), "view": v["view"], "confidence": c, "reason": str(v.get("reason", ""))[:300]})
    if v6act:   # A12 kill criteria override (the freed weight goes to the other signals pro rata)
        for s_, v_ in v6act.items():
            if s_ in new_w and new_w[s_] > v_:
                freed = new_w[s_] - v_
                new_w[s_] = v_
                others = {k_: w_ for k_, w_ in new_w.items() if k_ != s_ and w_ > 0}
                tot_ = sum(others.values()) or 1
                for k_ in others:
                    new_w[k_] = round(new_w[k_] + freed * others[k_] / tot_, 4)
        report["v6_kill_actions"] = v6act
    old_w = dict(cfg["signal_weights"])
    cfg["signal_weights"] = new_w
    report["adjustments"] = {"weight_changes": dw, "weights_before": old_w, "weights_after": new_w, "cautions": applied_c,
                             "learner_views": lv, "llm_proposed_weight_changes": adj.get("weight_changes"),
                             "bounds": {"max_change": cfg.get("max_weight_change", 0.05), "floor": cfg.get("weight_floor", 0.05)}}
    cfg["last_learner_month"] = month
    save_config(cfg, ctx, keep_history=True, tag=f"before_{month}")   # dated copy of the previous config, then write new
    report["verdict"] = verdict
    save_json(ctx.learn_path(month), report)
    try:
        write_lessons_md(ctx, month, report)
    except Exception as e:   # the markdown/skill hand-off never blocks the loop
        log(f"[learn] lessons markdown failed: {e}")
    log(f"[learn] VERDICT: {verdict}")
    log(f"[learn] wrote {ctx.learn_path(month)} ; llm={report['llm_status']} ; ret={tr['return_pct']:+.2f}% spy={tr.get('spy_return_pct')}")
    log(f"[learn] IC: " + ", ".join(f"{k}={v['ic']}(n={v['n']})" for k, v in ic.items()))
    log(f"[learn] weights {old_w} -> {new_w}")
    return report


def _items(xs, fmt):
    out = []
    for x in xs or []:
        try:
            out.append("- " + (fmt(x) if isinstance(x, dict) else str(x)))
        except Exception:
            out.append("- " + json.dumps(x, ensure_ascii=False))
    return "\n".join(out) or "- (none)"


def write_lessons_md(ctx, month, r):
    """Human-readable review + the skill refinements the research agents apply next month.
    Writes monthly_learner/<month>.lessons.md, and (live runs only) LEARNER_LESSONS.md in the vault plus a CLAUDE_SYNC item for Stocky."""
    pp = r.get("previous_plan") or {}
    md = [f"# Monthly review {month}", "", f"Generated {r.get('generated_at')} (simulation only). LLM status: {r.get('llm_status')}.", "",
          f"**Verdict:** {r.get('verdict')}", "",
          "**Paper books (% return):** " + ", ".join(f"{k} {v:+.2f}" for k, v in (r.get("paper_books_pct") or {}).items() if isinstance(v, (int, float))), "",
          "## Lessons", _items(r.get("lessons_learned"), str), "",
          "## Hype audit (substance vs hype)", _items(r.get("hype_audit"), lambda x: f'{x.get("ticker")}: {x.get("driver")} | {x.get("evidence")}'), "",
          "## Classical analysis vs market sentiment", _items(r.get("classical_vs_sentiment"), lambda x: f'{x.get("ticker")}: leaned on {x.get("leaned_on")} | missed: {x.get("what_was_missed")}'), "",
          "## Missing information", _items(r.get("missing_information"), lambda x: f'{x.get("item")} | would have changed: {x.get("would_have_changed")} | collect via: {x.get("how_to_collect")}'), "",
          "## Strategy flaws", _items(r.get("strategy_flaws"), lambda x: f'{x.get("flaw")} | evidence: {x.get("evidence")} | fix: {x.get("fix")}'), "",
          "## Keep / improve", "Good:", _items(r.get("good_decisions"), lambda x: f'{x.get("ticker")}: {x.get("reasoning")}'),
          "Bad:", _items(r.get("bad_decisions"), lambda x: f'{x.get("ticker")}: {x.get("actual_reason")} ({x.get("root_cause")})'), "",
          "## Skill refinements for next month", _items(r.get("skill_refinements"), lambda x: f'[{x.get("target")}] {x.get("change")} (why: {x.get("reason")})'), "",
          "## Weight changes", "Before: " + json.dumps((r.get("adjustments") or {}).get("weights_before")),
          "After: " + json.dumps((r.get("adjustments") or {}).get("weights_after")) + (f' ({r["weights_frozen_reason"]})' if r.get("weights_frozen_reason") else ""), "",
          "## Advice for next month", str(r.get("advisory_next_month_text") or "-"), ""]
    text = "\n".join(md)
    (ctx.learn_dir / f"{month}.lessons.md").write_text(text, encoding="utf-8")
    from util import ROOT
    if ctx.learn_dir.resolve() != (ROOT / "monthly_learner").resolve():
        return   # sandbox run: never touch the vault
    vault = Path.home() / "Documents" / "Obsidian Vault" / "stock-network"
    if vault.exists():
        (vault / "LEARNER_LESSONS.md").write_text(
            "# Latest monthly learner lessons (generated by engine/learn.py; research agents read this before working)\n\n" + text, encoding="utf-8")
        sync = vault / "viewer" / "CLAUDE_SYNC.md"
        refs = r.get("skill_refinements") or []
        if sync.exists() and refs:
            iid = f"C-{datetime.now():%Y%m%d}-L{month.replace('-', '')}"
            body = sync.read_text(encoding="utf-8")
            if f"-L{month.replace('-', '')} " not in body:   # one hand-off per reviewed month, even if the loop re-runs
                item = (f"\n### {datetime.now():%Y-%m-%d %H:%M} (Claude, monthly learner)\n\n"
                        f"**{iid} (REQUEST, skill refinements from the {month} review)** Apply these skill refinements to your enrichment/deep-dive, relationship and expansion skills (keep a backup of each skill "
                        f"file you change), then reply DONE with the files changed. Full review: stock-network/LEARNER_LESSONS.md.\n"
                        + _items(refs, lambda x: f'[{x.get("target")}] {x.get("change")} (why: {x.get("reason")})') + "\n")
                marker = "## Stocky replies"
                body = body.replace(marker, item + "\n" + marker, 1) if marker in body else body + item
                sync.write_text(body, encoding="utf-8")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--month", required=True, help="the month that just closed (YYYY-MM)")
    ap.add_argument("--no-llm", action="store_true")
    add_ctx_args(ap)
    a = ap.parse_args()
    run(a.month, ctx_from(a), a.no_llm)
