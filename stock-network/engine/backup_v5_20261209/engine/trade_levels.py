"""Per-position 1-month forecast, entry / stop-loss levels, and the alternative long/short (130/30) book.

SIMULATION ONLY: these are paper-trading instructions for the simulated plan. Nothing here places orders.

Evidence (engine/study_stops_shorts.py, 306-name universe, monthly rebalances 2022-01..2026-12, daily closes,
results in engine/output/stops_shorts_study.json):
  * Momentum top-12, hold all month: CAGR 42.6%, Sharpe 0.94, maxDD -52.7%.
  * Hard stop at 1.0 / 1.5 / 2.0 x one-month sigma: CAGR 34.5 / 40.4 / 42.2%; drawdown NOT reduced (monthly rebuild resets
    risk anyway). Take-profit and trailing stops also cost return. => stops here are insurance against a single-name
    blow-up, set WIDE (2.0 sigma) where the backtest cost was ~0.4pp CAGR. No automatic take-profit.
  * Shorting the bottom-6 by momentum lost money on its own (CAGR -13%, corr to SPY -0.48) on this survivor universe;
    no price-only short rule tested made money. As a 130/30 book it raised CAGR (49.4% vs 42.6%) with a deeper drawdown
    (-64.9%) and equal Sharpe: the gain comes from the extra 30% long, the short leg is a partial hedge.

Levels (sigma_d = 20-day daily volatility at the as-of close, sigma_m = sigma_d * sqrt(21)):
  long  entry : buy LIMIT at last_close * (1 + 0.25 * sigma_d), good for 3 trading days; if unfilled, keep the cash
  long  stop  : stop-loss (sell) at entry * (1 - clamp(2.0 * sigma_m, 8%, 30%))
  long  review: entry * (1 + 2.5 * sigma_m) -> re-check the thesis; not an automatic sell (take-profits cost return)
  short entry : sell-short LIMIT at last_close * (1 - 0.25 * sigma_d), 3 trading days
  short stop  : buy-to-cover stop at entry * (1 + clamp(2.0 * sigma_m, 8%, 30%))
Forecast: expected 1-month return = historical mean forward-21d return of the stock's momentum-rank decile (calibrated
on 5y), 80% interval = expected +/- 1.2816 * sigma_m, P(beat SPY) = historical share of that decile beating SPY.
Graded at month end by engine/track.py (interval coverage, pinball loss, Brier on P(beat SPY)).

Usage:
  python engine/trade_levels.py --calibrate <daily-closes parquet>     # writes engine/output/forecast_calibration.json
  python engine/trade_levels.py --annotate [--plan path]               # adds forecast/trade fields + long/short book
"""
import argparse, json, math, sys
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
from util import RAW, ENGINE, load_json, save_json, load_prices, log  # noqa: E402

CALIB = ENGINE / "output" / "forecast_calibration.json"
STOP_SIGMA, STOP_MIN, STOP_MAX = 2.0, 0.08, 0.30
REVIEW_SIGMA = 2.5
ENTRY_SIGMA_D = 0.25
ENTRY_DAYS = 3
Z80 = 1.2816
N_SHORT, SHORT_GROSS, LONG_GROSS = 6, 0.30, 1.30
SHORT_MIN_PRICE, SHORT_MIN_MCAP = 10.0, 5e9


def _mom_12_1(h):
    return h.iloc[-22] / h.iloc[-253] - 1


