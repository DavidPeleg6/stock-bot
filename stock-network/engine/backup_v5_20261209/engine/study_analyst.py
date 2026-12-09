"""Study: does the analyst signal predict 1-month returns? (review fix: analyst_upside carries 22% weight, never tested)

Point-in-time reconstruction from yfinance `upgrades_downgrades` (firm, date, currentPriceTarget):
  consensus target at t = median over firms of each firm's latest target dated in (t-120d, t]  (needs >= 3 firms)
  analyst_upside(t)     = consensus / close(t) - 1
  target_revision(t)    = consensus(t) / consensus(t-30d) - 1     (analyst revision momentum)
Compared with 12-1 momentum. Monthly rebalances 2022-01..2026-11, forward 21-trading-day returns.
Metrics: mean monthly Spearman IC (+ t-stat), top-12 equal-weight book CAGR/Sharpe, and composites using the engine's
z-scored weighting (z clipped at +/-3, like features.py).
Caveats: the vendor history may miss firms/targets (coverage grows over time); survivorship as in the other studies.

Usage: python engine/study_analyst.py --prices <closes parquet> [--refresh]
"""
import argparse, json, sys, time
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
from util import RAW, ENGINE, load_json, save_json  # noqa: E402

CACHE = RAW / "analyst_history.parquet"
OUT = ENGINE / "output" / "analyst_study.json"


def fetch(tickers, refresh=False):
    if CACHE.exists() and not refresh:
        return pd.read_parquet(CACHE)
    import yfinance as yf
    rows = []
    for i, t in enumerate(tickers):
        try:
            u = yf.Ticker(t).upgrades_downgrades
            if u is not None and len(u):
                u = u.reset_index()[["GradeDate", "Firm", "currentPriceTarget", "ToGrade", "Action"]]
                u["ticker"] = t
                rows.append(u)
        except Exception as e:
            print(f"  {t}: {e}")
        if i % 25 == 0:
            print(f"  {i}/{len(tickers)}", flush=True)
        time.sleep(0.2)
    df = pd.concat(rows, ignore_index=True)
    df["GradeDate"] = pd.to_datetime(df["GradeDate"]).dt.tz_localize(None)
    df.to_parquet(CACHE)
    return df


def consensus(h, t, d, window=120, min_firms=3):
    x = h.get(t)
    if x is None:
        return np.nan
    x = x[(x["GradeDate"] <= d) & (x["GradeDate"] > d - pd.Timedelta(days=window)) & (x["currentPriceTarget"] > 0)]
    if x.empty:
        return np.nan
    last = x.sort_values("GradeDate").groupby("Firm").tail(1)
    return float(last["currentPriceTarget"].median()) if len(last) >= min_firms else np.nan


def z(s):
    s = s.astype(float)
    return ((s - s.mean()) / s.std()).clip(-3, 3).fillna(0) if s.std() > 0 else s * 0


def perf(r):
    r = pd.Series(r)
    eq = (1 + r).cumprod()
    yrs = len(r) / 12
    return {"cagr": round(float(eq.iloc[-1] ** (1 / yrs) - 1) * 100, 1), "sharpe": round(float(r.mean() / r.std() * np.sqrt(12)), 2),
            "max_dd": round(float((eq / eq.cummax() - 1).min()) * 100, 1), "n": len(r)}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--prices", required=True)
    ap.add_argument("--refresh", action="store_true")
    a = ap.parse_args()
    px = pd.read_parquet(a.prices).sort_index()
    uni = [c for c in px.columns if c not in ("SPY", "QQQ", "SOXX")]
    hist = fetch(uni, a.refresh)
    H = {t: g for t, g in hist.groupby("ticker")}
    s = pd.Series(px.index, index=px.index)
    me = [d for d in s.groupby([px.index.year, px.index.month]).last() if px.index.get_loc(d) >= 273]
    ic = {k: [] for k in ("momentum", "analyst_upside", "target_revision")}
    books = {k: [] for k in ("momentum", "analyst_upside", "target_revision", "mom.33_up.22", "mom.33_up.22_rev.22", "mom.5_rev.5")}
    cover = []
    for t0, t1 in zip(me[:-1], me[1:]):
        i = px.index.get_loc(t0)
        h = px.iloc[: i + 1][uni]
        ok = (h.iloc[-273:].notna().sum() >= 260) & (h.iloc[-1] >= 5)
        names = list(ok[ok].index)
        last = h.iloc[-1][names]
        mom = (h.iloc[-22] / h.iloc[-253] - 1)[names]
        c0 = pd.Series({t: consensus(H, t, t0) for t in names})
        c1 = pd.Series({t: consensus(H, t, t0 - pd.Timedelta(days=30)) for t in names})
        up = c0 / last - 1
        rev = c0 / c1 - 1
        fwd = px.loc[t1, names] / px.loc[t0, names] - 1
        cover.append(float(up.notna().mean()))
        df = pd.DataFrame({"momentum": mom, "analyst_upside": up, "target_revision": rev, "fwd": fwd}).dropna(subset=["momentum", "fwd"])
        for k in ic:
            d = df[[k, "fwd"]].dropna()
            if len(d) >= 30:
                ic[k].append(float(d[k].rank().corr(d["fwd"].rank())))
        zz = {k: z(df[k]) for k in ("momentum", "analyst_upside", "target_revision")}
        comps = {"momentum": zz["momentum"], "analyst_upside": zz["analyst_upside"], "target_revision": zz["target_revision"],
                 "mom.33_up.22": 0.33 * zz["momentum"] + 0.22 * zz["analyst_upside"],
                 "mom.33_up.22_rev.22": 0.33 * zz["momentum"] + 0.22 * zz["analyst_upside"] + 0.22 * zz["target_revision"],
                 "mom.5_rev.5": 0.5 * zz["momentum"] + 0.5 * zz["target_revision"]}
        for k, sc in comps.items():
            top = sc.nlargest(12).index
            books[k].append(float(df.loc[top, "fwd"].mean()) - 0.002)
    out = {"period": [str(me[0].date()), str(me[-2].date())], "months": len(books["momentum"]),
           "analyst_coverage_mean": round(float(np.mean(cover)), 3),
           "ic": {k: {"mean": round(float(np.mean(v)), 4), "t_stat": round(float(np.mean(v) / (np.std(v, ddof=1) / np.sqrt(len(v)))), 2),
                      "hit": round(float(np.mean(np.array(v) > 0)), 2), "n": len(v)} for k, v in ic.items()},
           "top12_books": {k: perf(v) for k, v in books.items()},
           "half_split": {k: [perf(v[: len(v) // 2])["sharpe"], perf(v[len(v) // 2:])["sharpe"]] for k, v in books.items()}}
    save_json(OUT, out)
    print(json.dumps(out, indent=1))


if __name__ == "__main__":
    main()
