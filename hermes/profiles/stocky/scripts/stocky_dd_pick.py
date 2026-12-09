"""Pick and claim the next deep-dive ticker deterministically (replaces lane steps 1, 2, 3, 6).

Rule (from the lane prompt): first ticker in universe.json order whose note has no tagged
deep-dive section; otherwise the ticker whose last tagged deep-dive is oldest, if it is at
least MIN_AGE_DAYS old. Tickers without a note are skipped. A ticker claimed by another
live lane is skipped, so concurrent lanes never dive the same name.

Usage:
  stocky_dd_pick.py [--owner JOB] [--min-age-days N] [--dry-run] [--json]
Prints a compact context block for the agent, or nothing-to-do. Exit 0 = claimed, 1 = none.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import sys

sys.path.insert(0, str(__import__("pathlib").Path(__file__).parent))
import stocky_dd_lib as L  # noqa: E402

RECENT_BULLETS = 20
ANALYST_DAYS = 45
NEWS_MAX = 15
NAME_STOP = {"inc.", "corp", "corporation", "company", "holdings", "group", "limited", "technologies",
             "technology", "systems", "international", "global", "the", "plc", "n.v."}
BULLET_CHARS = 150
PROJECT_PY = r"C:\Users\David\AppData\Local\Programs\Python\Python312\python.exe"


def candidates(min_age_days: int):
    cutoff = (dt.date.today() - dt.timedelta(days=min_age_days)).isoformat()
    never, stale = [], []
    for i, t in enumerate(L.load_universe()):
        st = L.note_state(t)
        if st is None:
            continue
        if st["last_deep"] is None:
            never.append((i, st))
        elif st["last_deep"] <= cutoff:
            stale.append((st["last_deep"], i, st))
    stale.sort(key=lambda x: (x[0], x[1]))
    out = [s for _, s in never] + [s for _, _, s in stale]
    # Stocky v6 soft priority (Claude 2026-12-09): names in the current forecast set or the neglect map go first
    # (their deep dives feed the forecast dossier). Missing files = old order.
    pri = v6_priority()
    if pri:
        out = [s for s in out if s["ticker"] in pri] + [s for s in out if s["ticker"] not in pri]
    return out


def v6_priority(neglect_top=40):
    names = set()
    try:
        fc = L.NET / "raw_data" / "forecasts"
        qf = sorted(fc.glob("questions_*.json"), key=lambda p: p.stat().st_mtime, reverse=True)[:2]
        for f in qf:
            names |= {q["ticker"] for q in json.loads(f.read_text(encoding="utf-8")).get("questions", [])}
    except (OSError, ValueError):
        pass
    try:
        ng = json.loads((L.NET / "raw_data" / "neglect.json").read_text(encoding="utf-8"))
        names |= {x["ticker"] for x in ng.get("ranked", [])[:neglect_top]}
    except (OSError, ValueError):
        pass
    return names


def _jload(rel):
    try:
        return json.loads((L.NET / "raw_data" / rel).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


_ANALYST_CODE = r'''
import sys, pandas as pd
a = pd.read_parquet(sys.argv[1]); t = sys.argv[2]; days = int(sys.argv[3])
a = a[(a["ticker"] == t) & (pd.to_datetime(a["GradeDate"]) >= pd.Timestamp.now() - pd.Timedelta(days, unit="D"))]
for _, r in a.sort_values("GradeDate", ascending=False).head(12).iterrows():
    print(f"analyst (yfinance): {str(r['GradeDate'])[:10]} {r['Firm']} {r['Action']} -> {r['ToGrade']}, target {r['currentPriceTarget']}")
'''


def analyst_actions(t: str) -> list[str]:
    """Recent analyst actions from collectors/analyst_targets.py output. Run in the project Python
    (it has pandas/pyarrow; Hermes' script interpreter may not)."""
    import subprocess
    try:
        r = subprocess.run([PROJECT_PY, "-c", _ANALYST_CODE, str(L.NET / "raw_data" / "analyst_history.parquet"),
                            t, str(ANALYST_DAYS)], capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=60)
        return [ln for ln in r.stdout.splitlines() if ln.startswith("analyst")]
    except Exception:
        return []


def project_data(t: str, company: str, existing: list[str]) -> list[str]:
    """Facts the collectors already have for this ticker, so the agent need not search for them.
    News headlines are filtered by a static relevance rule (ticker or company-name token in the
    title) and by TF-IDF against bullets already in the note, so only new, on-topic leads remain."""
    out = []
    ev = _jload("events.json").get("tickers", {}).get(t)
    if ev:
        out.append("events.json: " + ", ".join(f"{k}={v}" for k, v in ev.items() if v not in (None, "")))
    sec = _jload("sec_signals.json").get("tickers", {}).get(t)
    if sec:
        ins = sec.get("insider") or {}
        out.append(f"sec_signals.json: last 10-K {sec.get('last_10k')}, last 10-Q {sec.get('last_10q')}, "
                   f"Form 4 filings {ins.get('form4_filings')}, insider buys {ins.get('buy_count')} / sells {ins.get('sell_count')}")
    out += analyst_actions(t)
    news = _jload("news.json").get("tickers", {}).get(t) or []
    words = {w for w in re.findall(r"[a-z]{4,}", company.lower()) if w not in NAME_STOP}
    rel = [n for n in news if re.search(r"\b" + re.escape(t) + r"\b", n.get("title", ""))
           or words & set(re.findall(r"[a-z]{4,}", n.get("title", "").lower()))]
    dups = L.near_duplicates([n.get("title", "") for n in rel], existing, threshold=0.6)
    kept = [n for i, n in enumerate(rel) if i not in dups][:NEWS_MAX]
    for n in kept:
        out.append(f"news lead: {n.get('published', '')[:10]} {n.get('publisher')}: {n.get('title')} {n.get('link')}")
    if news:
        out.append(f"(news.json: {len(news)} headlines, {len(news) - len(rel)} off-topic and {len(dups)} already in the note were dropped)")
    return out


def context_block(st: dict, company: str) -> str:
    deep = [s for s in st["sections"] if s["deep"]]
    recent = [b for s in deep for b in s["bullets"]][-RECENT_BULLETS:]
    lines = [
        "DEEP-DIVE TARGET (picked and claimed by stocky_dd_pick.py: do not scan the universe or other notes)",
        f"ticker: {st['ticker']}",
        f"company (status.json): {company or 'UNKNOWN - confirm identity before researching'}",
        f"note: {st['path'].as_posix()}",
        f"last tagged deep-dive: {st['last_deep'] or 'never'} ({st['n_deep']} tagged sections)",
        f"already recorded (latest {len(recent)} bullets, truncated; do not repeat these facts):",
    ]
    lines += ["  " + b[:BULLET_CHARS] + ("…" if len(b) > BULLET_CHARS else "") for b in recent] or ["  (none)"]
    allb = [b for s in st["sections"] for b in s["bullets"]]
    pdata = project_data(st["ticker"], company, allb)
    if pdata:
        lines.append("PROJECT DATA already collected (use for '(our data: X as of DATE)' and as leads; verify before citing):")
        lines += ["  " + x for x in pdata]
    return "\n".join(lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--owner", default="lane")
    ap.add_argument("--min-age-days", type=int, default=L.MIN_AGE_DAYS)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    names = L.company_names()
    for st in candidates(a.min_age_days):
        t = st["ticker"]
        if a.dry_run:
            if L.claim_info(t):
                continue
        elif not L.claim(t, a.owner):
            continue
        if not a.dry_run:
            L.ledger({"event": "claim", "ticker": t, "owner": a.owner})
        if a.json:
            print(json.dumps({"ticker": t, "company": names.get(t, ""), "note": st["path"].as_posix(),
                              "last_deep": st["last_deep"]}))
        else:
            print(context_block(st, names.get(t, "")))
        return 0
    print(f"NOTHING TO DO: every universe ticker with a note has a tagged deep-dive newer than "
          f"{a.min_age_days} days or is claimed by another lane.")
    return 1


if __name__ == "__main__":
    sys.exit(main())
