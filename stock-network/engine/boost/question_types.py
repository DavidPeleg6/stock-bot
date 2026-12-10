"""Boost item 5: models propose new forecast question types; code tests them before any is used. Claude, 2026-12-09.

1. PROPOSE: one claude-sonnet call (no tools) sees the current classes, our data and the test results so far, and proposes
   new yes/no monthly question types in a small, code-checkable form (the DSL below). Anything outside the DSL is dropped,
   so every proposal can be resolved automatically from our own data.
2. TEST (pure code, point in time): for every past month with price data, the question is declared for a sample of names
   with features as of the window start, and resolved after it. Leave-one-month-out, a small gradient-boosted classifier on
   PIT features predicts the outcome; it is compared with the trailing base rate (earlier months only). A type is
   "promising" when the gain is positive with a 90% bootstrap interval above zero, the base rate sits between 10% and 90%,
   and it resolves for >= 80% of names. Promising means "there is learnable structure for forecasters to find", nothing more.
3. REGISTRY: raw_data/forecasts/question_types.json keeps every proposal with its test result. Nothing here adds a class to
   the live ledger: that is a v6 engine change Claude makes deliberately, citing this file.

DSL (one dict per type): {"name": snake_case, "text": "Will {T} ...?", "metric": one of METRICS, "op": ">"|"<",
  "threshold": number, "units": "abs"|"sigma"}
Run:  python engine/boost/question_types.py [--no-propose] [--names 150]
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pit_common as PC  # noqa: E402
from pit_common import MI  # noqa: E402
import llm_client as LC  # noqa: E402
from util import RAW, load_json, save_json, month_end, prev_month  # noqa: E402

REG = RAW / "forecasts" / "question_types.json"
METRICS = {
    "ret": "stock return over the window",
    "rel_spy": "stock return minus SPY return",
    "rel_links": "stock return minus the mean return of its graph-linked companies",
    "max_dd": "worst peak-to-trough drawdown inside the window (negative number)",
    "vol_ratio": "realized volatility in the window / trailing 63-day volatility",
    "pct_rank": "percentile rank (0-1) of the stock's window return within the sampled universe",
    "pt_change": "change of the analyst consensus price target over the window",
}
FEATS = ["ret_1m", "ret_3m", "ret_6m", "ret_12m", "rel_1m", "rel_3m", "vol_1m", "vol_3m", "dist_52w_high", "max_dd_3m",
         "n_links", "nb_ret_1m", "pt_change_30d"]
EXISTING = ["ret_up", "beat_spy", "tail_up", "tail_dn", "eps_beat", "pt_rev_up", "event_llm"]


def months_available(px):
    out, m = [], f"{(px.index.min() + pd.DateOffset(months=13)):%Y-%m}"
    while pd.Timestamp(str(month_end(m))) <= px.index.max():
        out.append(m)
        y, mm = map(int, m.split("-"))
        m = f"{y + (mm == 12):04d}-{mm % 12 + 1:02d}"
    return out


def panel(n_names, px, nb):
    """One row per (month, ticker): PIT features + realized window metrics."""
    cache = RAW / "forecasts" / f"qt_panel_{n_names}.parquet"
    if cache.exists() and datetime.fromtimestamp(cache.stat().st_mtime).date() == datetime.now().date():
        return pd.read_parquet(cache)
    rows = []
    rng = np.random.default_rng(7)
    for m in months_available(px):
        start, end = str(month_end(prev_month(m))), str(month_end(m))
        cols = [t for t in px.columns if t != "SPY" and px[t].loc[:start].dropna().shape[0] >= 260]
        names = list(rng.choice(cols, min(n_names, len(cols)), replace=False))
        w = px.loc[pd.Timestamp(start): pd.Timestamp(end)]
        rets = {}
        for t in names:
            pf = PC.price_features(t, start, px)
            s = w[t].dropna()
            if pf is None or len(s) < 10:
                continue
            a, b = PC.last_close_on(px[t], start), PC.last_close_on(px[t], end)
            r = b / a - 1
            rets[t] = r
            nbr = [PC.realized_return(o, m, px) for o, _ in nb.get(t, []) if o in px.columns]
            nbr = [x for x in nbr if x is not None]
            hist = px[t].loc[:start].dropna().pct_change().iloc[-63:]
            wr = s.pct_change().dropna()
            pt0, pt1 = MI.consensus_pt(t, start), MI.consensus_pt(t, end)
            rows.append({"month": m, "ticker": t, **{k: pf.get(k) for k in FEATS if k in pf},
                         "n_links": len(nb.get(t, [])), "nb_ret_1m": PC.neighbour_features(t, start, nb, px)["nb_ret_1m"],
                         "pt_change_30d": PC.analyst_pit(t, start)["pt_change_30d"],
                         "sigma": float(hist.std() * np.sqrt(max(1, len(wr)))) if len(hist) > 20 else None,
                         "y_ret": r, "y_rel_spy": r - (PC.last_close_on(px["SPY"], end) / PC.last_close_on(px["SPY"], start) - 1),
                         "y_rel_links": (r - float(np.mean(nbr))) if nbr else None,
                         "y_max_dd": float((s / s.cummax() - 1).min()),
                         "y_vol_ratio": float(wr.std() / hist.std()) if len(hist) > 20 and hist.std() > 0 else None,
                         "y_pt_change": (pt1 / pt0 - 1) if pt0 and pt1 else None})
        if rets:
            rk = pd.Series(rets).rank(pct=True)
            for r in rows:
                if r["month"] == m:
                    r["y_pct_rank"] = float(rk.get(r["ticker"], np.nan))
        print(f"[qt] panel {m}: {len(rets)} names", flush=True)
    df = pd.DataFrame(rows)
    df.to_parquet(cache)
    return df


def outcome(df, qt):
    y = df[f"y_{qt['metric']}"].astype(float)
    th = float(qt["threshold"])
    if qt.get("units") == "sigma":
        th = df["sigma"].astype(float) * th
    out = (y > th) if qt["op"] == ">" else (y < th)
    return out.where(y.notna()).astype(float)


def test(df, qt):
    from sklearn.ensemble import HistGradientBoostingClassifier
    y = outcome(df, qt)
    d = df.assign(y=y).dropna(subset=["y"])
    coverage = len(d) / max(1, len(df))
    months = sorted(d["month"].unique())
    recs = []
    for i, m in enumerate(months):
        if i < 6:
            continue
        tr, te = d[d["month"].isin(months[:i])], d[d["month"] == m]   # strictly earlier months: no lookahead
        if tr["y"].nunique() < 2:
            continue
        clf = HistGradientBoostingClassifier(max_depth=3, max_iter=150, learning_rate=0.05, l2_regularization=1.0)
        clf.fit(tr[FEATS].astype(float), tr["y"])
        p = np.clip(clf.predict_proba(te[FEATS].astype(float))[:, 1], 0.02, 0.98)
        base = float(np.clip(tr["y"].mean(), 0.02, 0.98))
        recs.append(pd.DataFrame({"y": te["y"].values, "p": p, "b": base, "month": m}))
    if not recs:
        return {"status": "untestable", "coverage": round(coverage, 3)}
    r = pd.concat(recs)
    diff = ((r.b - r.y) ** 2 - (r.p - r.y) ** 2).to_numpy()
    rng = np.random.default_rng(0)
    bs = [rng.choice(diff, len(diff)).mean() for _ in range(1000)]
    br = float(d["y"].mean())
    res = {"n": int(len(r)), "months_tested": int(r["month"].nunique()), "coverage": round(coverage, 3), "base_rate": round(br, 3),
           "brier_model": round(float(((r.p - r.y) ** 2).mean()), 4), "brier_base": round(float(((r.b - r.y) ** 2).mean()), 4),
           "gain_ci90": [round(float(np.percentile(bs, 5)), 5), round(float(np.percentile(bs, 95)), 5)]}
    res["skill"] = round(1 - res["brier_model"] / res["brier_base"], 4) if res["brier_base"] else None
    res["status"] = "promising" if (res["gain_ci90"][0] > 0 and 0.1 <= br <= 0.9 and coverage >= 0.8) else "weak"
    return res


def valid(qt):
    try:
        return (re.fullmatch(r"[a-z][a-z0-9_]{2,40}", qt["name"]) and qt["metric"] in METRICS and qt["op"] in (">", "<")
                and np.isfinite(float(qt["threshold"])) and qt.get("units", "abs") in ("abs", "sigma") and "{T}" in qt["text"]
                and qt["name"] not in EXISTING)
    except Exception:
        return False


def propose(reg, k=8):
    slot = dict(LC.load_slots(ids=["claude-sonnet"], enabled_only=False)[0], no_tools=True)
    tried = [{"name": n, **{x: v.get(x) for x in ("metric", "op", "threshold", "units")},
              "result": {x: (v.get("test") or {}).get(x) for x in ("status", "skill", "base_rate")}} for n, v in reg["types"].items()]
    prompt = f"""You design resolvable monthly yes/no forecast questions for a SIMULATED supply-chain stock research system.
