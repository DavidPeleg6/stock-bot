"""Stage 3: monthly recommendation. The ONLY component that allocates money.

features -> composite -> top 15 -> ONE agy call (conviction/thesis/hypotheses) -> recomposite
-> greedy 7 with correlation penalty -> Black-Litterman sizing -> whole-share allocation -> monthly_recommendations/YYYY-MM.json
"""
import argparse, sys
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
from util import (book_value_before, record_superseded, RAW, STATUS, BENCHMARKS, SIGNALS, load_json, save_json, load_prices, load_config, active_cautions,
                  log, add_ctx_args, ctx_from, month_str, prev_month)
import features as F
import report
import tech100
import sizing
import agy_client

TOPN = 15
LLM_Z_SCALE = 2.0          # conviction in [-1,1] -> z-like units
MAX_PROMPT = 52000      # 2026-12-08: was 23000 (cut edges to 1-2 per name at 30 candidates); agy_client sends long prompts as a file
MIN_OBS = 150            # min daily observations in the last 252d for a ticker to be eligible


# ------------------------------------------------------------------ scoring
def composite_scores(df, cfg, asof):
    w = cfg["signal_weights"]
    comp = sum(w.get(s, 0.0) * df[s] for s in SIGNALS if s in df.columns)
    comp = comp + df["insider_bonus"]
    pen = pd.Series(0.0, index=df.index)
    vetoed = set()
    for c in active_cautions(cfg, asof):
        t = c.get("ticker")
        if t not in df.index:
            continue
        if c.get("kind") == "veto":
            vetoed.add(t)
        else:
            pen[t] += float(c.get("penalty", 0.5))
    return comp - pen, vetoed


def corr_matrix(prices, tickers, window=252):
    r = prices.reindex(columns=tickers).pct_change(fill_method=None).iloc[-window:]
    c = r.corr().fillna(0.0)
    for t in c.index:
        c.loc[t, t] = 1.0
    return c


def greedy_select(comp, corr, n, penalty, clusters=None, max_per=None):
    picked, trace = [], []
    pool = list(comp.index)
    cnt = {}
    while pool and len(picked) < n:
        best, best_adj, best_mc = None, -1e9, 0.0
        for t in pool:
            if clusters is not None and max_per is not None and cnt.get(clusters.get(t), 0) >= max_per:
                continue
            mc = float(np.mean([corr.loc[t, p] for p in picked])) if picked else 0.0
            adj = comp[t] - penalty * mc
            if adj > best_adj:
                best, best_adj, best_mc = t, adj, mc
        if best is None:      # every remaining name violates the per-cluster cap
            break
        picked.append(best)
        pool.remove(best)
        if clusters is not None:
            cnt[clusters.get(best)] = cnt.get(clusters.get(best), 0) + 1
        trace.append({"ticker": best, "cluster": (clusters or {}).get(best), "composite": round(float(comp[best]), 3), "mean_corr_to_picked": round(best_mc, 3),
                      "adjusted": round(float(best_adj), 3)})
    return picked, trace


# ------------------------------------------------------------------ LLM prompt
def edge_priority(e):
    st = e.get("stats") or {}
    sig = any((st.get(k) or {}).get("significant") for k in ("best_lag", "seller_leads", "buyer_leads"))
    return F.STRENGTH_W.get(e.get("strength"), 0.3) * F.CONF_W.get(e.get("confidence"), 0.6) + (0.5 if sig else 0)


def ticker_edges(graph, t, k, hyp_chars=150):
    out = []
    es = [e for e in graph["edges"] if e["from"] == t or e["to"] == t]
    es.sort(key=edge_priority, reverse=True)
    for e in es[:k]:
        st = e.get("stats") or {}
        bl = st.get("best_lag") or {}
        out.append({"rel": f'{e["from"]}->{e["to"]}', "type": e.get("type"), "strength": e.get("strength"),
                    "conf": e.get("confidence"), "corr1y": st.get("corr_1y"),
                    "leadlag": (f'{bl.get("direction")} lag{bl.get("lag")} r={bl.get("r")} sig={bl.get("significant")}' if bl else None),
                    "hyp": (e.get("hypothesis") or e.get("role") or "")[:hyp_chars]})
    return out


def recent_alerts(max_files=5, per_file=6):
    d = RAW / "alerts"
    files = sorted(d.glob("*.json"))[-max_files:] if d.exists() else []
    out = []
    for f in files:
        a = load_json(f, {})
        al = sorted(a.get("alerts", []), key=lambda x: -abs(x.get("move_pct") or 0))[:per_file]
        out.append({"date": a.get("date"), "alerts": [{"t": x["ticker"], "move": x.get("move_pct"), "flags": x.get("flags", [])[:2]} for x in al]})
    return out


def latest_learner(ctx, target_month):
    files = sorted(p for p in ctx.learn_dir.glob("????-??.json"))
    files = [p for p in files if p.stem < target_month]
    return (files[-1], load_json(files[-1])) if files else (None, None)


STOCKY_DB = Path.home() / "Documents" / "Obsidian Vault" / "stock-network" / "viewer" / "stocky.db"
_CLAIMS = {}


