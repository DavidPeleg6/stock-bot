"""Stocky v6: forecaster tournament. Models are config slots (engine/forecasters.json); a slot VERSION is
"<slot>@<resolved model id>" (A5), so a new model behind an alias enters on probation by itself.

weights(asof): skill_v = 1 - Brier_v / Brier_q on SHARED resolved questions in the lookback (120 d, A6);
  n < min_resolved -> probation weight; else w ~ exp(beta * skill); bench at skill < -0.05 with n >= 60;
  a challenger (n < 200) is capped at 25 %; weights move <= 15 points per update.
pool(ps, w, a): logit-weighted mean of the versions present, extremized by a. calibrate(): Platt per version once n >= 200 (A8).
Output raw_data/forecasts/tournament.json, raw_data/forecasts/calibration.json.
CLI: python engine/tournament.py --leaderboard | --update
"""
import argparse, json, math, os, sys
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
from util import RAW, load_json, save_json, log  # noqa: E402

FC = Path(os.environ.get("STOCKNET_FC_DIR") or (RAW / "forecasts"))   # env override = sandbox tests
TOURN = FC / "tournament.json"
CALIB = FC / "calibration.json"
ENGINE = Path(__file__).resolve().parent


def pooling_cfg():
    try:
        return json.loads((ENGINE / "forecasters.json").read_text(encoding="utf-8")).get("pooling", {})
    except Exception:
        return {}


def version_of(row):
    return f'{row["slot"]}@{row.get("model") or "unknown"}'


def _logit(p):
    p = min(max(float(p), 1e-4), 1 - 1e-4)
    return math.log(p / (1 - p))


def _sig(x):
    return 1 / (1 + math.exp(-x))


def calibrated(p, version, calib=None):
    c = (calib if calib is not None else (load_json(CALIB, {}) or {})).get(version)
    if not c:
        return p
    return _sig(c["a"] * _logit(p) + c.get("b", 0.0))


def pool(ps, w, a=1.0):
    """ps: {version: p}; w: {version: weight}. Versions without a weight get the mean weight (probation default)."""
    if not ps:
        return None
    ws = {v: (w.get(v) if w.get(v) is not None else (np.mean(list(w.values())) if w else 1.0)) for v in ps}
    tot = sum(ws.values())
    if tot <= 0:
        ws = {v: 1.0 for v in ps}
        tot = len(ps)
    x = sum(ws[v] * _logit(p) for v, p in ps.items()) / tot
    return _sig(a * x)


# ------------------------------------------------------------------ data
def resolved_rows(lookback_days=None, asof=None):
    """Live ledger rows joined with outcomes: [{version, qid, class, p, q, y, resolved_at}] (+ ripple sign rows)."""
    import forecast_ledger as FL
    res = FL.load_resolutions()
    rows = []
    lo = None
    if lookback_days:
        lo = (datetime.strptime(asof, "%Y-%m-%d") if asof else datetime.now()) - timedelta(days=lookback_days)
    for r in FL.load_ledger():
        if not r.get("live", True) or r.get("class") == "event_llm":
            continue
        o = res.get(r["qid"])
        if not o or o.get("outcome") is None:
            continue
        if lo and datetime.fromisoformat(o["resolved_at"][:19]) < lo:
            continue
        rows.append({"version": version_of(r), "slot": r["slot"], "qid": r["qid"], "class": r["class"], "p": r["p"],
                     "q": r["market_q"], "y": o["outcome"], "resolved_at": o["resolved_at"], "month": r["month"]})
    rs = load_json(RAW / "ripple" / "scores.json", {}) or {}
    for x in rs.get("resolved", []):
        if lo and datetime.fromisoformat(x["resolved_at"][:19]) < lo:
            continue
        rows.append({"version": f'{x["slot"]}@{x.get("model") or "unknown"}', "slot": x["slot"], "qid": x["pred_id"], "class": "ripple_sign",
                     "p": x["p"], "q": 0.5, "y": x["outcome"], "resolved_at": x["resolved_at"], "month": x.get("month")})
    return rows


def _by_version_question(rows):
    """Mean p per (version, qid) (samples averaged), with q and y."""
    agg = {}
    for r in rows:
        k = (r["version"], r["qid"])
        a = agg.setdefault(k, {"ps": [], "q": r["q"], "y": r["y"], "class": r["class"]})
        a["ps"].append(r["p"])
    return {k: {"p": float(np.mean(v["ps"])), "q": v["q"], "y": v["y"], "class": v["class"]} for k, v in agg.items()}


