"""Paper books tracked next to the main plan (SIMULATION ONLY, no orders).

DP 2026-12-08: keep the max-return single book (model_config v4) as THE plan, and track alternatives as paper books,
choosing after ~3 months of live results:
  main_with_stops : the main plan's positions with the stop-loss levels from trade_levels applied on daily closes
                    (tests DP's stop idea live; the main book itself is tracked without stops by engine/track.py)
  momentum_top12  : shadow book, plain 12-1 momentum top 12, equal weight (review fix 4: if the full engine can't beat
                    this net of costs, the LLM/analyst/notes layers are adding noise)
  sleeves_30_70   : Master Plan v2 sleeves. Aggressive 70% = main plan scaled; conservative 30% = the 6 lowest-volatility
                    names among the top-40 composite (positive momentum), equal weight. Flex +/-10pp from
                    raw_data/sleeve_flex.json {"YYYY-MM": {"conservative_pct": 35, "reason": "..."}} (Stocky's discretion,
                    must carry a reason). DD test: conservative sleeve maxDD must stay <= 60% of aggressive maxDD.
  long_short_130_30: from trade_levels.annotate (plan["long_short"]), cover-stops applied on daily closes, borrow 1%/yr.
  engine_no_ai    : shadow, top 12 by the quant composite before AI conviction (measures the AI layer live)
  ew_universe     : point-in-time equal-weight universe (benchmark)

Usage:
  python engine/paper_books.py --init [--plan current.json]   # build books for an existing plan (in place, backup kept)
  python engine/paper_books.py --track [--month YYYY-MM] [--close]   # mark books to market -> <month>.books.json
"""
import argparse, math, shutil, sys
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
from util import RAW, STATUS, load_json, save_json, load_prices, load_config, log, month_end  # noqa: E402
import trade_levels as TL  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
REC = ROOT / "monthly_recommendations"
SLEEVE_FLEX = RAW / "sleeve_flex.json"
COST = 0.001            # legacy per-side cost for books built before v6 (no "traded" field)
COST_SIDE = 0.0015      # v6 A11: 15 bps per side on traded weight
BORROW_D = 0.01 / 252


def _vol20(h, t):
    r = h[t].dropna().tail(21).pct_change().dropna()
    return float(r.std()) if len(r) >= 10 else np.nan


