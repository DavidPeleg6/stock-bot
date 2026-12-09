"""Stocky v6: market-implied reference probabilities q for the forecast ledger.

  implied_move(t, asof, horizon_end) : yfinance option chain, first expiry >= horizon_end, ATM call+put mid;
                                       straddle/spot = m (to expiry), scaled to the horizon by sqrt(days_h/days_exp);
                                       sigma_h = m / sqrt(2/pi). Cached raw_data/options/<asof>/<T>.json. None if no chain.
  hist_vol(t, asof, horizon_end)     : 63-day realized daily vol * sqrt(trading days to horizon) (fallback)
  digital(t, asof, horizon_end, K)   : call-spread digital P(S_T > K) from the cached chain where strikes allow (A2)
  p_return_above(x, sigma_h)         : Phi(-x/sigma_h) (zero drift)
  beat_base_rate(t)                  : trailing 8-quarter EPS beat rate, shrunk to 0.72 (A3: never 0.5)
  revision_base_rate(t)              : share of past month-ends with a positive 30-day consensus-PT change (analyst_history.parquet)
  market_q(question)                 : (q, src) for a question dict from forecast_ledger.build_questions
asof is always the last price date in price_data.json, never date.today().
CLI: python engine/market_implied.py --snapshot [--tickers A B]   (A2 daily point-in-time snapshot -> raw_data/options/history.jsonl)
     python engine/market_implied.py --show NVDA
"""
import argparse, json, math, sys, time, warnings
from datetime import date, datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

warnings.filterwarnings("ignore", category=DeprecationWarning)
warnings.filterwarnings("ignore", category=FutureWarning)

sys.path.insert(0, str(Path(__file__).resolve().parent))
from util import RAW, ROOT, load_json, save_json, load_prices, log  # noqa: E402

OPT = RAW / "options"
EARN_CACHE = RAW / "forecasts" / "earnings"
SLEEP = 0.3
BEAT_DEFAULT = 0.72
REV_DEFAULT = 0.5
_PX = {}
_EARN = {}


def _phi(x):
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def prices():
    if "px" not in _PX:
        _PX["px"] = load_prices(None, include_benchmarks=True)
    return _PX["px"]


def last_price_date():
    return str(prices().index[-1].date())


def _d(x):
    return x if isinstance(x, date) else datetime.strptime(str(x)[:10], "%Y-%m-%d").date()


def _bdays(a, b):
    return max(1, int(np.busday_count(_d(a), _d(b))))


# ------------------------------------------------------------------ option chains
def _mid(bid, ask):
    try:
        bid, ask = float(bid), float(ask)
    except (TypeError, ValueError):
        return None
    if not (bid > 0 and ask > 0 and ask >= bid):
        return None
    m = (bid + ask) / 2
    return m if (ask - bid) <= 0.5 * m else None


def fetch_chain(t, asof, horizon_end, refresh=False):
    """Cached chain summary for the first expiry >= horizon_end (or {'none': reason})."""
    f = OPT / str(asof) / f"{t}.json"
    key = str(horizon_end)
    cached = load_json(f, {}) or {}
    if key in cached and not refresh:
        return cached[key]
    res = {"none": "error"}
    try:
        import yfinance as yf
        tk = yf.Ticker(t)
        exps = list(tk.options or [])
        time.sleep(SLEEP)
        later = [e for e in exps if e >= str(horizon_end)]
        if not exps:
            res = {"none": "no_options"}
        elif not later:
            res = {"none": "no_expiry_after_horizon", "expiries": exps[-3:]}
        else:
            exp = later[0]
            ch = tk.option_chain(exp)
            time.sleep(SLEEP)
            px = prices()
            spot = float(px[t].dropna().iloc[-1]) if t in px.columns and px[t].notna().any() else None
            calls, puts = ch.calls, ch.puts
            if spot is None or calls.empty or puts.empty:
                res = {"none": "empty_chain"}
            else:
                def rows(df):
                    out = []
                    for _, r in df.iterrows():
                        k = float(r["strike"])
                        if 0.5 * spot <= k <= 1.6 * spot:
                            out.append([k, _mid(r.get("bid"), r.get("ask")), float(r.get("impliedVolatility") or 0) or None])
                    return out
                res = {"expiry": exp, "spot": round(spot, 4), "calls": rows(calls), "puts": rows(puts),
                       "fetched_at": datetime.now().isoformat(timespec="seconds")}
    except Exception as e:
        res = {"none": f"error: {repr(e)[:120]}"}
    cached[key] = res
    try:
        save_json(f, cached, indent=None)
    except Exception:
        pass
    return res


