#!/usr/bin/env python3
"""Print the compact classical-analysis input for tickers (the exact DATA block classical_narrative.py sends to agy),
and save results written by another model in the same schema.

  python collectors/classical_input.py show T1 T2 ...     -> JSON list on stdout
  python collectors/classical_input.py save FILE.json [--model NAME]
      FILE holds {"results": [...]} in the classical.txt schema; each valid item is written to raw_data/classical/<T>.json
Used when Gemini quota is short: Claude Code subagents write the narratives from the same numbers and rules.
"""
import argparse, json, sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from classical_narrative import FUND, OUT, VIEWS, compact  # noqa: E402
from common import load_json, save_json  # noqa: E402

KEYS = ["ticker", "classical_view", "confidence", "summary", "business_model", "profitability", "growth",
        "balance_sheet", "cash_flow_quality", "valuation", "moat", "risks", "bull_case", "bear_case", "verdict"]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["show", "save"])
    ap.add_argument("args", nargs="+")
    ap.add_argument("--model", default="claude-sonnet (Claude Code subagent)")
    a = ap.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")
    if a.cmd == "show":
        print(json.dumps([compact(load_json(FUND / f"{t.upper()}.json")) for t in a.args], ensure_ascii=False))
        return
    obj = json.loads(Path(a.args[0]).read_text(encoding="utf-8"))
    ok, bad = [], []
    for item in obj.get("results", []):
        t = str(item.get("ticker", "")).upper()
        missing = [k for k in KEYS if k not in item]
        if not (FUND / f"{t}.json").exists() or item.get("classical_view") not in VIEWS or missing:
            bad.append(f"{t}: missing {missing}" if missing else f"{t}: bad view/ticker")
            continue
        item["ticker"] = t
        item["as_of"] = load_json(FUND / f"{t}.json")["as_of"]
        item["_meta"] = {"model": a.model, "written_at": datetime.now().isoformat(timespec="seconds")}
        save_json(OUT / f"{t}.json", item)
        ok.append(t)
    print(f"saved {len(ok)}: {' '.join(ok)}")
    if bad:
        print("rejected: " + "; ".join(bad))


if __name__ == "__main__":
    main()
