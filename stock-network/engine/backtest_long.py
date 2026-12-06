"""Long walk-forward study (~5y monthly rebalances), price-only signals, many signal x sizing variants.

NO live engine file is modified. Imports engine feature/cluster/sizing/greedy functions.
Honest caveats (also written into the output json/md):
 * Survivorship/selection bias: the universe is today's large/winning companies, chosen with hindsight. This inflates ALL
   long-only variants, and especially the equal-weight-universe baseline.
 * Graph edges (customer spillover) are today's snapshot (edge existence is look-ahead); only returns are point-in-time.
 * No analyst / LLM / quality signals historically (snapshots only) -> only price signals are tested.
 * Prices are adjusted closes; features/covariance at date t use data <= t only. Trade at close of t, hold to next rebalance close.
 * Costs: 10 bps per unit of one-way traded notional (sum |w_new - w_drifted|), charged on the first day of each holding period.
 * Ticker without >= 273 trading days of history at a date is ineligible then.
"""
import argparse, sys, itertools
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
from util import RAW, load_json, save_json, load_config, log, BENCHMARKS, ENGINE
import features as F
import sizing
from recommend import greedy_select, corr_matrix

CACHE = ENGINE / "output" / "bt_prices_6y.parquet"
CACHE_CSV = ENGINE / "output" / "bt_prices_6y.csv"
MIN_HIST = 273          # 252 + 21 rows
COST = 0.001            # 10 bps per unit turnover
SIGNALS = ["mom", "spill", "mom+spill", "mom+lowvol"]
SIZINGS = ["bl_maxsharpe", "equal", "invvol", "minvol"]


def get_prices(uni, refresh=False):
    if not refresh:
        if CACHE.exists():
            try:
                return pd.read_parquet(CACHE)
            except Exception:
                pass
        if CACHE_CSV.exists():
            return pd.read_csv(CACHE_CSV, index_col=0, parse_dates=True)
    import yfinance as yf
    tick = list(uni) + BENCHMARKS
    d = yf.download(tick, period="6y", auto_adjust=True, progress=False, group_by="column", threads=True)
    px = d["Close"].copy()
    px.index = pd.to_datetime(px.index).tz_localize(None)
    px = px.sort_index().dropna(how="all")
    CACHE.parent.mkdir(parents=True, exist_ok=True)
    try:
        px.to_parquet(CACHE)
    except Exception:
        px.to_csv(CACHE_CSV)
    return px


def vol60(h):
    return h.pct_change(fill_method=None).iloc[-60:].std() * np.sqrt(252)


def composite(sig, mom, sp, lv, cfg):
    sw = cfg["signal_weights"]
    wm, ws = sw["momentum_12_1"], sw["customer_spillover"]
    if sig == "mom":
        return mom
    if sig == "spill":
        return sp
    if sig == "mom+spill":
        return (wm * mom + ws * sp) / (wm + ws)
    if sig == "mom+lowvol":
        return 0.6 * mom + 0.4 * lv
    raise ValueError(sig)


def size(method, sel, hist, cfg, clusters):
    n = len(sel)
    eq = pd.Series(1.0 / n, index=sel)
    wmin, wmax = cfg.get("min_weight", 0.05), cfg.get("max_weight", 0.25)
    pxs = hist[sel].iloc[-252:].ffill().dropna()
    if method == "equal":
        return eq, "equal"
    if method == "invvol":
        v = pxs.pct_change().std()
        w = (1 / v) / (1 / v).sum()
        for _ in range(20):                      # clip to bounds and renormalize
            w = w.clip(wmin, wmax); w = w / w.sum()
        return w, "invvol"
    if method == "minvol":
        try:
            from pypfopt import EfficientFrontier
            ef = EfficientFrontier(None, sizing.cov_lw(pxs), weight_bounds=(wmin, wmax))
            ef.min_volatility()
            w = pd.Series(ef.clean_weights(cutoff=0.0, rounding=None)).reindex(sel).fillna(0)
            return w / w.sum(), "minvol"
        except Exception:
            return eq, "equal_fallback"
    if method == "bl_maxsharpe":
        w, info = sizing.black_litterman_weights(pxs, {}, None, cfg, return_info=True, clusters={t: clusters[t] for t in sel})
        return w, info["method"]
    raise ValueError(method)


