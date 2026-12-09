"""Boost item 3: red-team agents attack each current pick. Claude, 2026-12-09.

For every position in monthly_recommendations/current.json, one adversarial forecaster (claude-opus slot, web search on)
gets the pick's own thesis/catalyst/risk/hypotheses and is told to build the STRONGEST case that the pick underperforms SPY
this month: what the thesis ignores, crowding, valuation, supply-chain read-throughs, dated risks inside the window,
plus concrete kill triggers. It returns p_underperform (a resolvable question: the stock's return from the plan's entry
date to month end is below SPY's) and a severity.

The red team never changes the plan (only engine/recommend.py allocates). Its output is evidence:
  raw_data/boost/redteam_<M>.json (one record per ticker, with sources) and redteam_<M>.md
  The p_underperform rows are scored at month end by --score (Brier vs 0.5 and vs the plan's own P(beat SPY)), so we learn
  whether red-team alarms predict losers before anyone acts on them.
Run:  python engine/boost/red_team.py [--tickers MU NVDA] [--redo] | --score 2026-12
"""
from __future__ import annotations

import argparse
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pit_common as PC  # noqa: E402,F401
from pit_common import MI  # noqa: E402
import llm_client as LC  # noqa: E402
from util import RAW, ROOT, load_json, save_json  # noqa: E402

OUT = RAW / "boost"
SLOT = "claude-opus"


def plan():
    return load_json(ROOT / "monthly_recommendations" / "current.json", {}) or {}


def prompt_for(p, month, asof, end):
    keep = {k: p.get(k) for k in ("ticker", "weight", "entry_price", "entry_date", "thesis", "catalyst", "risk", "hypotheses",
                                  "forecast_1m", "conviction", "cluster_members")}
    keep["cluster_members"] = str(keep.get("cluster_members"))[:300]
    return f"""You are a RED-TEAM analyst for a SIMULATED (paper-trading, no real money) stock research system. Today is {datetime.now():%Y-%m-%d}.
The system holds {p['ticker']} in its {month} plan (bought {p.get('entry_date')}, the window ends {end}). Your job is to build the
STRONGEST honest case that {p['ticker']} will UNDERPERFORM SPY from the entry date to {end}. Attack the thesis below:
what it ignores, what is already priced in, crowding and positioning, valuation, dated risks inside the window (earnings,
guidance, lock-ups, macro dates, customer/supplier read-throughs, competitors' reports), and anything in recent news or filings.
USE WEB SEARCH. Every fact needs a source (URL or filing name + date); no figures from memory. Then judge fairly:
p_underperform is your calibrated probability that the stock's return from {p.get('entry_date')} to {end} is below SPY's
(0.5 = no view; do not inflate it because your role is adversarial).
Output ONLY one JSON object:
{{"ticker":"{p['ticker']}","bear_case":["3-6 bullets, each with its source"],"thesis_gaps":["what the thesis ignores"],
"dated_risks":[{{"date":"YYYY-MM-DD","event":"...","why":"..."}}],"kill_triggers":["observable events that should end the position"],
"severity":"low|medium|high","p_underperform":0.5,"sources":["..."]}}

PICK:
{json.dumps(keep, default=str)[:6000]}"""


