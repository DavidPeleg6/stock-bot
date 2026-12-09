"""Stocky v6 (A10): neglect map -> raw_data/neglect.json.

neglect = z(-log1p(n_analysts)) + 0.5*no_options + 0.5*no_sec_data + 0.5*segment_complexity, only names with 60-day
average dollar volume >= $5M. segment_complexity = distinct industries among graph neighbours / 10 (capped at 1).
The top neglect_pool names join the monthly forecast set; Stocky's deep-dive picker prefers them (soft priority).
Option availability is cached in raw_data/options/has_options.json (refreshed weekly).
CLI: python engine/neglect.py [--refresh-options] [--top 20]
"""
import argparse, json, math, sys, time, traceback
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
from util import RAW, STATUS, load_json, save_json, log  # noqa: E402

OUT = RAW / "neglect.json"
HAS_OPT = RAW / "options" / "has_options.json"
MIN_ADV = 5e6


def adv60(t):
    f = RAW / "ohlcv" / f"{t}.csv"
    if not f.exists():
        return None
    try:
        d = pd.read_csv(f).tail(60)
        return float((d["Close"] * d["Volume"]).mean())
    except Exception:
        return None


def has_options(tickers, refresh=False, max_age_days=7):
    c = load_json(HAS_OPT, {}) or {}
    fresh = c.get("fetched_at") and (datetime.now() - datetime.fromisoformat(c["fetched_at"])).days < max_age_days
    have = dict(c.get("tickers") or {})
    todo = [t for t in tickers if refresh or not fresh or t not in have]
    if todo:
        import yfinance as yf
        for t in todo:
            try:
                have[t] = bool(yf.Ticker(t).options)
            except Exception:
                have[t] = have.get(t, False)
            time.sleep(0.25)
        save_json(HAS_OPT, {"fetched_at": datetime.now().isoformat(timespec="seconds"), "tickers": have})
    return have


def build(refresh_options=False):
    graph = load_json(RAW / "graph.json", {}) or {}
    uni = list(graph.get("universe") or [])
    status = (load_json(STATUS, {}) or {}).get("tickers", {})
    sec = (load_json(RAW / "sec_signals.json", {}) or {}).get("tickers", {}) or {}
    ind = {t: (status.get(t) or {}).get("industry") for t in uni}
    nbr = {t: set() for t in uni}
    for e in graph.get("edges", []):
        a, b = e.get("from"), e.get("to")
        if a in nbr and ind.get(b):
            nbr[a].add(ind[b])
        if b in nbr and ind.get(a):
            nbr[b].add(ind[a])
    opts = has_options(uni, refresh_options)
    rows = []
    for t in uni:
        adv = adv60(t)
        n = ((status.get(t) or {}).get("analyst") or {}).get("n_analysts") or 0
        rows.append({"ticker": t, "company": (status.get(t) or {}).get("company"), "adv60_usd": None if adv is None else round(adv),
                     "n_analysts": n, "no_options": int(not opts.get(t, False)), "no_sec_data": int(t not in sec),
                     "segment_complexity": round(min(1.0, len(nbr[t]) / 10), 3)})
    df = pd.DataFrame(rows).set_index("ticker")
    x = -np.log1p(df["n_analysts"].astype(float))
    df["z_coverage"] = ((x - x.mean()) / (x.std(ddof=0) or 1)).clip(-3, 3)
    df["neglect"] = df["z_coverage"] + 0.5 * df["no_options"] + 0.5 * df["no_sec_data"] + 0.5 * df["segment_complexity"]
    df["eligible"] = df["adv60_usd"].fillna(0) >= MIN_ADV
    ranked = df[df["eligible"]].sort_values("neglect", ascending=False)
    out = {"updated": datetime.now().isoformat(timespec="seconds"),
           "formula": "z(-log1p(n_analysts)) + 0.5*no_options + 0.5*no_sec_data + 0.5*segment_complexity; ADV60 >= $5M",
           "n_universe": len(df), "n_eligible": int(df["eligible"].sum()),
           "ranked": [{"ticker": t, **{k: (None if isinstance(v, float) and math.isnan(v) else v) for k, v in r.items() if k != "eligible"}}
                      for t, r in ranked.round(4).iterrows()]}
    save_json(OUT, out)
    return out


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--refresh-options", action="store_true")
    ap.add_argument("--top", type=int, default=15)
    a = ap.parse_args()
    try:
        o = build(a.refresh_options)
        log(f"[neglect] {o['n_eligible']}/{o['n_universe']} eligible; top: " +
            ", ".join(f"{r['ticker']}({r['neglect']:.2f}, n_an={r['n_analysts']})" for r in o["ranked"][:a.top]))
    except Exception as e:
        traceback.print_exc()
        log(f"[neglect] failed: {e!r}")
    sys.exit(0)
