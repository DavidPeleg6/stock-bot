"""Deterministic report sections for the monthly plan + markdown rendering (used by recommend.py)."""
import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
from util import RAW, BENCHMARKS, load_json

BENCHS = BENCHMARKS + ["TECH100"]
HORIZONS = {"1m": 21, "3m": 63, "6m": 126, "12m": 252}
BULL_KEYS = {"buy", "strong_buy"}
BEAR_KEYS = {"sell", "strong_sell", "underperform"}


def _ret(px, t, n):
    if t not in px.columns or len(px) <= n:
        return None
    return round(float(px[t].iloc[-1] / px[t].iloc[-1 - n] - 1) * 100, 2)


def portfolio_summary(positions, px):
    rows = []
    for p in positions:
        t = p["ticker"]
        r = {h: _ret(px, t, n) for h, n in HORIZONS.items()}
        vs = {b: {h: (round(r[h] - _ret(px, b, n), 2) if r[h] is not None and _ret(px, b, n) is not None else None)
                  for h, n in HORIZONS.items()} for b in BENCHS if b in px.columns}
        hi = float(px[t].iloc[-252:].max())
        rows.append({"ticker": t, "weight_pct": round(p["actual_weight"] * 100, 1), "ret_pct": r, "vs_benchmark_pp": vs,
                     "dist_52w_high_pct": round((float(px[t].iloc[-1]) / hi - 1) * 100, 1)})
    return {"positions": rows, "benchmark_ret_pct": {b: {h: _ret(px, b, n) for h, n in HORIZONS.items()} for b in BENCHS if b in px.columns}}


def rating_matrix(universe, status, conv):
    out = []
    for t in universe:
        s = status.get(t, {})
        a = s.get("analyst") or {}
        key, rm = a.get("recommendation_key"), a.get("recommendation_mean")
        lr = s.get("llm_research") or {}
        c = conv.get(t)
        if c is not None:
            llm = {"source": "agy_conviction", "conviction": round(c, 2)}
            lbull, lbear = c > 0.2, c < -0.05
        elif lr:
            rt = str(lr.get("rating", "")).upper()
            llm = {"source": "status.llm_research", "rating": lr.get("rating"), "target": lr.get("target_price"), "upside": lr.get("upside")}
            lbull, lbear = "BUY" in rt or "OUTPERFORM" in rt, "SELL" in rt or "UNDERPERFORM" in rt
        else:
            llm, lbull, lbear = None, False, False
        abull = (key in BULL_KEYS) or (rm is not None and rm <= 2.2)
        abear = (key in BEAR_KEYS) or (rm is not None and rm >= 3.5)
        div = None
        if (abull and lbear) or (key == "strong_buy" and c is not None and c < 0):
            div = f"analysts {key or rm} but LLM view negative"
        elif abear and lbull:
            div = f"analysts {key or rm} but LLM view positive"
        out.append({"ticker": t, "analyst": {"key": key, "rec_mean": rm, "target_mean": a.get("target_mean"), "upside_pct": a.get("upside_pct"),
                                             "n": a.get("n_analysts")}, "llm": llm, "divergence": bool(div), "divergence_text": div})
    return out


def _edge_line(graph, t):
    es = [e for e in graph.get("edges", []) if e["from"] == t or e["to"] == t]

    def pr(e):
        st = e.get("stats") or {}
        bl = st.get("best_lag") or {}
        return (1 if bl.get("significant") else 0, abs(bl.get("r") or 0))
    es.sort(key=pr, reverse=True)
    if not es:
        return "no graph edges"
    e = es[0]
    bl = (e.get("stats") or {}).get("best_lag") or {}
    return (f'strongest edge {e["from"]}->{e["to"]} ({e.get("type")}, {e.get("strength")}); lead-lag {bl.get("direction")} '
            f'lag {bl.get("lag")}d r={bl.get("r")} sig={bl.get("significant")}')