def build(plan, df, prices, cfg=None, rec_dir=None):
    """df: features frame indexed by ticker with composite/momentum columns, prices: closes <= asof.
    v6 (2026-12-09): engine_no_ai = pure-quant composite (fallback_weights: no forecast/ripple/LLM), gap_only, v6_blind_exit;
    every position carries `traded` = fraction of its weight that is new vs the same book last month (15 bps per side)."""
    asof = plan["asof"]
    h = prices.loc[: pd.Timestamp(asof)]
    last = h.iloc[-1]
    held = [p["ticker"] for p in plan["positions"]]
    ok = [t for t in df.index if t in h.columns and bool(df.loc[t].get("has_price", True))
          and float(df.loc[t].get("n_obs_252", 252) or 0) >= 240 and pd.notna(last.get(t)) and last[t] >= 5]
    books = {}
    # momentum-only shadow
    mcol = "momentum_12_1_raw" if "momentum_12_1_raw" in df.columns else "momentum_12_1"
    mom = df.loc[ok, mcol].dropna().sort_values(ascending=False)
    top = list(mom.index[:12])
    books["momentum_top12"] = {"desc": "shadow: 12-1 momentum top 12, equal weight",
                               "positions": [{"ticker": t, "side": 1, "weight": round(1 / 12, 4), "entry_price": round(float(last[t]), 4)} for t in top]}
    # engine without the AI layer: top 12 by composite0 (quant signals only, before the AI conviction), equal weight.
    # Main book minus this book = what the AI review (conviction + its exclusions) adds; the AI score can't be backtested
    # honestly (the model knows how past months turned out), so it is measured live.
    fw = (cfg or {}).get("fallback_weights")
    if fw:
        qc = sum(float(w_) * df.loc[ok, s_] for s_, w_ in fw.items() if s_ in df.columns and w_)
        c0 = (qc + df.loc[ok, "insider_bonus"]).dropna().sort_values(ascending=False)
    else:
        c0 = df.loc[ok, "composite0"].dropna().sort_values(ascending=False) if "composite0" in df.columns else pd.Series(dtype=float)
    books["engine_no_ai"] = {"desc": "shadow: quant composite only (no AI conviction), top 12, equal weight",
                             "positions": [{"ticker": t, "side": 1, "weight": round(1 / 12, 4), "entry_price": round(float(last[t]), 4)} for t in c0.index[:12]]}
    # sleeves 30/70 (+/-10 flex)
    flex = (load_json(SLEEVE_FLEX, {}) or {}).get(plan["month"]) or {}
    cons = float(flex.get("conservative_pct", 30))
    cons = min(40.0, max(20.0, cons)) / 100
    comp = df.loc[ok, "composite" if "composite" in df.columns else "composite0"].dropna().sort_values(ascending=False)
    pool = [t for t in comp.index[:40] if t not in held and float(df.loc[t, mcol]) > 0]
    vols = pd.Series({t: _vol20(h, t) for t in pool}).dropna().sort_values()
    csl = list(vols.index[:6])
    pos = [{"ticker": p["ticker"], "side": 1, "sleeve": "aggressive", "weight": round(float(p.get("actual_weight") or p["weight"]) * (1 - cons), 4),
            "entry_price": float(p["entry_price"])} for p in plan["positions"]]
    pos += [{"ticker": t, "side": 1, "sleeve": "conservative", "weight": round(cons / max(1, len(csl)), 4), "entry_price": round(float(last[t]), 4),
             "vol20_daily_pct": round(vols[t] * 100, 2)} for t in csl]
    books["sleeves_30_70"] = {"desc": f"Master Plan v2 sleeves: conservative {cons:.0%} (6 lowest-vol of top-40 composite) / aggressive {1-cons:.0%} (main plan)",
                              "conservative_pct": round(cons * 100), "flex_reason": flex.get("reason"),
                              "dd_test": "conservative sleeve maxDD must be <= 60% of aggressive sleeve maxDD", "positions": pos}
    # main with stops
    books["main_with_stops"] = {"desc": "main plan with stop-loss levels applied on daily closes (no take-profit)",
                                "positions": [{"ticker": p["ticker"], "side": 1, "weight": float(p.get("actual_weight") or p["weight"]),
                                               "entry_price": float(p["entry_price"]), "stop": (p.get("trade") or {}).get("stop_loss")} for p in plan["positions"]]}
    ls = plan.get("long_short") or {}
    if ls:
        books["long_short_130_30"] = {"desc": ls.get("name"),
                                      "positions": [{"ticker": x["ticker"], "side": 1, "weight": x["weight"], "entry_price": next(
                                          (float(p["entry_price"]) for p in plan["positions"] if p["ticker"] == x["ticker"]), None)} for x in ls.get("longs", [])]
                                      + [{"ticker": x["ticker"], "side": -1, "weight": abs(x["weight"]), "entry_price": round(float(last[x["ticker"]]), 4),
                                          "stop": x["trade"]["stop_loss"]} for x in ls.get("shorts", [])]}
    if "forecast_gap_raw" in df.columns and df["forecast_gap_raw"].notna().any():
        g = df.loc[[t for t in ok if t in df.index], "forecast_gap_raw"].dropna()
        g = g[g > 0].sort_values(ascending=False)[:12]
        if len(g):
            books["gap_only"] = {"desc": "v6: top 12 by positive forecast gap (pooled p - market q, x payoff), equal weight",
                                 "positions": [{"ticker": t, "side": 1, "weight": round(1 / len(g), 4), "entry_price": round(float(last[t]), 4)} for t in g.index]}
        books["v6_blind_exit"] = {"desc": "v6 A9: main plan; a holding flagged forecast_flip by the blind mid-month re-ask is sold to cash at the next close",
                                  "positions": [{"ticker": p["ticker"], "side": 1, "weight": float(p.get("actual_weight") or p["weight"]),
                                                 "entry_price": float(p["entry_price"])} for p in plan["positions"]]}
    books["ew_universe"] = {"desc": "benchmark: equal-weight universe, point in time",
                            "positions": [{"ticker": t, "side": 1, "weight": round(1 / len(ok), 6), "entry_price": round(float(last[t]), 4)} for t in ok]}
    # A11 turnover: fraction of each position's weight that is newly traded vs the same book last month
    prev = {}
    try:
        from util import prev_month
        pp = load_json(Path(rec_dir or REC) / f"{prev_month(plan['month'])}.json", {}) or {}
        prev = (pp.get("paper_books") or {}).get("books") or {}
    except Exception:
        prev = {}
    for name, b in books.items():
        pw = {(x["ticker"], x["side"]): x["weight"] for x in (prev.get(name) or {}).get("positions", [])}
        tw = 0.0
        for x in b["positions"]:
            old = pw.get((x["ticker"], x["side"]), 0.0)
            x["traded"] = round(min(1.0, abs(x["weight"] - old) / x["weight"]) if x["weight"] else 1.0, 4)
            tw += abs(x["weight"] - old)
        b["turnover"] = round(tw + sum(w for k, w in pw.items() if k not in {(x["ticker"], x["side"]) for x in b["positions"]}), 4)
    return {"asof": asof, "entry_date": asof, "books": books, "built_at": datetime.now().isoformat(timespec="seconds"), "cost_per_side": COST_SIDE}