def _atm(chain):
    spot = chain["spot"]
    c = {k: m for k, m, _ in chain["calls"] if m}
    p = {k: m for k, m, _ in chain["puts"] if m}
    common = sorted(set(c) & set(p), key=lambda k: abs(k - spot))
    if not common:
        return None
    k = common[0]
    ivs = [iv for kk, _, iv in chain["calls"] + chain["puts"] if kk == k and iv]
    return {"strike": k, "call": c[k], "put": p[k], "straddle": c[k] + p[k], "atm_iv": float(np.mean(ivs)) if ivs else None}


def implied_move(t, asof, horizon_end):
    """-> dict(m_exp, sigma_h, expiry, src) or None."""
    ch = fetch_chain(t, asof, horizon_end)
    if not ch or ch.get("none"):
        return None
    a = _atm(ch)
    if not a:
        return None
    m_exp = a["straddle"] / ch["spot"]
    d_h = max(1, (_d(horizon_end) - _d(asof)).days)
    d_e = max(d_h, (_d(ch["expiry"]) - _d(asof)).days)
    m_h = m_exp * math.sqrt(d_h / d_e)
    return {"m_exp": round(m_exp, 5), "m_h": round(m_h, 5), "sigma_h": round(m_h / math.sqrt(2 / math.pi), 5), "expiry": ch["expiry"],
            "atm_iv": a["atm_iv"], "src": f"options:{ch['expiry']}"}


def hist_vol(t, asof, horizon_end, window=63):
    px = prices()
    if t not in px.columns:
        return None
    s = px[t].loc[: pd.Timestamp(asof)].dropna().iloc[-window - 1:]
    r = s.pct_change().dropna()
    if len(r) < 20:
        return None
    return float(r.std(ddof=1) * math.sqrt(_bdays(asof, horizon_end)))


def sigma_h(t, asof, horizon_end):
    """(sigma over the horizon, src)."""
    im = implied_move(t, asof, horizon_end)
    if im and im["sigma_h"] > 0:
        return im["sigma_h"], im["src"]
    hv = hist_vol(t, asof, horizon_end)
    return (hv, "hist_vol_63d") if hv else (None, "none")


def sigma_rel(t, asof, horizon_end, bench="SPY"):
    """Vol of (r_t - r_spy) over the horizon from 252d daily returns (historical)."""
    px = prices()
    if t not in px.columns or bench not in px.columns:
        return None
    r = px[[t, bench]].loc[: pd.Timestamp(asof)].iloc[-253:].pct_change().dropna()
    if len(r) < 60:
        return None
    return float((r[t] - r[bench]).std(ddof=1) * math.sqrt(_bdays(asof, horizon_end)))


def digital(t, asof, horizon_end, K):
    """Call-spread digital P(S_T > K) (risk-neutral, undiscounted) from the two strikes around K; None if not possible."""
    ch = fetch_chain(t, asof, horizon_end)
    if not ch or ch.get("none"):
        return None
    c = sorted((k, m) for k, m, _ in ch["calls"] if m)
    lo = [x for x in c if x[0] <= K]
    hi = [x for x in c if x[0] > K]
    if not lo or not hi:
        return None
    (k1, c1), (k2, c2) = lo[-1], hi[0]
    if k2 - k1 > 0.15 * ch["spot"]:
        return None
    p = (c1 - c2) / (k2 - k1)
    return float(np.clip(p, 0.01, 0.99)) if np.isfinite(p) and 0 < p < 1.2 else None


def p_return_above(x, sig):
    if not sig or sig <= 0:
        return 0.5
    return _phi(-x / sig)


