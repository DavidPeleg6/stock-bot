"""Stocky v6: ripple engine. Predict the multi-hop impact of fresh events through raw_data/graph.json and keep the part
the market has not priced yet.

Files raw_data/ripple/: events.jsonl, predictions.jsonl (append-only), scores.json, residual.json.
  detect(asof)      events from raw_data/alerts/<date>.json (|move| > 5 %, or volume >= 2.5x), sec_signals.json recent 8-Ks with items
                    5.02 / 1.01 / 1.02, events.json last_earnings today/yesterday; news.json headlines attached as context.
                    event_id = sha1(ticker|date|kind); held names first, then |move| x graph degree; max 8 per day.
  neighborhood(t)   BFS over graph edges, 2 hops, hop 2 only through strong edges, <= 25 nodes.
  predict(event)    one LLM call (slot hy4 = Nous Hy4 by default since 2026-12-14; claude-opus if asked): per neighbour sign, expected 20-trading-day excess return vs SPY (bps),
                    priced_fraction_so_far, confidence, causal chain. "Already priced" uses closes BEFORE the prediction (A4).
  residual(asof)    sum conf * pred * (1 - priced) * 0.5**(age/10) minus realized excess since the prediction; never flips sign.
  score(asof)       predictions >= 20 trading days old: sign hit rate and rank IC by hop and slot; ripple_sign rows for the tournament (q = 0.5).
CLI: python engine/ripple.py --detect --predict | --residual | --score   [--asof D] [--slot S] [--max-events N] [--dry-run]
"""
import argparse, hashlib, json, os, sys, traceback, warnings
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

warnings.filterwarnings("ignore", category=DeprecationWarning)

sys.path.insert(0, str(Path(__file__).resolve().parent))
from util import RAW, ROOT, STATUS, load_json, save_json, load_prices, log  # noqa: E402

RIP = Path(os.environ.get("STOCKNET_RIPPLE_DIR") or (RAW / "ripple"))
EVENTS, PREDS = RIP / "events.jsonl", RIP / "predictions.jsonl"
STRONG = {"critical", "strong"}
ITEMS = {"5.02": "officer/director change", "1.01": "material agreement", "1.02": "termination of material agreement"}
HORIZON = 20


def _jl(p):
    out = []
    if Path(p).exists():
        for ln in Path(p).read_text(encoding="utf-8").splitlines():
            try:
                out.append(json.loads(ln))
            except Exception:
                pass
    return out


def _append(p, rows):
    RIP.mkdir(parents=True, exist_ok=True)
    with Path(p).open("a", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False, default=str) + "\n")


def _eid(t, d, kind):
    return hashlib.sha1(f"{t}|{d}|{kind}".encode()).hexdigest()[:12]


def _degree(graph):
    deg = {}
    for e in graph.get("edges", []):
        for k in ("from", "to"):
            deg[e[k]] = deg.get(e[k], 0) + 1
    return deg


def _held():
    cur = load_json(ROOT / "monthly_recommendations" / "current.json", {}) or {}
    return {p["ticker"] for p in cur.get("positions", [])}


