"""Boost item 4: full earnings-call transcripts and 10-K diffs across the graph. Claude, 2026-12-09.

Per company (holdings first, then the current forecast set, then the most-linked graph names), refreshed every 90 days:
  * 10-K diff: the two latest annual filings (10-K, or 20-F / 40-F) from EDGAR via edgartools. Sentences about customers,
    suppliers, competitors, concentration, capacity, risks and guidance that were ADDED or REMOVED year over year are cut
    out in code (difflib on normalized sentences), then one claude-sonnet call (no tools: the diff is the evidence)
    turns them into structured changes: new / dropped relationships, risk changes, strategy changes.
  * Earnings call: one claude-sonnet call with web search finds the latest earnings-call transcript (or the company's
    prepared remarks) and extracts dated, sourced facts: guidance, orders/backlog, customers and suppliers named,
    capacity, pricing, and what management said about the next quarter.
Writes raw_data/boost/filings/<T>.json (diff excerpt kept for audit) and appends new relationship candidates to
raw_data/boost/filings/link_candidates.jsonl for the weekly graph jobs to verify (nothing is written into graph.json here).
Run:  python engine/boost/filings_deep.py [--tickers MU NVDA] [--batch 8] [--no-transcripts]
"""
from __future__ import annotations

import argparse
import difflib
import json
import os
import re
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pit_common as PC  # noqa: E402,F401
import llm_client as LC  # noqa: E402
from util import RAW, ROOT, load_json, save_json  # noqa: E402

OUT = RAW / "boost" / "filings"
IDENTITY = os.environ.get("SEC_IDENTITY") or "StockNetwork Research Bot research-bot@example.com"
REFRESH_DAYS = 90
KEY = re.compile(r"(customer|supplier|vendor|competit|distributor|foundr|contract manufactur|sole source|single source|"
                 r"% of (?:our |total |net )?(?:revenue|sales)|accounted for|largest|partner|OEM|hyperscal|backlog|"
                 r"capacity|guidance|tariff|export|China|shortage|pricing|inventory|risk)", re.I)


def order(n_max=None):
    cur = load_json(ROOT / "monthly_recommendations" / "current.json", {}) or {}
    first = [p["ticker"] for p in cur.get("positions", [])]
    fc = []
    for f in sorted((RAW / "forecasts").glob("questions_*.json"))[-2:]:
        fc += [q["ticker"] for q in (load_json(f) or {}).get("questions", [])]
    nb, _ = PC.graph_neighbours()
    rest = sorted(nb, key=lambda t: -len(nb[t]))
    uni = set((load_json(RAW / "universe.json", {}) or {}).get("tickers", []))
    seen, out = set(), []
    for t in first + fc + rest:
        if t in uni and t not in seen:
            seen.add(t)
            out.append(t)
    return out[:n_max] if n_max else out


def due(t):
    d = load_json(OUT / f"{t}.json")
    if not d:
        return True
    if not d.get("earnings_call") and not d.get("annual_changes"):   # an earlier run got nothing (e.g. Claude capped): redo
        return True
    return datetime.now() - datetime.fromisoformat(d["built_at"]) > timedelta(days=REFRESH_DAYS)


def _sentences(text):
    text = re.sub(r"\s+", " ", text)
    ss = re.split(r"(?<=[.!?])\s+(?=[A-Z])", text)
    return [s.strip() for s in ss if 60 < len(s) < 700 and KEY.search(s)]


