"""Walk-forward monthly backtest (last 12 months) using price-derived signals only.

Signals: momentum_12_1 + customer_spillover (graph edge set is today's snapshot - structural, mild look-ahead on edge existence),
greedy-7 with correlation penalty, Black-Litterman sizing WITHOUT views (variant A, spec) and WITH composite views (variant B).
At each rebalance date t only data <= t is used for features/covariance; trades at close of t, held to the next rebalance close.
Analyst/LLM/quality are snapshots and are excluded. Market caps (prior) are today's snapshot (small look-ahead; ranks stable).
No transaction costs / whole-share rounding.
"""
import argparse, sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
from util import RAW, STATUS, load_json, save_json, load_prices, load_config, log, BENCHMARKS, ENGINE
import features as F
import sizing
from recommend import greedy_select, corr_matrix


def stats(eq):
    eq = eq.dropna()
    r = eq.pct_change().dropna()
    days = (eq.index[-1] - eq.index[0]).days
    cagr = (eq.iloc[-1] / eq.iloc[0]) ** (365.0 / days) - 1
    return {"total_return_pct": round((eq.iloc[-1] / eq.iloc[0] - 1) * 100, 2), "cagr_pct": round(cagr * 100, 2),
            "ann_vol_pct": round(r.std() * np.sqrt(252) * 100, 2),
            "sharpe": round(r.mean() / r.std() * np.sqrt(252), 2) if r.std() > 0 else None,
            "max_drawdown_pct": round(float((eq / eq.cummax() - 1).min()) * 100, 2)}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--months", type=int, default=12)
    ap.add_argument("--legacy", action="store_true", help="old rules: no cluster limits, market-cap BL prior")
    a = ap.parse_args()
    cfg = load_config()
    if a.legacy:
        cfg.update({"bl_prior": "market_cap", "max_per_cluster": None, "max_cluster_weight": 1.0})
    graph = load_json(RAW / "graph.json", {})
    status = (load_json(STATUS, {}) or {}).get("tickers", {})
    uni = list(graph["universe"])
    px = load_prices(None, True)
    pu = px[uni]
    idx = px.index
    firsts = [g.index[0] for _, g in pd.Series(idx, index=idx).groupby([idx.year, idx.month])]
    reb = firsts[-(a.months + 1):]
    log(f"rebalance dates: {[str(d.date()) for d in reb]}")
    w_m, w_s = cfg["signal_weights"]["momentum_12_1"], cfg["signal_weights"]["customer_spillover"]
    mc = {t: (status.get(t) or {}).get("market_cap") for t in uni}
    curves = {"A_no_views": [], "B_composite_views": [], "equal_weight_universe": [], "SPY": [], "QQQ": [], "SOXX": []}
    month_rows, picks = [], []
    for k in range(len(reb) - 1):
        d0, d1 = reb[k], reb[k + 1]
        hist = px.loc[:d0]
        if len(hist) < 230:
            raise SystemExit(f"not enough history at {d0}: {len(hist)} rows")
        hu = hist[uni]
        mom = F.winsor_z(F.momentum_12_1(hu, uni))
        r1 = F.ret_1m(hu, uni)
        sp, _ = F.customer_spillover(graph, r1, uni)
        comp = (w_m * mom + w_s * F.winsor_z(sp)) / (w_m + w_s)
        cand = comp.sort_values(ascending=False).index[:15]
        corr = corr_matrix(hu, uni)
        clusters, _m = sizing.compute_clusters(corr, cfg.get("cluster_cut", 0.5))
        mp = cfg.get("max_per_cluster")
        sel, _ = greedy_select(comp[cand], corr, cfg["n_positions"], cfg["corr_penalty"], clusters, mp)
        if len(sel) < cfg["n_positions"]:      # widen pool like the live recommender
            wide = comp.sort_values(ascending=False).index[:cfg.get("wide_pool", 25)]
            sel, _ = greedy_select(comp[wide], corr, cfg["n_positions"], cfg["corr_penalty"], clusters, mp)
        pxs = hu[sel].iloc[-252:].ffill().dropna()
        wA, iA = sizing.black_litterman_weights(pxs, {t: mc[t] for t in sel}, None, cfg, return_info=True, clusters={t: clusters[t] for t in sel})
        prior, _ = sizing.market_prior(sizing.cov_lw(pxs), {t: mc[t] for t in sel}, cfg["bl"]["risk_aversion"], cfg.get("bl_prior", "equal"))
        views = [{"ticker": t, "q": float(prior[t] + cfg["bl"]["view_scale"] * comp[t]), "conf": 0.5} for t in sel]
        wB, iB = sizing.black_litterman_weights(pxs, {t: mc[t] for t in sel}, views, cfg, return_info=True, clusters={t: clusters[t] for t in sel})
        seg = px.loc[d0:d1]
        rel = seg / seg.iloc[0]
        row = {"rebalance": str(d0.date()), "picks": sel, "wA": {t: round(float(wA[t]), 3) for t in sel}, "methodA": iA["method"], "mean_pairwise_corr": sizing.mean_pairwise_corr(corr, sel), "n_clusters": len({clusters[t] for t in sel}), "methodB": iB["method"]}
        for name, ser in (("A_no_views", (rel[sel] * wA[sel]).sum(axis=1)), ("B_composite_views", (rel[sel] * wB[sel]).sum(axis=1)),
                          ("equal_weight_universe", rel[uni].mean(axis=1)), ("SPY", rel["SPY"]), ("QQQ", rel["QQQ"]), ("SOXX", rel["SOXX"])):
            curves[name].append(ser)
            row[name] = round(float(ser.iloc[-1] - 1) * 100, 2)
        month_rows.append(row)
        log(f'{row["rebalance"]} {sel} A={row["A_no_views"]:+.1f}% B={row["B_composite_views"]:+.1f}% EW={row["equal_weight_universe"]:+.1f}% SPY={row["SPY"]:+.1f}% ({iA["method"]})')
    out = {"method_notes": __doc__.strip().splitlines(), "months": month_rows, "stats": {}}
    for name, parts in curves.items():
        eq, level = [], 1.0
        for s in parts:
            seg = s * level
            eq.append(seg if not eq else seg.iloc[1:])
            level = float(seg.iloc[-1])
        full = pd.concat(eq)
        out["stats"][name] = stats(full)
        mr = np.array([r[name] for r in month_rows])
        out["stats"][name]["hit_rate_positive_months"] = round(float((mr > 0).mean()), 3)
        out["stats"][name]["hit_rate_vs_SPY"] = round(float((mr > np.array([r["SPY"] for r in month_rows])).mean()), 3)
    mpc = [r["mean_pairwise_corr"] for r in month_rows]
    out["mean_pairwise_corr_of_picks"] = round(float(np.mean(mpc)), 3)
    out["rules"] = "legacy (no clusters, market-cap prior)" if a.legacy else {k: cfg.get(k) for k in ("cluster_cut", "max_per_cluster", "max_cluster_weight", "bl_prior")}
    out["period"] = [str(reb[0].date()), str(reb[-1].date())]
    save_json(ENGINE / "output" / ("backtest_legacy.json" if a.legacy else "backtest.json"), out)
    log("\nstats:")
    log(f"mean pairwise corr of picks: {out['mean_pairwise_corr_of_picks']}")
    for k, v in out["stats"].items():
        log(f"  {k:24s} {dict((a_, float(b_)) for a_, b_ in v.items())}")


if __name__ == "__main__":
    main()