def stocky_claims(t, asof_date, k=2, chars=140, days=21):
    """Recent sourced CONFIRMED/REPORTED facts from Stocky's enrichment notes (claims table of the viewer DB, read-only).
    Facts PUBLISHED within `days` before asof (published_at from the bullet's Source date, else the note's section date),
    and written no later than asof (no look-ahead in replays). Empty if the DB is missing."""
    if k <= 0:
        return []
    key = (t, asof_date, days)
    if key not in _CLAIMS:
        rows = []
        try:
            import re, sqlite3
            from datetime import timedelta
            a = datetime.strptime(asof_date, "%Y-%m-%d")
            lo = (a - timedelta(days=days)).strftime("%Y-%m-%d")
            # live run (as-of = last close, run a day or two later): notes written since the close count;
            # historical replays (as-of more than 5 days ago) stop at the as-of date (no look-ahead)
            hi = datetime.now().strftime("%Y-%m-%d") if (datetime.now() - a).days <= 5 else asof_date
            con = sqlite3.connect(f"file:{STOCKY_DB.as_posix()}?mode=ro", uri=True)
            q = ("SELECT tier, text FROM claims WHERE ticker=? AND has_source=1 AND tier IN ('CONFIRMED','REPORTED') "
                 "AND COALESCE(published_at, section_date) BETWEEN ? AND ? AND section_date <= ? AND claim_id NOT IN (SELECT supersedes_claim_id FROM claims "
                 "WHERE supersedes_claim_id IS NOT NULL) ORDER BY COALESCE(published_at, section_date) DESC, tier='REPORTED', claim_id DESC LIMIT 40")
            got = list(con.execute(q, (t, lo, hi, hi)))
            # most material first (Stocky tags "Materiality: high"); skip its data-discrepancy meta bullets
            got.sort(key=lambda r: 0 if re.search(r"Materiality:\s*high", r[1] or "", re.I) else 1)
            for tier, text in got:
                if re.search(r"discrepancy|not fixed|our data:", (text or "")[:120], re.I):
                    continue
                body = re.sub(r"^\s*-\s*\[[^\]]*\]\s*", "", text or "")
                body = re.split(r"\s(?:Materiality|Falsifiable|Source):", body)[0].strip()
                if body:
                    rows.append(("C: " if tier == "CONFIRMED" else "R: ") + body)
            con.close()
        except Exception:
            rows = []
        _CLAIMS[key] = rows
    return [r[:chars] for r in _CLAIMS[key][:k]]


