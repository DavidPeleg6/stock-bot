#!/usr/bin/env python3
"""Weekly (the BIGGER recurring job): discover business links between tickers we already track that have NO edge in graph.json.
Ranks candidate pairs by evidence (excess-return corr vs SPY + sector ETF proxy over 1y and 3m, significant lead-lag, shared
2-hop counterparties), asks agy about the top N pairs (6 per call), and records:
  raw_data/agy_research/discovery/<date>/batch_<n>.json   raw outputs
  raw_data/agy_research/discovered_links.json             accepted links (origin "discovery", confidence >= medium)
  raw_data/agy_research/discovery_rejections.json         pairs judged none/low-confidence (not re-asked for --cooldown days)
Run: python collectors/discover_links.py [--top 24] [--batch-size 6] [--cooldown 90] [--dry-run]"""
import argparse, sys, itertools
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
sys.path.insert(0, __import__("os").path.dirname(__file__))
from common import *
import numpy as np
import pandas as pd
import edge_stats
import agy_relationships as agy

AR = RAW / "agy_research"
DISC = AR / "discovery"
LINKS = AR / "discovered_links.json"
REJ = AR / "discovery_rejections.json"
PROMPT = Path(__file__).resolve().parent / "prompts" / "discover.txt"
DIRS = {"supplies_to", "buys_from", "competes_with", "partners_with", "shared_customer", "shared_input"}


def pkey(a, b):
    return "|".join(sorted((a, b)))


def multi_resid(y, X):
    A = np.column_stack([np.ones(len(X)), X.values])
    return pd.Series(y.values - A @ np.linalg.lstsq(A, y.values, rcond=None)[0], index=y.index)


