#!/usr/bin/env python3
"""Monthly, SMALL job: for each researched ticker ask agy (3 tickers per call) what materially changed in its existing
relationships since it was last researched/checked, plus major new relationships. Saves raw output to
raw_data/agy_research/maintenance/<date>/batch_<n>.json and appends applied updates to raw_data/agy_research/link_updates.json
(consumed by build_graph.py). Run: python collectors/maintain_links.py [--tickers T ...] [--batch-size 3] [--dry-run]"""
import argparse, sys, json
from concurrent.futures import ThreadPoolExecutor
sys.path.insert(0, __import__("os").path.dirname(__file__))
from common import *
import agy_relationships as agy

REL = RAW / "agy_research" / "relationships"
MAINT = RAW / "agy_research" / "maintenance"
UPDATES = RAW / "agy_research" / "link_updates.json"
STATE = MAINT / "state.json"          # {ticker: last_checked_date}
PROMPT = Path(__file__).resolve().parent / "prompts" / "maintain.txt"
CHANGES = {"ended", "new", "strengthened", "weakened"}


def compact(doc):
    lines = []
    for r in doc.get("relationships", []):
        what = " ".join(str(r.get("what", "")).split()[:8])
        lines.append(f"- {r.get('counterparty')} | {r.get('direction')} | {r.get('type')} | {what}")
    return "\n".join(lines) or "- (none)"


def since_date(t, doc, state):
    ra = (doc.get("_meta") or {}).get("researched_at") or doc.get("as_of") or today()
    return max(str(ra)[:10], state.get(t, ""))


def apply_updates(results, run_date, known):
    """Append valid changes to link_updates.json (dedupe on ticker/counterparty/change/event date)."""
    cur = load_json(UPDATES, [])
    seen = {(u["ticker"], u["counterparty"], u["change"], u.get("date")) for u in cur}
    added = []
    for res in results:
        t = str(res.get("ticker", "")).upper()
        if t not in known:
            continue
        for c in res.get("changes", []) or []:
            ch = str(c.get("change", "")).lower()
            cp = str(c.get("counterparty", "")).strip().upper()
            if ch not in CHANGES or not cp or cp == t:
                continue
            u = {**c, "ticker": t, "counterparty": cp, "change": ch, "logged": run_date}
            k = (t, cp, ch, u.get("date"))
            if k in seen:
                continue
            seen.add(k); cur.append(u); added.append(u)
    save_json(UPDATES, cur)
    return added


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--tickers", nargs="*")
    ap.add_argument("--batch-size", type=int, default=3)
    ap.add_argument("--workers", type=int, default=3)
    ap.add_argument("--timeout", type=int, default=1200)
    ap.add_argument("--dry-run", action="store_true", help="print prompts, no agy calls")
    a = ap.parse_args()
    run_date = today()
    docs = {}
    for f in sorted(REL.glob("*.json")):
        d = load_json(f)
        if d and d.get("relationships") is not None:
            docs[str(d.get("ticker", f.stem)).upper()] = d
    tickers = [t.upper() for t in a.tickers] if a.tickers else list(docs)
    tickers = [t for t in tickers if t in docs]
    state = load_json(STATE, {})
    batches = [tickers[i:i + a.batch_size] for i in range(0, len(tickers), a.batch_size)]
    log(f"maintain_links: {len(tickers)} tickers, {len(batches)} batches")
    tmpl = PROMPT.read_text(encoding="utf-8")

    def run(ib):
        i, b = ib
        blocks = "\n\n".join(f"### {t} (check changes since {since_date(t, docs[t], state)})\n{compact(docs[t])}" for t in b)
        prompt = tmpl.replace("{TODAY}", run_date).replace("{BLOCKS}", blocks)
        if a.dry_run:
            print(prompt); return i, b, None, 0
        calls = 0
        for _ in range(2):
            calls += 1
            out = agy.call_agy(prompt, a.timeout)
            obj = agy.extract_json(out, key="results")
            if obj:
                return i, b, obj, calls
            (MAINT / run_date).mkdir(parents=True, exist_ok=True)
            (MAINT / run_date / f"batch_{i}.raw.txt").write_text(out, encoding="utf-8")
        return i, b, None, calls

    total_calls, all_results = 0, []
    with ThreadPoolExecutor(a.workers) as ex:
        for i, b, obj, calls in ex.map(run, list(enumerate(batches, 1))):
            total_calls += calls
            if not obj:
                log(f"  batch {i} {b}: " + ("dry run" if a.dry_run else "FAILED")); continue
            save_json(MAINT / run_date / f"batch_{i}.json", {"tickers": b, "run_date": run_date, **obj})
            all_results += obj["results"]
            for t in b:
                state[t] = run_date
            log(f"  batch {i} {b}: {sum(len(r.get('changes') or []) for r in obj['results'])} changes")
    if not a.dry_run:
        save_json(STATE, state)
        added = apply_updates(all_results, run_date, set(docs))
        for u in added:
            log(f"  {u['ticker']}-{u['counterparty']}: {u['change']} ({u.get('confidence')}) {u.get('what')}")
        log(f"maintain_links: {len(added)} new updates logged -> {UPDATES.name}")
    log(f"agy calls made: {total_calls}")


if __name__ == "__main__":
    run_main(main)