def build_prompt(df, cand, graph, status, asof_date, lessons, month, corr_cand):
    # Calendar dates from raw_data/events.json (yfinance calendar), always passed so the reviewer never guesses them
    # (2026-12-06 audit: plan said SNX reports "late December"; data had 2027-01-07).
    ev = (load_json(RAW / "events.json", {}) or {}).get("tickers", {}) or {}

    def dates(t):
        e = ev.get(t) or {}
        return [e.get("next_earnings"), e.get("last_earnings"), e.get("ex_dividend")]

    def make(k_edges, hyp_chars, k_notes=0, note_chars=0):
        rows = []
        for t in cand:
            s = status.get(t, {})
            a = s.get("analyst") or {}
            sg = s.get("signals") or {}
            r = df.loc[t]
            rd = lambda x, n=0: None if x is None or (isinstance(x, float) and np.isnan(x)) else round(float(x), n)
            rows.append({
                "t": t, "name": (s.get("company") or "")[:28], "ind": (s.get("industry") or "")[:28], "px": rd(r["price"], 1),
                "comp": rd(r["composite0"], 2),
                "z": [rd(r[k], 1) for k in ("analyst_upside", "momentum_12_1", "customer_spillover", "quality", "target_revision")],
                "analyst": [rd(a.get("upside_pct")), rd(a.get("recommendation_mean"), 1), a.get("n_analysts")],
                "ret1m3m12m": [rd(sg.get(k)) for k in ("ret_1m", "ret_3m", "ret_12m")], "rsi": rd(sg.get("rsi14")),
                "vol20d": rd(sg.get("vol_20d_ann_pct")), "revg": rd(s.get("revenue_growth_pct")), "fpe": rd(s.get("forward_pe")),
                "earn": r["earnings_date"] if r["event_risk"] else None,
                "dates": dates(t),
                "edges": ticker_edges(graph, t, k_edges, hyp_chars),
                "notes": stocky_claims(t, asof_date, k_notes, note_chars),
            })
        return {"asof": asof_date, "month": month, "zkeys": ["analyst_upside", "momentum_12_1", "customer_spillover", "quality", "target_revision"],
                "candidates": rows, "alerts": recent_alerts(3, 5), "prior_lessons": lessons}

    import json as _json
    # keep the 4 strongest edges and up to 2 recent research-note facts, then trim notes first, edges after, only if needed
    for k, hc, kn, nc in ((4, 110, 2, 140), (4, 110, 1, 120), (4, 80, 1, 100), (4, 80, 0, 0), (3, 70, 0, 0), (2, 60, 0, 0), (1, 50, 0, 0)):
        body = make(k, hc, kn, nc)
        txt = _json.dumps(body, ensure_ascii=False, separators=(",", ":"))
        if len(txt) < MAX_PROMPT:
            break
    try:
        n_pos = _json.loads((Path(__file__).resolve().parent / "model_config.json").read_text(encoding="utf-8")).get("n_positions", 12)
    except Exception:
        n_pos = 12
    instr = f"""You are the research analyst for a SIMULATED monthly {n_pos}-stock portfolio (paper trading, no real money) built on a
supply-chain/AI-infrastructure relationship network. Today is {asof_date}; the plan covers the next ~month ({month}).
Below is DATA (JSON) for {len(cand)} candidate stocks pre-selected by a quantitative model: z-scores (analyst_upside, momentum_12_1,
customer_spillover = trailing returns of the stock's customers, quality, target_revision = 30-day change in the analysts' consensus price target), analyst consensus, price signals, earnings dates, the stock's
strongest relationship-graph edges (with a causal hypothesis and lead-lag stats), "notes" = recent facts from our own research notes
("C:" = confirmed by a filing/company release, "R:" = reported by press/analysts; dated within 3 weeks, check them before relying),
recent price alerts, and lessons from prior months.
USE WEB SEARCH to check the latest news, guidance, earnings dates, regulatory/macro events for each candidate (last ~4 weeks matters most).
HORIZON: everything is about the next ~1 month only (the plan is rebuilt every month); 12-month analyst targets and long-term stories
matter only through what they imply for this month.
SOURCING RULES (your text is shown to the investor and drives money decisions):
- State as fact only what a filing, company release or earnings call says; prefix anything from press/analyst reports with "reported:".
- Never upgrade a claim (e.g. a delayed 10-Q is not a "material weakness" unless the filing or company says so).
- Every number you quote must come from the DATA below or from a source you found today; do not recall figures from memory.
- DATES: "dates" = [next_earnings, last_earnings, last_ex_dividend] from the market calendar (next_earnings may be an estimate).
  Use these dates; if a company release you found today confirms a different date, use it and cite it. Never guess a date,
  and never call an event a catalyst for this month unless its date falls inside the month (a dividend whose ex-date has
  passed, or earnings after the month ends, are not this month's catalysts). Fiscal periods: name them as the company does.
- Judge each ticker on its own evidence; a conviction near 0 is the right answer when evidence is mixed or thin.
For EACH candidate give:
- conviction: number in [-1,1] (positive = expect to outperform SPY over the next month; weigh the quant scores but override them if news says so)
- thesis: exactly 2 sentences
- catalyst: the key catalyst in the next month
- risk: the key risk
- hypotheses: 1-2 FALSIFIABLE hypotheses for the coming month, each with "text", "check" (how to measure it) and "test" - a machine-checkable
  price test using only these forms: {{"type":"relative_return","a":"NVDA","b":"SOXX","op":">"}} (a beats b over the month) or
  {{"type":"return","a":"NVDA","op":">","value":0.03}} (a month return above value). Tickers may be any candidate or SPY/QQQ/SOXX.
Also give "market_view": 2-3 sentences on the macro/sector backdrop that matters for this month.
Output ONLY one JSON object, no prose, in exactly this shape:
{{"market_view":"...","tickers":{{"TICK":{{"conviction":0.4,"thesis":"...","catalyst":"...","risk":"...","hypotheses":[{{"text":"...","check":"...","test":{{...}}}}]}}}}}}

DATA:
"""
    return instr + txt


def llm_step(df, cand, graph, status, asof_date, lessons, month, corr_cand):
    prompt = build_prompt(df, cand, graph, status, asof_date, lessons, month, corr_cand)
    obj, info = agy_client.ask_json(prompt, tag=f"recommend_{month}", require_keys=["tickers"])
    return obj, info, len(prompt)


def clean_hyps(h, tick):
    out = []
    for x in (h or [])[:2]:
        if isinstance(x, dict) and x.get("text"):
            out.append({"text": str(x["text"]), "check": str(x.get("check", "")), "test": x.get("test") if isinstance(x.get("test"), dict) else None})
        elif isinstance(x, str):
            out.append({"text": x, "check": "", "test": None})
    return out


def load_cached_llm(month, cand):
    """Newest saved agy output for this month whose ticker set equals the current top-N candidates."""
    for f in sorted(agy_client.LOGS.glob(f"agy_recommend_{month}_*_try*.txt"), reverse=True):
        txt = f.read_text(encoding="utf-8", errors="replace")
        if "# OUTPUT:" not in txt:
            continue
        obj = agy_client.extract_json(txt.split("# OUTPUT:", 1)[1], ["tickers"])
        if obj and set((obj.get("tickers") or {}).keys()) >= set(cand) and set(cand) >= set(obj["tickers"].keys()):
            return obj, {"reused_from": str(f), "ok": True, "attempts": 0}
    return None, None


def forecast_month_for(month, min_names=10):
    """The forecast-ledger month backing a plan: `month` itself, else its pilot (`month`-pilot); None if neither has
    pooled-able live rows for >= min_names names."""
    try:
        import forecast_ledger as FL
    except Exception:
        return None
    for m in (month, f"{month}-pilot"):
        names = {r["ticker"] for r in FL.load_ledger(m) if r["class"] != "event_llm" and not r["class"].endswith("_reask")}
        if len(names) >= min_names:
            return m
    # No LLM forecasts at all: the distilled cheap forecaster stands in, if it beat the market q out of sample
    # (engine/output/distill/meta.json use_in_normal) and model_config "distilled_fallback" is not false (Claude, 2026-12-22).
    try:
        from util import ROOT as _ROOT
        meta = load_json(_ROOT / "engine" / "output" / "distill" / "meta.json", {}) or {}
        cfg = load_json(_ROOT / "engine" / "model_config.json", {}) or {}
        dd = (load_json(FL.FC / f"distilled_{month}.json", {}) or {}).get("p") or {}
        names = {q.split("|")[1] for q in dd if "|" in q}
        if meta.get("use_in_normal") and cfg.get("distilled_fallback", True) and len(names) >= min_names:
            return f"{month}-distilled"
    except Exception:
        pass
    return None