def skill_table(rows, calib=None):
    vq = _by_version_question(rows)
    versions = sorted({v for v, _ in vq})
    qsets = {v: {q for vv, q in vq if vv == v} for v in versions}
    established = [v for v in versions if len(qsets[v]) >= 30]
    shared = set.intersection(*[qsets[v] for v in established]) if len(established) >= 2 else set()
    out = {}
    for v in versions:
        qs = qsets[v] & shared if len(shared) >= 30 and v in established else qsets[v]
        if not qs:
            continue
        ps = [calibrated(vq[(v, q)]["p"], v, calib) for q in qs]
        ys = [vq[(v, q)]["y"] for q in qs]
        qq = [vq[(v, q)]["q"] for q in qs]
        b = float(np.mean([(p - y) ** 2 for p, y in zip(ps, ys)]))
        bq = float(np.mean([(p - y) ** 2 for p, y in zip(qq, ys)]))
        out[v] = {"n": len(qs), "brier": round(b, 5), "brier_q": round(bq, 5), "skill": round(1 - b / bq, 4) if bq > 0 else 0.0,
                  "shared_set": bool(len(shared) >= 30 and v in established)}
    return out


def weights(asof=None, cfg=None, prev=None, versions_seen=None):
    cfg = cfg or pooling_cfg()
    rows = resolved_rows(cfg.get("lookback_days", 120), asof)
    sk = skill_table(rows)
    beta, min_n = float(cfg.get("beta", 25.0)), int(cfg.get("min_resolved_for_weight", 30))
    pw, cap, full_n = float(cfg.get("probation_weight", 0.5)), float(cfg.get("challenger_cap", 0.25)), int(cfg.get("challenger_full_n", 200))
    bench_s, bench_n, max_dw = float(cfg.get("bench_skill", -0.05)), int(cfg.get("bench_min_n", 60)), float(cfg.get("max_weight_change", 0.15))
    versions = sorted(set(sk) | set(versions_seen or []))
    raw, status = {}, {}
    est = {v: math.exp(beta * sk[v]["skill"]) for v in versions if v in sk and sk[v]["n"] >= min_n}
    base = float(np.mean(list(est.values()))) if est else 1.0
    for v in versions:
        s = sk.get(v)
        if s and s["n"] >= bench_n and s["skill"] < bench_s:
            raw[v], status[v] = 0.0, "benched"
        elif s and s["n"] >= min_n:
            raw[v], status[v] = est[v], "active"
        else:
            raw[v], status[v] = pw * base, "probation"
    tot = sum(raw.values()) or 1.0
    w = {v: raw[v] / tot for v in versions}
    # challenger cap: versions with < full_n resolved cannot exceed `cap` (unless they are the only ones)
    for _ in range(20):
        over = [v for v in w if (sk.get(v, {}).get("n", 0) < full_n) and w[v] > cap + 1e-9]
        if not over or len(w) <= 1 or all(sk.get(v, {}).get("n", 0) < full_n for v in w):
            break
        for v in over:
            w[v] = cap
        rest = [v for v in w if v not in over]
        rs = sum(w[v] for v in rest)
        free = 1 - cap * len(over)
        for v in rest:
            w[v] = w[v] / rs * free if rs > 0 else free / len(rest)
    # A6: weights move <= max_dw per update
    if prev:
        for _ in range(50):
            w = {v: float(np.clip(w[v], prev.get(v, w[v]) - max_dw, prev.get(v, w[v]) + max_dw)) for v in w}
            s = sum(w.values())
            w = {v: x / s for v, x in w.items()} if s > 0 else w
            if all(abs(w[v] - prev.get(v, w[v])) <= max_dw + 1e-6 for v in w):
                break
    return {v: round(x, 4) for v, x in w.items()}, status, sk


def current_weights():
    t = load_json(TOURN, {}) or {}
    return t.get("weights") or {}


