"""Stage 6: maintain monthly_learner/index.json and monthly_recommendations/ledger.json."""
import argparse, sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from util import load_json, save_json, log, add_ctx_args, ctx_from, load_config, carry_segments


def run(ctx):
    cfg = load_config(ctx.config_path)
    capital0 = cfg.get("capital", 30000)
    # ---- learner index
    idx = []
    for p in sorted(ctx.learn_dir.glob("????-??.json")):
        r = load_json(p, {})
        pp = r.get("previous_plan") or {}
        idx.append({"review_month": r.get("review_month"), "file": p.name, "return_pct": pp.get("return_pct"),
                    "spy_return_pct": pp.get("spy_return_pct"), "tech100_return_pct": pp.get("tech100_return_pct"),
                    "alpha_vs_tech100_pp": pp.get("alpha_vs_tech100_pp"), "verdict": r.get("verdict"), "alpha_vs_spy_pp": pp.get("alpha_vs_spy_pp"),
                    "lessons_learned": r.get("lessons_learned"), "repeating_patterns": r.get("repeating_patterns"),
                    "signal_ic": {k: v.get("ic") for k, v in (r.get("signal_ic") or {}).items()},
                    "weights_after": (r.get("adjustments") or {}).get("weights_after"), "generated_at": r.get("generated_at")})
    save_json(ctx.learn_dir / "index.json", {"updated": datetime.now().isoformat(timespec="seconds"), "reports": idx})
    # ---- ledger
    # 2026-12-20: plans carry the real book value forward. Superseded (re-planned) segments come first in the chain, then each
    # finalized month; every plan's own return compounds on the previous end value, starting from the original capital0.
    entries, eq = [], capital0
    open_entry = None
    segs = sorted(carry_segments(ctx.rec_dir), key=lambda s: (s["month"], s.get("end_date") or ""))
    seg_rows = []
    for s in segs:
        start = eq
        eq = float(s["end_value"]) if (s.get("end_value") is not None and s.get("start_value") is not None and abs(eq - float(s["start_value"])) < 0.5) \
            else eq * (1 + s["return_pct"] / 100)
        seg_rows.append({"month": s["month"], "plan": s.get("plan"), "entry_date": s.get("entry_date"), "end_date": s.get("end_date"),
                         "return_pct": s["return_pct"], "spy_return_pct": s.get("spy_return_pct"), "tech100_return_pct": s.get("tech100_return_pct"),
                         "equity_start": round(start, 2), "equity_end": round(eq, 2), "superseded": True})
    for p in sorted(ctx.rec_dir.glob("????-??.tracking.json")):
        t = load_json(p, {})
        if not t.get("finalized"):
            open_entry = {"month": t.get("month"), "as_of": t.get("as_of"), "return_pct": t.get("pnl_pct"),
                          "spy_return_pct": (t.get("benchmarks_pct") or {}).get("SPY"), "value": t.get("value"),
                          "tech100_return_pct": (t.get("benchmarks_pct") or {}).get("TECH100"), "alpha_tech100_pp": t.get("alpha_tech100_pp")}
            continue
        r, s = t["return_pct"], t.get("spy_return_pct")
        start = eq
        eq = float(t["value"]) if (t.get("value") is not None and t.get("capital") is not None and abs(eq - float(t["capital"])) < 0.5) \
            else eq * (1 + r / 100)
        entries.append({"month": t["month"], "entry_date": t["entry_date"], "end_date": t["end_date"], "return_pct": r,
                        "spy_return_pct": s, "alpha_pp": None if s is None else round(r - s, 3),
                        "tech100_return_pct": t.get("tech100_return_pct"),
                        "alpha_tech100_pp": None if t.get("tech100_return_pct") is None else round(r - t["tech100_return_pct"], 3),
                        "beat_tech100": None if t.get("tech100_return_pct") is None else bool(r > t["tech100_return_pct"]),
                        "qqq_return_pct": (t.get("benchmarks_pct") or {}).get("QQQ"),
                        "soxx_return_pct": (t.get("benchmarks_pct") or {}).get("SOXX"),
                        "max_drawdown_pct": t.get("max_drawdown_pct"), "equity_start": round(start, 2), "equity_end": round(eq, 2)})
    spy_eq = tech_eq = capital0
    for e in seg_rows + entries:
        spy_eq *= 1 + (e["spy_return_pct"] or 0) / 100
        e["spy_equity_end"] = round(spy_eq, 2)
        tech_eq *= 1 + (e.get("tech100_return_pct") or 0) / 100
        e["tech100_equity_end"] = round(tech_eq, 2)
    led = {"updated": datetime.now().isoformat(timespec="seconds"), "start_capital": capital0, "simulated": True,
           "superseded_segments": seg_rows, "months": entries, "equity_curve": [{"date": "start", "equity": capital0, "tech100_equity": capital0, "spy_equity": capital0}] +
                        [{"date": e["end_date"], "equity": e["equity_end"], "tech100_equity": e["tech100_equity_end"], "spy_equity": e["spy_equity_end"]} for e in seg_rows + entries],
           "cumulative_tech100_return_pct": round((tech_eq / capital0 - 1) * 100, 3), "cumulative_alpha_vs_tech100_pp": round((eq - tech_eq) / capital0 * 100, 3),
           "cumulative_return_pct": round((eq / capital0 - 1) * 100, 3), "open_month": open_entry,
           # real book value right now: carried-in equity at the open plan's start x the open plan's own return
           "book_value": round(open_entry["value"] if open_entry and open_entry.get("value") else eq, 2),
           "book_start_of_open_plan": round(eq, 2)}
    led["total_return_pct"] = round((led["book_value"] / capital0 - 1) * 100, 3)   # since the original start, open plan included
    save_json(ctx.rec_dir / "ledger.json", led)
    log(f"[archive] learner reports={len(idx)} ledger months={len(entries)} equity={eq:,.2f} book_value={led['book_value']:,.2f} total={led['total_return_pct']:+.2f}%")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    add_ctx_args(ap)
    run(ctx_from(ap.parse_args()))
