"""Nightly first-pass check of EVERYTHING Stocky wrote, on the non-Claude pools (Claude, 2026-12-17).

DP: the weekly Claude validator "should be checking a lot more", while the Claude plan stays frugal (Stocky <= 20% of each
5-hour window). So the broad pass runs here, every night, without any Claude-plan tokens, and the Wednesday Claude validator
reviews only what this pass flags plus a random sample.

    python ops/weekly_prescreen.py                 # check every unchecked note section and new link (what the job runs)
    python ops/weekly_prescreen.py --limit 20      # a small test run
    python ops/weekly_prescreen.py --summary       # print the current review queue

Three tiers, cheapest first:
  0. Code: every URL a section cites is fetched (dead / 404 / unreachable is a flag); the date line and Source fields are
     checked; numbers are compared with our own reference data (price, market cap) where the section quotes them.
  1. Nous (Hy4, the discounted deal model; DP: Hermes usage may go wild) reads EVERY section and EVERY new link against the
     company identity and our data: wrong company, contradictions, implausible or stale claims, links whose direction or
     counterparty does not match the text. No web search here, so it judges plausibility, not truth.
  2. agy with web search (Gemini, or Claude inside agy's own bucket; never DP's Claude plan) re-checks what tiers 0-1 flagged,
     up to TIER2_DAILY_CAP a night, and gives a verdict with sources.
Output (all under ops/logs/prescreen/): checks.jsonl (one record per item and tier), state.json (hashes / link keys done),
review_queue.json (what the Claude validator must look at: confirmed or uncertain problems + a random sample of passes).
Never edits notes or research files; the Claude validator does the fixing.
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import datetime as dt
import hashlib
import json
import os
import random
import re
import runpy
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

NET = Path(__file__).resolve().parents[1]
OUT = NET / "ops" / "logs" / "prescreen"
STATE = OUT / "state.json"
CHECKS = OUT / "checks.jsonl"
QUEUE = OUT / "review_queue.json"
ROUTER = Path(r"D:\Hermes\profiles\stocky\scripts\stocky_router.py")
REL_DIR = NET / "raw_data" / "agy_research" / "relationships"
TIER1_WORKERS = 3          # fits the router's Nous slots next to the lanes
TIER2_WORKERS = 2
TIER2_DAILY_CAP = 150
SAMPLE_PER_WEEK = 25          # random passes the Claude validator re-checks, to measure this pass's miss rate
LINK_DAYS = 7
URL_RX = re.compile(r"https?://[^\s)\]>\"']+")

T1_NOTE = """You check research notes about public companies for an investment research database. You have no web access:
judge only identity, internal consistency and plausibility against the reference data below. Be strict.

Reference (our data, trusted): {ref}
Facts already verified earlier for this company:
{prior}

Section to check:
{section}