def calibrate(px, out=CALIB):
    """Momentum-decile -> forward 21d return stats over the price history given (monthly, data <= t only)."""
    px = px.sort_index()
    uni = [c for c in px.columns if c not in ("SPY", "QQQ", "SOXX")]
    s = pd.Series(px.index, index=px.index)
    me = [d for d in s.groupby([px.index.year, px.index.month]).last() if px.index.get_loc(d) >= 273]
    rows = []
    for t0, t1 in zip(me[:-1], me[1:]):
        i = px.index.get_loc(t0)
        h = px.iloc[: i + 1][uni]
        ok = (h.iloc[-273:].notna().sum() >= 260) & (h.iloc[-1] >= 5)
        m = _mom_12_1(h)[ok].dropna()
        if len(m) < 40:
            continue
        dec = (m.rank(pct=True) * 10).clip(upper=9.999).astype(int)
        fwd = px.loc[t1, m.index] / px.loc[t0, m.index] - 1
        spy = float(px.loc[t1, "SPY"] / px.loc[t0, "SPY"] - 1)
        for t in m.index:
            if np.isfinite(fwd[t]):
                rows.append((int(dec[t]), float(fwd[t]), float(fwd[t] > spy)))
    df = pd.DataFrame(rows, columns=["decile", "fwd", "beat"])
    g = df.groupby("decile")
    res = {"made_at": datetime.now().isoformat(timespec="seconds"), "period": [str(me[0].date()), str(me[-1].date())],
           "n_obs": len(df), "note": "decile 9 = strongest 12-1 momentum; survivorship-biased universe (today's names)",
           "deciles": {str(k): {"mean_fwd_21d": round(float(v["fwd"].mean()), 4), "median_fwd_21d": round(float(v["fwd"].median()), 4),
                                "p_beat_spy": round(float(v["beat"].mean()), 3), "n": int(len(v))} for k, v in g}}
    save_json(out, res)
    return res


def _sigma(px_hist, t):
    r = px_hist[t].dropna().tail(21).pct_change().dropna()
    sd = float(r.std()) if len(r) >= 10 else float("nan")
    return sd if np.isfinite(sd) and sd > 0 else 0.03


def _clamp(x, lo, hi):
    return max(lo, min(hi, x))


def long_levels(last, sd):
    sm = sd * math.sqrt(21)
    entry = last * (1 + ENTRY_SIGMA_D * sd)
    stop_pct = _clamp(STOP_SIGMA * sm, STOP_MIN, STOP_MAX)
    return {"order": "BUY LIMIT", "entry_limit": round(entry, 2), "entry_valid_trading_days": ENTRY_DAYS,
            "if_unfilled": "keep the cash for this position until next month",
            "stop_loss": round(entry * (1 - stop_pct), 2), "stop_loss_pct": round(-stop_pct * 100, 1),
            "stop_order": "SELL STOP (good till month end)",
            "review_level": round(entry * (1 + REVIEW_SIGMA * sm), 2),
            "review_note": "re-check the thesis; not an automatic sell", "take_profit": None,
            "sigma_daily_pct": round(sd * 100, 2), "sigma_month_pct": round(sm * 100, 1)}


def short_levels(last, sd):
    sm = sd * math.sqrt(21)
    entry = last * (1 - ENTRY_SIGMA_D * sd)
    stop_pct = _clamp(STOP_SIGMA * sm, STOP_MIN, STOP_MAX)
    return {"order": "SELL SHORT LIMIT", "entry_limit": round(entry, 2), "entry_valid_trading_days": ENTRY_DAYS,
            "if_unfilled": "skip this short until next month",
            "stop_loss": round(entry * (1 + stop_pct), 2), "stop_loss_pct": round(stop_pct * 100, 1),
            "stop_order": "BUY-TO-COVER STOP (good till month end)", "take_profit": None,
            "sigma_daily_pct": round(sd * 100, 2), "sigma_month_pct": round(sm * 100, 1)}


def forecast(t, decile, sd, calib, side=1):
    d = (calib.get("deciles") or {}).get(str(decile)) or {}
    mu = float(d.get("mean_fwd_21d", 0.0))
    sm = sd * math.sqrt(21)
    pb = float(d.get("p_beat_spy", 0.5))
    if side < 0:
        mu, pb = -mu, 1 - pb   # short profit = -return; "beat" = the stock lags SPY
    return {"exp_return_pct": round(mu * 100, 2), "p10_pct": round((mu - Z80 * sm) * 100, 1), "p90_pct": round((mu + Z80 * sm) * 100, 1),
            "p_beat_spy" if side > 0 else "p_lag_spy": round(pb, 3), "momentum_decile": int(decile),
            "method": "momentum-decile calibration (engine/output/forecast_calibration.json) +/- 1.28 x own 1-month sigma"}