def _book_path(month):
    return REC / f"{month}.books.json"


def track(month=None, close=False):
    cur = load_json(REC / "current.json") or {}
    month = month or cur.get("month")
    plan = load_json(REC / f"{month}.json") or cur
    pb = plan.get("paper_books")
    if not pb:
        log(f"[paper_books] {month}: plan has no paper_books; run --init")
        return None
    px = load_prices(None, include_benchmarks=True)
    entry = pd.Timestamp(pb["entry_date"])
    px = px[px.index > entry]
    if close:
        px = px[px.index <= pd.Timestamp(month_end(month))]
    out = {"month": month, "entry_date": pb["entry_date"], "as_of": str(px.index[-1].date()) if len(px) else pb["entry_date"],
           "finalized": bool(close), "books": {}}
    flips = {x["ticker"]: x["flagged_at"] for x in ((load_json(RAW / "forecasts" / f"flips_{month}.json", {}) or {}).get("flips") or [])}
    for name, b in pb["books"].items():
        if name == "v6_blind_exit" and flips:
            b = dict(b, positions=[dict(p, exit_after=flips.get(p["ticker"])) if p["ticker"] in flips else p for p in b["positions"]])
        out["books"][name] = _mark(b, px)
    sl = out["books"].get("sleeves_30_70")
    if sl:
        out["books"]["sleeves_30_70"]["sleeve_dd"] = _sleeve_dd(pb["books"]["sleeves_30_70"], px)
    main = (load_json(REC / f"{month}.tracking.json") or {})
    out["main_book_pct"] = main.get("pnl_pct")
    out["spy_pct"] = (main.get("benchmarks_pct") or {}).get("SPY")
    if close:
        out["forecast_grades"] = grade_forecasts(plan, px)
    out["updated_at"] = datetime.now().isoformat(timespec="seconds")
    save_json(_book_path(month), out)
    log(f"[paper_books] {month} as_of={out['as_of']} " + " | ".join(f"{k} {v['return_pct']:+.2f}%" for k, v in out["books"].items()))
    return out


def _mark(book, px):
    """Buy-and-hold per position from entry close; a stop exits at that day's close; shorts pay borrow. Returns % on gross 1.0."""
    tot, series, n_stopped = 0.0, None, 0
    gross = sum(p["weight"] for p in book["positions"])
    for p in book["positions"]:
        t, e = p["ticker"], p.get("entry_price")
        if t not in px.columns or not e:
            continue
        s = px[t].dropna()
        if s.empty:
            continue
        rel = s / e - 1
        ex = p.get("exit_after")
        if ex:   # v6_blind_exit: sold to cash at the first close after the flag date
            after = rel.index[rel.index > pd.Timestamp(ex)]
            if len(after):
                d = after[0]
                rel = rel.where(rel.index <= d, rel.loc[d])
                n_stopped += 1
        stop = p.get("stop")
        if stop:
            hit = (s <= stop) if p["side"] > 0 else (s >= stop)
            if hit.any():
                d = hit.idxmax()
                rel = rel.where(rel.index <= d, rel.loc[d])
                n_stopped += 1
        cost = 2 * COST_SIDE * float(p["traded"]) if "traded" in p else 2 * COST
        r = p["side"] * rel - cost - (BORROW_D * np.arange(1, len(rel) + 1) if p["side"] < 0 else 0)
        contrib = p["weight"] * r
        series = contrib if series is None else series.add(contrib, fill_value=0)
    if series is None:
        return {"return_pct": 0.0, "max_drawdown_pct": 0.0, "n_positions": 0}
    eq = 1 + series.ffill()
    dd = float((eq / eq.cummax().clip(lower=1.0) - 1).min())
    return {"return_pct": round(float(series.iloc[-1]) * 100, 2), "max_drawdown_pct": round(dd * 100, 2),
            "gross": round(gross, 3), "n_positions": len(book["positions"]), "n_stopped": n_stopped,
            "series": {str(d.date()): round(float(v) * 100, 3) for d, v in series.items()}}