def detect(asof=None, max_events=8):
    px = load_prices(None, include_benchmarks=True)
    asof = asof or str(px.index[-1].date())
    prev = str(px.loc[: pd.Timestamp(asof) - pd.Timedelta(days=1)].index[-1].date())
    graph = load_json(RAW / "graph.json", {}) or {}
    uni = set(graph.get("universe") or [])
    deg, held = _degree(graph), _held()
    news = (load_json(RAW / "news.json", {}) or {}).get("tickers", {}) or {}
    seen = {e["event_id"] for e in _jl(EVENTS)}
    cands = {}

    def day_move(t, d):
        if t not in px.columns:
            return None
        s = px[t].loc[: pd.Timestamp(d)].dropna()
        return float(s.iloc[-1] / s.iloc[-2] - 1) if len(s) >= 2 else None

    def add(t, d, kind, facts, source, move):
        if t not in uni:
            return
        eid = _eid(t, d, kind)
        if eid in seen or eid in cands:
            return
        hl = [f'{str(n.get("published", ""))[:10]} {n.get("publisher")}: {n.get("title")}' for n in (news.get(t) or [])
              if str(n.get("published", ""))[:10] >= prev][:4]
        cands[eid] = {"event_id": eid, "ticker": t, "date": d, "kind": kind, "facts": facts, "source": source, "move": move,
                      "headlines": hl, "held": t in held, "degree": deg.get(t, 0), "detected_at": datetime.now().isoformat(timespec="seconds")}

    for d in (asof, prev):
        a = load_json(RAW / "alerts" / f"{d}.json", {}) or {}
        for x in a.get("alerts", []):
            mv = x.get("move_1d_pct") if x.get("move_1d_pct") is not None else x.get("move_pct")
            vol = any("volume" in str(f).lower() for f in x.get("flags", []))
            if (mv is not None and abs(mv) > 5) or vol:
                add(x["ticker"], x.get("date") or d, "price_move", "; ".join(x.get("flags", [])[:3]), f"raw_data/alerts/{d}.json",
                    None if mv is None else mv / 100)
    sec = (load_json(RAW / "sec_signals.json", {}) or {}).get("tickers", {}) or {}
    for t, v in sec.items():
        for k in v.get("recent_8k") or []:
            if str(k.get("date")) in (asof, prev):
                its = [i for i in k.get("items", []) if i in ITEMS]
                if its:
                    add(t, k["date"], "8k_" + "_".join(its), "8-K items " + ", ".join(f"{i} ({ITEMS[i]})" for i in its),
                        "SEC EDGAR 8-K (raw_data/sec_signals.json)", day_move(t, k["date"]))
    ev = (load_json(RAW / "events.json", {}) or {}).get("tickers", {}) or {}
    for t, v in ev.items():
        le = str((v or {}).get("last_earnings") or "")[:10]
        if le in (asof, prev):
            add(t, le, "earnings", f"earnings reported {le}; EPS surprise {v.get('eps_surprise_pct')}%", "raw_data/events.json (yfinance)",
                day_move(t, asof))
    ranked = sorted(cands.values(), key=lambda e: (not e["held"], -(abs(e["move"] or 0.01) * (1 + e["degree"]))))[:max_events]
    _append(EVENTS, ranked)
    log(f"[ripple] detect {asof}: {len(cands)} candidate events, {len(ranked)} kept: " + ", ".join(f'{e["ticker"]}:{e["kind"]}' for e in ranked))
    return ranked


def neighborhood(graph, t, hops=2, max_nodes=25):
    adj = {}
    for e in graph.get("edges", []):
        adj.setdefault(e["from"], []).append((e["to"], e))
        adj.setdefault(e["to"], []).append((e["from"], e))
    out, seen, frontier = [], {t}, [(t, [])]
    for h in range(1, hops + 1):
        nxt = []
        for node, path in frontier:
            for nb, e in sorted(adj.get(node, []), key=lambda x: (x[1].get("strength") not in STRONG, x[1].get("confidence") != "high")):
                if nb in seen:
                    continue
                if h >= 2 and e.get("strength") not in STRONG:
                    continue
                seen.add(nb)
                step = {"rel": f'{e["from"]}->{e["to"]}', "type": e.get("type"), "strength": e.get("strength"),
                        "hyp": (e.get("hypothesis") or e.get("role") or "")[:180]}
                out.append({"ticker": nb, "hop": h, "path": path + [step]})
                nxt.append((nb, path + [step]))
                if len(out) >= max_nodes:
                    return out
        frontier = nxt
    return out


def _ret_since(px, t, d0, d1):
    if t not in px.columns:
        return None
    s = px[t].dropna()
    a = s.loc[: pd.Timestamp(d0) - pd.Timedelta(days=1)]
    b = s.loc[: pd.Timestamp(d1)]
    return float(b.iloc[-1] / a.iloc[-1] - 1) if len(a) and len(b) else None


