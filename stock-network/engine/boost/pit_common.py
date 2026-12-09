"""Point-in-time helpers for the boost jobs (pit_replay, distill, question_types). Claude, 2026-12-09.

Everything here sees ONLY data dated on or before `asof`:
  * prices: raw_data/price_data.json truncated at asof (closes are final after the close of asof)
  * analyst consensus: raw_data/analyst_history.parquet rows with GradeDate <= asof (market_implied.consensus_pt)
  * earnings: yfinance earnings table rows dated <= asof for history; the next report date inside the window is a
    scheduled date companies publish ahead of time (the only forward-looking field, and it carries no outcome)
  * graph: counterparty tickers and link TYPE only (no hypotheses, stats or source text: those were researched later)
Nothing reads status.json, fundamentals, news, notes or options chains (all of those are "as of today").
Options are switched off (MI.implied_move / MI.digital -> None) so q comes from historical vol and base rates.
"""
from __future__ import annotations

import json
import math
import sys
from pathlib import Path

import numpy as np
import pandas as pd

ENGINE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ENGINE))
from util import RAW, load_json, month_end, prev_month  # noqa: E402
import market_implied as MI  # noqa: E402

# No options history exists for past dates: force the historical-vol / base-rate branch of market_q.
MI.implied_move = lambda *a, **k: None
MI.digital = lambda *a, **k: None

PIT_DIR = RAW / "forecasts" / "pit"
CLASSES = ["ret_up", "beat_spy", "tail_up", "tail_dn", "eps_beat", "pt_rev_up"]


def last_close_on(s: pd.Series, d) -> float | None:
    x = s.loc[: pd.Timestamp(d)].dropna()
    return float(x.iloc[-1]) if len(x) else None


def window(month):
    return str(month_end(prev_month(month))), str(month_end(month))


def graph_neighbours():
    g = load_json(RAW / "graph.json", {}) or {}
    nb, names = {}, {}
    for t, n in (g.get("nodes") or {}).items():
        names[t] = {"company": n.get("company"), "industry": n.get("industry"), "sector": n.get("sector")}
    for e in g.get("edges") or []:
        a, b, ty = e.get("from"), e.get("to"), e.get("type")
        nb.setdefault(a, []).append((b, ty))
        nb.setdefault(b, []).append((a, ty))
    return nb, names


def price_features(t, asof, px=None) -> dict | None:
    px = MI.prices() if px is None else px
    if t not in px.columns:
        return None
    s = px[t].loc[: pd.Timestamp(asof)].dropna()
    if len(s) < 130:
        return None
    spy = px["SPY"].loc[: pd.Timestamp(asof)].dropna() if "SPY" in px.columns else None
    r = s.pct_change().dropna()
    last = float(s.iloc[-1])

    def ret(n):
        return float(s.iloc[-1] / s.iloc[-n - 1] - 1) if len(s) > n else None

    def sret(n):
        return float(spy.iloc[-1] / spy.iloc[-n - 1] - 1) if spy is not None and len(spy) > n else None

    hi = float(s.iloc[-252:].max())
    f = {"ret_1m": ret(21), "ret_3m": ret(63), "ret_6m": ret(126), "ret_12m": ret(252),
         "rel_1m": None, "rel_3m": None, "vol_1m": float(r.iloc[-21:].std() * math.sqrt(252)),
         "vol_3m": float(r.iloc[-63:].std() * math.sqrt(252)), "dist_52w_high": last / hi - 1,
         "max_dd_3m": float((s.iloc[-63:] / s.iloc[-63:].cummax() - 1).min())}
    if f["ret_1m"] is not None and sret(21) is not None:
        f["rel_1m"] = f["ret_1m"] - sret(21)
    if f["ret_3m"] is not None and sret(63) is not None:
        f["rel_3m"] = f["ret_3m"] - sret(63)
    return {k: (None if v is None or not np.isfinite(v) else round(v, 5)) for k, v in f.items()}


def neighbour_features(t, asof, nb, px=None) -> dict:
    px = MI.prices() if px is None else px
    rs = {}
    for o, ty in nb.get(t, []):
        if o in px.columns:
            s = px[o].loc[: pd.Timestamp(asof)].dropna()
            if len(s) > 22:
                rs.setdefault(ty or "other", []).append(float(s.iloc[-1] / s.iloc[-22] - 1))
    allr = [x for v in rs.values() for x in v]
    return {"n_links": len(nb.get(t, [])), "nb_ret_1m": round(float(np.mean(allr)), 5) if allr else None,
            "nb_ret_1m_by_type": {k: round(float(np.mean(v)), 4) for k, v in rs.items()}}


