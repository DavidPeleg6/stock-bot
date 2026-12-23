"""Boost item 1: point-in-time replay of the v6 forecasts on past months. Claude, 2026-12-09 (DP: "strictly no lookahead").

For each past month M (window = close of the last day of M-1 -> close of the last day of M):
  1. questions are declared from data dated <= the window start only (engine/boost/pit_common.py),
  2. the forecaster answers WITHOUT tools (no web, no files) from a point-in-time dossier,
  3. the questions are resolved from prices / analyst history / earnings after the window,
  4. scores compare the model p with the market/base-rate q (Brier skill) and test the gap signal as a stock picker.

Lookahead controls (all enforced in code):
  * months are replayed only if the window START is on/after the forecaster's training cutoff (KNOWLEDGE_CUTOFF below):
    a model cannot have learned outcomes that happened after its training data ended. Unknown model ids are refused.
  * no tools: claude -p runs with web/file tools disallowed (llm_client slot["no_tools"]).
  * the dossier holds only prices <= asof, analyst targets <= asof, earnings history <= asof, the scheduled next report
    date, and graph link types (no researched text). No status.json, fundamentals, news, notes or options.
  * the prompt states the as-of date and tells the model to ignore anything it believes happened after it.
  * names are a seeded random sample of tickers with >= 130 trading days of history at the start (not the current plan).
  Known residual biases: the universe itself was assembled in Dec 2026 (survivorship), and a model's stated cutoff
  may be approximate (keep a margin; set KNOWLEDGE_CUTOFF conservatively).

Writes only to raw_data/forecasts/pit/ (separate from the live, hash-chained ledger; tournament weights are untouched):
  questions_<M>.json, rows.jsonl (one row per forecast), scores.json, report.md

Run:  python engine/boost/pit_replay.py [--months 2026-07 2026-08 ...] [--names 40] [--slots claude-opus] [--samples 1]
      python engine/boost/pit_replay.py --score-only
Default months: every month whose window starts on/after the cutoff and has fully resolved.
"""
from __future__ import annotations

import argparse
import json
import os
import random
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pit_common as PC  # noqa: E402  (also disables options in market_implied)
from pit_common import MI, PIT_DIR  # noqa: E402
import llm_client as LC  # noqa: E402
from util import load_json, save_json, next_month  # noqa: E402

# Training-data cutoffs per resolved model id prefix. Months whose window starts before the cutoff are refused.
# claude-opus-5-5: June 2026 (stated). Add other models only with a known cutoff (be conservative).
KNOWLEDGE_CUTOFF = {"claude-opus-5-5": "2026-06-30"}
DEFAULT_SLOTS = ["claude-opus"]
ROWS = PIT_DIR / "rows.jsonl"
_lock = threading.Lock()


def cutoff_for(model_id: str | None):
    for k, v in KNOWLEDGE_CUTOFF.items():
        if model_id and model_id.startswith(k):
            return v
    return None


def eligible_months(cutoff: str, last_px: pd.Timestamp):
    out, m = [], cutoff[:7]
    while True:
        m = next_month(m) if PC.window(m)[0] < cutoff else m
        start, end = PC.window(m)
        if pd.Timestamp(end) > last_px:
            break
        if start >= cutoff:
            out.append(m)
        m = next_month(m)
    return sorted(set(out))


def sample_names(month, n, px):
    start, _ = PC.window(month)
    ok = [t for t in px.columns if t != "SPY" and px[t].loc[: pd.Timestamp(start)].dropna().shape[0] >= 130]
    rnd = random.Random(f"pit-{month}")
    rnd.shuffle(ok)
    return sorted(ok[:n])


def dossier(t, q0, nb, names, px):
    start = q0["start_date"]
    return {"ticker": t, "as_of": start, "company": (names.get(t) or {}).get("company"),
            "industry": (names.get(t) or {}).get("industry"),
            "price_stats_as_of": PC.price_features(t, start, px),
            "supply_chain_links": [{"ticker": o, "type": ty} for o, ty in nb.get(t, [])[:15]],
            "linked_companies": PC.neighbour_features(t, start, nb, px),
            "analyst_as_of": PC.analyst_pit(t, start),
            "earnings": PC.earnings_pit(t, start, q0["end_date"])}