Existing classes: {EXISTING}. Questions must resolve from our own data with this DSL only:
metrics: {json.dumps(METRICS)}; op ">" or "<"; threshold a number; units "abs" (raw) or "sigma" (multiples of the stock's
trailing 1-window volatility). Good questions have a base rate between 15% and 85% and are where supply-chain knowledge,
news and guidance should give a forecaster an edge over the base rate. Avoid near-duplicates of existing classes and of these
already-tested types: {json.dumps(tried)[:4000]}
Return ONLY JSON: {{"types":[{{"name":"snake_case","text":"Will {{T}} ... ?","metric":"...","op":">","threshold":0.0,"units":"abs","why":"one line"}}]}}
Propose {k}."""
    obj, info = LC.ask_json(prompt, slot, tag="qtypes_propose", require_keys=["types"], timeout=600)
    return [t for t in (obj or {}).get("types", []) if isinstance(t, dict) and valid(t)]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-propose", action="store_true")
    ap.add_argument("--names", type=int, default=150)
    a = ap.parse_args()
    reg = load_json(REG) or {"note": "Proposed question types and their point-in-time tests (engine/boost/question_types.py). "
                                     "Not used by the live ledger until Claude adds a class on purpose.", "types": {}}
    new = [] if a.no_propose else propose(reg)
    for t in new:
        reg["types"].setdefault(t["name"], {**t, "proposed_at": datetime.now().isoformat(timespec="seconds")})
    px = MI.prices()
    nb, _ = PC.graph_neighbours()
    df = panel(a.names, px, nb)
    for name, t in reg["types"].items():
        if not t.get("test") or not a.no_propose:
            t["test"] = test(df, t)
            t["tested_at"] = datetime.now().isoformat(timespec="seconds")
            print(f"[qt] {name}: {t['test']}", flush=True)
    reg["updated_at"] = datetime.now().isoformat(timespec="seconds")
    save_json(REG, reg)
    good = [n for n, t in reg["types"].items() if (t.get("test") or {}).get("status") == "promising"]
    print(f"[qt] {len(new)} new proposals; {len(reg['types'])} in registry; promising: {good}")


if __name__ == "__main__":
    main()