def excess_corr(ret, a, b, proxy, n):
    d = ret[[a, b, "SPY", proxy]].dropna().tail(n)
    if len(d) < max(20, n // 2):
        return None
    X = d[["SPY", proxy]] if proxy != "SPY" else d[["SPY"]]
    return float(multi_resid(d[a], X).corr(multi_resid(d[b], X)))


def is_semi(node):
    return "semiconductor" in str((node or {}).get("industry", "")).lower()


def rank_pairs(g, ret):
    U = [t for t in g["universe"] if t in ret.columns]
    nodes = g["nodes"]
    linked, nbrs = set(), {t: set() for t in U}
    for e in list(g["edges"]) + list(g.get("ended_edges", [])):
        linked.add(pkey(e["from"], e["to"]))
        if e.get("status") != "ended" and e["from"] in nbrs and e["to"] in nbrs:
            nbrs[e["from"]].add(e["to"]); nbrs[e["to"]].add(e["from"])
    scored = []
    for a, b in itertools.combinations(U, 2):
        if pkey(a, b) in linked:
            continue
        proxy = "SOXX" if is_semi(nodes.get(a)) and is_semi(nodes.get(b)) else "QQQ"
        c1, c3 = excess_corr(ret, a, b, proxy, edge_stats.W1Y), excess_corr(ret, a, b, proxy, edge_stats.W3M)
        if c1 is None or c3 is None or np.isnan(c1) or np.isnan(c3):
            continue
        corr = 0.5 * (abs(c1) + abs(c3)) * (1.0 if c1 * c3 > 0 else 0.5)
        shared = sorted(nbrs[a] & nbrs[b])
        scored.append({"pair": [a, b], "proxy": proxy, "excess_corr_1y": round(c1, 3), "excess_corr_3m": round(c3, 3),
                       "shared_counterparties": shared, "_corr": corr})
    # lead-lag only for the top 300 by corr + hop bonus (cost control)
    for s in scored:
        s["_pre"] = s["_corr"] + 0.08 * min(len(s["shared_counterparties"]), 3)
    scored.sort(key=lambda s: -s["_pre"])
    for s in scored[:300]:
        a, b = s["pair"]
        y = ret[[a, b]].dropna().tail(edge_stats.W1Y)
        best = None
        for lead, fol in ((a, b), (b, a)):
            r = edge_stats._lag(y[lead], y[fol])
            if r and r["significant"] and (best is None or abs(r["r"]) > abs(best["r"])):
                best = {"leader": lead, "lag": r["lag"], "r": r["r"]}
        s["lead_lag"] = best
        s["score"] = round(s["_pre"] + (0.5 * abs(best["r"]) if best else 0), 4)
    top = [s for s in scored if "score" in s]
    top.sort(key=lambda s: -s["score"])
    return top


def pair_block(i, s, nodes):
    a, b = s["pair"]
    ev = [f"excess corr 1y {s['excess_corr_1y']}, 3m {s['excess_corr_3m']} (vs SPY + {s['proxy']})"]
    if s.get("lead_lag"):
        ll = s["lead_lag"]; ev.append(f"{ll['leader']} leads by {ll['lag']}d (r={ll['r']})")
    if s["shared_counterparties"]:
        ev.append("both linked to " + ", ".join(s["shared_counterparties"]))
    nm = lambda t: f"{t} ({nodes.get(t, {}).get('company', t)})"
    return f"{i}. [{a}, {b}]  {nm(a)} / {nm(b)}\n   statistical hints only: " + "; ".join(ev)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--top", type=int, default=24)
    ap.add_argument("--batch-size", type=int, default=6)
    ap.add_argument("--cooldown", type=int, default=90)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--timeout", type=int, default=1200)
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    g = load_json(RAW / "graph.json")
    ret = load_returns(True)
    run_date = today()
    rej = load_json(REJ, [])
    links = load_json(LINKS, [])
    cutoff = (date.today() - timedelta(days=a.cooldown)).isoformat()
    skip = {pkey(*r["pair"]) for r in rej if r.get("date", "") >= cutoff} | {pkey(l["ticker"], l["counterparty"]) for l in links}
    ranked = [s for s in rank_pairs(g, ret) if pkey(*s["pair"]) not in skip]
    top = ranked[:a.top]
    log(f"discover_links: {len(ranked)} eligible pairs, asking about top {len(top)}")
    for s in top:
        log(f"  {s['pair'][0]}-{s['pair'][1]} score {s['score']} c1y {s['excess_corr_1y']} c3m {s['excess_corr_3m']} "
            f"ll {s.get('lead_lag')} 2hop {s['shared_counterparties']}")
    batches = [top[i:i + a.batch_size] for i in range(0, len(top), a.batch_size)]
    tmpl = PROMPT.read_text(encoding="utf-8")
    nodes = g["nodes"]

    def run(ib):
        i, b = ib
        prompt = tmpl.replace("{TODAY}", run_date).replace("{PAIRS}", "\n".join(pair_block(j, s, nodes) for j, s in enumerate(b, 1)))
        if a.dry_run:
            return i, b, None, 0
        calls = 0
        for _ in range(2):
            calls += 1
            out = agy.call_agy(prompt, a.timeout)
            obj = agy.extract_json(out, key="results")
            if obj:
                return i, b, obj, calls
            (DISC / run_date).mkdir(parents=True, exist_ok=True)
            (DISC / run_date / f"batch_{i}.raw.txt").write_text(out, encoding="utf-8")
        return i, b, None, calls

    calls_total, nl, nr = 0, 0, 0
    known = {pkey(*s["pair"]): s for s in top}
    with ThreadPoolExecutor(a.workers) as ex:
        for i, b, obj, calls in ex.map(run, list(enumerate(batches, 1))):
            calls_total += calls
            if not obj:
                log(f"  batch {i}: " + ("dry run" if a.dry_run else "FAILED")); continue
            save_json(DISC / run_date / f"batch_{i}.json", {"run_date": run_date, "pairs": [s["pair"] for s in b], **obj})
            for r in obj["results"]:
                p = [str(x).upper() for x in r.get("pair", [])]
                if len(p) != 2 or pkey(*p) not in known:
                    continue
                s = known[pkey(*p)]
                ok = (r.get("verdict") == "link" and r.get("direction") in DIRS
                      and str(r.get("confidence", "")).lower() in ("high", "medium"))
                if ok:
                    links = [l for l in links if pkey(l["ticker"], l["counterparty"]) != pkey(*p)]
                    links.append({"ticker": p[0], "counterparty": p[1], **{k: r.get(k) for k in (
                        "direction", "type", "what", "revenue_exposure", "strength", "hypothesis", "source", "confidence")},
                        "origin": "discovery", "discovered_at": run_date,
                        "evidence": {k: s.get(k) for k in ("excess_corr_1y", "excess_corr_3m", "lead_lag", "shared_counterparties", "score")}})
                    nl += 1
                    log(f"  LINK {p[0]}-{p[1]}: {r.get('direction')} {r.get('type')} ({r.get('confidence')}) {r.get('what')}")
                else:
                    why = r.get("explanation") or ("low confidence: " + str(r.get("what")) if r.get("verdict") == "link" else "none")
                    rej = [x for x in rej if pkey(*x["pair"]) != pkey(*p)]
                    rej.append({"pair": p, "date": run_date, "reason": why, "verdict": r.get("verdict")})
                    nr += 1
                    log(f"  none {p[0]}-{p[1]}: {why}")
    if not a.dry_run:
        save_json(LINKS, links); save_json(REJ, rej)
    log(f"discover_links: {nl} links accepted, {nr} rejected")
    log(f"agy calls made: {calls_total}")


if __name__ == "__main__":
    run_main(main)