def prompt_for(t, qs, dos):
    ql = [{"qid": q["qid"], "class": q["class"], "question": q["text"], "market_q": q["market_q"], "q_source": q["market_q_src"]}
          for q in qs]
    body = json.dumps({"dossier": dos, "questions": ql}, ensure_ascii=False, default=str, separators=(",", ":"))
    asof = qs[0]["start_date"]
    return f"""You are a calibrated forecaster in a SIMULATED point-in-time replay of a stock research system (paper trading, no money).
It is the close of {asof}. Answer as of that moment. You have NO tools: use only the data below and what you knew on {asof}.
If you believe you know anything that happened after {asof}, ignore it completely: this is a test of forecasting, not memory.
Company: {t} ({dos.get('company') or 'see dossier'}). Each question resolves at the end of the window; market_q is the
historical-vol or base-rate probability. Start from market_q, adjust only for specific reasons from the data or from what was known
on {asof} (sector conditions, the company's situation, supply-chain links, analyst moves, earnings history), and give p.
p in [0.02, 0.98]; p == market_q when you have no edge.
Output ONLY one JSON object:
{{"ticker":"{t}","forecasts":[{{"qid":"...","reason":"one sentence","p":0.5}}]}}

DATA:
{body}"""


def load_rows():
    return [json.loads(x) for x in ROWS.read_text(encoding="utf-8").splitlines() if x.strip()] if ROWS.exists() else []


def generate(months, n_names, slot_ids, samples, max_parallel, max_calls=None):
    PIT_DIR.mkdir(parents=True, exist_ok=True)
    px = MI.prices()
    nb, names = PC.graph_neighbours()
    slots = LC.load_slots(ids=slot_ids, enabled_only=False)
    done = {(r["qid"], r["slot"], r["sample"]) for r in load_rows()}
    jobs = []
    for m in months:
        qf = PIT_DIR / f"questions_{m}.json"
        doc = load_json(qf) or {"month": m, "window": PC.window(m), "created_at": datetime.now().isoformat(timespec="seconds"),
                                "names": sample_names(m, n_names, px), "questions": []}
        if len(doc["names"]) < n_names:   # widen an existing month (same seeded order, so earlier names stay)
            doc["names"] = sorted(set(doc["names"]) | set(sample_names(m, n_names, px)))
        have = {q["ticker"] for q in doc["questions"]}
        for t in doc["names"]:
            if t not in have:
                doc["questions"].extend(PC.make_questions(m, t, px))
        save_json(qf, doc)
        by_t = {}
        for q in doc["questions"]:
            by_t.setdefault(q["ticker"], []).append(q)
        for t, qs in by_t.items():
            pr = prompt_for(t, qs, dossier(t, qs[0], nb, names, px))
            for s in slots:
                for k in range(samples):
                    if any((q["qid"], s["id"], k) not in done for q in qs):
                        jobs.append((m, t, qs, pr, s, k))
    print(f"[pit] {len(jobs)} calls pending over {months}", flush=True)
    if max_calls and len(jobs) > max_calls:   # spread Opus use over many hourly ticks (it shares DP's Claude plan)
        jobs = jobs[:max_calls]
        print(f"[pit] this run: first {max_calls}", flush=True)
    stop = {"flag": False}

    def one(m, t, qs, pr, slot, k):
        if stop["flag"]:
            return
        s = dict(slot, no_tools=True)
        if os.environ.get("PIT_NO_DAILY_CAP"):   # DP 2026-12-22: Claude limits lifted for the blitz; the plan's own limits still apply
            s["daily_cap"] = 10 ** 9
        obj, info = LC.ask_json(pr, s, tag=f"pit_{m}_{t}_s{k}", require_keys=["forecasts"], timeout=600)
        if info.get("capped"):
            stop["flag"] = True
            print(f"[pit] {slot['id']} capped / cooling down; stopping (resume later)", flush=True)
            return
        if obj is None:
            return
        cut = cutoff_for(info.get("model"))
        if not cut or qs[0]["start_date"] < cut:
            stop["flag"] = True
            print(f"[pit] REFUSED: model {info.get('model')} has no known cutoff on/before {qs[0]['start_date']}; "
                  f"add it to KNOWLEDGE_CUTOFF only if its training cutoff is known", flush=True)
            return
        by = {q["qid"]: q for q in qs}
        out = []
        for f in obj.get("forecasts") or []:
            q = by.get(f.get("qid")) if isinstance(f, dict) else None
            try:
                p = float(f.get("p"))
            except (TypeError, ValueError, AttributeError):
                continue
            if q is None or not np.isfinite(p):
                continue
            out.append({"qid": q["qid"], "month": m, "ticker": t, "class": q["class"], "asof": q["asof"],
                        "market_q": q["market_q"], "market_q_src": q["market_q_src"], "slot": slot["id"],
                        "model": info.get("model"), "model_cutoff": cut, "sample": k, "p": round(float(np.clip(p, 0.02, 0.98)), 4),
                        "reason": str(f.get("reason") or "")[:300], "created_at": datetime.now().isoformat(timespec="seconds")})
        with _lock, ROWS.open("a", encoding="utf-8") as fh:
            for r in out:
                fh.write(json.dumps(r) + "\n")
        print(f"[pit] {slot['id']} {m} {t} s{k}: {len(out)} rows ({info.get('model')}, {info.get('seconds')}s)", flush=True)

    with ThreadPoolExecutor(max_workers=max_parallel) as ex:
        for f in as_completed([ex.submit(one, *j) for j in jobs]):
            try:
                f.result()
            except Exception as e:
                print(f"[pit] job failed: {e!r}", flush=True)