def perf(r):
    r = r.dropna()
    if len(r) < 5:
        return {}
    eq = (1 + r).cumprod()
    yrs = (r.index[-1] - r.index[0]).days / 365.25
    cagr = eq.iloc[-1] ** (1 / yrs) - 1
    sd = r.std()
    return {"cagr_pct": round(cagr * 100, 2), "ann_vol_pct": round(sd * np.sqrt(252) * 100, 2),
            "sharpe": round(r.mean() / sd * np.sqrt(252), 2) if sd > 0 else None,
            "max_dd_pct": round(float((eq / eq.cummax() - 1).min()) * 100, 2),
            "total_return_pct": round((eq.iloc[-1] - 1) * 100, 2)}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--refresh", action="store_true")
    ap.add_argument("--is-frac", type=float, default=0.6)
    a = ap.parse_args()
    cfg = load_config()
    uni = list(load_json(RAW / "universe.json")["tickers"])
    graph = load_json(RAW / "graph.json", {})
    px = get_prices(uni, a.refresh)
    log(f"prices {px.shape} {px.index[0].date()}..{px.index[-1].date()}; missing cols: {[t for t in uni if t not in px.columns]}")
    uni = [t for t in uni if t in px.columns]
    idx = px.index
    firsts = [g.index[0] for _, g in pd.Series(idx, index=idx).groupby([idx.year, idx.month])]
    reb = [d for d in firsts if (idx <= d).sum() >= MIN_HIST]
    reb.append(idx[-1])                        # final mark
    log(f"{len(reb)-1} rebalances {reb[0].date()} .. {reb[-2].date()}, ends {reb[-1].date()}")

    variants = [f"{s}|{z}" for s in SIGNALS for z in SIZINGS]
    names = variants + ["EW_universe", "SPY", "QQQ", "SOXX"]
    daily = {n: [] for n in names}
    mret = {n: [] for n in names}
    turn = {n: [] for n in names}
    prev_w = {n: None for n in names}
    meta = []
    for k in range(len(reb) - 1):
        d0, d1 = reb[k], reb[k + 1]
        hist = px.loc[:d0]
        elig = [t for t in uni if hist[t].notna().sum() >= MIN_HIST and pd.notna(hist[t].iloc[-1])]
        hu = hist[elig]
        mom = F.winsor_z(F.momentum_12_1(hu, elig))
        r1 = F.ret_1m(hu, elig)
        spr, _ = F.customer_spillover(graph, r1, elig)
        sp = F.winsor_z(spr)
        lv = F.winsor_z(-vol60(hu))
        corr = corr_matrix(hu, elig)
        clusters, _m = sizing.compute_clusters(corr, cfg.get("cluster_cut", 0.5))
        mp = cfg.get("max_per_cluster")
        seg = px.loc[d0:d1].ffill()
        rel = seg / seg.iloc[0]
        wts = {}
        sel_cache = {}
        for s in SIGNALS:
            comp = composite(s, mom, sp, lv, cfg)
            cand = comp.sort_values(ascending=False).index[:15]
            sel, _ = greedy_select(comp[cand], corr, cfg["n_positions"], cfg["corr_penalty"], clusters, mp)
            if len(sel) < cfg["n_positions"]:
                wide = comp.sort_values(ascending=False).index[:cfg.get("wide_pool", 25)]
                sel, _ = greedy_select(comp[wide], corr, cfg["n_positions"], cfg["corr_penalty"], clusters, mp)
            sel_cache[s] = sel
            for z in SIZINGS:
                w, _meth = size(z, sel, hu, cfg, clusters)
                wts[f"{s}|{z}"] = w
        wts["EW_universe"] = pd.Series(1.0 / len(elig), index=elig)
        for b in BENCHMARKS:
            wts[b] = pd.Series({b: 1.0})
        for n in names:
            w = wts[n].astype(float)
            pw = prev_w[n]
            if pw is None:
                tn = float(w.abs().sum())              # initial build
                tn_stat = None
            else:
                tn = float(w.sub(pw, fill_value=0).abs().sum())
                tn_stat = tn
            cost = COST * tn if n not in BENCHMARKS else (COST if pw is None else 0.0)
            path = rel[w.index].mul(w, axis=1).sum(axis=1)
            path.iloc[1:] = path.iloc[1:] * (1 - cost)      # cost charged on first day after rebalance
            r = path.pct_change().iloc[1:]
            r.iloc[0] = path.iloc[1] - 1.0
            daily[n].append(r)
            mret[n].append(float(path.iloc[-1] - 1))
            if tn_stat is not None and n not in BENCHMARKS:
                turn[n].append(tn_stat)
            end = (rel[w.index].iloc[-1] * w)
            prev_w[n] = end / end.sum()
        meta.append({"rebalance": str(d0.date()), "n_eligible": len(elig),
                     "picks": {s: sel_cache[s] for s in SIGNALS}})
        log(f"{d0.date()} elig={len(elig)} mom+spill={sel_cache['mom+spill']}")

    dret = {n: pd.concat(daily[n]) for n in names}
    mdates = [d for d in reb[:-1]]
    mdf = pd.DataFrame(mret, index=mdates)
    k_is = int(round(len(mdf) * a.is_frac))
    is_m, oos_m = mdf.iloc[:k_is], mdf.iloc[k_is:]
    is_end = reb[k_is]                          # first rebalance of OOS = end of IS window
    log(f"IS months {len(is_m)} ({is_m.index[0].date()}..{is_m.index[-1].date()}), OOS {len(oos_m)} ({oos_m.index[0].date()}..{oos_m.index[-1].date()})")

    def window_stats(m_sub, lo, hi):
        out = {}
        for n in names:
            r = dret[n].loc[lo:hi]
            st = perf(r)
            st["hit_vs_SPY"] = round(float((m_sub[n] > m_sub["SPY"]).mean()), 3)
            st["hit_vs_EW"] = round(float((m_sub[n] > m_sub["EW_universe"]).mean()), 3)
            st["avg_turnover"] = round(float(np.mean(turn[n])), 3) if turn[n] and n not in BENCHMARKS else None
            if n in variants:
                # turnover restricted to the window
                pass
            out[n] = st
        return out

    def window_turn(n, lo_i, hi_i):
        t = turn[n]   # t[j] is turnover at rebalance j+1
        sub = t[max(lo_i - 1, 0):hi_i - 1] if lo_i > 0 else t[:hi_i - 1]
        return round(float(np.mean(sub)), 3) if sub else None

    full = window_stats(mdf, reb[0], reb[-1])
    ins = window_stats(is_m, reb[0], reb[k_is])
    oos = window_stats(oos_m, reb[k_is], reb[-1])
    for n in variants:
        ins[n]["avg_turnover"] = window_turn(n, 0, k_is)
        oos[n]["avg_turnover"] = window_turn(n, k_is, len(mdf))
    winner = max(variants, key=lambda n: (ins[n].get("sharpe") or -9))
    ew_o, spy_o = oos["EW_universe"], oos["SPY"]
    w_o = oos[winner]
    verdict = {"in_sample_winner": winner,
               "oos_sharpe": w_o["sharpe"], "oos_cagr_pct": w_o["cagr_pct"],
               "beats_EW_universe_oos_sharpe": bool(w_o["sharpe"] > ew_o["sharpe"]),
               "beats_EW_universe_oos_cagr": bool(w_o["cagr_pct"] > ew_o["cagr_pct"]),
               "beats_SPY_oos_sharpe": bool(w_o["sharpe"] > spy_o["sharpe"]),
               "beats_SPY_oos_cagr": bool(w_o["cagr_pct"] > spy_o["cagr_pct"])}
    # marginal (sizing / signal averaged) OOS Sharpe to avoid picking a lucky cell
    marg = {"by_sizing": {z: round(float(np.mean([oos[f"{s}|{z}"]["sharpe"] for s in SIGNALS])), 3) for z in SIZINGS},
            "by_signal": {s: round(float(np.mean([oos[f"{s}|{z}"]["sharpe"] for z in SIZINGS])), 3) for s in SIGNALS}}
    out = {"notes": __doc__.strip().splitlines(),
           "windows": {"full": [str(reb[0].date()), str(reb[-1].date())],
                       "in_sample": [str(reb[0].date()), str(reb[k_is].date())],
                       "out_of_sample": [str(reb[k_is].date()), str(reb[-1].date())],
                       "n_months": len(mdf), "n_in_sample": len(is_m), "n_oos": len(oos_m)},
           "in_sample": ins, "out_of_sample": oos, "full": full, "walk_forward": verdict, "oos_marginals": marg,
           "monthly_returns": {n: [round(x, 5) for x in mdf[n]] for n in names}, "monthly_dates": [str(d.date()) for d in mdf.index],
           "picks": meta,
           "lowvol_definition": "0.6*z(12-1 momentum) + 0.4*z(-60d realized vol)",
           "config_used": {k: cfg.get(k) for k in ("n_positions", "min_weight", "max_weight", "max_per_cluster", "max_cluster_weight", "corr_penalty", "cluster_cut", "signal_weights", "bl_prior")}}
    save_json(ENGINE / "output" / "backtest_long.json", out)

    def table(st, title, rows):
        L = [f"### {title}", "", "| variant | CAGR % | vol % | Sharpe | maxDD % | hit vs SPY | hit vs EW | turnover |", "|---|---|---|---|---|---|---|---|"]
        for n in rows:
            s = st[n]
            L.append(f"| {n} | {s['cagr_pct']} | {s['ann_vol_pct']} | {s['sharpe']} | {s['max_dd_pct']} | {s['hit_vs_SPY']} | {s['hit_vs_EW']} | {s['avg_turnover'] if s['avg_turnover'] is not None else '-'} |")
        return L + [""]
    base = ["EW_universe", "SPY", "QQQ", "SOXX"]
    md = ["# Long walk-forward backtest", "",
          f"Full {out['windows']['full']}, in-sample {out['windows']['in_sample']} ({len(is_m)} mo), OOS {out['windows']['out_of_sample']} ({len(oos_m)} mo). Cost 10 bps/unit turnover.", "",
          f"**In-sample winner (Sharpe): `{winner}`** -> OOS Sharpe {w_o['sharpe']} / CAGR {w_o['cagr_pct']}% vs EW-universe {ew_o['sharpe']} / {ew_o['cagr_pct']}% and SPY {spy_o['sharpe']} / {spy_o['cagr_pct']}%. "
          f"Beats EW (Sharpe/CAGR): {verdict['beats_EW_universe_oos_sharpe']}/{verdict['beats_EW_universe_oos_cagr']}; beats SPY: {verdict['beats_SPY_oos_sharpe']}/{verdict['beats_SPY_oos_cagr']}.", ""]
    md += table(oos, "Out-of-sample (all variants)", variants + base)
    md += table(ins, "In-sample", variants + base)
    md += table(full, "Full period", variants + base)
    md += ["OOS mean Sharpe by sizing: " + str(marg["by_sizing"]), "", "OOS mean Sharpe by signal: " + str(marg["by_signal"]), "",
           "## Caveats", "- Survivorship/selection bias: universe = today's large companies; inflates every long-only variant and especially the equal-weight-universe baseline.",
           "- Graph edges are today's snapshot (look-ahead on edge existence).",
           "- No analyst/LLM/quality signals historically; price-only signals tested. Low-vol tilt = 0.6*mom z + 0.4*(-60d vol z).", "- ~5y, one regime; OOS ~2 years: wide error bars."]
    (ENGINE / "output" / "backtest_long.md").write_text("\n".join(md), encoding="utf-8")
    log("\n".join(md))


if __name__ == "__main__":
    main()
