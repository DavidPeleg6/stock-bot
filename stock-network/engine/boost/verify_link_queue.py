"""Verify queued link proposals (raw_data/enrichment_link_queue.json) with web search. Claude, 2026-12-23.

Same job as STEP 2 of the weekly Claude task, for proposals queued by the boost filings pass (queued == --queued).
Per proposal one claude-sonnet call (WebSearch/WebFetch) must confirm the relationship from a dated source and return the full
collectors/prompts/relationships.txt record. Confirmed: appended to raw_data/agy_research/relationships/<from>.json and the
proposal moves to "processed". Not confirmed: moves to "processed" with status rejected and the reason. Nothing is deleted.
Run:  python engine/boost/verify_link_queue.py [--queued 2026-12-23] [--workers 3]
"""
import argparse
import json
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import llm_client as LC  # noqa: E402
from util import RAW, load_json, save_json  # noqa: E402

Q = RAW / "enrichment_link_queue.json"
REL = RAW / "agy_research" / "relationships"
_lock = threading.Lock()


def prompt(p, names):
    a, b = p["from_ticker"], p["counterparty"]
    return f"""Verify one business relationship for a SIMULATED stock research system. Today is {datetime.now():%Y-%m-%d}.
Claimed: {a} ({names.get(a, '')}) and {b} ({names.get(b, '')}): type "{p.get('type')}", evidence: "{p.get('what')}", source: {p.get('source')}.
USE WEB SEARCH (filings first, then the companies' own releases, then reputable news). Confirm the two companies' identities.
Return ONLY JSON. If the relationship is confirmed by a dated source you actually found:
{{"verified": true, "record": {{"counterparty": "{b}", "direction": "supplies_to|buys_from|competes_with|partners_with (from {a}'s side)",
"type": "foundry|memory|packaging|equipment|components|networking|software|cloud|power|customer|competitor|licensing|other",
"what": "one sentence", "revenue_exposure": "share of the seller's revenue or 'unknown'", "strength": "critical|strong|moderate|weak",
"hypothesis": "If <event at one company>, then <effect at the other> within <window>", "source": "name + date + URL", "confidence": "high|medium|low"}}}}
Otherwise: {{"verified": false, "reason": "one line"}}"""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--queued", default="2026-12-23")
    ap.add_argument("--workers", type=int, default=3)
    a = ap.parse_args()
    q = load_json(Q)
    todo = [p for p in q["proposals"] if p.get("queued") == a.queued]
    g = load_json(RAW / "graph.json", {}) or {}
    names = {t: n.get("company") for t, n in (g.get("nodes") or {}).items()}
    slot = LC.load_slots(ids=["claude-sonnet"], enabled_only=False)[0]
    res = {"confirmed": 0, "rejected": 0, "failed": 0}
    done = []

    def one(p):
        obj, info = LC.ask_json(prompt(p, names), slot, tag=f"linkq_{p['from_ticker']}_{p['counterparty']}",
                                require_keys=["verified"], timeout=600)
        with _lock:
            if obj is None:
                res["failed"] += 1
                return
            stamp = datetime.now().isoformat(timespec="seconds")
            if obj.get("verified") and isinstance(obj.get("record"), dict) and obj["record"].get("source"):
                f = REL / f"{p['from_ticker']}.json"
                d = load_json(f) or {"ticker": p["from_ticker"], "relationships": []}
                rec = dict(obj["record"], counterparty=p["counterparty"], origin="boost filings 10-K diff, verified by Claude Sonnet",
                           verified_at=stamp)
                d.setdefault("relationships", []).append(rec)
                save_json(f, d)
                done.append(dict(p, status="confirmed", processed_at=stamp))
                res["confirmed"] += 1
            else:
                done.append(dict(p, status="rejected", reason=str(obj.get("reason") or "no dated source found")[:300],
                                 processed_at=stamp))
                res["rejected"] += 1
            print(f"[linkq] {p['from_ticker']}->{p['counterparty']}: {done[-1]['status']}", flush=True)

    with ThreadPoolExecutor(max_workers=a.workers) as ex:
        list(ex.map(one, todo))
    q = load_json(Q)   # re-read: the weekly task may have touched it meanwhile
    ids = {(d["from_ticker"], d["counterparty"], d.get("queued")) for d in done}
    q["proposals"] = [p for p in q["proposals"] if (p["from_ticker"], p["counterparty"], p.get("queued")) not in ids]
    q.setdefault("processed", []).extend(done)
    save_json(Q, q)
    print(json.dumps(res))


if __name__ == "__main__":
    main()
