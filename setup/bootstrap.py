#!/usr/bin/env python3
"""First full data build on a fresh machine, in dependency order.

    python setup/bootstrap.py --root <stock-network folder> [--month 2027-01] [--no-llm]

Uses the seed files shipped in stock-network/raw_data (universe, exclusions, relationship research,
classical narratives) and downloads everything else (prices, fundamentals, SEC data, news).
--no-llm builds the plan without the agy/Gemini review (use it until agy is signed in).
Takes roughly 1-2 hours for ~200 tickers, mostly yfinance and SEC downloads.
"""
import argparse, os, subprocess, sys, time
from datetime import datetime
from pathlib import Path


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", required=True)
    ap.add_argument("--month", default=f"{datetime.now():%Y-%m}")
    ap.add_argument("--no-llm", action="store_true")
    a = ap.parse_args()
    root = Path(a.root).resolve()
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    rec = ["engine/recommend.py", "--month", a.month, "--force"] + (["--no-llm"] if a.no_llm else [])
    steps = [
        ["collectors/run_weekly.py", "--skip-discovery"],   # universe, prices, correlations, edge stats, signals, SEC, events, news, graph
        ["collectors/edge_stats.py"],                        # second pass now that graph.json exists
        ["collectors/build_graph.py"],
        ["collectors/fundamentals.py"],
        ["collectors/classical_narrative.py"],               # agy; only tickers without a shipped narrative
        ["engine/tech100.py"],
        rec,
        ["engine/run_daily.py"],
        ["ops/validate_data.py", "--no-spot"],
        ["ops/build_obsidian.py"],
        ["ops/build_report.py"],
    ]
    if a.no_llm:
        steps.remove(["collectors/classical_narrative.py"])
    for s in steps:
        t0 = time.time()
        print(f"==> {' '.join(s)}", flush=True)
        r = subprocess.run([sys.executable, *s], cwd=root, env=env)
        print(f"    exit {r.returncode} in {time.time() - t0:.0f}s", flush=True)
        if r.returncode != 0 and s[0] in ("collectors/run_weekly.py", "engine/recommend.py"):
            sys.exit(f"stopped: {s[0]} failed")
    print("bootstrap done: open reports/index.html and monthly_recommendations/current.json")


if __name__ == "__main__":
    main()
