"""Deep research with Gemini 4 Neon (agy, web search) on the plan's names before a monthly plan (Claude, 2026-12-28).

DP: the Gemini weekly quota just reset; use Gemini Neon (the balanced model) for a deeper research piece.
For each name: dated catalysts in the coming month, guidance and estimate changes, supply-chain shifts (orders, customers,
suppliers), the bear case, and what would change a 1-month view, every fact with a source. Evidence only: it never
changes the plan; the monthly recommender and Stocky's dossier can read it.

    python engine/boost/neon_research.py                    # current holdings + top forecast names
    python engine/boost/neon_research.py --tickers MU AMD   # chosen names
Output: raw_data/boost/neon/<YYYY-MM-DD>/<T>.md and index.md. Runs 3 at a time; skips names already done today.
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import datetime as dt
import json
import subprocess
import sys
from pathlib import Path

NET = Path(__file__).resolve().parents[2]
AGY = r"C:\Users\David\AppData\Local\agy\bin\agy.exe"
MODEL = "gemini-4-neon-high"
OUT = NET / "raw_data" / "boost" / "neon" / dt.date.today().isoformat()

PROMPT = """Deep research brief on {name} ({t}), as of {today}. Search the web thoroughly (company releases, SEC filings,
earnings-call transcripts, reputable press, analyst actions). Cover, with a source (publisher + date + URL) on every fact:
1. Dated catalysts in the next 5 weeks (earnings date, product launches, investor days, regulatory decisions, lock-ups).
2. Latest guidance and how consensus estimates and price targets moved in the last 60 days (firm, old -> new, date).
3. Supply-chain changes in the last 90 days: orders, customer wins/losses, supplier issues, capacity, pricing (name the
   counterparties and their tickers).
4. The strongest bear case right now, with evidence.
5. What would most change a one-month view of the stock, up or down, and how likely each is.
Mark anything you could not confirm with a source as UNCONFIRMED. Plain markdown, headed sections, bullets, no preamble."""


def names():
    cur = json.loads((NET / "monthly_recommendations" / "current.json").read_text(encoding="utf-8"))
    out = [p["ticker"] for p in cur.get("positions", [])]
    pooled = sorted((NET / "raw_data" / "forecasts").glob("pooled_*.json"))
    if pooled:
        try:
            d = json.loads(pooled[-1].read_text(encoding="utf-8"))
            rows = d.get("names") or d.get("tickers") or d.get("rows") or []
            for r in rows if isinstance(rows, list) else rows.keys():
                t = r.get("ticker") if isinstance(r, dict) else r
                if t and t not in out:
                    out.append(t)
                if len(out) >= 24:
                    break
        except Exception:
            pass
    return out


def company(t):
    try:
        f = json.loads((NET / "raw_data" / "fundamentals" / f"{t}.json").read_text(encoding="utf-8"))
        return f.get("name") or f.get("longName") or f.get("company") or t
    except Exception:
        return t


def one(t):
    path = OUT / f"{t}.md"
    if path.exists():
        return t, "skipped (done today)"
    prompt = PROMPT.format(name=company(t), t=t, today=dt.date.today().isoformat())
    try:
        r = subprocess.run([AGY, "-p", prompt, "--model", MODEL, "--print-timeout", "900s"], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=1000, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        out, rc = (r.stdout or "").strip(), r.returncode
    except subprocess.TimeoutExpired:
        out, rc = "", 124
    if rc != 0 or len(out) < 400:
        return t, f"failed rc={rc}: {(out or '')[:160]}"
    path.write_text(f"# {company(t)} ({t}): Gemini 4 Neon deep research, {dt.date.today()}\n\n{out}\n", encoding="utf-8")
    return t, f"ok ({len(out):,} chars)"


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    ap = argparse.ArgumentParser()
    ap.add_argument("--tickers", nargs="*")
    a = ap.parse_args()
    OUT.mkdir(parents=True, exist_ok=True)
    ts = a.tickers or names()
    res = {}
    with cf.ThreadPoolExecutor(3) as ex:
        for t, s in ex.map(one, ts):
            res[t] = s
            print(t, s, flush=True)
    (OUT / "index.md").write_text("# Gemini 4 Neon deep research, " + dt.date.today().isoformat() + "\n\n"
                                  + "\n".join(f"- [{t}]({t}.md): {s}" for t, s in res.items()) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