def predict(event, slot_id="hy4", dry_run=False):
    import llm_client as LC
    px = load_prices(None, include_benchmarks=True)
    asof = str(px.index[-1].date())       # closes up to the last price date, i.e. before this prediction
    graph = load_json(RAW / "graph.json", {}) or {}
    status = (load_json(STATUS, {}) or {}).get("tickers", {})
    nb = neighborhood(graph, event["ticker"])
    if not nb:
        return []
    spy = _ret_since(px, "SPY", event["date"], asof) or 0.0
    rows = []
    for n in nb:
        r = _ret_since(px, n["ticker"], event["date"], asof)
        rows.append({"t": n["ticker"], "name": ((status.get(n["ticker"]) or {}).get("company") or "")[:30], "hop": n["hop"],
                     "path": n["path"], "excess_ret_since_event": None if r is None else round(r - spy, 4)})
    import forecast_ledger as FL
    for r_ in rows:   # each neighbour's own deep-dive context, short
        r_["note"] = FL.note_excerpt(r_["t"], 350)
    body = {"event": {k: event.get(k) for k in ("ticker", "date", "kind", "facts", "source", "move", "headlines")},
            "event_company": (status.get(event["ticker"]) or {}).get("company"),
            "event_company_note": FL.note_excerpt(event["ticker"], 3000),
            "prices_through": asof, "neighbours": rows}
    prompt = f"""You analyse supply-chain ripple effects for a SIMULATED stock research system (paper trading only). Today is {datetime.now():%Y-%m-%d}.
An event hit {event['ticker']} on {event['date']}. Below: the event facts and primary source, and its graph neighbours (1-2 hops, with the
relationship path and hypothesis) with our Obsidian research note on the event company and a short note per neighbour, and each neighbour's return in excess of SPY from the close before the event through {asof}
(that move is ALREADY PRICED evidence). USE WEB SEARCH to confirm what the event was (filing, release, earnings) before reasoning.
For each neighbour where you see a real causal channel, predict the expected excess return vs SPY over the next 20 trading days in basis points,
the fraction of the total effect already priced so far (0-1), your confidence (0-1) and the causal chain in one sentence. Skip neighbours with no
plausible channel. Be conservative: most events move few neighbours; a zero or small prediction is fine.
Output ONLY one JSON object: {{"event_summary":"one sentence, with source","predictions":[{{"ticker":"","sign":1,"exp_excess_bps":120,"priced_fraction":0.3,"confidence":0.4,"chain":""}}]}}

DATA:
{json.dumps(body, ensure_ascii=False, separators=(",", ":"), default=str)}"""
    if dry_run:
        log(prompt[:2500])
        return []
    slot = LC.load_slots(ids=[slot_id], enabled_only=False)[0]
    obj, info = LC.ask_json(prompt, slot, tag=f"ripple_{event['ticker']}_{event['date']}", require_keys=["predictions"])
    if not obj:
        return []
    hop = {n["ticker"]: n["hop"] for n in nb}
    out = []
    now = datetime.now().isoformat(timespec="seconds")
    for p in obj.get("predictions") or []:
        t = str(p.get("ticker", "")).upper()
        if t not in hop or t not in px.columns:
            continue
        try:
            bps, pr, cf = float(p.get("exp_excess_bps")), float(p.get("priced_fraction", 0)), float(p.get("confidence", 0))
        except (TypeError, ValueError):
            continue
        sgn = int(np.sign(bps)) if bps else int(np.sign(float(p.get("sign") or 0)))
        out.append({"pred_id": hashlib.sha1(f'{event["event_id"]}|{t}|{slot["id"]}|{now}'.encode()).hexdigest()[:14],
                    "event_id": event["event_id"], "event_ticker": event["ticker"], "event_summary": str(obj.get("event_summary") or "")[:300],
                    "created_at": now, "asof": asof, "slot": slot["id"], "model": info.get("model"), "ticker": t, "hop": hop[t],
                    "sign": sgn, "exp_bps": round(bps, 1), "priced": float(np.clip(pr, 0, 1)), "conf": float(np.clip(cf, 0, 1)),
                    "chain": str(p.get("chain") or "")[:300], "base_px": float(px[t].dropna().iloc[-1]), "base_spy": float(px["SPY"].dropna().iloc[-1])})
    _append(PREDS, out)
    log(f"[ripple] {event['ticker']} {event['kind']}: {len(out)} predictions ({info.get('model')})")
    return out


def _excess(px, p, upto=None):
    s, b = px[p["ticker"]].dropna(), px["SPY"].dropna()
    s = s.loc[: pd.Timestamp(upto)] if upto else s
    b = b.loc[: pd.Timestamp(upto)] if upto else b
    return float(s.iloc[-1] / p["base_px"] - 1) - float(b.iloc[-1] / p["base_spy"] - 1)


