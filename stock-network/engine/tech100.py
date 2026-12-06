"""TECH100: our own equal-weight index of the full universe (monthly rebalanced), base 100.

- build_index(prices, universe): daily level series; base 100 at the first date where >=80% of universe tickers have prices.
  Each month (first trading day) it rebalances to equal weights across tickers that have a price on that date; within the month the
  holdings drift (buy-and-hold). If coverage never reaches 80% of the universe, the base date uses coverage of the tickers that exist
  in price_data (a warning is logged).
- ew_return(prices, tickers, d0, d1): equal-weight buy-and-hold return from entry (the 'month's EW return' benchmark used for plans).
- python engine/tech100.py writes raw_data/tech100_index.json (past 2 years); run_daily.py calls it.
"""
import argparse, sys
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
from util import RAW, load_json, save_json, load_prices, log

NAME = "TECH100"
COVERAGE = 0.80


def universe_list():
    g = load_json(RAW / "graph.json", {}) or {}
    return list(g.get("universe") or (load_json(RAW / "universe.json", {}) or {}).get("tickers", []))


def build_index(prices, universe):
    cols = [t for t in universe if t in prices.columns]
    if not cols:
        return pd.Series(dtype=float), None
    px = prices[cols].sort_index()
    cov = px.notna().sum(axis=1) / len(universe)
    ok = cov[cov >= COVERAGE]
    if ok.empty:
        log(f"[tech100] WARNING: coverage never reaches {COVERAGE:.0%} of the universe; using tickers present in price_data")
        cov = px.notna().sum(axis=1) / len(cols)
        ok = cov[cov >= COVERAGE]
    if ok.empty:
        return pd.Series(dtype=float), None
    base = ok.index[0]
    px = px.loc[base:].ffill()
    months = pd.Series(px.index, index=px.index).groupby([px.index.year, px.index.month])
    level, out = 100.0, []
    for _, g in months:
        d0 = g.iloc[0]
        hold = [t for t in cols if pd.notna(px.loc[d0, t])]
        seg = px.loc[g.iloc[0]: g.iloc[-1], hold]
        rel = seg / seg.iloc[0]
        ser = rel.mean(axis=1) * level
        if out:          # first day of the new month continues from the previous month's last level (rebalance, no jump)
            ser = ser.copy()
            ser.iloc[0] = level
        out.append(ser)
        level = float(ser.iloc[-1])
    s = pd.concat(out)
    return s[~s.index.duplicated(keep="last")], base


def ew_return(prices, tickers, d0, d1=None):
    """Equal-weight buy-and-hold % return from d0 over tickers with a price on d0. Returns (pct, tickers_used)."""
    px = prices.reindex(columns=list(tickers)).ffill()
    d0 = pd.Timestamp(d0)
    d1 = pd.Timestamp(d1) if d1 is not None else px.index[-1]
    p0, p1 = px.loc[:d0].iloc[-1], px.loc[:d1].iloc[-1]
    ok = p0.notna() & p1.notna()
    return float((p1[ok] / p0[ok]).mean() - 1) * 100, list(p0.index[p0.notna()])


def stats_from(s):
    def r(n):
        return round(float(s.iloc[-1] / s.iloc[-1 - n] - 1) * 100, 2) if len(s) > n else None
    return {"1m": r(21), "3m": r(63), "6m": r(126), "12m": r(252)}


def write_index(path=RAW / "tech100_index.json", prices=None):
    prices = prices if prices is not None else load_prices(None, include_benchmarks=False)
    uni = universe_list()
    s, base = build_index(prices, uni)
    if s.empty:
        log("[tech100] no data")
        return None
    cutoff = s.index[-1] - pd.DateOffset(years=2)
    s2 = s[s.index >= cutoff]
    n_last = int(prices[[t for t in uni if t in prices.columns]].iloc[-1].notna().sum())
    out = {"name": NAME, "description": "Equal-weight index of the full tracked universe, rebalanced monthly (first trading day).",
           "base": 100, "base_date": str(base.date()), "series_start": str(s2.index[0].date()), "base_rule": f">={COVERAGE:.0%} of universe tickers have prices",
           "n_universe": len(uni), "n_constituents_latest": n_last, "last_date": str(s.index[-1].date()),
           "last_level": round(float(s.iloc[-1]), 3), "returns_pct": stats_from(s),
           "updated_at": datetime.now().isoformat(timespec="seconds"),
           "series": {str(d.date()): round(float(v), 3) for d, v in s2.items()}}
    save_json(path, out)
    log(f"[tech100] level {out['last_level']} ({out['last_date']}), base {out['base_date']}, constituents {n_last}/{len(uni)}, returns {out['returns_pct']}")
    return out


if __name__ == "__main__":
    argparse.ArgumentParser().parse_args()
    write_index()