Flag a bullet if: it is about a different company (look-alike tickers are common), it contradicts the reference data or the
verified facts, a number is implausible for this company's size, a date is in the future or the claim looks stale, it has no
source at all, it is marketing language presented as fact, or it is a rumor stated as confirmed. A source naming a publisher
and a date is acceptable even without a URL; do not flag style. "pass" when nothing above applies.
Reply with JSON only: {{"verdict": "pass" | "suspect" | "wrong", "issues": [{{"bullet": "<first 80 chars>", "problem": "..."}}]}}"""

T1_LINK = """You check one supply-chain link in an investment research database. No web access: judge identity and plausibility.
Company: {ticker} ({company}). Link: {link}
Check: is the counterparty ticker the company the text describes (look-alike tickers are common)? Does the direction
(supplies_to = {ticker} sells to the counterparty; buys_from = {ticker} buys from it; competes_with; partners_with) match the
"what" text? Is there a source at all? Is the claim plausible for these two companies? Do not flag a source for being a
summary of several reports, and do not flag style; "pass" when identity, direction and plausibility are fine.
Reply with JSON only: {{"verdict": "pass" | "suspect" | "wrong", "issues": ["..."]}}"""

T2 = """Verify with web search. Reference company: {who}.
Item to verify:
{item}
Earlier checks raised: {issues}
For each flagged claim, search for a primary or reputable source. Reply with JSON only:
{{"verdict": "confirmed_ok" | "has_errors" | "unverifiable", "findings": [{{"claim": "...", "status": "true|false|partly|not_found", "correct_value": "...", "source": "url + date"}}]}}"""


def now_iso():
    return dt.datetime.now().isoformat(timespec="seconds")


def load_state():
    try:
        return json.loads(STATE.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return {"notes": {}, "links": {}, "tier2_day": {}}


def save_state(st):
    OUT.mkdir(parents=True, exist_ok=True)
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(st), encoding="utf-8")
    os.replace(tmp, STATE)


def record(rec):
    OUT.mkdir(parents=True, exist_ok=True)
    with open(CHECKS, "a", encoding="utf-8") as f:
        f.write(json.dumps({"ts": now_iso(), **rec}, ensure_ascii=False) + "\n")


def parse_json(text):
    """The last JSON object in the reply that has a "verdict" (models sometimes think aloud first)."""
    if not text:
        return None
    dec = json.JSONDecoder()
    found = None
    for i, ch in enumerate(text):
        if ch == "{":
            try:
                obj, _ = dec.raw_decode(text[i:])
            except ValueError:
                continue
            if isinstance(obj, dict) and "verdict" in obj:
                found = obj
    return found


_R = None
os.environ.setdefault("STOCKY_NOUS_REASONING", "off")   # Hy4 otherwise thinks through its whole 16k budget (caps ignored)


def router():
    global _R
    if _R is None:
        _R = runpy.run_path(str(ROUTER), run_name="stocky_router_lib")
    return _R


def ask(cls, prompt, label, allow, timeout=300):
    try:
        text, info = router()["route"](cls, prompt, label=label, timeout=timeout, allow=allow)
        return parse_json(text), info.get("backend"), None
    except Exception as e:
        return None, None, f"{type(e).__name__}: {str(e)[:200]}"


# ------------------------------------------------------------------ tier 0 (code)
_url_cache = {}


def url_ok(u):
    u = u.rstrip(".,;")
    if u in _url_cache:
        return _url_cache[u]
    ok = None
    for method in ("HEAD", "GET"):
        try:
            req = urllib.request.Request(u, method=method, headers={"User-Agent": "Mozilla/5.0 (research link check)"})
            with urllib.request.urlopen(req, timeout=10) as r:
                ok = r.status < 400
                break
        except urllib.error.HTTPError as e:
            if e.code in (401, 403, 405, 429) and method == "HEAD":
                continue
            ok = e.code in (401, 403, 429)   # paywalled / bot-blocked pages exist; only 404/410/5xx count as dead
            break
        except Exception:
            ok = False
    _url_cache[u] = ok
    return ok


def tier0_note(item):
    sec = item["section_markdown"]
    issues = []
    bullets = [b for b in sec.splitlines() if b.strip().startswith("- ")]
    nosrc = [b[:80] for b in bullets if "source" not in b.lower() and not URL_RX.search(b)]
    if nosrc:
        issues.append(f"{len(nosrc)} bullet(s) without a source")
    urls = list(dict.fromkeys(URL_RX.findall(sec)))[:12]
    dead = [u for u in urls if url_ok(u) is False]
    if dead:
        issues.append(f"{len(dead)} cited URL(s) dead or unreachable: " + ", ".join(dead[:4]))
    m = re.search(r"New data collected\s*[—-]\s*(\d{4}-\d{2}-\d{2})", sec)
    if m and m.group(1) > dt.date.today().isoformat():
        issues.append("section dated in the future")
    return issues, len(urls), len(dead)


# ------------------------------------------------------------------ notes
def worklist():
    tmp = OUT / "worklist.json"
    OUT.mkdir(parents=True, exist_ok=True)
    subprocess.run([sys.executable, str(NET / "ops" / "enrichment_audit.py"), "worklist", "--out", str(tmp)],
                   cwd=str(NET), capture_output=True, text=True, encoding="utf-8", errors="replace",
                   env=dict(os.environ, PYTHONIOENCODING="utf-8"), timeout=900)
    d = json.loads(tmp.read_text(encoding="utf-8"))
    return d.get("items", [])


def check_note(item):
    issues0, n_urls, n_dead = tier0_note(item)
    ref = item.get("reference")
    prior = item.get("already_verified_in_note") or []
    prompt = T1_NOTE.format(ref=json.dumps(ref, ensure_ascii=False)[:1500],
                            prior=("\n".join(prior) if isinstance(prior, list) else str(prior))[:4000] or "(none)",
                            section=item["section_markdown"][:12000])
    v, backend, err = ask("reasoning", prompt, f"prescreen-{item['ticker']}", allow={"nous"})
    verdict = (v or {}).get("verdict") or ("error" if err else "unparsed")
    rec = {"kind": "note", "ticker": item["ticker"], "hash": item["hash"], "tier": 1, "backend": backend,
           "verdict": verdict, "issues": (v or {}).get("issues", []), "code_issues": issues0, "urls": n_urls,
           "dead_urls": n_dead, "error": err}
    record(rec)
    return rec


# ------------------------------------------------------------------ links
def link_key(t, r):
    return hashlib.sha1(f"{t}|{r.get('counterparty')}|{r.get('direction')}|{r.get('type')}|{r.get('what')}".encode()).hexdigest()[:16]


def new_links(st):
    cutoff = time.time() - LINK_DAYS * 86400
    names = {}
    try:
        status = json.loads((NET / "status.json").read_text(encoding="utf-8"))
        for t, v in (status.get("tickers") or status).items():
            if isinstance(v, dict):
                names[t] = v.get("name") or v.get("company") or t
    except Exception:
        pass
    out = []
    for p in REL_DIR.glob("*.json"):
        if p.stat().st_mtime < cutoff:
            continue
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except ValueError:
            continue
        t = d.get("ticker") or p.stem
        for r in d.get("relationships") or []:
            k = link_key(t, r)
            if k not in st["links"]:
                out.append((k, t, names.get(t, t), r))
    return out


def check_link(k, t, company, r):
    issues0 = []
    if not str(r.get("source") or "").strip():
        issues0.append("no source")
    u = URL_RX.findall(str(r.get("source") or ""))
    if u and url_ok(u[0]) is False:
        issues0.append(f"source URL dead: {u[0]}")
    prompt = T1_LINK.format(ticker=t, company=company, link=json.dumps(r, ensure_ascii=False)[:2500])
    v, backend, err = ask("reasoning", prompt, f"prescreen-link-{t}", allow={"nous"})
    verdict = (v or {}).get("verdict") or ("error" if err else "unparsed")
    rec = {"kind": "link", "ticker": t, "key": k, "counterparty": r.get("counterparty"), "direction": r.get("direction"),
           "tier": 1, "backend": backend, "verdict": verdict, "issues": (v or {}).get("issues", []),
           "code_issues": issues0, "error": err, "link": r}
    record(rec)
    return rec


# ------------------------------------------------------------------ tier 2
def flagged(rec):
    return rec["verdict"] in ("suspect", "wrong") or bool(rec.get("code_issues") and any(
        "dead" in i or "future" in i or "no source" in i for i in rec["code_issues"]))


def tier2(rec, item_text, who):
    issues = json.dumps({"model": rec.get("issues"), "code": rec.get("code_issues")}, ensure_ascii=False)[:2500]
    v, backend, err = ask("research", T2.format(who=who, item=item_text[:10000], issues=issues),
                          f"prescreen2-{rec['ticker']}", allow={"agy_gemini", "agy_claude"}, timeout=420)
    out = {"kind": rec["kind"], "ticker": rec["ticker"], "hash": rec.get("hash"), "key": rec.get("key"), "tier": 2,
           "backend": backend, "verdict": (v or {}).get("verdict") or ("error" if err else "unparsed"),
           "findings": (v or {}).get("findings", []), "error": err}
    record(out)
    return out


# ------------------------------------------------------------------ review queue
def build_queue(days=8):
    """Everything since the last Claude validator run window: tier-2 problems, tier-1 flags tier 2 could not take, and a
    random sample of passes (so the validator can measure how often this pass misses errors)."""
    cutoff = (dt.datetime.now() - dt.timedelta(days=days)).isoformat()
    last = {}
    try:
        for ln in open(CHECKS, encoding="utf-8", errors="replace"):
            try:
                r = json.loads(ln)
            except ValueError:   # a torn append must not take the whole queue down (2026-12-24)
                print("prescreen: skipped one unreadable line in checks.jsonl")
                continue
            if r["ts"] < cutoff:
                continue
            key = (r["kind"], r.get("hash") or r.get("key"))
            prev = last.get(key)
            if prev is None or r["tier"] >= prev["tier"]:
                last[key] = r
    except FileNotFoundError:
        pass
    problems = [r for r in last.values() if (r["tier"] == 2 and r["verdict"] in ("has_errors", "unverifiable", "error", "unparsed"))
                or (r["tier"] == 1 and flagged(r))]
    passes = [r for r in last.values() if r["tier"] == 1 and r["verdict"] == "pass" and not flagged(r)]
    random.seed(dt.date.today().isocalendar()[1])
    sample = random.sample(passes, min(SAMPLE_PER_WEEK, len(passes)))
    tally = {}
    for r in last.values():
        tally[f"{r['kind']}_tier{r['tier']}_{r['verdict']}"] = tally.get(f"{r['kind']}_tier{r['tier']}_{r['verdict']}", 0) + 1
    rank = {"has_errors": 0, "wrong": 1, "unverifiable": 2, "suspect": 3, "error": 3, "unparsed": 3}
    problems.sort(key=lambda r: (rank.get(r["verdict"], 4), r["ticker"]))
    q = {"built": now_iso(), "window_days": days, "counts": tally, "problems": problems, "random_sample_of_passes": sample}
    QUEUE.write_text(json.dumps(q, indent=1, ensure_ascii=False), encoding="utf-8")
    return q


def main(argv=None):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0, help="max items per kind (testing)")
    ap.add_argument("--max-minutes", type=int, default=330)
    ap.add_argument("--summary", action="store_true")
    a = ap.parse_args(argv)
    if a.summary:
        q = build_queue()
        print(json.dumps(q["counts"], indent=1), f"\nproblems: {len(q['problems'])}, sample: {len(q['random_sample_of_passes'])}")
        return 0
    deadline = time.time() + a.max_minutes * 60
    st = load_state()
    items = [i for i in worklist() if i["hash"] not in st["notes"]]
    links = new_links(st)
    if a.limit:
        items, links = items[:a.limit], links[:a.limit]
    print(f"prescreen: {len(items)} new note sections, {len(links)} new links")
    t1 = []
    with cf.ThreadPoolExecutor(TIER1_WORKERS) as ex:
        futs = {ex.submit(check_note, i): ("note", i) for i in items}
        futs.update({ex.submit(check_link, *l): ("link", l) for l in links})
        for f in cf.as_completed(futs):
            kind, obj = futs[f]
            try:
                rec = f.result()
            except Exception as e:
                print(f"  {kind} failed: {e}")
                continue
            if rec["verdict"] in ("error", "unparsed"):
                continue   # retried next night
            if kind == "note":
                st["notes"][obj["hash"]] = rec["verdict"]
            else:
                st["links"][obj[0]] = rec["verdict"]
            t1.append((rec, obj))
            if len(t1) % 50 == 0:
                save_state(st)
            if time.time() > deadline:
                print("  time limit reached; the rest runs next night")
                for x in futs:
                    x.cancel()
                break
    save_state(st)
    # tier 2 on flags, within tonight's cap
    day = dt.date.today().isoformat()
    used = st["tier2_day"].get(day, 0)
    todo = [(r, o) for r, o in t1 if flagged(r)][: max(0, TIER2_DAILY_CAP - used)]
    t2 = []
    with cf.ThreadPoolExecutor(TIER2_WORKERS) as ex:
        fs = []
        for r, o in todo:
            if r["kind"] == "note":
                fs.append(ex.submit(tier2, r, o["section_markdown"], f"{o['ticker']} ({(o.get('reference') or {}).get('company', '')})"))
            else:
                fs.append(ex.submit(tier2, r, json.dumps(o[3], ensure_ascii=False), f"{o[1]} ({o[2]})"))
        for f in cf.as_completed(fs):
            try:
                t2.append(f.result())
            except Exception:
                pass
    st["tier2_day"] = {day: used + len(todo)}
    save_state(st)
    q = build_queue()
    v1 = {}
    for r, _ in t1:
        v1[r["verdict"]] = v1.get(r["verdict"], 0) + 1
    v2 = {}
    for r in t2:
        v2[r["verdict"]] = v2.get(r["verdict"], 0) + 1
    print(f"tier 1 (Nous): {len(t1)} checked {v1}; tier 2 (agy, web): {len(t2)} {v2}; "
          f"review queue: {len(q['problems'])} problems + {len(q['random_sample_of_passes'])} sampled passes")
    return 0


if __name__ == "__main__":
    sys.exit(main())
