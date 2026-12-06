#!/usr/bin/env python3
"""Classical-analysis narratives written by agy (Gemini) from the deterministic fundamentals.

Reads raw_data/fundamentals/<T>.json, writes raw_data/classical/<T>.json (raw model output in classical/_raw/).
Batches 4 tickers per agy call, 4 calls in parallel. Skips tickers whose classical file is newer than their
fundamentals file unless --force. Usage: python collectors/classical_narrative.py [--tickers A B] [--force]
"""
import argparse, json, os, subprocess, sys, time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import RAW, load_json, load_universe, log, run_main, save_json  # noqa: E402
from agy_relationships import extract_json, AGY, MODEL  # noqa: E402

FUND = RAW / "fundamentals"
OUT = RAW / "classical"
RAWDIR = OUT / "_raw"
PROMPT = Path(__file__).resolve().parent / "prompts" / "classical.txt"
VIEWS = {"undervalued", "fairly valued", "overvalued"}
CALLS = {"n": 0}


def bn(x, nd=2):
    return None if x is None else round(x / 1e9, nd)


def r(x, nd=3):
    return None if x is None else round(x, nd)


def compact(d):
    fx = d.get("fx_to_usd") or 1.0
    a, t, rt, v, s, p = d["annual"], d["ttm"], d["ratios"], d["valuation"], d["scores"], d.get("peers") or {}
    usd = lambda lst: [bn(x * fx) if x is not None else None for x in lst]
    dcf = v.get("dcf", {})
    return {
        "ticker": d["ticker"], "name": d["profile"].get("name"), "sector": d["profile"].get("sector"),
        "industry": d["profile"].get("industry"), "country": d["profile"].get("country"),
        "statement_currency": d["financial_currency"], "fiscal_years": d["fiscal_years"],
        "annual_usd_bn": {"revenue": usd(a["revenue"]), "operating_income": usd(a["operating_income"]),
                          "net_income": usd(a["net_income"]), "free_cash_flow": usd(a["free_cash_flow"])},
        "annual_margins": {"gross": [r(x) for x in rt["gross_margin"]], "operating": [r(x) for x in rt["operating_margin"]],
                           "net": [r(x) for x in rt["net_margin"]], "fcf": [r(x) for x in rt["fcf_margin"]]},
        "ttm_usd_bn": {k: bn(t.get(k) * fx) if t.get(k) is not None else None
                       for k in ("revenue", "operating_income", "net_income", "ebitda", "free_cash_flow", "sbc", "capex")},
        "ttm_margins": rt["ttm_margins"],
        "returns_growth_quality": {k: r(rt.get(k)) for k in (
            "roe", "roa", "roic", "revenue_cagr_3y", "eps_cagr_3y", "fcf_conversion", "sbc_pct_revenue",
            "interest_coverage", "net_debt_to_ebitda", "current_ratio", "capex_pct_revenue")},
        "margin_trend": rt["margin_trend"], "dupont": rt["dupont"],
        "balance_usd_bn": {k: bn(t["balance"][k] * fx) if t["balance"].get(k) is not None else None
                           for k in ("total_assets", "total_equity", "total_debt", "cash")},
        "piotroski_f": s.get("piotroski_f"), "altman_z": s.get("altman_z"),
        "valuation": {"price": v["price"], "market_cap_usd_bn": bn(v["market_cap_usd"], 1), "ev_usd_bn": bn(v["ev_usd"], 1),
                      **{k: r(v.get(k), 2) for k in ("pe_ttm", "pe_fwd", "ev_ebitda", "ev_sales", "p_fcf", "peg")},
                      "fcf_yield": r(v.get("fcf_yield")), "wacc": dcf.get("wacc"),
                      "dcf_growth_5y": dcf.get("growth_5y"), "dcf_value_per_share": dcf.get("intrinsic_value_per_share"),
                      "dcf_upside": dcf.get("upside_pct"), "reverse_dcf_implied_fcf_growth_10y": v.get("reverse_dcf_implied_growth"),
                      "reverse_dcf_note": v.get("reverse_dcf_note")},
        "universe_percentiles": (p.get("universe_percentiles") or {}),
        "peer_group": p.get("group"), "peer_group_medians": p.get("group_medians_ex_self"),
        "flags": d["flags"], "data_gaps": d["data_gaps"],
    }