def run(tickers=None, redo=False, workers=3):
    c = plan()
    month, asof = c.get("month"), c.get("asof")
    if not month:
        print("[redteam] no current plan")
        return
    end = str(PC.month_end(month))
    OUT.mkdir(parents=True, exist_ok=True)
    f = OUT / f"redteam_{month}.json"
    doc = load_json(f) or {"month": month, "plan_created_at": c.get("created_at"), "records": {}}
    if doc.get("plan_created_at") != c.get("created_at"):   # the plan was re-issued: red-team the new one
        doc = {"month": month, "plan_created_at": c.get("created_at"), "records": {}, "superseded": doc.get("records")}
    slot = LC.load_slots(ids=[SLOT], enabled_only=False)[0]
    todo = [p for p in c.get("positions", []) if (not tickers or p["ticker"] in tickers) and (redo or p["ticker"] not in doc["records"])]
    print(f"[redteam] {month}: {len(todo)} picks to attack", flush=True)

    def one(p):
        obj, info = LC.ask_json(prompt_for(p, month, asof, end), slot, tag=f"redteam_{month}_{p['ticker']}",
                                require_keys=["p_underperform"], timeout=900)
        if obj is None:
            print(f"[redteam] {p['ticker']}: no answer (capped={info.get('capped')})", flush=True)
            return
        try:
            obj["p_underperform"] = float(np.clip(float(obj["p_underperform"]), 0.02, 0.98))
        except (TypeError, ValueError):
            return
        obj.update({"model": info.get("model"), "created_at": datetime.now().isoformat(timespec="seconds"),
                    "entry_date": p.get("entry_date"), "plan_p_beat_spy": (p.get("forecast_1m") or {}).get("p_beat_spy")
                    if isinstance(p.get("forecast_1m"), dict) else None})
        doc["records"][p["ticker"]] = obj
        save_json(f, doc)
        print(f"[redteam] {p['ticker']}: severity {obj.get('severity')}, p_underperform {obj['p_underperform']:.2f}", flush=True)

    with ThreadPoolExecutor(max_workers=workers) as ex:
        list(ex.map(one, todo))
    write_md(doc)


def write_md(doc):
    rs = doc["records"]
    order = sorted(rs, key=lambda t: -rs[t].get("p_underperform", 0))
    L = [f"# Red team — {doc['month']} plan", "",
         "Adversarial review of each pick (claude-opus, web search). Evidence only: the plan is unchanged. "
         "p_underperform = P(return from entry to month end < SPY).", ""]
    for t in order:
        r = rs[t]
        L += [f"## {t} — severity {r.get('severity')}, p_underperform {r.get('p_underperform'):.2f}", ""]
        L += [f"- {b}" for b in (r.get("bear_case") or [])[:6]]
        if r.get("kill_triggers"):
            L += ["", "Kill triggers: " + "; ".join(map(str, r["kill_triggers"][:5]))]
        L.append("")
    (OUT / f"redteam_{doc['month']}.md").write_text("\n".join(L), encoding="utf-8")


def score(month):
    doc = load_json(OUT / f"redteam_{month}.json")
    if not doc:
        return None
    px = MI.prices()
    end = str(PC.month_end(month))
    if pd.Timestamp(end) > px.index.max():
        print(f"[redteam] {month} has not ended")
        return None
    out = []
    for t, r in doc["records"].items():
        a, b = PC.last_close_on(px[t], r["entry_date"]), PC.last_close_on(px[t], end)
        sa, sb = PC.last_close_on(px["SPY"], r["entry_date"]), PC.last_close_on(px["SPY"], end)
        if not all([a, b, sa, sb]):
            continue
        y = int(b / a - 1 < sb / sa - 1)
        out.append({"ticker": t, "y_underperform": y, "p_red": r["p_underperform"],
                    "p_plan": None if r.get("plan_p_beat_spy") is None else 1 - float(r["plan_p_beat_spy"])})
    d = pd.DataFrame(out)
    res = {"month": month, "n": len(d), "brier_red": round(float(((d.p_red - d.y_underperform) ** 2).mean()), 4),
           "brier_coin": round(float(((0.5 - d.y_underperform) ** 2).mean()), 4)}
    if d["p_plan"].notna().any():
        dd = d[d.p_plan.notna()]
        res["brier_plan"] = round(float(((dd.p_plan - dd.y_underperform) ** 2).mean()), 4)
    doc["score"] = res
    save_json(OUT / f"redteam_{month}.json", doc)
    print(json.dumps(res))
    return res


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--tickers", nargs="*")
    ap.add_argument("--redo", action="store_true")
    ap.add_argument("--score")
    a = ap.parse_args()
    if a.score:
        score(a.score)
    else:
        run(a.tickers, a.redo)
        # also score any finished month that has a red-team file but no score yet
        for f in sorted(OUT.glob("redteam_*.json")):
            d = load_json(f) or {}
            if not d.get("score") and d.get("month") and d["month"] != plan().get("month"):
                score(d["month"])


if __name__ == "__main__":
    main()