def residual(asof=None, half_life_days=10, max_age=40):
    px = load_prices(None, include_benchmarks=True)
    asof = asof or str(px.index[-1].date())
    idx = px.index
    out = {}
    for p in _jl(PREDS):
        if p["ticker"] not in px.columns:
            continue
        age = int(((idx > pd.Timestamp(p["asof"])) & (idx <= pd.Timestamp(asof))).sum())
        if age > max_age:
            continue
        pred = p["exp_bps"] / 1e4
        rem = p["conf"] * pred * (1 - p["priced"]) * 0.5 ** (age / half_life_days) - (_excess(px, p, asof) if age > 0 else 0.0)
        if np.sign(rem) != np.sign(pred):
            rem = 0.0
        e = out.setdefault(p["ticker"], {"residual": 0.0, "n": 0, "events": []})
        e["residual"] += rem
        e["n"] += 1
        e["events"].append(p["event_ticker"])
    for e in out.values():
        e["residual"] = round(e["residual"], 6)
        e["events"] = sorted(set(e["events"]))
    save_json(RIP / "residual.json", {"asof": asof, "half_life_days": half_life_days, "tickers": out})
    log(f"[ripple] residual {asof}: {len(out)} names; top " + ", ".join(f"{t} {v['residual']:+.4f}" for t, v in sorted(out.items(), key=lambda kv: -kv[1]['residual'])[:5]))
    return out


def score(asof=None):
    px = load_prices(None, include_benchmarks=True)
    idx = px.index
    preds = _jl(PREDS)
    rows, resolved = [], []
    for p in preds:
        if p["ticker"] not in px.columns:
            continue
        after = idx[idx > pd.Timestamp(p["asof"])]
        if len(after) < HORIZON:
            continue
        end = after[HORIZON - 1]
        real = _excess(px, p, end)
        rows.append({**p, "realized": real, "hit": int(np.sign(real) == p["sign"]) if p["sign"] else None})
        if p["sign"]:
            resolved.append({"pred_id": p["pred_id"], "slot": p["slot"], "model": p.get("model"), "p": round(0.5 + 0.45 * p["conf"] * p["sign"], 4),
                             "outcome": int(real > 0), "resolved_at": str(end.date()) + "T23:00:00", "month": str(end.date())[:7]})
    by = {}
    for r in rows:
        for key in (f'hop{r["hop"]}', f'slot:{r["slot"]}', "all"):
            by.setdefault(key, []).append(r)
    stats = {}
    for k, rs in by.items():
        hits = [r["hit"] for r in rs if r["hit"] is not None]
        x = pd.Series([r["exp_bps"] * r["conf"] for r in rs])
        y = pd.Series([r["realized"] for r in rs])
        ic = float(x.rank().corr(y.rank())) if len(rs) >= 8 and x.nunique() > 1 else None
        stats[k] = {"n": len(rs), "sign_hit_rate": round(float(np.mean(hits)), 4) if hits else None, "rank_ic": None if ic is None else round(ic, 4)}
    save_json(RIP / "scores.json", {"updated": datetime.now().isoformat(timespec="seconds"), "horizon_days": HORIZON, "stats": stats,
                                    "resolved": resolved})
    log(f"[ripple] scored {len(rows)} predictions: {stats.get('all')}")
    return stats


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--detect", action="store_true")
    ap.add_argument("--predict", action="store_true")
    ap.add_argument("--residual", action="store_true")
    ap.add_argument("--score", action="store_true")
    ap.add_argument("--asof", default=None)
    # DP 2026-12-22: Hermes (Nous) is out of tokens, Claude takes over its load while the Claude override is on
    # (D:/Hermes/profiles/stocky/cache/pools/claude_override.json, removed by `stocky_pools.py --claude-override off`).
    _ov = Path(r"D:\Hermes\profiles\stocky\cache\pools\claude_override.json")
    ap.add_argument("--slot", default="claude-sonnet" if _ov.exists() else "hy4")
    ap.add_argument("--max-events", type=int, default=8)
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    try:
        evs = detect(a.asof, a.max_events) if a.detect else []
        if a.predict:
            done = {p["event_id"] for p in _jl(PREDS)}
            for e in evs or [e for e in _jl(EVENTS) if e["event_id"] not in done][-a.max_events:]:
                try:
                    predict(e, a.slot, a.dry_run)
                except Exception as ex:
                    log(f"[ripple] predict {e.get('ticker')} failed: {ex!r}")
        if a.residual:
            residual(a.asof)
        if a.score:
            score(a.asof)
    except Exception as e:
        traceback.print_exc()
        log(f"[ripple] failed: {e!r}")
    sys.exit(0)
