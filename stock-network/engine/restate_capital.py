"""Restate a plan's whole-share allocation to a new capital at the SAME entry prices and target weights (no LLM, no re-pick).
Used once on 2026-12-20 to start plan 2026-12 from the carried book value ($29,638.72) instead of a fresh $30,000.
  python engine/restate_capital.py --month 2026-12 [--capital X]   # default X = util.book_value_before(month)"""
import argparse, shutil, sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from util import ROOT, START_CAPITAL, load_json, save_json, log, book_value_before, ctx_from, add_ctx_args


def run(month, capital=None, ctx=None):
    rec = ctx.rec_dir
    plan = load_json(ctx.plan_path(month))
    capital = round(float(capital if capital is not None else book_value_before(rec, month)), 2)
    old = float(plan["capital"])
    (rec / "_superseded").mkdir(exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M")
    for suffix in (".json", ".tracking.json", ".md"):
        f = rec / f"{month}{suffix}"
        if f.exists():
            shutil.copy2(f, rec / "_superseded" / f"pre_carry_{stamp}_{month}{suffix}")
    from pypfopt import DiscreteAllocation
    import pandas as pd
    pos = plan["positions"]
    w = {p["ticker"]: float(p["weight"]) for p in pos}
    lp = pd.Series({p["ticker"]: float(p["entry_price"]) for p in pos})
    alloc, _ = DiscreteAllocation(w, lp, total_portfolio_value=capital).greedy_portfolio()
    invested = 0.0
    for p in pos:
        p["shares"] = int(alloc.get(p["ticker"], 0))
        p["dollars"] = round(p["shares"] * p["entry_price"], 2)
        p["actual_weight"] = round(p["dollars"] / capital, 4)
        invested += p["dollars"]
        tr = p.get("trade") or {}
        if "max_loss_if_stopped_dollars" in tr:
            tr["max_loss_if_stopped_dollars"] = round(p["dollars"] * -tr["stop_loss_pct"] / 100, 0)
    r = capital / old
    ls = plan.get("long_short") or {}
    if ls:   # alternative 130/30 book: dollars scale, shares re-derived
        ls["capital"] = capital
        for x in ls.get("longs", []) + ls.get("shorts", []):
            x["dollars"] = round(x["dollars"] * r, 2)
            lim = (x.get("trade") or {}).get("entry_limit")
            if lim:
                x["shares"] = int(abs(x["dollars"]) // lim) * (1 if x["dollars"] > 0 else -1)
            if "max_loss_if_stopped_dollars" in (x.get("trade") or {}):
                x["trade"]["max_loss_if_stopped_dollars"] = round(x["trade"]["max_loss_if_stopped_dollars"] * r, 0)
    plan["capital"], plan["start_capital"], plan["carried_in"] = capital, START_CAPITAL, abs(capital - START_CAPITAL) > 0.005
    plan["invested"], plan["cash"] = round(invested, 2), round(capital - invested, 2)
    plan["carry_note"] = (f"2026-12-20: restated from ${old:,.2f} to ${capital:,.2f} (book value carried in from the superseded early-December plan) "
                          "at the same entry prices and target weights; no re-pick. Original start $30,000.")
    save_json(ctx.plan_path(month), plan)
    if (load_json(rec / "current.json", {}) or {}).get("month") == month:
        save_json(rec / "current.json", plan)
    import report
    (rec / f"{month}.md").write_text(report.render_md(plan), encoding="utf-8")
    tr = load_json(ctx.track_path(month)) or {}
    if tr:   # force a clean recompute of the value series with the new share counts (hypotheses are kept)
        tr["series"] = []
        save_json(ctx.track_path(month), tr)
    import track
    track.run(month, False, ctx)
    log(f"[restate] {month}: capital ${old:,.2f} -> ${capital:,.2f}, invested ${invested:,.2f}, cash ${plan['cash']:,.2f}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--month", required=True)
    ap.add_argument("--capital", type=float, default=None)
    add_ctx_args(ap)
    a = ap.parse_args()
    run(a.month, a.capital, ctx_from(a))