# ------------------------------------------------------------------ earnings / analyst base rates
def earnings_table(t, max_age_days=7):
    """yfinance earnings_dates cached under raw_data/forecasts/earnings/<T>.json (refreshed weekly)."""
    if t in _EARN:
        return _EARN[t]
    f = EARN_CACHE / f"{t}.json"
    c = load_json(f)
    if c and (datetime.now() - datetime.fromisoformat(c["fetched_at"])).days < max_age_days:
        _EARN[t] = c["rows"]
        return c["rows"]
    rows = []
    try:
        import yfinance as yf
        ed = yf.Ticker(t).get_earnings_dates(limit=16)
        time.sleep(SLEEP)
        if ed is not None:
            for d, r in ed.iterrows():
                rows.append({"date": str(pd.Timestamp(d).date()), "est": None if pd.isna(r.get("EPS Estimate")) else float(r["EPS Estimate"]),
                             "rep": None if pd.isna(r.get("Reported EPS")) else float(r["Reported EPS"]),
                             "surprise_pct": None if pd.isna(r.get("Surprise(%)")) else float(r["Surprise(%)"])})
        save_json(f, {"ticker": t, "fetched_at": datetime.now().isoformat(timespec="seconds"), "rows": rows}, indent=None)
    except Exception:
        rows = (c or {}).get("rows", [])
    _EARN[t] = rows
    return rows


def beat_base_rate(t, asof=None, k=8, prior_n=4):
    asof = str(asof or last_price_date())
    rows = [r for r in earnings_table(t) if r["date"] <= asof and r["rep"] is not None and r["est"] is not None][:k]
    if not rows:
        return BEAT_DEFAULT, "default_0.72"
    beats = sum(1 for r in rows if r["rep"] > r["est"])
    return round((beats + BEAT_DEFAULT * prior_n) / (len(rows) + prior_n), 4), f"trailing_{len(rows)}q_beat_rate"


def earnings_move(t, asof=None, k=8):
    """Mean absolute 1-day close-to-close move after the last k earnings dates (price data); None if unknown."""
    asof = str(asof or last_price_date())
    px = prices()
    if t not in px.columns:
        return None
    s = px[t].dropna()
    mv = []
    for r in [r for r in earnings_table(t) if r["date"] <= asof][:k]:
        d = pd.Timestamp(r["date"])
        before = s.loc[: d - pd.Timedelta(days=1)]
        after = s.loc[d + pd.Timedelta(days=1):]
        if len(before) and len(after):
            mv.append(abs(after.iloc[0] / before.iloc[-1] - 1))
    return float(np.mean(mv)) if mv else None


_AH = {}


def _analyst_hist():
    if "h" not in _AH:
        f = RAW / "analyst_history.parquet"
        h = pd.read_parquet(f) if f.exists() else pd.DataFrame(columns=["ticker", "GradeDate", "Firm", "currentPriceTarget"])
        _AH["h"] = h[h["currentPriceTarget"] > 0] if len(h) else h
    return _AH["h"]


def consensus_pt(t, d, window=120, min_firms=3):
    h = _analyst_hist()
    g = h[h["ticker"] == t]
    d = pd.Timestamp(d) + pd.Timedelta(hours=23, minutes=59)
    x = g[(g["GradeDate"] <= d) & (g["GradeDate"] > d - pd.Timedelta(days=window))]
    if x.empty:
        return None
    last = x.sort_values("GradeDate").groupby("Firm").tail(1)
    return float(last["currentPriceTarget"].median()) if len(last) >= min_firms else None


def pt_change(t, d, lag_days=30):
    c0, c1 = consensus_pt(t, d), consensus_pt(t, pd.Timestamp(d) - pd.Timedelta(days=lag_days))
    return (c0 / c1 - 1) if c0 and c1 else None


def revision_base_rate(t, asof=None, months=24, prior_n=6):
    asof = pd.Timestamp(asof or last_price_date())
    vals = []
    for i in range(1, months + 1):
        d = (asof - pd.DateOffset(months=i)).normalize()
        v = pt_change(t, d)
        if v is not None and v != 0:
            vals.append(v > 0)
    if not vals:
        return REV_DEFAULT, "default_0.5"
    return round((sum(vals) + REV_DEFAULT * prior_n) / (len(vals) + prior_n), 4), f"pt_rev_rate_{len(vals)}m"