def annual_diff(t, max_chars=24000):
    from edgar import Company, set_identity
    set_identity(IDENTITY)
    co = Company(t)
    fl = None
    for form in ("10-K", "20-F", "40-F"):
        x = co.get_filings(form=form)
        if x is not None and len(x) >= 2:
            fl = x
            break
    if fl is None:
        return None
    new, old = fl[0], fl[1]
    sn, so = _sentences(new.text() or ""), _sentences(old.text() or "")
    norm = lambda s: re.sub(r"[\d,$%.]+", "#", s.lower())
    on, nn = {norm(s) for s in so}, {norm(s) for s in sn}
    added = [s for s in sn if norm(s) not in on]
    removed = [s for s in so if norm(s) not in nn]
    # drop near-duplicates (reworded sentences): keep only those without a close match on the other side
    def novel(cands, other):
        out = []
        for s in cands:
            if not difflib.get_close_matches(norm(s), [norm(o) for o in other[:4000]], n=1, cutoff=0.85):
                out.append(s)
        return out
    added, removed = novel(added[:600], so), novel(removed[:600], sn)
    def cap(xs, n):
        o, k = [], 0
        for s in xs:
            if k + len(s) > n:
                break
            o.append(s)
            k += len(s)
        return o
    return {"form": new.form, "new": {"date": str(new.filing_date), "accession": new.accession_no},
            "old": {"date": str(old.filing_date), "accession": old.accession_no},
            "added": cap(added, max_chars // 2), "removed": cap(removed, max_chars // 2),
            "n_added": len(added), "n_removed": len(removed)}


def diff_prompt(t, company, d):
    return f"""You analyse year-over-year changes in {t} ({company})'s annual report ({d['form']} filed {d['new']['date']} vs
{d['old']['date']}). Below are sentences that are NEW in the latest filing and sentences that were REMOVED. Use only this text.
Return ONLY JSON:
{{"new_relationships":[{{"counterparty":"name","type":"customer|supplier|competitor|partner|foundry|distributor","evidence":"quote"}}],
"dropped_relationships":[{{"counterparty":"...","evidence":"quote"}}],
"risk_changes":["new or removed risk, one line each"],"strategy_changes":["..."],
"concentration":"any customer/supplier concentration change, or none","summary":"2 sentences"}}

ADDED:
{json.dumps(d['added'], ensure_ascii=False)}

REMOVED:
{json.dumps(d['removed'], ensure_ascii=False)}"""


def call_prompt(t, company):
    return f"""Find the most recent earnings-call transcript of {t} ({company}) (or the company's prepared remarks / earnings
release if no transcript is public). USE WEB SEARCH and fetch it. Confirm it is the right company. Extract only what was said
on that call, with the call date and the URL. Today is {datetime.now():%Y-%m-%d}.
Return ONLY JSON:
{{"ticker":"{t}","call_date":"YYYY-MM-DD","source_url":"...","guidance":"next-quarter / full-year guidance in their words",
"orders_backlog":"...","customers_named":["..."],"suppliers_named":["..."],"capacity_pricing":"...",
"risks_flagged":["..."],"quotes":["2-4 short verbatim quotes that matter for the next month"],"tone":"positive|mixed|negative"}}"""


def one(t, names, sonnet, transcripts):
    rec = {"ticker": t, "built_at": datetime.now().isoformat(timespec="seconds")}
    company = (names.get(t) or {}).get("company") or t
    try:
        d = annual_diff(t)
    except Exception as e:
        d, rec["diff_error"] = None, repr(e)[:300]
    if d:
        rec["annual_diff"] = d
        if d["added"] or d["removed"]:
            obj, info = LC.ask_json(diff_prompt(t, company, d), dict(sonnet, no_tools=True), tag=f"10kdiff_{t}",
                                    require_keys=["summary"], timeout=600)
            rec["annual_changes"] = obj
            if obj:
                with (OUT / "link_candidates.jsonl").open("a", encoding="utf-8") as fh:
                    for r in obj.get("new_relationships") or []:
                        fh.write(json.dumps({"ticker": t, **r, "source": f"{d['form']} {d['new']['date']} {d['new']['accession']}",
                                             "found_at": rec["built_at"]}) + "\n")
    if transcripts:
        obj, info = LC.ask_json(call_prompt(t, company), sonnet, tag=f"call_{t}", require_keys=["call_date"], timeout=900)
        rec["earnings_call"] = obj
    save_json(OUT / f"{t}.json", rec)
    print(f"[filings] {t}: diff {'+' + str(d['n_added']) + '/-' + str(d['n_removed']) if d else 'none'}, "
          f"call {'ok' if rec.get('earnings_call') else 'none'}", flush=True)
    return rec


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--tickers", nargs="*")
    ap.add_argument("--batch", type=int, default=8)
    ap.add_argument("--no-transcripts", action="store_true")
    ap.add_argument("--workers", type=int, default=3)
    a = ap.parse_args()
    OUT.mkdir(parents=True, exist_ok=True)
    _, names = PC.graph_neighbours()
    todo = a.tickers or [t for t in order() if due(t)][: a.batch]
    sonnet = LC.load_slots(ids=["claude-sonnet"], enabled_only=False)[0]
    print(f"[filings] {len(todo)} companies: {todo}", flush=True)
    with ThreadPoolExecutor(max_workers=a.workers) as ex:
        list(ex.map(lambda t: one(t, names, sonnet, not a.no_transcripts), todo))


if __name__ == "__main__":
    main()
