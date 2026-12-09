"""Study: do stop-losses / take-profits help a monthly momentum book, and does a short leg add return?

Read-only research script (no live file is modified). Monthly rebalance over ~5y of daily closes:
  long book  = top-N by momentum_12_1 (252d return skipping the last 21d), equal weight
  short book = bottom-K by the same score among liquid names (price >= $5), equal weight
Exit rules are simulated on DAILY CLOSES (real stop orders trigger intraday, so real fills are a bit
different and gaps make losses larger than the stop distance).
  stop      : sell when close <= entry * (1 - m * sigma20 * sqrt(21))   (sigma20 = 20d daily vol at entry)
  trail     : stop ratchets up to max_close_since_entry * (1 - same distance)
  take-profit: sell when close >= entry * (1 + tp * sigma20 * sqrt(21))
Money from an exit sits in cash until the next rebalance.
Short P&L = -return; borrow cost 1%/yr; cover-stop when close >= entry * (1 + m * sigma * sqrt(21)).

Caveats: the universe is today's 306 names (survivorship: long books and EW look better than reality,
short books look WORSE than reality because today's names are survivors). Costs 10 bps per side.

Usage: python engine/study_stops_shorts.py --prices <parquet of daily closes> [--out file.json]
"""
import argparse, json
import numpy as np
import pandas as pd

COST = 0.001
BORROW = 0.01 / 252


def month_ends(idx):
    s = pd.Series(idx, index=idx)
    return list(s.groupby([idx.year, idx.month]).last())


def sim_leg(px, names, t0, t1, side, stop_m=None, trail=False, tp_m=None):
    """Equal-weight leg from close t0 to close t1. Returns the leg's period return (fraction)."""
    seg = px.loc[t0:t1, names]
    if seg.shape[0] < 2 or not names:
        return 0.0, 0
    hist = px.loc[:t0, names].tail(21).pct_change()
    sig = hist.std().fillna(hist.std().mean()) * np.sqrt(21)
    rets, n_exit = [], 0
    for t in names:
        p = seg[t].dropna()
        if len(p) < 2:
            continue
        e = p.iloc[0]
        d = float(sig[t]) if np.isfinite(sig[t]) and sig[t] > 0 else 0.10
        out = p.iloc[-1]
        peak = e
        for v in p.iloc[1:]:
            if side > 0:
                peak = max(peak, v) if trail else peak
                stop = peak * (1 - stop_m * d) if stop_m else -np.inf
                if v <= stop:
                    out = v; n_exit += 1; break
                if tp_m and v >= e * (1 + tp_m * d):
                    out = v; n_exit += 1; break
            else:
                peak = min(peak, v) if trail else peak
                stop = peak * (1 + stop_m * d) if stop_m else np.inf
                if v >= stop:
                    out = v; n_exit += 1; break
                if tp_m and v <= e * (1 - tp_m * d):
                    out = v; n_exit += 1; break
        r = out / e - 1
        rets.append(side * r - 2 * COST - (BORROW * len(p) if side < 0 else 0))
    return (float(np.mean(rets)) if rets else 0.0), n_exit


def perf(r):
    r = pd.Series(r)
    eq = (1 + r).cumprod()
    yrs = len(r) / 12
    cagr = eq.iloc[-1] ** (1 / yrs) - 1 if yrs > 0 else np.nan
    sh = r.mean() / r.std() * np.sqrt(12) if r.std() > 0 else np.nan
    dd = (eq / eq.cummax() - 1).min()
    return {"cagr": round(float(cagr) * 100, 1), "sharpe": round(float(sh), 2), "max_dd": round(float(dd) * 100, 1),
            "mean_month": round(float(r.mean()) * 100, 2), "hit_rate": round(float((r > 0).mean()) * 100, 0), "n": len(r)}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--prices", required=True)
    ap.add_argument("--n-long", type=int, default=12)
    ap.add_argument("--n-short", type=int, default=6)
    ap.add_argument("--out", default=None)
    a = ap.parse_args()
    px = pd.read_parquet(a.prices).sort_index()
    bench = px[["SPY"]].copy()
    uni = [c for c in px.columns if c not in ("SPY", "QQQ", "SOXX")]
    me = month_ends(px.index)
    me = [d for d in me if px.index.get_loc(d) >= 273]
    variants = {
        "hold": dict(),
        "stop_1.0sd": dict(stop_m=1.0), "stop_1.5sd": dict(stop_m=1.5), "stop_2.0sd": dict(stop_m=2.0),
        "trail_1.5sd": dict(stop_m=1.5, trail=True), "trail_2.0sd": dict(stop_m=2.0, trail=True),
        "stop_1.5sd_tp_2.5sd": dict(stop_m=1.5, tp_m=2.5),
    }
    res = {k: [] for k in variants}
    short_res = {k: [] for k in ("short_hold", "short_stop_1.5sd", "short_trail_1.5sd")}
    spy, ew, exits = [], [], {k: 0 for k in variants}
    for t0, t1 in zip(me[:-1], me[1:]):
        i = px.index.get_loc(t0)
        h = px.iloc[: i + 1][uni]
        ok = h.iloc[-273:].notna().sum() >= 260
        last = h.iloc[-1]
        mom = (h.iloc[-22] / h.iloc[-253] - 1)[ok & (last >= 5)].dropna()
        if len(mom) < 40:
            continue
        longs = list(mom.nlargest(a.n_long).index)
        shorts = list(mom.nsmallest(a.n_short).index)
        for k, kw in variants.items():
            r, n = sim_leg(px, longs, t0, t1, +1, **kw)
            res[k].append(r); exits[k] += n
        short_res["short_hold"].append(sim_leg(px, shorts, t0, t1, -1)[0])
        short_res["short_stop_1.5sd"].append(sim_leg(px, shorts, t0, t1, -1, stop_m=1.5)[0])
        short_res["short_trail_1.5sd"].append(sim_leg(px, shorts, t0, t1, -1, stop_m=1.5, trail=True)[0])
        spy.append(float(bench.loc[t1, "SPY"] / bench.loc[t0, "SPY"] - 1))
        seg = px.loc[[t0, t1], list(mom.index)]
        ew.append(float((seg.iloc[1] / seg.iloc[0] - 1).mean()))
    out = {"period": [str(me[0].date()), str(me[-1].date())], "n_long": a.n_long, "n_short": a.n_short,
           "long_variants": {k: perf(v) | {"exits_per_month": round(exits[k] / max(1, len(v)), 2)} for k, v in res.items()},
           "short_legs_alone": {k: perf(v) for k, v in short_res.items()},
           "spy": perf(spy), "ew_universe": perf(ew)}
    L = pd.Series(res["hold"]);
    for k, s in short_res.items():
        s = pd.Series(s)
        out.setdefault("long_short_130_30", {})[k] = perf(1.3 * L + 0.3 * s - 0.3 * 0.0)
        out.setdefault("short_minus_spy_corr", {})[k] = round(float(np.corrcoef(s, spy)[0, 1]), 2)
    print(json.dumps(out, indent=1))
    if a.out:
        json.dump(out, open(a.out, "w"), indent=1)


if __name__ == "__main__":
    main()
