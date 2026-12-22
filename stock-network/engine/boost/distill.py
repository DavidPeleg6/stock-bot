"""Boost item 2: distil the Opus forecasts into a cheap model that normal mode can run for free. Claude, 2026-12-09.

Training rows: every Opus forecast we have (point-in-time replay rows in raw_data/forecasts/pit/rows.jsonl and live
v6 ledger rows), one per (question, sample). Features are point-in-time only (pit_common.feature_row: price stats,
relative strength, linked-company returns, analyst target change, market_q, sigma, question class), all computed as of
the question's own as-of date. Target = the Opus p, fitted as a gradient-boosted correction to the market q
(sklearn HistGradientBoostingRegressor, XGBoost-style trees; xgboost itself is not installed).

Evaluation (leave-one-month-out over months that have resolved outcomes, so a month is never scored by a model that saw it):
  fidelity = correlation of distilled p with Opus p; Brier of distilled p vs outcome, against q and against Opus.
The model is promoted for normal-mode use ("use_in_normal": true in the meta file) only when its out-of-sample Brier beats
q with a 90% bootstrap interval above zero and at least 300 resolved rows. Until then it is a shadow: forecasts are
written and scored, nothing reads them for allocation.

Writes: engine/output/distill/model.joblib, meta.json, report.md; raw_data/forecasts/distilled_<M>.json (for the current
month's live questions, when present).
Run:  python engine/boost/distill.py [--predict-month 2026-12]
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pit_common as PC  # noqa: E402
from pit_common import MI, PIT_DIR  # noqa: E402
from util import RAW, load_json, save_json  # noqa: E402

OUT = PC.ENGINE / "output" / "distill"
FC = RAW / "forecasts"
TEACHER = "claude-opus"
MIN_PROMOTE_N = 300


def _logit(p):
    p = np.clip(np.asarray(p, float), 0.02, 0.98)
    return np.log(p / (1 - p))


def _sig(x):
    return 1 / (1 + np.exp(-x))


def _jsonl(p):
    return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x.strip()] if p.exists() else []


def teacher_rows():
    """[(question dict, p, source)] for every Opus forecast we have."""
    out = []
    qs = {}
    for f in PIT_DIR.glob("questions_*.json"):
        for q in (load_json(f) or {}).get("questions", []):
            qs[q["qid"]] = q
    for r in _jsonl(PIT_DIR / "rows.jsonl"):
        if r["slot"] == TEACHER and r["qid"] in qs:
            out.append((qs[r["qid"]], r["p"], "pit"))
    for f in FC.glob("questions_*.json"):
        for q in (load_json(f) or {}).get("questions", []):
            qs[q["qid"]] = q
    for r in _jsonl(FC / "ledger.jsonl"):
        if r.get("slot") == TEACHER and r.get("qid") in qs and not str(r.get("class", "")).endswith("_reask"):
            out.append((qs[r["qid"]], r["p"], "live"))
    return out


def build_frame(rows):
    nb, _ = PC.graph_neighbours()
    px = MI.prices()
    recs, cache = [], {}
    for q, p, src in rows:
        key = q["qid"]
        if key not in cache:
            f = PC.feature_row(q, nb, px)
            y = PC.resolve(q, px) if pd.Timestamp(q.get("end_date", "2999-01-01")) <= px.index.max() else None
            cache[key] = (f, y)
        f, y = cache[key]
        recs.append({**f, "qid": key, "month": q["month"][:7], "ticker": q["ticker"], "class": q["class"], "teacher_p": p,
                     "y": y, "src": src})
    return pd.DataFrame(recs)


FEATS = None


def feats(df):
    return [c for c in df.columns if c not in ("qid", "month", "ticker", "class", "teacher_p", "y", "src")]


def fit(df):
    from sklearn.ensemble import HistGradientBoostingRegressor
    X = df[feats(df)].astype(float)
    target = _logit(df["teacher_p"]) - _logit(df["market_q"].fillna(0.5))
    m = HistGradientBoostingRegressor(max_depth=3, max_iter=200, learning_rate=0.05, l2_regularization=1.0,
                                      min_samples_leaf=max(5, len(df) // 50))
    m.fit(X, target)
    return m


def predict(m, df):
    X = df[feats(df)].astype(float)
    return np.clip(_sig(_logit(df["market_q"].fillna(0.5)) + m.predict(X)), 0.02, 0.98)


def evaluate(df):
    res = df[df["y"].notna()]
    months = sorted(res["month"].unique())
    preds = []
    for mth in months:
        tr, te = df[df["month"] != mth], res[res["month"] == mth]
        if len(tr) < 50 or te.empty:
            continue
        m = fit(tr)
        te = te.assign(p_dist=predict(m, te))
        preds.append(te)
    if not preds:
        return {"n": 0, "note": "need at least 2 months with outcomes and 50 training rows"}, None
    ev = pd.concat(preds)
    # one row per question (mean over teacher samples)
    g = ev.groupby("qid").agg(y=("y", "first"), q=("market_q", "first"), p_dist=("p_dist", "mean"), p_teacher=("teacher_p", "mean"),
                              month=("month", "first"))
    b = lambda p: float(np.mean((g[p] - g["y"]) ** 2))
    diff = ((g["q"] - g["y"]) ** 2 - (g["p_dist"] - g["y"]) ** 2).to_numpy()
    rng = np.random.default_rng(0)
    bs = [rng.choice(diff, len(diff)).mean() for _ in range(1000)]
    out = {"n": int(len(g)), "months": months, "fidelity_corr": round(float(np.corrcoef(g["p_dist"], g["p_teacher"])[0, 1]), 4),
           "brier_distilled": round(b("p_dist"), 4), "brier_teacher": round(b("p_teacher"), 4), "brier_q": round(b("q"), 4),
           "gain_vs_q_ci90": [round(float(np.percentile(bs, 5)), 4), round(float(np.percentile(bs, 95)), 4)]}
    out["use_in_normal"] = bool(out["n"] >= MIN_PROMOTE_N and out["gain_vs_q_ci90"][0] > 0)
    return out, g


def predict_month(m, month):
    f = FC / f"questions_{month}.json"
    doc = load_json(f)
    if not doc and not month.endswith("-pilot"):
        # a month with no LLM forecasts yet: declare its questions (same rules as the ledger) so the distilled model can answer
        try:
            import forecast_ledger as FL
            doc = FL.build_questions(month, MI.last_price_date(), FL.forecast_set(month))
        except Exception as e:
            print(f"[distill] could not declare questions for {month}: {e!r}")
            doc = None
    if not doc:
        return None
    nb, _ = PC.graph_neighbours()
    px = MI.prices()
    qs = doc.get("questions", [])
    df = pd.DataFrame([{**PC.feature_row(q, nb, px), "qid": q["qid"]} for q in qs])
    if df.empty:
        return None
    df["p"] = predict(m, df)
    out = {"month": month, "built_at": datetime.now().isoformat(timespec="seconds"), "model": "distill/model.joblib",
           "note": "distilled from Opus; shadow unless meta.use_in_normal", "p": dict(zip(df["qid"], df["p"].round(4)))}
    save_json(FC / f"distilled_{month}.json", out)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--predict-month")
    a = ap.parse_args()
    OUT.mkdir(parents=True, exist_ok=True)
    rows = teacher_rows()
    if len(rows) < 50:
        print(f"[distill] only {len(rows)} Opus rows; need 50+ (run pit_replay first). Nothing written.")
        return
    df = build_frame(rows)
    ev, g = evaluate(df)
    m = fit(df)
    import joblib
    joblib.dump({"model": m, "features": feats(df)}, OUT / "model.joblib")
    meta = {"built_at": datetime.now().isoformat(timespec="seconds"), "teacher": TEACHER, "n_train_rows": len(df),
            "n_pit": int((df["src"] == "pit").sum()), "n_live": int((df["src"] == "live").sum()), "features": feats(df),
            "eval_leave_one_month_out": ev, "use_in_normal": ev.get("use_in_normal", False)}
    save_json(OUT / "meta.json", meta)
    lines = [f"# Distilled forecaster — {meta['built_at'][:16]}", "",
             f"Teacher {TEACHER}: {len(df)} rows ({meta['n_pit']} PIT replay, {meta['n_live']} live). Leave-one-month-out evaluation:", "",
             "```", json.dumps(ev, indent=1), "```", "",
             "Promoted for normal mode" if meta["use_in_normal"] else
             f"Shadow only (promotion needs >= {MIN_PROMOTE_N} resolved questions and a 90% interval of the Brier gain over q above zero)."]
    (OUT / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    month = a.predict_month or (load_json(RAW.parent / "monthly_recommendations" / "current.json", {}) or {}).get("month")
    pm = (predict_month(m, month) or predict_month(m, f"{month}-pilot")) if month else None   # December runs on the pilot ledger
    print(json.dumps({"rows": len(df), "eval": ev, "predicted": len((pm or {}).get("p", {}))}, indent=1, default=str))


if __name__ == "__main__":
    main()