def _brier(p, y):
    p, y = np.asarray(p, float), np.asarray(y, float)
    return float(np.mean((p - y) ** 2)) if len(p) else None


def score():
    px = MI.prices()
    rows = load_rows()
    qs = {}
    for f in PIT_DIR.glob("questions_*.json"):
        for q in (load_json(f) or {}).get("questions", []):
            qs[q["qid"]] = q
    res = {}
    for qid, q in qs.items():
        res[qid] = PC.resolve(q, px)
    # pool samples per (qid, slot): mean p
    agg = {}
    for r in rows:
        agg.setdefault((r["qid"], r["slot"]), []).append(r)
    recs = []
    for (qid, slot), rs in agg.items():
        y = res.get(qid)
        if y is None:
            continue
        recs.append({"qid": qid, "slot": slot, "month": rs[0]["month"], "ticker": rs[0]["ticker"], "class": rs[0]["class"],
                     "p": float(np.mean([r["p"] for r in rs])), "q": rs[0]["market_q"], "y": y})
    df = pd.DataFrame(recs)
    out = {"built_at": datetime.now().isoformat(timespec="seconds"), "n_rows": len(rows), "n_resolved": len(df),
           "cutoffs": KNOWLEDGE_CUTOFF, "by_class": {}, "by_month": {}, "overall": {}, "picker": {}}
    if df.empty:
        save_json(PIT_DIR / "scores.json", out)
        return out

    def block(d):
        bp, bq = _brier(d["p"], d["y"]), _brier(d["q"], d["y"])
        # bootstrap CI of the Brier difference (q - p > 0 means the model beat the market/base rate)
        diff = ((d["q"] - d["y"]) ** 2 - (d["p"] - d["y"]) ** 2).to_numpy()
        rng = np.random.default_rng(0)
        bs = [rng.choice(diff, len(diff)).mean() for _ in range(1000)] if len(diff) > 5 else [0]
        return {"n": int(len(d)), "brier_model": round(bp, 4), "brier_market": round(bq, 4),
                "skill_vs_market": round(1 - bp / bq, 4) if bq else None,
                "brier_gain_ci90": [round(float(np.percentile(bs, 5)), 4), round(float(np.percentile(bs, 95)), 4)],
                "mean_abs_gap": round(float((d["p"] - d["q"]).abs().mean()), 4)}

    out["overall"] = block(df)
    for c, d in df.groupby("class"):
        out["by_class"][c] = block(d)
    for m, d in df.groupby("month"):
        out["by_month"][m] = block(d)
    # Picker test: per month, gap = mean(p - q) over ret_up + beat_spy; top 12 by gap vs the sampled names (equal weight).
    pk = []
    for m, d in df[df["class"].isin(["ret_up", "beat_spy"])].groupby("month"):
        g = d.groupby("ticker").apply(lambda x: float((x["p"] - x["q"]).mean()), include_groups=False).sort_values(ascending=False)
        rets = {t: PC.realized_return(t, m, px) for t in g.index}
        rets = {t: r for t, r in rets.items() if r is not None}
        if len(rets) < 15:
            continue
        top = [t for t in g.index if t in rets][:12]
        allr = float(np.mean(list(rets.values())))
        topr = float(np.mean([rets[t] for t in top]))
        ic = float(pd.Series(g).reindex(list(rets)).rank().corr(pd.Series(rets).rank()))
        pk.append({"month": m, "n": len(rets), "top12_ret": round(topr, 4), "all_ret": round(allr, 4),
                   "excess": round(topr - allr, 4), "rank_ic": round(ic, 4), "top12": top})
    out["picker"] = {"months": pk, "mean_excess": round(float(np.mean([x["excess"] for x in pk])), 4) if pk else None,
                     "mean_rank_ic": round(float(np.mean([x["rank_ic"] for x in pk])), 4) if pk else None}
    save_json(PIT_DIR / "scores.json", out)
    lines = [f"# PIT replay of v6 forecasts — {out['built_at'][:16]}", "",
             f"{out['n_resolved']} resolved forecasts ({out['n_rows']} rows). Model cutoffs: {KNOWLEDGE_CUTOFF}. "
             "Skill > 0 means the model beat the market/base-rate q (Brier). No tools, point-in-time dossier.", "",
             "| slice | n | Brier model | Brier q | skill | 90% CI of gain |", "|---|---|---|---|---|---|"]
    for k, b in [("overall", out["overall"])] + [(f"class {c}", b) for c, b in out["by_class"].items()] + \
            [(f"month {m}", b) for m, b in out["by_month"].items()]:
        lines.append(f"| {k} | {b['n']} | {b['brier_model']} | {b['brier_market']} | {b['skill_vs_market']} | {b['brier_gain_ci90']} |")
    lines += ["", "## Gap signal as a picker (top 12 by mean p - q on ret_up/beat_spy vs all sampled names)", ""]
    for x in pk:
        lines.append(f"- {x['month']}: top-12 {x['top12_ret']:+.2%} vs all {x['all_ret']:+.2%} (excess {x['excess']:+.2%}), "
                     f"rank IC {x['rank_ic']:+.3f}, n={x['n']}")
    (PIT_DIR / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--months", nargs="*")
    ap.add_argument("--names", type=int, default=40)
    ap.add_argument("--slots", nargs="*", default=DEFAULT_SLOTS)
    ap.add_argument("--samples", type=int, default=1)
    ap.add_argument("--max-parallel", type=int, default=4)
    ap.add_argument("--score-only", action="store_true")
    ap.add_argument("--max-calls", type=int, default=40, help="per run; the boost worker reruns it until done")
    a = ap.parse_args()
    if not a.score_only:
        cut = min(KNOWLEDGE_CUTOFF.values())
        months = a.months or eligible_months(max(KNOWLEDGE_CUTOFF.values()), MI.prices().index.max())
        bad = [m for m in months if PC.window(m)[0] < cut]
        if bad:
            sys.exit(f"refused (window starts before the earliest model cutoff {cut}): {bad}")
        generate(months, a.names, a.slots, a.samples, a.max_parallel, a.max_calls)
    s = score()
    print(json.dumps({k: s[k] for k in ("n_resolved", "overall", "picker")}, indent=1, default=str)[:3000])


if __name__ == "__main__":
    main()