# ------------------------------------------------------------------ q per question
def market_q(q):
    """q: question dict (ticker, class, threshold, asof, end_date). -> (q, src)."""
    t, cls, asof, end = q["ticker"], q["class"].replace("_reask", ""), q["asof"], q["end_date"]
    if cls == "beat_spy":
        return 0.5, "drift0_relative"
    if cls in ("ret_up", "tail_up", "tail_dn"):
        x = float(q.get("threshold") or 0.0) + float(q.get("x_offset") or 0.0)
        spot = q.get("spot")
        sig = q.get("sigma_h")
        q_norm = p_return_above(x, sig)
        if spot and not q.get("x_offset"):
            dg = digital(t, asof, end, spot * (1 + x))
            # sanity (2026-12-09 pilot: thin chains gave ATM digitals of 0.25): use the digital only near the normal-model value
            if dg is not None and abs(dg - q_norm) <= 0.12:
                return (round(dg, 4), "options_digital") if cls != "tail_dn" else (round(1 - dg, 4), "options_digital")
        sig = q.get("sigma_h")
        p_up = p_return_above(x, sig)
        return (round(p_up, 4), f"normal0:{q.get('sigma_src')}") if cls != "tail_dn" else (round(1 - p_up, 4), f"normal0:{q.get('sigma_src')}")
    if cls == "eps_beat":
        return beat_base_rate(t, asof)
    if cls == "pt_rev_up":
        return revision_base_rate(t, asof)
    return 0.5, "uninformed"


# ------------------------------------------------------------------ A2 daily snapshot
def snapshot(tickers, asof=None):
    """ATM IV and straddle implied move at the expiry nearest 30 calendar days, appended to raw_data/options/history.jsonl."""
    asof = asof or last_price_date()
    out = OPT / "history.jsonl"
    done = set()
    if out.exists():
        for ln in out.read_text(encoding="utf-8").splitlines():
            try:
                r = json.loads(ln)
                if r.get("asof") == asof:
                    done.add(r["ticker"])
            except Exception:
                pass
    import yfinance as yf
    target = _d(asof) + timedelta(days=30)
    n = 0
    with out.open("a", encoding="utf-8") as f:
        for t in tickers:
            if t in done:
                continue
            row = {"asof": asof, "ticker": t, "taken_at": datetime.now().isoformat(timespec="seconds")}
            try:
                exps = list(yf.Ticker(t).options or [])
                time.sleep(SLEEP)
                if not exps:
                    row["none"] = "no_options"
                else:
                    exp = min(exps, key=lambda e: abs((_d(e) - target).days))
                    ch = fetch_chain(t, asof, exp)     # cached under this expiry key
                    a = _atm(ch) if ch and not ch.get("none") else None
                    if a:
                        days = max(1, (_d(ch["expiry"]) - _d(asof)).days)
                        row.update({"expiry": ch["expiry"], "days": days, "spot": ch["spot"], "atm_strike": a["strike"],
                                    "straddle_move": round(a["straddle"] / ch["spot"], 5), "atm_iv": a["atm_iv"],
                                    "move_30d": round(a["straddle"] / ch["spot"] * math.sqrt(30 / days), 5)})
                    else:
                        row["none"] = (ch or {}).get("none") or "no_atm_quotes"
            except Exception as e:
                row["none"] = f"error: {repr(e)[:100]}"
            f.write(json.dumps(row) + "\n")
            n += 1
    return n


def snapshot_set(limit=80):
    """Holdings + the latest forecast set (questions files), at most `limit` names."""
    cur = load_json(ROOT / "monthly_recommendations" / "current.json", {}) or {}
    names = [p["ticker"] for p in cur.get("positions", [])]
    qf = sorted((RAW / "forecasts").glob("questions_*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    for f in qf[:2]:
        for q in (load_json(f, {}) or {}).get("questions", []):
            names.append(q["ticker"])
    return list(dict.fromkeys(names))[:limit]


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--snapshot", action="store_true")
    ap.add_argument("--tickers", nargs="*")
    ap.add_argument("--show", default=None)
    ap.add_argument("--horizon", default=None)
    a = ap.parse_args()
    try:
        if a.snapshot:
            tk = a.tickers or snapshot_set()
            n = snapshot(tk)
            log(f"[market_implied] snapshot {last_price_date()}: {n} new rows for {len(tk)} names -> {OPT / 'history.jsonl'}")
        if a.show:
            asof = last_price_date()
            hz = a.horizon or str((pd.Timestamp(asof) + pd.offsets.MonthEnd(1)).date())
            log(json.dumps({"asof": asof, "horizon": hz, "implied": implied_move(a.show, asof, hz), "hist": hist_vol(a.show, asof, hz),
                            "sigma_rel": sigma_rel(a.show, asof, hz), "beat": beat_base_rate(a.show, asof),
                            "rev": revision_base_rate(a.show, asof), "earn_move": earnings_move(a.show, asof)}, indent=1, default=str))
    except Exception as e:     # never crash cron
        log(f"[market_implied] failed: {e!r}")
    sys.exit(0)
