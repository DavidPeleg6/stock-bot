#!/usr/bin/env python3
"""Universe radar: keep the tracked universe at its cap (1,000) with the most interesting supply-chain companies.

Once the universe is full, expansion waves stop and this radar proposes SWAPS instead: an out-of-universe company
(found the same way as always, as a counterparty in the supply-chain graph) replaces the least interesting tracked
company when its interest score is clearly higher.

Interest score (same units for both sides, so they are comparable):
  link score  = sum over links to tracked companies of strength x confidence (competitor links count half)
                + 1.5 per distinct linked tracked company (0.75 if competitor-only)       [as in expand_universe.score]
  + liquidity = 0.5 x log10(avg daily dollar volume / $1M), floored at 0
Protected from retirement: current holdings, core tickers, tickers added in the last 8 weeks (still being researched),
and anything listed in raw_data/radar_protect.json.
A swap is proposed only if candidate score >= incumbent score + MARGIN and the candidate passes expand_universe.check().

  python collectors/radar.py [--max-swaps 20] [--margin 3.0]       -> raw_data/radar.json (proposals only)
  python collectors/radar.py --apply                                 -> applies raw_data/radar.json proposals:
        candidate appended as a new wave ("radar swap"), incumbent added to universe_additions.json "radar_retired"
        (reversible: a retired company can come back through the radar later; it is not on the permanent removed list)
"""
import argparse, math, sys
from datetime import date, timedelta
sys.path.insert(0, __import__("os").path.dirname(__file__))
from common import *  # noqa: F401,F403
import expand_universe as ex

MARGIN = 3.0


def incumbent_scores(graph, uni):
    st = {t: {"s": 0.0, "by": {}} for t in uni}
    for e in graph.get("edges", []):
        a, b = e.get("from"), e.get("to")
        if a not in st or b not in st:
            continue
        comp = e.get("type") == "competitor"
        w = ex.STRENGTH.get((e.get("strength") or "").lower(), 0.5) * ex.CONF.get((e.get("confidence") or "").lower(), 0.4) * (0.5 if comp else 1)
        for me, other in ((a, b), (b, a)):
            st[me]["s"] += w
            st[me]["by"][other] = st[me]["by"].get(other, False) or not comp
    return {t: v["s"] + ex.DISTINCT_BONUS * sum(1.0 if nc else 0.5 for nc in v["by"].values()) for t, v in st.items()}


def liquidity(info):
    px = info.get("currentPrice") or info.get("regularMarketPrice") or info.get("previousClose") or 0
    vol = info.get("averageDailyVolume3Month") or info.get("averageVolume") or 0
    dv = px * vol
    return max(0.0, 0.5 * math.log10(dv / 1e6)) if dv > 0 else 0.0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--max-swaps", type=int, default=20)
    ap.add_argument("--margin", type=float, default=MARGIN)
    ap.add_argument("--min-cap", type=float, default=1.0)
    ap.add_argument("--apply", action="store_true")
    a = ap.parse_args()
    adds = load_json(RAW / "universe_additions.json", {"tickers": [], "waves": []})
    if a.apply:
        plan = load_json(RAW / "radar.json", {})
        sw = plan.get("swaps", [])
        if not sw:
            log("radar: nothing to apply")
            return
        new = [s["candidate"] for s in sw]
        old = [s["retire"] for s in sw]
        adds["tickers"] = [t for t in adds.get("tickers", []) if t not in old] + [t for t in new if t not in adds.get("tickers", [])]
        adds.setdefault("radar_retired", [])
        adds["radar_retired"] = [t for t in adds["radar_retired"] if t not in new] + [t for t in old if t not in adds["radar_retired"]]
        adds.setdefault("waves", []).append({"date": today(), "tickers": new, "source": "radar swap",
                                             "radar_retired": old, "swaps": sw})
        save_json(RAW / "universe_additions.json", adds)
        log(f"radar: applied {len(sw)} swaps: " + ", ".join(f"{s['retire']}->{s['candidate']}" for s in sw))
        return

    uni = load_universe()
    tick = list(uni["tickers"])
    graph = load_json(RAW / "graph.json", {})
    cache = load_json(ex.CACHE_FILE, {}) or {}
    ex.OPTS.update(min_cap=a.min_cap * 1e9, allow_otc=True)
    inc = incumbent_scores(graph, tick)
    protect = set(uni.get("core", [])) | set(load_json(RAW / "radar_protect.json", []) or [])
    cur = load_json(ROOT / "monthly_recommendations" / "current.json", {}) or {}
    protect |= {p["ticker"] for p in cur.get("positions", [])}
    recent = (date.today() - timedelta(weeks=8)).isoformat()
    for w in adds.get("waves", []):
        if w.get("date", "") >= recent:
            protect |= set(w.get("tickers", []))
    removed = {t for w in adds.get("waves", []) for t in w.get("removed", [])} | set(adds.get("removed", []))
    removed |= set((load_json(RAW / "universe_exclusions.json", {}) or {}).get("excluded", {}))
    inc_rows = []
    for t in tick:
        info = ex.fetch_info(t, cache, False)
        inc_rows.append({"ticker": t, "score": round(inc[t] + liquidity(info), 2), "link_score": round(inc[t], 2),
                         "protected": t in protect})
    cands = []
    for c in graph.get("expansion_candidates", []):
        t = c["ticker"]
        if t in tick or t in removed or t in BENCHMARKS:
            continue
        info = ex.fetch_info(t, cache, False)
        if ex.check(c, info):
            continue
        cands.append({"ticker": t, "score": round(ex.score(c) + liquidity(info), 2), "link_score": ex.score(c),
                      "linked": sorted({l["universe_ticker"] for l in c.get("links", [])}),
                      "name": info.get("shortName") or t})
    save_json(ex.CACHE_FILE, cache)
    cands.sort(key=lambda r: -r["score"])
    weak = sorted([r for r in inc_rows if not r["protected"]], key=lambda r: r["score"])
    swaps = []
    for c, w in zip(cands, weak):
        if len(swaps) >= a.max_swaps or c["score"] < w["score"] + a.margin:
            break
        swaps.append({"candidate": c["ticker"], "candidate_name": c["name"], "candidate_score": c["score"],
                      "candidate_links": c["linked"], "retire": w["ticker"], "retire_score": w["score"],
                      "why": f"{c['ticker']} links to {len(c['linked'])} tracked companies (score {c['score']}) vs "
                             f"{w['ticker']} {w['score']} (margin {a.margin})"})
    out = {"date": today(), "universe_size": len(tick), "cap_note": "swaps only make sense when the universe is at its cap",
           "margin": a.margin, "swaps": swaps, "weakest_incumbents": weak[:30], "top_candidates": cands[:30]}
    save_json(RAW / "radar.json", out)
    log(f"radar: {len(tick)} tracked, {len(cands)} eligible candidates, {len(swaps)} swaps proposed (margin {a.margin})")
    for s in swaps:
        log(f"  {s['retire']:6} ({s['retire_score']}) -> {s['candidate']:6} ({s['candidate_score']}) {s['candidate_name']}")


if __name__ == "__main__":
    run_main(main)