def call_agy(prompt, timeout=1200):
    CALLS["n"] += 1
    try:
        p = subprocess.run([AGY, "-p", prompt, "--model", MODEL, "--print-timeout", f"{timeout}s"],
                           capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=timeout + 100, cwd=os.environ.get("TEMP", "."))
        return p.stdout + "\n" + p.stderr
    except subprocess.TimeoutExpired:
        return ""


def run_batch(idx, batch, timeout):
    data = [compact(load_json(FUND / f"{t}.json")) for t in batch]
    prompt = (PROMPT.read_text(encoding="utf-8").replace("{AS_OF}", datetime.now().date().isoformat())
              .replace("{N}", str(len(batch))).replace("{DATA}", json.dumps(data, ensure_ascii=False, separators=(",", ":"))))
    got, pending = {}, list(batch)
    for attempt in range(2):
        if not pending:
            break
        if attempt:  # retry only the missing ones
            data = [compact(load_json(FUND / f"{t}.json")) for t in pending]
            prompt = (PROMPT.read_text(encoding="utf-8").replace("{AS_OF}", datetime.now().date().isoformat())
                      .replace("{N}", str(len(pending))).replace("{DATA}", json.dumps(data, ensure_ascii=False, separators=(",", ":"))))
        t0 = time.time()
        out = call_agy(prompt, timeout)
        RAWDIR.mkdir(parents=True, exist_ok=True)
        (RAWDIR / f"batch_{idx:02d}_try{attempt}.txt").write_text(out, encoding="utf-8")
        obj = extract_json(out, key="results") or {}
        for item in obj.get("results", []):
            t = str(item.get("ticker", "")).upper()
            if t in pending and item.get("classical_view") in VIEWS and item.get("summary"):
                item["ticker"] = t
                item["as_of"] = load_json(FUND / f"{t}.json")["as_of"]
                item["_meta"] = {"model": MODEL, "written_at": datetime.now().isoformat(timespec="seconds"),
                                 "seconds": round(time.time() - t0), "batch": idx}
                save_json(OUT / f"{t}.json", item)
                got[t] = item["classical_view"]
        pending = [t for t in pending if t not in got]
    return idx, got, pending


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--tickers", nargs="*")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--batch", type=int, default=4)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--timeout", type=int, default=1200)
    a = ap.parse_args()
    OUT.mkdir(parents=True, exist_ok=True)
    todo = []
    for t in (a.tickers or load_universe()["tickers"]):
        f = FUND / f"{t}.json"
        if not f.exists():
            log(f"{t}: no fundamentals file, skipped")
            continue
        c = OUT / f"{t}.json"
        if not a.force and c.exists() and c.stat().st_mtime > f.stat().st_mtime:
            continue
        todo.append(t)
    batches = [todo[i:i + a.batch] for i in range(0, len(todo), a.batch)]
    log(f"{len(todo)} tickers in {len(batches)} agy calls ({a.workers} parallel), model {MODEL}")
    failed = []
    with ThreadPoolExecutor(a.workers) as ex:
        for idx, got, pending in ex.map(lambda ib: run_batch(ib[0], ib[1], a.timeout), enumerate(batches)):
            log(f"{datetime.now():%H:%M:%S} batch {idx}: ok {len(got)} {got} missing {pending}")
            failed += pending
    log(f"agy calls made: {CALLS['n']}; failed tickers: {failed}")


if __name__ == "__main__":
    run_main(main)