def top_avoid(comp_all, df, graph, k=3):
    def reason(t):
        r = df.loc[t]
        z = ", ".join(f"{s.split('_')[0]} {r[s]:+.1f}" for s in ("analyst_upside", "momentum_12_1", "customer_spillover", "quality"))
        return f"composite {comp_all[t]:+.2f} ({z}); {_edge_line(graph, t)}"
    s = comp_all.sort_values(ascending=False)
    return ([{"ticker": t, "composite": round(float(comp_all[t]), 3), "reason": reason(t)} for t in s.index[:k]],
            [{"ticker": t, "composite": round(float(comp_all[t]), 3), "reason": reason(t)} for t in s.index[::-1][:k]])


def risk_flags(positions, status, df, lrep, asof_date):
    flags = []
    if lrep:
        for h in lrep.get("hypotheses_results") or []:
            res = str(h.get("result") or h.get("status") or "").lower()
            if any(w in res for w in ("falsif", "fail", "wrong", "refut", "false")):
                flags.append({"type": "falsified_hypothesis", "detail": f'{h.get("ticker", "")}: {h.get("text") or h.get("hypothesis")}'})
    rsi = {t: (status.get(t, {}).get("signals") or {}).get("rsi14") for t in df.index}
    ob = [t for t, v in rsi.items() if v is not None and v > 70]
    os_ = [t for t, v in rsi.items() if v is not None and v < 30]
    if len(ob) >= 5:
        flags.append({"type": "cluster_overbought", "detail": f"{len(ob)} universe names RSI>70: {', '.join(ob)}"})
    if len(os_) >= 5:
        flags.append({"type": "cluster_oversold", "detail": f"{len(os_)} universe names RSI<30: {', '.join(os_)}"})
    for p in positions:
        sc = p["scores"]
        if sc.get("event_risk"):
            flags.append({"type": "earnings_in_month", "ticker": p["ticker"], "detail": f'{p["ticker"]} reports {sc.get("earnings_date")}'})
    held = {p["ticker"] for p in positions}
    cs = load_json(RAW / "corr_shifts.json", {}) or {}
    for sft in cs.get("shifts", []) or []:
        txt = str(sft)
        if any(h in (sft.get("pair") or [sft.get("a"), sft.get("b")] if isinstance(sft, dict) else []) for h in held) or \
                any(f"'{h}'" in txt for h in held):
            flags.append({"type": "corr_shift", "detail": txt[:200]})
    return flags


def watchlist(positions, max_items=5):
    items = []
    for p in sorted(positions, key=lambda x: x["scores"].get("earnings_date") or "9"):
        if p["scores"].get("event_risk"):
            items.append({"when": p["scores"]["earnings_date"], "what": f'{p["ticker"]} earnings'})
    for p in positions:
        for h in p.get("hypotheses", []):
            items.append({"when": "month", "what": f'{p["ticker"]}: {h.get("check") or h.get("text")}'})
        if p.get("catalyst"):
            items.append({"when": "month", "what": f'{p["ticker"]} catalyst: {p["catalyst"]}'})
    return items[:max_items] if len(items) >= 3 else items


def build_sections(positions, px_all, universe, status, graph, df, comp_all, conv, lrep, asof_date):
    top, avoid = top_avoid(comp_all, df, graph)
    return {"portfolio_summary": portfolio_summary(positions, px_all),
            "rating_matrix": rating_matrix(universe, status, conv),
            "top_buys": top, "avoid": avoid,
            "risk_flags": risk_flags(positions, status, df, lrep, asof_date),
            "watchlist": watchlist(positions)}


def _f(x, nd=1):
    return "n/a" if x is None else f"{x:+.{nd}f}"


