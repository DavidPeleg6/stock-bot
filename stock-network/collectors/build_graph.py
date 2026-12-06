"""Stage-3 input: build raw_data/graph.json (nodes = status.json signals, edges = seed relationships + agy research,
edge_stats attached, expansion_candidates = out-of-universe counterparties). Also rewrites raw_data/relationships.json
(original schema + extra edge fields, directed edges only). Seed edges are read from raw_data/relationships_seed.json
(copied from the original relationships.json on first run) so the run is idempotent. Run: python collectors/build_graph.py"""
import sys, re, shutil
sys.path.insert(0, __import__("os").path.dirname(__file__))
from common import *

CONF = {"high": 3, "medium": 2, "low": 1}
TICK = re.compile(r"^[A-Z][A-Z0-9.\-]{0,6}$")
UNDIR = {"competes_with": "competitor", "partners_with": "partner"}


def seed_edges():
    seed = RAW / "relationships_seed.json"
    if not seed.exists():
        shutil.copy(RAW / "relationships.json", seed)
    return load_json(seed)["relationships"]


def norm_agy(uni):
    """Return (edges within universe, outside-universe records)."""
    inside, outside = [], []
    d = RAW / "agy_research" / "relationships"
    for f in sorted(d.glob("*.json")) if d.exists() else []:
        try:
            doc = load_json(f)
        except Exception as e:
            log(f"  skip {f.name}: {e}"); continue
        t = str(doc.get("ticker", f.stem)).upper()
        for r in doc.get("relationships", []):
            c = str(r.get("counterparty", "")).strip().upper()
            if not TICK.match(c) or c == t:
                continue
            dr = r.get("direction", "")
            base = {"role": r.get("what"), "what": r.get("what"), "strength": r.get("strength"),
                    "revenue_exposure": r.get("revenue_exposure"), "hypothesis": r.get("hypothesis"),
                    "source": r.get("source"), "confidence": r.get("confidence"), "origin": "agy"}
            if dr == "supplies_to":
                e = {"from": t, "to": c, "type": r.get("type", "other"), "directed": True, **base}
            elif dr == "buys_from":
                e = {"from": c, "to": t, "type": r.get("type", "other"), "directed": True, **base}
            elif dr in UNDIR:
                a, b = sorted([t, c])
                e = {"from": a, "to": b, "type": UNDIR[dr], "directed": False, **base}
            else:
                continue
            if t in uni and c in uni:
                inside.append(e)
            else:
                outside.append({"universe_ticker": t, "counterparty": c, "edge": e})
    return inside, outside

AR = RAW / "agy_research"
UNDIR_X = {**UNDIR, "shared_customer": "shared_customer", "shared_input": "shared_input"}


def _rel_edge(t, c, r, origin, extra=None):
    """Edge from a relationship record {direction,type,what,...} between ticker t and counterparty c (same rules as norm_agy)."""
    dr = r.get("direction", "")
    base = {"role": r.get("what"), "what": r.get("what"), "strength": r.get("strength"),
            "revenue_exposure": r.get("revenue_exposure"), "hypothesis": r.get("hypothesis"),
            "source": r.get("source"), "confidence": r.get("confidence"), "origin": origin, **(extra or {})}
    if dr == "supplies_to":
        return {"from": t, "to": c, "type": r.get("type", "other"), "directed": True, **base}
    if dr == "buys_from":
        return {"from": c, "to": t, "type": r.get("type", "other"), "directed": True, **base}
    if dr in UNDIR_X:
        a, b = sorted([t, c])
        return {"from": a, "to": b, "type": UNDIR_X[dr] if dr in ("shared_customer", "shared_input") else UNDIR[dr],
                "directed": False, **base}
    return None


def merge_discovery_and_updates(merged, U):
    """Add discovered_links.json edges (origin 'discovery'); apply link_updates.json: ended -> status 'ended' (removed from
    active edges), new -> origin 'maintenance', strengthened/weakened -> maintenance_note. Returns (ended_edges, outside)."""
    outside = []
    for l in load_json(AR / "discovered_links.json", []) or []:
        t, c = str(l.get("ticker", "")).upper(), str(l.get("counterparty", "")).upper()
        e = _rel_edge(t, c, l, "discovery", {"discovered_at": l.get("discovered_at"), "discovery_evidence": l.get("evidence")})
        if e and t in U and c in U:
            merged.setdefault((e["from"], e["to"], e["type"]), e)
    ended = []
    ups = sorted(load_json(AR / "link_updates.json", []) or [], key=lambda u: (u.get("date") or "", u.get("logged") or ""))
    for u in ups:
        t, c, ch = u["ticker"], u["counterparty"], u["change"]
        conf = (u.get("confidence") or "").lower()
        if ch == "new":
            e = _rel_edge(t, c, u, "maintenance", {"update_date": u.get("date")})
            if not e or conf == "low":
                continue
            if t in U and c in U:
                merged.setdefault((e["from"], e["to"], e["type"]), e)
            else:
                outside.append({"universe_ticker": t if t in U else c, "counterparty": c if t in U else t, "edge": e})
            continue
        keys = [k for k in merged if {k[0], k[1]} == {t, c}]
        for k in keys:
            if ch == "ended" and conf in ("high", "medium"):
                e = merged.pop(k)
                e.update(status="ended", ended_date=u.get("date"), ended_what=u.get("what"), ended_source=u.get("source"))
                ended.append(e)
            elif ch in ("strengthened", "weakened"):
                merged[k]["maintenance_note"] = {"change": ch, "what": u.get("what"), "date": u.get("date"), "source": u.get("source")}
    return ended, outside