def earnings_pit(t, asof, end):
    rows = MI.earnings_table(t, max_age_days=30)
    past = [r for r in rows if r["date"] <= str(asof) and r["rep"] is not None and r["est"] is not None][:8]
    nxt = sorted(r["date"] for r in rows if str(asof) < r["date"] <= str(end))
    return {"history": [{"date": r["date"], "est": r["est"], "rep": r["rep"], "surprise_pct": r["surprise_pct"]} for r in past],
            "next_in_window": nxt[0] if nxt else None}


def analyst_pit(t, asof):
    c = MI.consensus_pt(t, asof)
    ch = MI.pt_change(t, asof)
    return {"consensus_pt": None if c is None else round(c, 2), "pt_change_30d": None if ch is None else round(ch, 4)}


def make_questions(month, t, px=None):
    """Same classes, thresholds and q rules as forecast_ledger.make_questions, but strictly point in time."""
    start, end = window(month)
    px = MI.prices() if px is None else px
    if t not in px.columns:
        return []
    spot = last_close_on(px[t], start)
    if spot is None:
        return []
    sig = MI.hist_vol(t, start, end)
    src = "hist_vol_63d" if sig else "none"
    base = {"month": month, "ticker": t, "asof": start, "start_date": start, "end_date": end, "resolve_by": end,
            "spot": round(spot, 4), "sigma_h": None if sig is None else round(sig, 5), "sigma_src": src}
    win = f"from the close of {start} to the close of the last trading day on/before {end}"
    qs = []

    def add(cls, text, **kw):
        q = dict(base, qid=f"PIT|{month}|{t}|{cls}", **{"class": cls, "text": text}, **kw)
        q["market_q"], q["market_q_src"] = MI.market_q(q)
        qs.append(q)

    add("ret_up", f"Will {t} close higher {win}?", threshold=0.0)
    add("beat_spy", f"Will {t}'s price return beat SPY's {win}?", threshold=0.0)
    if sig:
        add("tail_up", f"Will {t} rise more than {sig:+.1%} (one sigma) {win}?", threshold=round(sig, 5))
        add("tail_dn", f"Will {t} fall more than {sig:.1%} (one sigma) {win}?", threshold=round(-sig, 5))
    e = earnings_pit(t, start, end)
    if e["next_in_window"]:
        add("eps_beat", f"Will {t} report EPS above the consensus estimate at its earnings on ~{e['next_in_window']}?",
            threshold=0.0, earnings_date=e["next_in_window"])
    if MI.consensus_pt(t, start) is not None:
        add("pt_rev_up", f"Will {t}'s analyst consensus price target be higher at {end} than 30 days earlier?", threshold=0.0)
    return qs


def resolve(q, px=None):
    """-> 1/0/None using data after the window (only called after the window closed)."""
    px = MI.prices() if px is None else px
    t, cls, start, end = q["ticker"], q["class"], q["start_date"], q["end_date"]
    if cls in ("ret_up", "beat_spy", "tail_up", "tail_dn"):
        if pd.Timestamp(end) > px.index.max():
            return None
        a, b = last_close_on(px[t], start), last_close_on(px[t], end)
        if not a or not b:
            return None
        r = b / a - 1
        if cls == "ret_up":
            return int(r > 0)
        if cls == "beat_spy":
            sa, sb = last_close_on(px["SPY"], start), last_close_on(px["SPY"], end)
            return int(r > sb / sa - 1)
        if cls == "tail_up":
            return int(r > q["threshold"])
        return int(r < q["threshold"])
    if cls == "eps_beat":
        for r in MI.earnings_table(t, max_age_days=30):
            if r["date"] >= q.get("earnings_date", "9999") and r["rep"] is not None and r["est"] is not None:
                return int(r["rep"] > r["est"])
        return None
    if cls == "pt_rev_up":
        ch = MI.pt_change(t, end)
        return None if ch is None or ch == 0 else int(ch > 0)
    return None


def realized_return(t, month, px=None):
    px = MI.prices() if px is None else px
    start, end = window(month)
    a, b = last_close_on(px[t], start), last_close_on(px[t], end)
    return None if not a or not b else b / a - 1


def feature_row(q, nb, px=None) -> dict:
    """Numeric PIT features for one question (used by distill and question_types)."""
    t, asof = q["ticker"], q["asof"]
    pf = price_features(t, asof, px) or {}
    nf = neighbour_features(t, asof, nb, px)
    an = analyst_pit(t, asof)
    f = {**{k: pf.get(k) for k in ("ret_1m", "ret_3m", "ret_6m", "ret_12m", "rel_1m", "rel_3m", "vol_1m", "vol_3m",
                                   "dist_52w_high", "max_dd_3m")},
         "n_links": nf["n_links"], "nb_ret_1m": nf["nb_ret_1m"], "pt_change_30d": an["pt_change_30d"],
         "market_q": q.get("market_q"), "sigma_h": q.get("sigma_h")}
    for c in CLASSES:
        f[f"cls_{c}"] = int(q["class"].replace("_reask", "") == c)
    return f