def fit_calibration(cfg=None):
    """A8: Platt scaling per version once n >= calibration_min_n (slope clipped 1.0-1.8)."""
    cfg = cfg or pooling_cfg()
    min_n = int(cfg.get("calibration_min_n", 200))
    vq = _by_version_question(resolved_rows())
    out = load_json(CALIB, {}) or {}
    for v in sorted({v for v, _ in vq}):
        pts = [(_logit(x["p"]), x["y"]) for (vv, _), x in vq.items() if vv == v]
        if len(pts) < min_n:
            continue
        a, b = 1.0, 0.0
        for _ in range(50):   # Newton on log loss
            g, H = np.zeros(2), np.zeros((2, 2))
            for z, y in pts:
                p = _sig(a * z + b)
                g += (p - y) * np.array([z, 1.0])
                H += p * (1 - p) * np.outer([z, 1.0], [z, 1.0])
            try:
                step = np.linalg.solve(H + 1e-6 * np.eye(2), g)
            except np.linalg.LinAlgError:
                break
            a, b = a - step[0], b - step[1]
            if np.abs(step).max() < 1e-6:
                break
        out[v] = {"a": round(float(np.clip(a, 1.0, 1.8)), 4), "b": round(float(np.clip(b, -1, 1)), 4), "n": len(pts),
                  "fitted_at": datetime.now().isoformat(timespec="seconds")}
    save_json(CALIB, out)
    return out


def update_status(asof=None):
    """Register slot versions seen in the ledger (A5), recompute weights, write tournament.json and the slot statuses."""
    import forecast_ledger as FL
    t = load_json(TOURN, {}) or {}
    reg = t.get("versions") or {}
    for r in FL.load_ledger():
        v = version_of(r)
        if v not in reg:
            reg[v] = {"slot": r["slot"], "model_id": r.get("model"), "first_seen": r["created_at"][:10], "status": "probation"}
            log(f"[tournament] new forecaster version registered on probation: {v}")
    calib = fit_calibration()
    w, status, sk = weights(asof, prev=t.get("weights"), versions_seen=list(reg))
    for v in reg:
        reg[v]["status"] = status.get(v, reg[v].get("status"))
        reg[v].update({k: sk.get(v, {}).get(k) for k in ("n", "brier", "brier_q", "skill")})
        reg[v]["weight"] = w.get(v)
    hist = t.get("history") or []
    hist.append({"at": datetime.now().isoformat(timespec="seconds"), "weights": w})
    out = {"updated": datetime.now().isoformat(timespec="seconds"), "versions": reg, "weights": w, "calibrated": sorted(calib),
           "history": hist[-36:]}
    save_json(TOURN, out)
    # mirror slot statuses (benched slots are skipped by load_slots) into forecasters.json
    try:
        fp = ENGINE / "forecasters.json"
        fc = json.loads(fp.read_text(encoding="utf-8"))
        latest = {}
        for v, r in reg.items():
            if r["slot"] not in latest or r["first_seen"] >= latest[r["slot"]]["first_seen"]:
                latest[r["slot"]] = r
        changed = False
        for s in fc["slots"]:
            st = (latest.get(s["id"]) or {}).get("status")
            if st and s.get("status") != st:
                s["status"], changed = st, True
        if changed:
            save_json(fp, fc)
    except Exception as e:
        log(f"[tournament] could not mirror statuses: {e!r}")
    return out


def leaderboard():
    t = load_json(TOURN, {}) or {}
    rows = sorted((t.get("versions") or {}).items(), key=lambda kv: -(kv[1].get("weight") or 0))
    lines = [f"{'version':60s} {'status':9s} {'n':>5s} {'brier':>7s} {'brier_q':>7s} {'skill':>7s} {'weight':>6s}"]
    for v, r in rows:
        f = lambda x, d=4: "-" if x is None else f"{x:.{d}f}"
        lines.append(f"{v[:60]:60s} {str(r.get('status')):9s} {str(r.get('n') or 0):>5s} {f(r.get('brier')):>7s} {f(r.get('brier_q')):>7s} "
                     f"{f(r.get('skill')):>7s} {f(r.get('weight'), 3):>6s}")
    return "\n".join(lines)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--leaderboard", action="store_true")
    ap.add_argument("--update", action="store_true")
    ap.add_argument("--asof", default=None)
    a = ap.parse_args()
    try:
        if a.update:
            update_status(a.asof)
        log(leaderboard())
    except Exception as e:
        import traceback
        traceback.print_exc()
        log(f"[tournament] failed: {e!r}")
    sys.exit(0)