def crank(e):
    return CONF.get((e.get("confidence") or "").lower(), 0)


def main():
    uni = load_universe()
    U = set(uni["tickers"])
    merged = {}
    for r in seed_edges():
        e = {"from": r["from"], "to": r["to"], "type": r["type"], "directed": True, "role": r.get("role"),
             "strength": r.get("strength"), "origin": "seed", "confidence": None}
        merged[(e["from"], e["to"], e["type"])] = e
    inside, outside = norm_agy(U)
    for e in inside:
        k = (e["from"], e["to"], e["type"])
        cur = merged.get(k)
        if cur is None:
            merged[k] = e
        elif cur["origin"] == "seed":
            e["role"] = cur["role"] or e["role"]       # keep seed role text
            e["seed_strength"] = cur.get("strength")
            merged[k] = e
        elif crank(e) > crank(cur):
            e["role"] = cur["role"] if cur.get("role") else e["role"]
            merged[k] = e
    ended_edges, outside_m = merge_discovery_and_updates(merged, U)
    outside += outside_m
    # edge stats (compute any missing, e.g. new agy edges)
    import edge_stats
    stats = load_json(RAW / "edge_stats.json", {})
    missing = [k for k in merged if f"{k[0]}->{k[1]}" not in stats]
    if missing:
        ret = load_returns(True)
        for k in missing:
            stats[f"{k[0]}->{k[1]}"] = edge_stats.compute_edge(ret, k[0], k[1])
        save_json(RAW / "edge_stats.json", stats)
        log(f"  computed stats for {len(missing)} new edges")
    edges = []
    for k, e in merged.items():
        e = dict(e)
        e["stats"] = stats.get(f"{k[0]}->{k[1]}")
        edges.append(e)
    edges.sort(key=lambda e: (not e["directed"], e["from"], e["to"], e["type"]))

    # nodes
    st = load_json(STATUS, {}).get("tickers", {})
    nodes = {}
    for t in uni["tickers"]:
        n = dict(st.get(t, {}))
        n["ticker"] = t
        n.setdefault("company", t)   # added tickers have no status.json entry until signals.py has run
        n["is_core"] = t in uni["core"]
        nodes[t] = n

    # expansion candidates
    exp = {}
    for o in outside:
        c = o["counterparty"]
        x = exp.setdefault(c, {"ticker": c, "linked_universe_tickers": [], "links": []})
        if o["universe_ticker"] not in x["linked_universe_tickers"]:
            x["linked_universe_tickers"].append(o["universe_ticker"])
        e = o["edge"]
        x["links"].append({"universe_ticker": o["universe_ticker"], "edge_from": e["from"], "edge_to": e["to"],
                           "type": e["type"], "strength": e["strength"], "what": e["what"],
                           "hypothesis": e["hypothesis"], "confidence": e["confidence"]})
    cands = sorted(exp.values(), key=lambda x: (-len(x["linked_universe_tickers"]), x["ticker"]))
    for x in cands:
        x["n_universe_links"] = len(x["linked_universe_tickers"])

    save_json(RAW / "graph.json", {"date": today(), "universe": uni["tickers"], "core": uni["core"],
                                   "nodes": nodes, "edges": edges, "ended_edges": ended_edges, "expansion_candidates": cands})
    directed = [{k: v for k, v in e.items() if k not in ("stats", "directed")} for e in edges if e["directed"]]
    save_json(RAW / "relationships.json", {"date": today(), "total_tickers": len(uni["tickers"]),
              "core_tickers": uni["core"], "supply_chain_tickers": uni["supply_chain"], "relationships": directed})
    n_agy = sum(e["origin"] == "agy" for e in edges)
    log(f"build_graph: {len(nodes)} nodes, {len(edges)} edges ({n_agy} agy, {sum(e["origin"] == "discovery" for e in edges)} discovery, {sum(e["origin"] == "maintenance" for e in edges)} maintenance; {len(ended_edges)} ended), {sum(1 for e in edges if e['stats'] and 'error' not in e['stats'])} with stats, {len(cands)} expansion candidates")


if __name__ == "__main__":
    run_main(main)