# ------------------------------------------------------------------ main
def run(month=None, asof=None, no_llm=False, force=False, ctx=None, reuse_llm=False):
    ctx = ctx
    cfg = load_config(ctx.config_path)
    prices_all = load_prices(asof, include_benchmarks=True)
    graph = load_json(RAW / "graph.json", {})
    status = (load_json(STATUS, {}) or {}).get("tickers", {})
    last_date = prices_all.index[-1]
    asof_date = str(last_date.date())
    month = month or asof_date[:7]
    if ctx.plan_path(month).exists() and not force:
        raise SystemExit(f"plan {ctx.plan_path(month)} exists (use --force to overwrite)")
    if ctx.plan_path(month).exists():   # re-plan: bank the old plan's result so the new plan starts from the real book value
        seg = record_superseded(ctx.rec_dir, month)
        if seg:
            log(f"[recommend] old {month} plan banked: {seg['return_pct']:+.3f}% -> ${seg['end_value']:,.2f} as of {seg['end_date']}")
    log(f"[recommend] month={month} asof={asof_date} llm={'off' if no_llm else 'on'} config={ctx.config_path}")

    # ---- v6 (2026-12-09): forecasts replace the separate LLM review; no LLM call at rebalance beyond the forecasts
    v6_cfg = int(cfg.get("version", 0)) >= 6
    fmonth, v6 = None, False
    if v6_cfg:
        fmonth = forecast_month_for(month)
        v6 = fmonth is not None
        if not v6:
            cfg = dict(cfg, signal_weights=dict(cfg.get("fallback_weights") or cfg["signal_weights"]))
            log(f"[recommend] v6: no forecast ledger for {month}; pure-quant fallback weights {cfg['signal_weights']}")
        no_llm = True       # v6 never runs the old Gemini conviction review (DP 2026-12-09: run only v6)
    df = F.compute_features(asof=asof, prices=prices_all, graph=graph, status=status, cluster_cut=cfg.get('cluster_cut', 0.5),
                            month=fmonth if v6 else None, class_weights=cfg.get("forecast_class_weights"))
    v6diag = dict(df.attrs.get("v6") or {})
    narr = {}
    if v6:
        import forecast_ledger as FL
        narr = FL.narratives(fmonth)
        log(f"[recommend] v6 path: forecast month {fmonth}, {v6diag.get('n_forecasts')} names with forecasts, gap/momentum corr {v6diag.get('gap_mom_corr')}")
    universe = list(df.index)
    lookahead = status.get("AAPL", {}).get("signals", {}).get("price_date", asof_date) > asof_date
    comp0, vetoed = composite_scores(df, cfg, asof_date)
    df["composite0"] = comp0
    tradable = [t for t in universe if bool(df.loc[t, "has_price"]) and df.loc[t, "n_obs_252"] >= MIN_OBS]
    ranked = [t for t in comp0.sort_values(ascending=False).index if t not in vetoed and t in tradable]
    topn, widen = int(cfg.get('candidate_pool', TOPN)), int(cfg.get('wide_pool', 25))
    cand = ranked[:topn]
    log(f"[recommend] candidates({len(cand)}): {cand}; vetoed={sorted(vetoed)}")
    corr_all = corr_matrix(prices_all, universe)

    # ---- learner context
    lp, lrep = latest_learner(ctx, month)
    lessons = None
    learner_views = []
    if lrep:
        lessons = {"review_month": lrep.get("review_month"), "lessons_learned": lrep.get("lessons_learned"),
                   "repeating_patterns": lrep.get("repeating_patterns"), "advice": lrep.get("advisory_next_month_text"),
                   "signal_ic": lrep.get("signal_ic"), "hype_audit": lrep.get("hype_audit"),
                   "classical_vs_sentiment": lrep.get("classical_vs_sentiment"), "missing_information": lrep.get("missing_information"),
                   "strategy_flaws": lrep.get("strategy_flaws"),
                   "review_instructions": [x for x in (lrep.get("skill_refinements") or [])
                                           if isinstance(x, dict) and x.get("target") == "recommendation_review"]}
        if lrep.get("review_month") == prev_month(month):
            learner_views = (lrep.get("adjustments") or {}).get("learner_views") or []

    # ---- LLM review (top-N), selection, optional follow-up review of unreviewed selected names
    lt, conv, llm_calls = {}, {}, []
    market_view = [""]

    def review(tickers, label, allow_cache=False):
        obj, info, plen = None, None, 0
        if reuse_llm:   # any review (main or follow-up) whose exact ticker set was already answered this month
            obj, info = load_cached_llm(month, tickers)
            if obj:
                log(f"[recommend] reusing cached agy response {info['reused_from']}")
        if obj is None:
            obj, info, plen = llm_step(df, tickers, graph, status, asof_date, lessons, f"{month}" + ("" if label == "main" else "_followup"), corr_all)
        llm_calls.append({"label": label, "tickers": list(tickers), "prompt_chars": plen, "ok": obj is not None, "info": info})
        if obj is None:
            return False
        if label == "main":
            market_view[0] = (obj.get("market_view") or "").strip()
        got = obj.get("tickers", {}) or {}
        for t in tickers:
            e = got.get(t)
            try:
                c = float(np.clip(float(e.get("conviction")), -1, 1)) if isinstance(e, dict) else None
            except (TypeError, ValueError):
                c = None
            if c is None:
                continue          # no valid conviction -> NOT reviewed
            lt[t] = e
            conv[t] = c
        return True

    def refresh():
        df["llm_conviction"] = 0.0
        for t, c in conv.items():
            df.loc[t, "llm_conviction"] = c * LLM_Z_SCALE
        c2, _ = composite_scores(df, cfg, asof_date)
        df["composite"] = c2
        return c2

    if not no_llm:
        if not review(cand, "main", allow_cache=True):
            raise SystemExit("agy returned no usable JSON for the recommendation step (see engine/logs). Re-run, or use --no-llm.")
    comp = refresh()
    llm_info = llm_calls[0]["info"] if llm_calls else None
    plen = llm_calls[0]["prompt_chars"] if llm_calls else 0

    n = cfg["n_positions"]
    clusters, members = sizing.compute_clusters(corr_all, cfg.get("cluster_cut", 0.5))
    max_per = cfg.get("max_per_cluster", 2)
    min_fund = float(cfg.get("min_conviction_to_fund", 0.0))   # funded names need positive evidence, not just "not negative"
    excluded = {}

    def eligible(pool, reviewed_only=False):
        out = []
        for t in pool:
            c = conv.get(t)
            if c is not None and c < 0:
                excluded[t] = {"ticker": t, "conviction": c, "reason": f"negative LLM conviction ({c:+.2f}); no money allocated"}
                continue
            if c is not None and c < min_fund:
                excluded[t] = {"ticker": t, "conviction": c,
                               "reason": f"LLM conviction {c:+.2f} below the funding floor {min_fund:+.2f}; no money allocated"}
                continue
            if reviewed_only and t not in conv:
                continue
            if v6 and cfg.get("v6_fund_requires_forecast", True) and pd.isna(df.loc[t, "forecast_gap_raw"]):
                excluded[t] = {"ticker": t, "conviction": None, "reason": "no live forecast for this month (v6 funds only forecast names)"}
                continue
            out.append(t)
        return out

    prev_hold = [p_["ticker"] for p_ in ((load_json(ctx.rec_dir / "current.json", {}) or {}).get("positions") or [])]
    band = int(cfg.get("hold_band_rank", 0) or 0) if v6_cfg else 0
    hold_kept = []

    def do_select(pool, reviewed_only=False):
        el = eligible(pool, reviewed_only)
        ordered = comp[el].sort_values(ascending=False)
        if band:   # A11 hold band: a current holding stays while its composite rank is within the top `band`
            topb = list(ordered.index[:band])
            keep = [t for t in prev_hold if t in topb][:n]
            hold_kept[:] = keep
            if keep:
                ordered = pd.concat([ordered[keep] + 1e3, ordered.drop(index=keep)])
        sel_, tr_ = greedy_select(ordered, corr_all, n, cfg["corr_penalty"], clusters, max_per)
        for x in tr_:
            if x["ticker"] in hold_kept:
                x["composite"] = round(float(comp[x["ticker"]]), 3)
                x["adjusted"] = round(x["adjusted"] - 1e3, 3)
                x["hold_band"] = True
        return sel_, tr_

    if v6:   # forecast set: every name that has live forecasts this month (candidates + ripple + neglect + holdings)
        fnames = [t for t in ranked if not pd.isna(df.loc[t, "forecast_gap_raw"])]
        cand = list(dict.fromkeys(fnames))
    pool_used = list(cand)
    sel, trace = do_select(pool_used)
    for size in (widen, 2 * widen, len(ranked)):      # progressively widen until the cluster rules can fill n names
        if len(sel) >= n:
            break
        log(f"[recommend] only {len(sel)}/{n} picks from top {len(pool_used)}; widening pool to top {min(size, len(ranked))}")
        pool_used = ranked[:size]
        sel, trace = do_select(pool_used)
    followup = None
    unrev = [t for t in sel if t not in conv]
    if unrev and not no_llm:
        extra = [t for t in ranked if t not in conv and t not in unrev][:5]
        log(f"[recommend] follow-up agy review for unreviewed selected {unrev} + next unreviewed {extra}")
        ok = review(unrev + extra, "followup")
        followup = {"selected_unreviewed": unrev, "extra": extra, "ok": ok}
        comp = refresh()
        pool_used = list(dict.fromkeys(pool_used + extra + unrev))
        pool_used.sort(key=lambda t: -comp[t])
        sel, trace = do_select(pool_used, reviewed_only=True)     # only LLM-reviewed names may receive money
        # still short (cluster rules / negative convictions)? widen over every reviewed name, then review once more
        for rnd_ in range(2):
            if len(sel) >= n:
                break
            pool_used = [t for t in ranked if t in conv]
            sel, trace = do_select(pool_used, reviewed_only=True)
            if len(sel) >= n or no_llm:
                break
            nxt = [t for t in ranked if t not in conv][:8]
            if not nxt:
                break
            log(f"[recommend] only {len(sel)}/{n} reviewed picks; extra agy review of next unreviewed {nxt}")
            review(nxt, f"followup{rnd_ + 2}")
            comp = refresh()
            ranked = [t for t in comp.sort_values(ascending=False).index if t in set(ranked)]
            pool_used = [t for t in ranked if t in conv]
            sel, trace = do_select(pool_used, reviewed_only=True)
    if len(sel) * cfg["max_weight"] < 1.0:
        raise SystemExit(f"cannot build a portfolio: only {len(sel)} eligible (reviewed) names")
    unreviewed_sel = [t for t in sel if t not in conv]
    llm_complete = (not no_llm) and not unreviewed_sel
    log(f"[recommend] selected {sel}; clusters {[clusters[t] for t in sel]}; excluded_by_conviction {sorted(excluded)}; unreviewed={unreviewed_sel}")

    # ---- Black-Litterman sizing
    latest = prices_all.iloc[-1]
    px = prices_all[sel].dropna(how="all").iloc[-252:].ffill().dropna()
    mcaps = {t: (status.get(t) or {}).get("market_cap") for t in sel}
    k = cfg["bl"]["view_scale"]
    views = []
    v6g = {}
    if v6:
        import forecast_ledger as FL
        v6g = FL.gap_signal(fmonth, cfg.get("forecast_class_weights"))
    prior_probe, _ = sizing.market_prior(sizing.cov_lw(px), mcaps, cfg["bl"]["risk_aversion"], cfg.get("bl_prior", "equal"))
    for t in sel:
        c = conv.get(t)
        conf = 0.5 if c is None else 0.3 + 0.5 * abs(c)
        if v6 and not pd.isna(df.loc[t, "forecast_gap_raw"]):
            sh_ = (v6g.get(t) or {}).get("sigma_h") or 0.1
            conf = 0.3 + 0.5 * min(1.0, abs(float(df.loc[t, "forecast_gap_raw"])) / sh_)
        views.append({"ticker": t, "q": float(prior_probe[t] + k * comp[t]), "conf": conf, "src": "composite"})
    for lv in learner_views:
        t = lv.get("ticker")
        if t in sel and lv.get("view") in ("bullish", "bearish"):
            sgn = 1 if lv["view"] == "bullish" else -1
            views.append({"ticker": t, "q": float(prior_probe[t] + sgn * cfg["bl"]["learner_view_scale"] * max(0.2, float(lv.get("confidence", 0.5)) * 2)),
                          "conf": float(lv.get("confidence", 0.5)), "src": "learner"})
    # cluster cap must be feasible: sum_c min(cap, k_c * max_weight) >= 1; otherwise relax it to the smallest feasible value (recorded)
    cfg_bl, cap_note = dict(cfg), None
    cnts = {}
    for t in sel:
        cnts[clusters[t]] = cnts.get(clusters[t], 0) + 1
    cap0 = cfg.get("max_cluster_weight") or 1.0
    cap_x = cap0
    while sum(min(cap_x, k_ * cfg["max_weight"]) for k_ in cnts.values()) < 1.0 - 1e-9 and cap_x < 1.0:
        cap_x = round(cap_x + 0.01, 2)
    if cap_x > cap0:
        cap_note = {"configured": cap0, "used": cap_x, "reason": f"infeasible with {len(sel)} picks in {len(cnts)} clusters"}
        cfg_bl["max_cluster_weight"] = cap_x
        log(f"[recommend] cluster cap relaxed {cap0} -> {cap_x}: {cap_note['reason']}")
    w, sinfo = sizing.black_litterman_weights(px, mcaps, views, cfg_bl, return_info=True, clusters={t: clusters[t] for t in sel})
    log(f"[recommend] sizing: {sinfo['method']} {sinfo.get('fallback') or ''}")

    # ---- whole shares
    from pypfopt import DiscreteAllocation
    # 2026-12-20 (DP): each plan starts from the real book value carried over from the previous plan(s), not from $30k again
    start_capital = cfg["capital"]
    capital = book_value_before(ctx.rec_dir, month, start_capital)
    log(f"[recommend] capital: book value carried in ${capital:,.2f} (original start ${start_capital:,.0f})")
    lp_sel = latest[sel]
    da = DiscreteAllocation(w[w > 0].to_dict(), lp_sel, total_portfolio_value=capital)
    alloc, leftover = da.greedy_portfolio()

    bench = {b: round(float(latest[b]), 4) for b in BENCHMARKS if b in latest.index}
    tidx, _tb = tech100.build_index(prices_all, universe)
    t_members = [t for t in universe if pd.notna(latest.get(t))]
    tech = {"name": "TECH100", "level": round(float(tidx.iloc[-1]), 3) if len(tidx) else None, "base_date": str(_tb.date()) if _tb is not None else None,
            "n_constituents": len(t_members), "entry_prices": {t: round(float(latest[t]), 4) for t in t_members}}
    bench["TECH100"] = tech["level"]
    prices_rep = prices_all.assign(TECH100=tidx.reindex(prices_all.index)) if len(tidx) else prices_all
    positions = []
    for t in sel:
        sh = int(alloc.get(t, 0))
        px_t = float(latest[t])
        lt_t = lt.get(t, {}) if isinstance(lt.get(t), dict) else {}
        if v6 and t in narr:
            lt_t = {"thesis": narr[t].get("thesis"), "catalyst": narr[t].get("catalyst"), "risk": narr[t].get("risk"),
                    "hypotheses": [], "narrative_from": f'{narr[t].get("slot")} ({narr[t].get("model")})'}
        r = df.loc[t]
        positions.append({
            "ticker": t, "weight": round(float(w[t]), 4), "actual_weight": round(sh * px_t / capital, 4),
            "dollars": round(sh * px_t, 2), "shares": sh, "entry_price": round(px_t, 4), "entry_date": asof_date,
            "composite": round(float(r["composite"]), 3),
            "scores": {s: round(float(r[s]), 3) for s in SIGNALS} | {"insider_bonus": float(r["insider_bonus"]), "event_risk": bool(r["event_risk"]),
                                                                       "earnings_date": r["earnings_date"] if r["event_risk"] else None},
            "conviction": conv.get(t), "cluster": clusters[t], "cluster_members": members[clusters[t]],
            "in_llm_call": t in cand, "reviewed_by_llm": t in conv,
            "data_gaps": [g for g in str(df.loc[t, "data_gaps"] or "").split(";") if g],
            "thesis": lt_t.get("thesis") or ("(no LLM step - NOT REVIEWED)" if no_llm else "(NOT REVIEWED BY LLM)"),
            "catalyst": lt_t.get("catalyst"), "risk": lt_t.get("risk"),
            "hypotheses": clean_hyps(lt_t.get("hypotheses"), t),
        })
        if v6:
            positions[-1]["narrative_from"] = lt_t.get("narrative_from")
            positions[-1]["forecasts"] = {c_: {"p_pool": v_["p_pool"], "q": v_["q"]} for c_, v_ in ((v6g.get(t) or {}).get("by_class") or {}).items()}
            positions[-1]["forecast_gap_raw"] = (v6g.get(t) or {}).get("gap_raw")
            positions[-1]["hold_band"] = t in hold_kept
            if t in narr:
                positions[-1]["thesis"] = narr[t].get("thesis") or positions[-1]["thesis"]
    invested = sum(p["dollars"] for p in positions)
    cash = round(capital - invested, 2)
    sel_txt = ", ".join(f'{p["ticker"]} {p["actual_weight"]:.0%}' for p in positions)
    rationale = market_view[0]
    rationale = (rationale + " " if rationale else "") + (
        f"Selected {len(sel)} of the top {len(pool_used)} composite names (max {max_per}/cluster, cluster cap {cfg.get('max_cluster_weight')}, "
        f"corr penalty {cfg['corr_penalty']}, BL prior {cfg.get('bl_prior', 'equal')}); "
        f"Black-Litterman ({sinfo['method']}) sizing: {sel_txt}; cash ${cash:,.2f}.")

    plan = {
        "month": month, "created_at": datetime.now().isoformat(timespec="seconds"), "asof": asof_date, "capital": capital,
        "start_capital": start_capital, "carried_in": bool(abs(capital - start_capital) > 0.005),
        "simulated": True,
        "model_config_snapshot": {k2: cfg[k2] for k2 in ("signal_weights", "max_weight", "min_weight", "n_positions", "capital",
                                                          "corr_penalty", "cautions", "bl", "cluster_cut", "max_per_cluster", "max_cluster_weight",
                                                          "candidate_pool", "wide_pool", "bl_prior")},
        "positions": positions, "cash": cash, "invested": round(invested, 2),
        "candidates_considered": [{"ticker": t, "composite0": round(float(df.loc[t, "composite0"]), 3), "composite": round(float(comp[t]), 3),
                                   "conviction": conv.get(t), "cluster": clusters[t], "in_llm_call": t in cand, "excluded": t in excluded,
                                   "scores": {s: round(float(df.loc[t, s]), 3) for s in SIGNALS[:4]}, "selected": t in sel} for t in pool_used],
        "excluded_by_conviction": list(excluded.values()),
        "llm_review": {"complete": llm_complete, "no_llm_run": bool(no_llm), "unreviewed_selected": unreviewed_sel, "followup": followup,
                       "calls": [{k3: v3 for k3, v3 in c3.items() if k3 != "info"} | {"raw_files": (c3["info"] or {}).get("raw_files")} for c3 in llm_calls],
                       "n_reviewed": len(conv)},
        "data_gaps": {t: [g for g in str(df.loc[t, "data_gaps"] or "").split(";") if g] for t in df.index if str(df.loc[t, "data_gaps"] or "")},
        "cluster_cap_relaxed": cap_note,
        "untradable_excluded": sorted(set(universe) - set(tradable)),
        "clusters": {str(i): m for i, m in members.items()}, "cluster_cut": cfg.get("cluster_cut", 0.5),
        "diversification": {"mean_pairwise_corr": sizing.mean_pairwise_corr(corr_all, sel), "n_clusters_held": len({clusters[t] for t in sel}),
                            "cluster_weights": {str(c_): round(sum(p_["actual_weight"] for p_ in positions if p_["cluster"] == c_), 4) for c_ in sorted({clusters[t] for t in sel})},
                            "cluster_cap_used": cfg_bl.get("max_cluster_weight"),
                            "cluster_cap_ok": all(sum(p_["actual_weight"] for p_ in positions if p_["cluster"] == c_) <= cfg_bl.get("max_cluster_weight", 1) + 0.02 for c_ in {clusters[t] for t in sel}),
                            "pool_used": len(pool_used)},
        "selection_trace": trace, "sizing": sinfo,
        "benchmarks": bench, "tech100": tech, "learner_report_used": (lp.name if lp else None),
        "learner_views_used": [lv for lv in learner_views if lv.get("ticker") in sel],
        "llm": {"used": not no_llm, "prompt_chars": plen, "info": llm_info, "n_calls": len(llm_calls)},
        "snapshot_lookahead": bool(lookahead),
        "rationale": rationale,
    }
    if v6_cfg:
        try:
            import tournament as TN
            tw = TN.current_weights()
        except Exception:
            tw = {}
        rr = sorted(((t, float(df.loc[t, "ripple_residual_raw"])) for t in df.index if not pd.isna(df.loc[t, "ripple_residual_raw"])),
                    key=lambda x: -x[1])[:10]
        plan["v6"] = {"active": v6, "forecast_month": fmonth, "n_forecasts": v6diag.get("n_forecasts"), "tournament_weights": tw,
                      "ripple_residual_top": [{"ticker": t, "residual": round(v, 5)} for t, v in rr],
                      "gap_mom_corr": v6diag.get("gap_mom_corr"), "ripple_mom_corr": v6diag.get("ripple_mom_corr"),
                      "hold_band_kept": list(hold_kept), "diagnostics": v6diag,
                      "note": ("v6: forecast ledger + ripple; no separate LLM review" if v6 else
                               "v6 config but no forecasts for this month: pure-quant fallback weights, no LLM call")}
    plan.update(report.build_sections(positions, prices_rep, universe, status, graph, df, comp, conv, lrep, asof_date))
    if sinfo.get("fallback"):
        plan["risk_flags"].insert(0, {"type": "sizing_fallback", "detail": f'equal-weight fallback used ({sinfo["fallback"][:120]}); cluster caps may not hold'})
    if not plan["diversification"]["cluster_cap_ok"]:
        plan["risk_flags"].insert(0, {"type": "cluster_cap_violated", "detail": str(plan["diversification"]["cluster_weights"])})
    if v6_cfg and not v6:
        plan["risk_flags"].insert(0, {"type": "forecast_ledger_missing", "detail": f"no forecasts for {month}: pure-quant fallback (fallback_weights), no AI review"})
    if v6:
        miss = [p_["ticker"] for p_ in positions if not p_.get("narrative_from")]
        if miss:
            plan["risk_flags"].insert(0, {"type": "narrative_missing", "detail": f"no forecast narrative for {miss}"})
    if not llm_complete and not v6_cfg:
        msg = "NO-LLM RUN: positions not reviewed" if no_llm else f"LLM REVIEW INCOMPLETE for {unreviewed_sel}"
        plan["risk_flags"].insert(0, {"type": "llm_review_missing", "detail": msg})
        log(f"[recommend] !!! {msg}")
    fp = F.write_features(df, ctx, asof_date)
    plan["features_file"] = str(fp)
    # 2026-12-08 (DP): entry/stop levels + 1-month forecast per position, long/short 130/30 and other paper books
    try:
        import trade_levels, paper_books
        fdf = df.drop(index=[t for t in vetoed if t in df.index])
        if "composite" not in fdf.columns:
            fdf = fdf.assign(composite=fdf["composite0"])
        plan = trade_levels.annotate(plan, px=prices_all, feats=fdf.reset_index().rename(columns={"index": "ticker"}),
                                     mcaps=trade_levels._mcaps())
        plan["paper_books"] = paper_books.build(plan, fdf, prices_all, cfg=cfg, rec_dir=ctx.rec_dir)
    except Exception as ex:   # never block the plan on the add-ons
        plan.setdefault("risk_flags", []).insert(0, {"type": "trade_levels_failed", "detail": repr(ex)[:200]})
        log(f"[recommend] trade levels / paper books failed: {ex!r}")
    (ctx.rec_dir / f"{month}.md").write_text(report.render_md(plan), encoding="utf-8")
    save_json(ctx.plan_path(month), plan)
    save_json(ctx.rec_dir / "current.json", plan)
    log(f"[recommend] wrote {ctx.plan_path(month)} ; features {fp}")
    for p in positions:
        log(f'  {p["ticker"]:5s} w={p["actual_weight"]:.1%} ${p["dollars"]:>9,.2f} {p["shares"]:>4d} sh @ {p["entry_price"]:.2f}  conv={p["conviction"]}')
    log(f"  cash ${cash:,.2f}")
    return plan


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--month", default=None)
    ap.add_argument("--asof", default=None)
    ap.add_argument("--no-llm", action="store_true")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--reuse-llm", action="store_true", help="reuse a saved agy response (engine/logs) if the candidate set is unchanged")
    add_ctx_args(ap)
    a = ap.parse_args()
    run(a.month, a.asof, a.no_llm, a.force, ctx_from(a), a.reuse_llm)
