"""Stage 4: mark-to-market the active plan (daily). --close finalizes a month using closes through its last trading day."""
import argparse, sys
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
from util import START_CAPITAL, RAW, BENCHMARKS, load_json, save_json, load_prices, log, add_ctx_args, ctx_from, month_end


def _max_dd(vals):
    peak, mdd = -1e18, 0.0
    for v in vals:
        peak = max(peak, v)
        if peak > 0:
            mdd = min(mdd, v / peak - 1)
    return round(mdd * 100, 3)


def run(month=None, close=False, ctx=None):
    if month is None:
        cur = load_json(ctx.rec_dir / "current.json")
        if not cur:
            log("[track] no active plan; nothing to do")
            return None
        month = cur["month"]
    plan = load_json(ctx.plan_path(month))
    if not plan:
        log(f"[track] no plan for {month}; nothing to do")
        return None
    tickers = [p["ticker"] for p in plan["positions"]]
    bm = [b for b in BENCHMARKS if b in plan.get("benchmarks", {})]
    px = load_prices(None, include_benchmarks=True)
    entry = pd.Timestamp(plan["positions"][0]["entry_date"]) if plan["positions"] else pd.Timestamp(plan["asof"])
    end_cap = pd.Timestamp(month_end(month)) if close else None
    px = px[px.index >= entry]
    if end_cap is not None:
        px = px[px.index <= end_cap]
    if px.empty:
        log("[track] no prices after entry")
        return None
    if close and px.index[-1] < end_cap - pd.DateOffset(days=4):
        log(f"[track] WARNING: last close {px.index[-1].date()} is well before month end {end_cap.date()}; month finalized on available data")

    tr = load_json(ctx.track_path(month)) or {}
    if tr.get("finalized") and not close:
        log(f"[track] {month} already finalized; skipping")
        return tr
    # Claude 2026-12-12: after a re-plan the stored series holds the old picks; keep only rows that price every current pick
    # from this plan's entry on (missing rows are recomputed from price_data below).
    series = {r["date"]: r for r in tr.get("series", []) if not r.get("intraday") and r["date"] >= str(entry.date())
              and all(t in (r.get("positions") or {}) for t in tickers)}
    capital, cash = plan["capital"], plan["cash"]
    ent = {p["ticker"]: p for p in plan["positions"]}
    b0 = plan["benchmarks"]
    tech = plan.get("tech100") or {}
    t0 = tech.get("entry_prices") or {}

    def point(d, prices_row, intraday=False):
        pv = {t: ent[t]["shares"] * float(prices_row[t]) for t in tickers}
        value = sum(pv.values()) + cash
        r = {"date": d, "value": round(value, 2), "pnl": round(value - capital, 2), "pnl_pct": round((value / capital - 1) * 100, 3),
             "positions": {t: round(float(prices_row[t]), 4) for t in tickers}}
        for b in bm:
            r[f"{b.lower()}_pct"] = round((float(prices_row[b]) / b0[b] - 1) * 100, 3)
        if t0:   # TECH100: equal-weight buy-and-hold of the universe from entry (constituents with a price at entry)
            rel = []
            for tk, p0 in t0.items():
                pv_ = prices_row.get(tk) if hasattr(prices_row, "get") else None
                if pv_ is not None and not pd.isna(pv_) and p0:
                    rel.append(float(pv_) / p0)
            if len(rel) >= 0.8 * len(t0):
                r["tech100_pct"] = round((float(np.mean(rel)) - 1) * 100, 3)
                r["alpha_tech100_pp"] = round(r["pnl_pct"] - r["tech100_pct"], 3)
        if "spy_pct" in r:
            r["alpha_spy_pp"] = round(r["pnl_pct"] - r["spy_pct"], 3)
        if intraday:
            r["intraday"] = True
        return r

    for d, row in px.iterrows():
        if row[tickers].isna().any():
            continue
        series[str(d.date())] = point(str(d.date()), row)

    if not close:   # intraday overlay when newer than last close
        idy = load_json(RAW / "intraday.json", {}) or {}
        it = idy.get("tickers", {})
        last_close = px.index[-1]
        sess = {v.get("session_date") for t, v in it.items() if t in tickers + bm}
        if len(sess) == 1 and it and all(t in it for t in tickers + bm):
            sd = sess.pop()
            if sd and pd.Timestamp(sd) > last_close:
                row = {t: it[t]["last"] for t in it if isinstance(it[t], dict) and it[t].get("last") is not None}
                series[sd] = point(sd, row, intraday=True)

    dates = sorted(series)
    ser = [series[d] for d in dates]
    vals = [capital] + [r["value"] for r in ser]
    mdd = _max_dd(vals)
    last = ser[-1]
    pos_out = []
    for t in tickers:
        e = ent[t]
        pxs = [e["entry_price"]] + [r["positions"][t] for r in ser]
        pnl = (last["positions"][t] - e["entry_price"]) * e["shares"]
        ret = (last["positions"][t] / e["entry_price"] - 1) * 100
        spy = last.get("spy_pct")
        pos_out.append({"ticker": t, "shares": e["shares"], "entry_price": e["entry_price"], "last": last["positions"][t],
                        "pnl": round(pnl, 2), "pnl_pct": round(ret, 3), "contribution_pct": round(pnl / capital * 100, 3),
                        "vs_spy_pp": None if spy is None else round(ret - spy, 3),
                        "vs_tech100_pp": None if "tech100_pct" not in last else round(ret - last["tech100_pct"], 3),
                        "vs_qqq_pp": None if "qqq_pct" not in last else round(ret - last["qqq_pct"], 3),
                        "vs_soxx_pp": None if "soxx_pct" not in last else round(ret - last["soxx_pct"], 3),
                        "max_drawdown_pct": _max_dd(pxs)})
    hyps = tr.get("hypotheses") or [{"ticker": p["ticker"], "text": h["text"], "check": h.get("check"), "test": h.get("test"),
                                     "status": "pending"} for p in plan["positions"] for h in p.get("hypotheses", [])]
    start_capital = float(plan.get("start_capital") or START_CAPITAL)
    out = {"month": month, "capital": capital, "start_capital": start_capital,
           "total_return_pct": round((last["value"] / start_capital - 1) * 100, 3), "entry_date": str(entry.date()), "as_of": last["date"],
           "intraday": bool(last.get("intraday")), "value": last["value"], "pnl": last["pnl"], "pnl_pct": last["pnl_pct"],
           "benchmarks_pct": {b: last.get(f"{b.lower()}_pct") for b in bm} | ({"TECH100": last.get("tech100_pct")} if "tech100_pct" in last else {}),
           "alpha_spy_pp": last.get("alpha_spy_pp"), "alpha_tech100_pp": last.get("alpha_tech100_pp"),
           "max_drawdown_pct": mdd, "positions": pos_out, "hypotheses": hyps, "series": ser,
           "finalized": bool(close), "updated_at": datetime.now().isoformat(timespec="seconds")}
    if close:
        out["end_date"] = last["date"]
        out["closed_at"] = out["updated_at"]
        out["return_pct"] = last["pnl_pct"]
        out["spy_return_pct"] = last.get("spy_pct")
        out["tech100_return_pct"] = last.get("tech100_pct")
        out["beat_tech100"] = None if last.get("alpha_tech100_pp") is None else bool(last["alpha_tech100_pp"] > 0)
    save_json(ctx.track_path(month), out)
    log(f"[track] {month} as_of={last['date']}{' (intraday)' if out['intraday'] else ''} value=${last['value']:,.2f} "
        f"pnl={last['pnl_pct']:+.2f}% spy={last.get('spy_pct')} tech100={last.get('tech100_pct')} alpha={last.get('alpha_spy_pp')}/{last.get('alpha_tech100_pp')} maxDD={mdd}% finalized={close}")
    for p in pos_out:
        log(f"   {p['ticker']:5s} {p['pnl_pct']:+7.2f}%  ${p['pnl']:>9,.2f}  contrib {p['contribution_pct']:+.2f}%  vsSPY {p['vs_spy_pp']}")
    return out


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--month", default=None)
    ap.add_argument("--close", action="store_true")
    add_ctx_args(ap)
    a = ap.parse_args()
    run(a.month, a.close, ctx_from(a))
