"""Empirical stats for every relationship edge: corr_1y, corr_3m, excess-return corr vs SPY, and lead-lag (k=1..5).
Edges from raw_data/relationships.json, raw_data/graph_edges_extra.json (optional) and raw_data/graph.json (agy edges from last build).
Writes raw_data/edge_stats.json keyed "FROM->TO". Run: python collectors/edge_stats.py"""
import sys
sys.path.insert(0, __import__("os").path.dirname(__file__))
from common import *
import numpy as np
import pandas as pd

W1Y, W3M, MAXLAG = 252, 63, 5


def _r(x):
    return None if x is None or (isinstance(x, float) and np.isnan(x)) else round(float(x), 4)


def _resid(y, m):
    X = np.column_stack([np.ones(len(m)), m.values])
    beta = np.linalg.lstsq(X, y.values, rcond=None)[0]
    return pd.Series(y.values - X @ beta, index=y.index)


def _lag(lead, follow):
    """Best lag k in 1..5 for corr(lead[t-k], follow[t])."""
    best = None
    for k in range(1, MAXLAG + 1):
        d = pd.concat([lead.shift(k), follow], axis=1).dropna()
        if len(d) < 30:
            continue
        r = float(d.iloc[:, 0].corr(d.iloc[:, 1]))
        if np.isnan(r):
            continue
        if best is None or abs(r) > abs(best["r"]):
            n = len(d)
            best = {"lag": k, "r": round(r, 4), "n": n, "significant": bool(abs(r) > 2 / np.sqrt(n))}
    return best


def compute_edge(ret, a, b):
    if a not in ret.columns or b not in ret.columns:
        return {"error": "missing price data", "missing": [t for t in (a, b) if t not in ret.columns]}
    d = ret[[a, b]].dropna()
    y, m3 = d.tail(W1Y), d.tail(W3M)
    out = {"n_1y": len(y), "corr_1y": _r(y[a].corr(y[b])), "corr_3m": _r(m3[a].corr(m3[b]))}
    if "SPY" in ret.columns:
        dd = ret[[a, b, "SPY"]].dropna().tail(W1Y)
        out["excess_corr_1y"] = _r(_resid(dd[a], dd["SPY"]).corr(_resid(dd[b], dd["SPY"]))) if len(dd) > 30 else None
    else:
        out["excess_corr_1y"] = None
    s2b = _lag(y[a], y[b])   # a (seller) leads b (buyer)
    b2s = _lag(y[b], y[a])   # buyer leads seller
    out["seller_leads"] = s2b
    out["buyer_leads"] = b2s
    cands = [(k, v) for k, v in (("seller_leads", s2b), ("buyer_leads", b2s)) if v]
    if cands:
        k, v = max(cands, key=lambda kv: abs(kv[1]["r"]))
        out["best_lag"] = {"direction": k, **v}
    else:
        out["best_lag"] = None
    return out


def collect_edges():
    edges = {}
    for f, key in (("relationships.json", "relationships"), ("graph_edges_extra.json", "relationships"), ("graph.json", "edges")):
        d = load_json(RAW / f)
        if not d:
            continue
        lst = d.get(key, d.get("edges", [])) if isinstance(d, dict) else d
        for e in lst:
            edges.setdefault(f"{e['from']}->{e['to']}", (e["from"], e["to"]))
    return edges


def main():
    ret = load_returns(True)
    edges = collect_edges()
    stats = {k: compute_edge(ret, a, b) for k, (a, b) in edges.items()}
    save_json(RAW / "edge_stats.json", stats)
    ok = sum(1 for v in stats.values() if "error" not in v)
    sig = sum(1 for v in stats.values() if v.get("best_lag") and v["best_lag"]["significant"])
    log(f"edge_stats: {len(stats)} edges ({ok} computed, {sig} with significant lead-lag)")


if __name__ == "__main__":
    run_main(main)