def render_md(plan):
    L = [f'# Portfolio plan {plan["month"]} (SIMULATED, ${plan["capital"]:,} capital, as of {plan["asof"]})', ""]
    rv = plan.get("llm_review", {})
    if rv.get("no_llm_run"):
        L += ["**!! NO-LLM RUN: positions below were NOT reviewed by the LLM (reviewed_by_llm=false).**", ""]
    elif not rv.get("complete", True):
        L += [f'**!! LLM REVIEW INCOMPLETE: unreviewed positions {rv.get("unreviewed_selected")}**', ""]
    L += ["| Ticker | Weight | $ | Shares | Entry | Conv | Thesis |", "|---|---|---|---|---|---|---|"]
    for p in plan["positions"]:
        th = (p.get("thesis") or "").replace("|", "/")
        L.append(f'| {p["ticker"]} | {p["actual_weight"]:.1%} | {p["dollars"]:,.0f} | {p["shares"]} | {p["entry_price"]:.2f} | '
                 f'{_f(p.get("conviction"), 2)} | {th} |')
    L += [f'| CASH | {plan["cash"] / plan["capital"]:.1%} | {plan["cash"]:,.2f} | | | | |', ""]
    gp = [f'{p["ticker"]}: {", ".join(p["data_gaps"])}' for p in plan["positions"] if p.get("data_gaps")]
    if gp:
        L += ["Data gaps (held names): " + "; ".join(gp), ""]
    L += ["## Rationale", plan.get("rationale", ""), ""]
    dv = plan.get("diversification", {})
    L += [f'## Clusters (avg-linkage, 1-corr cut {plan.get("cluster_cut")}); mean pairwise corr of picks {dv.get("mean_pairwise_corr", 0):.2f}, '
          f'{dv.get("n_clusters_held")} clusters held']
    held = {}
    for p in plan["positions"]:
        held.setdefault(p["cluster"], []).append(p["ticker"])
    for cid, tk in held.items():
        L.append(f'- C{cid}: holds {", ".join(tk)} | members: {", ".join(plan["clusters"][str(cid)])}')
    for x in plan.get("excluded_by_conviction", []):
        L.append(f'- EXCLUDED {x["ticker"]}: {x["reason"]}')
    L.append("")
    ps = plan["portfolio_summary"]
    L += ["## Portfolio summary (returns %, vs SPY / TECH100 in pp)", "| Ticker | Wt% | 1m | 3m | 6m | 12m | vs SPY 1m/12m | vs TECH100 1m/12m | 52w-high dist |", "|---|---|---|---|---|---|---|---|---|"]
    for r in ps["positions"]:
        v = r["vs_benchmark_pp"].get("SPY", {})
        v2 = r["vs_benchmark_pp"].get("TECH100", {})
        L.append(f'| {r["ticker"]} | {r["weight_pct"]} | ' + " | ".join(_f(r["ret_pct"][h]) for h in HORIZONS) +
                 f' | {_f(v.get("1m"))}/{_f(v.get("12m"))} | {_f(v2.get("1m"))}/{_f(v2.get("12m"))} | {r["dist_52w_high_pct"]}% |')
    bm = ps["benchmark_ret_pct"]
    t = plan.get("tech100") or {}
    L.append(f'TECH100 (equal-weight universe index, bar to beat): entry level {t.get("level")} over {t.get("n_constituents")} names')
    L.append("Benchmarks 1m/12m: " + "; ".join(f'{b} {_f(bm[b]["1m"])}/{_f(bm[b]["12m"])}' for b in bm))
    L += ["", "## Top buys / Avoid"]
    L += [f'- BUY {x["ticker"]}: {x["reason"]}' for x in plan["top_buys"]]
    L += [f'- AVOID {x["ticker"]}: {x["reason"]}' for x in plan["avoid"]]
    div = [r for r in plan["rating_matrix"] if r["divergence"]]
    L += ["", "## Analyst vs LLM divergences"]
    L += [f'- {r["ticker"]}: {r["divergence_text"]} (analyst upside {r["analyst"]["upside_pct"]}%)' for r in div] or ["- none"]
    L += ["", "## Risk flags"]
    L += [f'- [{x["type"]}] {x["detail"]}' for x in plan["risk_flags"]] or ["- none"]
    L += ["", "## Watchlist"]
    L += [f'- {x["when"]}: {x["what"]}' for x in plan["watchlist"]] or ["- none"]
    L += ["", "## Hypotheses to check"]
    for p in plan["positions"]:
        for h in p.get("hypotheses", []):
            L.append(f'- {p["ticker"]}: {h["text"]} (check: {h.get("check")})')
    if plan.get("learner_report_used"):
        L += ["", f'_Learner report used: {plan["learner_report_used"]}_']
    return "\n".join(L[:170]) + "\n"