def _sleeve_dd(book, px):
    res = {}
    for sl in ("conservative", "aggressive"):
        pos = [p for p in book["positions"] if p.get("sleeve") == sl]
        w = sum(p["weight"] for p in pos) or 1
        m = _mark({"positions": [dict(p, weight=p["weight"] / w) for p in pos]}, px)
        res[sl] = {"return_pct": m["return_pct"], "max_drawdown_pct": m["max_drawdown_pct"]}
    a, c = res["aggressive"]["max_drawdown_pct"], res["conservative"]["max_drawdown_pct"]
    res["dd_ratio"] = None if a >= 0 else round(c / a, 2)
    res["dd_test_pass"] = None if a >= 0 else bool(c / a <= 0.6)
    return res


def grade_forecasts(plan, px):
    """Month-end grading of positions' forecast_1m: 80%-interval coverage, pinball loss (q10/q90), Brier on P(beat SPY)."""
    rows = []
    spy = None
    if "SPY" in px.columns and len(px):
        b0 = (plan.get("benchmarks") or {}).get("SPY")
        spy = float(px["SPY"].dropna().iloc[-1] / b0 - 1) if b0 else None
    for p in plan["positions"]:
        f, t = p.get("forecast_1m"), p["ticker"]
        if not f or t not in px.columns or px[t].dropna().empty:
            continue
        r = float(px[t].dropna().iloc[-1] / p["entry_price"] - 1) * 100
        lo, hi = f["p10_pct"], f["p90_pct"]
        pin = lambda q, y, tau: max(tau * (y - q), (tau - 1) * (y - q))
        row = {"ticker": t, "realized_pct": round(r, 2), "exp_pct": f["exp_return_pct"], "in_80pct_interval": bool(lo <= r <= hi),
               "pinball": round(pin(lo, r, 0.1) + pin(hi, r, 0.9), 3), "abs_err_pp": round(abs(r - f["exp_return_pct"]), 2)}
        if spy is not None and "p_beat_spy" in f:
            beat = float(r / 100 > spy)
            row["beat_spy"] = bool(beat)
            row["brier"] = round((f["p_beat_spy"] - beat) ** 2, 4)
        rows.append(row)
    if not rows:
        return {}
    br = [r["brier"] for r in rows if "brier" in r]
    return {"positions": rows, "coverage_80": round(np.mean([r["in_80pct_interval"] for r in rows]), 3),
            "mean_pinball": round(float(np.mean([r["pinball"] for r in rows])), 3),
            "brier": round(float(np.mean(br)), 4) if br else None, "brier_coinflip": 0.25}


def init(plan_path):
    plan = load_json(plan_path)
    shutil.copy2(plan_path, REC / "_superseded" / f"pre_books_{datetime.now():%Y%m%d_%H%M}_{Path(plan_path).name}")
    import features as F
    from recommend import composite_scores
    cfg = load_config()
    asof = plan["asof"]
    prices = load_prices(asof, include_benchmarks=True)
    df = F.compute_features(asof=asof, prices=prices, graph=load_json(RAW / "graph.json", {}),
                            status=(load_json(STATUS, {}) or {}).get("tickers", {}), cluster_cut=cfg.get("cluster_cut", 0.5))
    comp0, vetoed = composite_scores(df, cfg, asof)
    df["composite0"] = comp0
    conv = {p["ticker"]: p.get("conviction") for p in plan["positions"]}
    df["composite"] = comp0
    df = df.drop(index=[t for t in vetoed if t in df.index])
    plan = TL.annotate(plan, px=prices, feats=df.reset_index().rename(columns={"index": "ticker"}), mcaps=TL._mcaps())
    plan["paper_books"] = build(plan, df, prices)
    plan["paper_books"]["note"] = ("Built after the fact on 2026-12-08 for the December plan (features recomputed as of the plan's "
                                   "as-of date; status/analyst data are 2026-12-08 snapshots).") if datetime.now().strftime("%Y-%m-%d") > asof else None
    save_json(plan_path, plan)
    if Path(plan_path).name == "current.json":
        save_json(REC / f"{plan['month']}.json", plan)
    log(f"[paper_books] init {plan['month']}: books {list(plan['paper_books']['books'])}; shorts "
        f"{[x['ticker'] for x in plan['long_short']['shorts']]}")
    return plan


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--init", action="store_true")
    ap.add_argument("--plan", default=str(REC / "current.json"))
    ap.add_argument("--track", action="store_true")
    ap.add_argument("--month", default=None)
    ap.add_argument("--close", action="store_true")
    a = ap.parse_args()
    if a.init:
        init(Path(a.plan))
    if a.track:
        track(a.month, a.close)


if __name__ == "__main__":
    main()
