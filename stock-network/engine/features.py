"""Stage 3 feature engineering: cross-sectional z-scored signals per universe ticker.

Signals: analyst_upside, momentum_12_1, customer_spillover (Cohen & Frazzini 2008), quality.
Flags: event_risk (earnings within 30d, optional raw_data/events.json), insider bonus (optional raw_data/sec_signals.json).
"""
import argparse, sys
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
from util import RAW, STATUS, BENCHMARKS, load_json, load_prices, log, Ctx, add_ctx_args, ctx_from

STRENGTH_W = {"critical": 1.0, "strong": 0.7, "significant": 0.4, "moderate": 0.4, "weak": 0.2}
CONF_W = {"high": 1.0, "medium": 0.7, "low": 0.4, None: 0.6}
NON_SUPPLY_TYPES = {"competitor", "partner"}
INSIDER_BONUS = 0.2


def winsor_z(s, lim=3.0):
    s = pd.to_numeric(s, errors="coerce")
    sd = s.std(ddof=0)
    if not np.isfinite(sd) or sd == 0:
        return pd.Series(0.0, index=s.index)
    z = (s - s.mean()) / sd
    z = z.clip(-lim, lim)
    return z.fillna(0.0)


def momentum_12_1(prices, tickers, lookback=252, skip=21):
    """Return over [t-lookback, t-skip]; uses as many days as are available if history is a bit short."""
    n = len(prices)
    lb = min(lookback, n - 1)
    if lb <= skip + 20:
        return pd.Series(np.nan, index=tickers)
    p = prices[tickers]
    return p.iloc[-1 - skip] / p.iloc[-1 - lb] - 1.0


def ret_1m(prices, tickers, days=21):
    if len(prices) <= days:
        return pd.Series(np.nan, index=tickers)
    p = prices[tickers]
    return p.iloc[-1] / p.iloc[-1 - days] - 1.0


def edge_ok(e, universe):
    if not e.get("directed", True) or e.get("type") in NON_SUPPLY_TYPES:
        return False
    if e.get("from") not in universe or e.get("to") not in universe:
        return False
    st = e.get("stats") or {}
    sig = any((st.get(k) or {}).get("significant") for k in ("best_lag", "seller_leads", "buyer_leads"))
    return e.get("confidence") == "high" or bool(sig)


def customer_spillover(graph, r1m, universe):
    """Weighted average trailing 1m return of a ticker's customers (edges from=ticker -> to=customer)."""
    num = {t: 0.0 for t in universe}
    den = {t: 0.0 for t in universe}
    ncust = {t: 0 for t in universe}
    for e in graph.get("edges", []):
        if not edge_ok(e, universe):
            continue
        c = r1m.get(e["to"])
        if c is None or not np.isfinite(c):
            continue
        w = STRENGTH_W.get(e.get("strength"), 0.3) * CONF_W.get(e.get("confidence"), 0.6)
        num[e["from"]] += w * c
        den[e["from"]] += w
        ncust[e["from"]] += 1
    s = pd.Series({t: (num[t] / den[t] if den[t] > 0 else np.nan) for t in universe})
    return s, pd.Series(ncust)