def annotate(plan, px=None, feats=None, calib=None, mcaps=None):
    """Add forecast_1m + trade levels to each long position and build plan['long_short'] (130/30 alternative book)."""
    asof = plan.get("asof")
    px = px if px is not None else load_prices(asof)
    calib = calib or load_json(CALIB, {}) or {}
    h = px.loc[: pd.Timestamp(asof)]
    uni = [c for c in h.columns if c not in ("SPY", "QQQ", "SOXX", "TECH100")]
    ok = (h.iloc[-273:].notna().sum() >= 260) if len(h) >= 273 else h.notna().sum() > 0
    mom = _mom_12_1(h[uni])[ok.reindex(uni).fillna(False)].dropna() if len(h) >= 253 else pd.Series(dtype=float)
    dec = (mom.rank(pct=True) * 10).clip(upper=9.999).astype(int) if len(mom) else pd.Series(dtype=int)
    capital = float(plan.get("capital") or 30000)
    for p in plan["positions"]:
        t = p["ticker"]
        last = float(p.get("entry_price") or h[t].dropna().iloc[-1])
        sd = _sigma(h, t)
        p["trade"] = long_levels(last, sd)
        p["trade"]["max_loss_if_stopped_dollars"] = round(float(p.get("dollars") or 0) * -p["trade"]["stop_loss_pct"] / 100, 0)
        p["forecast_1m"] = forecast(t, int(dec.get(t, 5)), sd, calib)
    # ---- 130/30 long/short alternative book
    feats = feats if feats is not None else _features(plan)
    ls = {"name": "Long/short 130/30 (alternative, simulated)", "asof": asof, "capital": capital,
          "long_gross": LONG_GROSS, "short_gross": SHORT_GROSS, "net_exposure": round(LONG_GROSS - SHORT_GROSS, 2),
          "construction": ("Longs: the main plan's positions scaled to 130% of capital (same picks and relative weights). "
                           f"Shorts: the {N_SHORT} lowest engine composite scores among names with price >= ${SHORT_MIN_PRICE:.0f}, "
                           f"market cap >= ${SHORT_MIN_MCAP/1e9:.0f}B, not an OTC ADR, full price history and no earnings inside the month, "
                           "equal weight, 30% of capital in total."),
          "evidence": ("5y backtest (engine/study_stops_shorts.py): 130/30 CAGR 49.4% vs long-only 42.6%, Sharpe 0.93 vs 0.94, "
                       "maxDD -64.9% vs -52.7%. The short leg alone lost money (-13%/yr) but hedges market falls (corr to SPY -0.48). "
                       "Expect more return in up markets and deeper drawdowns; it needs a margin account and pays borrow fees."),
          "longs": [], "shorts": []}
    for p in plan["positions"]:
        w = float(p.get("actual_weight") or p.get("weight") or 0) * LONG_GROSS
        ls["longs"].append({"ticker": t_ if (t_ := p["ticker"]) else None, "weight": round(w, 4), "dollars": round(w * capital, 2),
                            "shares": int(w * capital // p["trade"]["entry_limit"]) if p["trade"]["entry_limit"] else 0,
                            "trade": p["trade"], "forecast_1m": p["forecast_1m"]})
    if feats is not None and len(feats):
        f = feats.set_index("ticker") if "ticker" in feats.columns else feats
        held = {p["ticker"] for p in plan["positions"]}
        cand = f[(f.get("has_price", True) == True) & (f["price"] >= SHORT_MIN_PRICE) & (~f.index.isin(held))]  # noqa: E712
        # OTC ADRs (5-letter tickers ending in Y/F, e.g. XIACY) are hard/expensive to borrow: never short them
        cand = cand[[not (len(t) == 5 and t[-1] in "YF") for t in cand.index]]
        if "n_obs_252" in cand.columns:
            cand = cand[cand["n_obs_252"] >= 240]
        if "event_risk" in cand.columns:
            cand = cand[~cand["event_risk"].fillna(False).astype(bool)]
        mc = mcaps if mcaps is not None else _mcaps()
        if mc:
            cand = cand[[mc.get(t, 0) >= SHORT_MIN_MCAP for t in cand.index]]
        score = cand["composite"] if "composite" in cand.columns else cand["composite0"]
        picks = list(score.nsmallest(N_SHORT).index)
        ws = SHORT_GROSS / max(1, len(picks))
        for t in picks:
            if t not in h.columns or h[t].dropna().empty:
                continue
            last = float(h[t].dropna().iloc[-1])
            sd = _sigma(h, t)
            lv = short_levels(last, sd)
            lv["max_loss_if_stopped_dollars"] = round(ws * capital * lv["stop_loss_pct"] / 100, 0)
            r = cand.loc[t]
            ls["shorts"].append({"ticker": t, "weight": round(-ws, 4), "dollars": round(-ws * capital, 2),
                                 "shares": -int(ws * capital // lv["entry_limit"]), "composite": round(float(score[t]), 3),
                                 "why": _short_why(r), "trade": lv, "forecast_1m": forecast(t, int(dec.get(t, 0)), sd, calib, side=-1)})
    el = sum(x["weight"] * x["forecast_1m"]["exp_return_pct"] for x in ls["longs"])
    es = sum(-x["weight"] * x["forecast_1m"]["exp_return_pct"] for x in ls["shorts"])  # short exp_return already sign-flipped
    eo = sum(float(p.get("actual_weight") or 0) * p["forecast_1m"]["exp_return_pct"] for p in plan["positions"])
    ls["expected_month_return_pct"] = round(el + es, 2)
    plan["forecast_1m_portfolio"] = {"exp_return_pct": round(eo, 2), "method": "weighted momentum-decile calibration",
                                     "graded_at_month_end": True}
    plan["long_short"] = ls
    plan["trade_rules"] = {"simulation_only": True, "entry": f"limit at last close +{ENTRY_SIGMA_D} daily sigma, {ENTRY_DAYS} trading days",
                           "stop": f"{STOP_SIGMA} x one-month sigma, clamped {int(STOP_MIN*100)}-{int(STOP_MAX*100)}%",
                           "take_profit": "none (backtest: take-profits cut return)", "evidence_file": "engine/output/stops_shorts_study.json"}
    return plan


def _short_why(r):
    bits = []
    for k, lab in (("momentum_12_1", "momentum"), ("analyst_upside", "analyst upside"), ("quality", "quality"),
                   ("llm_conviction", "AI conviction"), ("customer_spillover", "customer spillover")):
        v = r.get(k) if hasattr(r, "get") else None
        if v is not None and np.isfinite(v) and v < -0.3:
            bits.append(f"{lab} z {v:+.1f}")
    return "weak " + ", ".join(bits) if bits else "lowest composite score"


def _features(plan):
    fp = plan.get("features_file")
    try:
        return pd.read_csv(fp) if fp and Path(fp).exists() else None
    except Exception:
        return None


def _mcaps():
    st = (load_json(Path(__file__).resolve().parent.parent / "status.json", {}) or {}).get("tickers", {}) or {}
    out = {}
    for t, s in st.items():
        v = s.get("market_cap") or (s.get("fundamentals") or {}).get("market_cap")
        if isinstance(v, (int, float)):
            out[t] = float(v)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--calibrate", default=None, help="parquet of daily closes (needs SPY) to calibrate forecasts")
    ap.add_argument("--annotate", action="store_true")
    ap.add_argument("--plan", default=str(Path(__file__).resolve().parent.parent / "monthly_recommendations" / "current.json"))
    ap.add_argument("--out", default=None, help="write the annotated plan here instead of in place")
    a = ap.parse_args()
    if a.calibrate:
        r = calibrate(pd.read_parquet(a.calibrate))
        print(json.dumps(r, indent=1))
    if a.annotate:
        plan = load_json(Path(a.plan))
        plan = annotate(plan)
        save_json(Path(a.out or a.plan), plan)
        log(f"[trade_levels] annotated {len(plan['positions'])} longs, {len(plan['long_short']['shorts'])} shorts -> {a.out or a.plan}")


if __name__ == "__main__":
    main()