def _walk_records(obj):
    """Yield dicts that look like event records from an unknown-shaped structure."""
    if isinstance(obj, dict):
        if any(k in obj for k in ("ticker", "symbol")) and any("date" in k for k in obj):
            yield obj
        for k, v in obj.items():
            if isinstance(v, dict) and not any(kk in v for kk in ("ticker", "symbol")) and k.isupper() and len(k) <= 6:
                v2 = dict(v)
                v2.setdefault("ticker", k)
                if any("date" in kk for kk in v2):
                    yield v2
                    continue
            yield from _walk_records(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _walk_records(v)


def earnings_flags(universe, asof, horizon_days=30):
    """Return {ticker: date_str} for earnings events inside the next horizon_days (events.json optional)."""
    ev = load_json(RAW / "events.json")
    out = {}
    if not ev:
        return out
    lo = pd.Timestamp(asof).normalize(); hi = lo + timedelta(days=int(horizon_days))
    tk = ev.get("tickers") if isinstance(ev, dict) else None
    if isinstance(tk, dict) and any(isinstance(v, dict) and "next_earnings" in v for v in tk.values()):
        for t, v in tk.items():
            ne = v.get("next_earnings") if isinstance(v, dict) else None
            if t in universe and ne:
                try:
                    d = pd.Timestamp(str(ne)[:10])
                except Exception:
                    continue
                if lo <= d <= hi:
                    out[t] = str(d.date())
        return out
    for r in _walk_records(ev):
        t = (r.get("ticker") or r.get("symbol") or "").upper()
        if t not in universe:
            continue
        kind = " ".join(str(r.get(k, "")) for k in ("type", "event", "kind", "name", "title")).lower()
        if kind.strip() and "earn" not in kind and "result" not in kind and "report" not in kind:
            continue
        for k, v in r.items():
            if "date" in k and isinstance(v, str):
                try:
                    d = pd.Timestamp(v[:10])
                except Exception:
                    continue
                if lo <= d <= hi:
                    out[t] = min(out.get(t, "9999"), str(d.date()))
    return out


def insider_net_buying(universe):
    """{ticker: net buy $} from raw_data/sec_signals.json (optional, shape-tolerant)."""
    sec = load_json(RAW / "sec_signals.json")
    out = {}
    if not sec:
        return out

    def scan(t, d):
        for k, v in d.items():
            kl = k.lower()
            if "insider" in kl and "net" in kl and isinstance(v, (int, float)):
                return float(v)
            if isinstance(v, dict) and "insider" in kl:
                for kk, vv in v.items():
                    if "net" in kk.lower() and isinstance(vv, (int, float)):
                        return float(vv)
        return None

    tick = sec.get("tickers", sec) if isinstance(sec, dict) else {}
    if isinstance(tick, dict):
        for t, d in tick.items():
            if t in universe and isinstance(d, dict):
                v = scan(t, d)
                if v is not None:
                    out[t] = v
    return out


def target_revision(tick, asof_ts, window=120, lag_days=30, min_firms=3):
    """Point-in-time consensus price-target change over `lag_days` (median of each firm's latest target in the window).
    Source raw_data/analyst_history.parquet (collectors/analyst_targets.py). Tested in engine/study_analyst.py:
    monthly IC +0.029 (t 1.48) vs analyst_upside -0.022 (t -0.94), 2022-2026."""
    f = RAW / "analyst_history.parquet"
    if not f.exists():
        return pd.Series(np.nan, index=tick)
    h = pd.read_parquet(f)
    h = h[(h["currentPriceTarget"] > 0) & (h["ticker"].isin(tick))]

    def cons(g, d):
        x = g[(g["GradeDate"] <= d) & (g["GradeDate"] > d - pd.Timedelta(days=window))]
        if x.empty:
            return np.nan
        last = x.sort_values("GradeDate").groupby("Firm").tail(1)
        return float(last["currentPriceTarget"].median()) if len(last) >= min_firms else np.nan

    d0 = pd.Timestamp(asof_ts) + pd.Timedelta(hours=23, minutes=59)
    out = {}
    for t, g in h.groupby("ticker"):
        c0, c1 = cons(g, d0), cons(g, d0 - pd.Timedelta(days=lag_days))
        out[t] = (c0 / c1 - 1) if c0 and c1 and np.isfinite(c0) and np.isfinite(c1) else np.nan
    return pd.Series(out, dtype=float).reindex(tick)


def residualize(y, X):
    """OLS residual of y on the columns of X (cross-sectional, rows where y is present); NaN elsewhere."""
    d = pd.concat([y.rename("_y"), X], axis=1).dropna(subset=["_y"])
    d = d.fillna(0.0)
    if len(d) < X.shape[1] + 5:
        return y - y.mean(), None
    A = np.column_stack([np.ones(len(d)), d[X.columns].values])
    beta, *_ = np.linalg.lstsq(A, d["_y"].values, rcond=None)
    r = pd.Series(d["_y"].values - A @ beta, index=d.index)
    return r.reindex(y.index), beta


def v6_signals(df, month, class_weights=None):
    """forecast_gap (engine/forecast_ledger.gap_signal for `month`, residualized on momentum_12_1, ret_1m, target_revision,
    analyst_upside, then z-scored only across names WITH forecasts) and ripple_residual (raw_data/ripple/residual.json,
    residualized on momentum_12_1 and customer_spillover). Missing -> 0 and a data-gap flag. Returns diagnostics."""
    from util import load_json as _lj
    diag = {"forecast_month": month, "n_forecasts": 0, "gap_mom_corr": None, "ripple_n": 0, "ripple_mom_corr": None}
    df["forecast_gap_raw"] = np.nan
    df["forecast_gap"] = 0.0
    df["ripple_residual_raw"] = np.nan
    df["ripple_residual"] = 0.0
    if month:
        try:
            import forecast_ledger as FL
            g = FL.gap_signal(month, class_weights)
            raw = pd.Series({t: v["gap_raw"] for t, v in g.items() if t in df.index}, dtype=float)
            if len(raw) >= 5:
                df.loc[raw.index, "forecast_gap_raw"] = raw
                diag["n_forecasts"] = int(len(raw))
                mom = df.loc[raw.index, "momentum_12_1_raw"]
                if mom.notna().sum() > 4 and raw.std() > 0:
                    diag["gap_mom_corr"] = round(float(raw.corr(mom)), 4)
                X = df.loc[raw.index, ["momentum_12_1", "ret_1m", "target_revision", "analyst_upside"]].astype(float)
                res, _b = residualize(raw, X)
                df.loc[raw.index, "forecast_gap"] = winsor_z(res).values
        except Exception as e:
            diag["error"] = repr(e)[:200]
    rr = (_lj(RAW / "ripple" / "residual.json", {}) or {}).get("tickers", {})
    rs = pd.Series({t: v.get("residual") for t, v in rr.items() if t in df.index and v.get("residual")}, dtype=float)
    if len(rs) >= 5:
        df.loc[rs.index, "ripple_residual_raw"] = rs
        diag["ripple_n"] = int(len(rs))
        diag["ripple_mom_corr"] = round(float(rs.corr(df.loc[rs.index, "momentum_12_1_raw"])), 4) if rs.std() > 0 else None
        res, _b = residualize(rs, df.loc[rs.index, ["momentum_12_1", "customer_spillover"]].astype(float))
        df.loc[rs.index, "ripple_residual"] = winsor_z(res).values
    elif len(rs):
        df.loc[rs.index, "ripple_residual_raw"] = rs
        df.loc[rs.index, "ripple_residual"] = np.clip(rs / (rs.abs().max() or 1), -1, 1).values
        diag["ripple_n"] = int(len(rs))
    return diag


def compute_features(asof=None, prices=None, graph=None, status=None, cluster_cut=0.5, month=None, class_weights=None):
    graph = graph or load_json(RAW / "graph.json", {})
    status = status or (load_json(STATUS, {}) or {}).get("tickers", {})
    universe = list(graph["universe"])
    prices = prices if prices is not None else load_prices(asof, include_benchmarks=True)
    asof_ts = prices.index[-1]
    pu = prices.reindex(columns=universe)      # universe tickers without price data stay as all-NaN columns (flagged as data gaps)
    tick = list(pu.columns)

    mom = momentum_12_1(pu, tick)
    r1m = ret_1m(pu, tick)
    spill, ncust = customer_spillover(graph, r1m, tick)

    ups, nan_, gm, om, rg = {}, {}, {}, {}, {}
    for t in tick:
        s = status.get(t, {})
        a = s.get("analyst") or {}
        u, n = a.get("upside_pct"), a.get("n_analysts") or 0
        ups[t] = (np.clip(u, -30, 60) * (n / (n + 5.0))) if u is not None else np.nan
        nan_[t] = n
        gm[t] = s.get("gross_margin_pct")
        om[t] = s.get("operating_margin_pct")
        rg[t] = min(s["revenue_growth_pct"], 100.0) if s.get("revenue_growth_pct") is not None else np.nan
    ups, gm, om, rg = (pd.Series(x, dtype=float) for x in (ups, gm, om, rg))

    df = pd.DataFrame(index=tick)
    df["analyst_upside_raw"] = ups
    df["momentum_12_1_raw"] = mom
    df["ret_1m"] = r1m
    df["customer_spillover_raw"] = spill
    df["n_customers"] = ncust
    df["quality_raw"] = pd.concat([winsor_z(gm), winsor_z(om), winsor_z(rg)], axis=1).mean(axis=1)
    df["analyst_upside"] = winsor_z(ups)
    df["momentum_12_1"] = winsor_z(mom)
    df["customer_spillover"] = winsor_z(spill)
    df["quality"] = winsor_z(df["quality_raw"])
    df["target_revision_raw"] = target_revision(tick, asof_ts)
    df["target_revision"] = winsor_z(df["target_revision_raw"]).fillna(0.0)
    df["llm_conviction"] = 0.0
    df.attrs["v6"] = v6_signals(df, month, class_weights)

    earn = earnings_flags(tick, asof_ts)
    ins = insider_net_buying(tick)
    df["event_risk"] = [t in earn for t in tick]
    df["earnings_date"] = [earn.get(t) for t in tick]
    df["insider_net_buy"] = [ins.get(t) for t in tick]
    df["insider_bonus"] = [INSIDER_BONUS if (ins.get(t) or 0) > 0 else 0.0 for t in tick]
    df["price"] = pu.ffill().iloc[-1]
    df["has_price"] = pu.iloc[-5:].notna().any(axis=0) & df["price"].notna()
    df["n_obs_252"] = pu.iloc[-252:].notna().sum()
    # correlation cluster label (average linkage on 1-corr over the full universe)
    import sizing
    c = pu.pct_change(fill_method=None).iloc[-252:].corr()
    cl, _m = sizing.compute_clusters(c, cluster_cut)
    df["cluster"] = [cl.get(t) for t in tick]
    sec_exists = (RAW / "sec_signals.json").exists()
    ev_exists = (RAW / "events.json").exists()
    evd = (load_json(RAW / "events.json", {}) or {}).get("tickers", {}) if ev_exists else {}
    gaps = []
    for t in tick:
        g, s = [], status.get(t) or {}
        if not df.loc[t, "has_price"]:
            g.append("no_price_data")
        elif df.loc[t, "n_obs_252"] < 150:
            g.append(f"short_history({int(df.loc[t, 'n_obs_252'])}d)")
        if np.isnan(ups.get(t, np.nan)):
            g.append("no_analyst_data")
        miss = [nm for nm, ser in (("gross_margin", gm), ("op_margin", om), ("rev_growth", rg)) if np.isnan(ser.get(t, np.nan))]
        if miss:
            g.append("no_" + "+".join(miss))
        if sec_exists and t not in ins:
            g.append("no_sec_data")
        if ev_exists and not (evd.get(t) or {}).get("next_earnings"):
            g.append("no_earnings_date")
        if month and pd.isna(df.loc[t, "forecast_gap_raw"]):
            g.append("no_forecast")
        gaps.append(";".join(g))
    df["data_gaps"] = gaps
    df["price_date"] = str(asof_ts.date())
    df.index.name = "ticker"
    return df


def write_features(df, ctx, asof_date):
    p = ctx.out_dir / f"features_{asof_date}.csv"
    df.to_csv(p, encoding="utf-8")
    return p


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--asof", default=None)
    add_ctx_args(ap)
    a = ap.parse_args()
    ctx = ctx_from(a)
    f = compute_features(a.asof)
    p = write_features(f, ctx, f["price_date"].iloc[0])
    log("wrote", p)
    log(f[["analyst_upside", "momentum_12_1", "customer_spillover", "quality", "event_risk", "insider_bonus"]].round(2).to_string())
