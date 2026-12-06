"""Pearson correlations on daily returns (last ~1Y, universe only). Writes raw_data/correlations.json, corr_matrix.json,
a dated snapshot raw_data/history/corr_matrix_YYYY-MM-DD.json and raw_data/corr_shifts.json (pairs moved >0.10 vs the
newest snapshot older than 6 days). Run: python collectors/correlations.py"""
import sys
sys.path.insert(0, __import__("os").path.dirname(__file__))
from common import *
from itertools import combinations
from datetime import datetime, timedelta
import numpy as np

WINDOW = 252
THRESH = 0.10


def main():
    uni = load_universe()
    ret = load_returns(False)
    cols = [t for t in uni["tickers"] if t in ret.columns]
    ret = ret[cols].tail(WINDOW)
    corr = ret.corr()
    d = today()
    pairs, matrix = {}, {}
    for a, b in combinations(sorted(cols), 2):
        r = corr.loc[a, b]
        if not np.isnan(r):
            pairs[f"{a}-{b}"] = {"r": round(float(r), 4),
                                 "intensity": "strong" if abs(r) > 0.7 else "moderate" if abs(r) > 0.4 else "weak"}
    for a in cols:
        matrix[a] = {b: (round(float(corr.loc[a, b]), 4) if not np.isnan(corr.loc[a, b]) else 0) for b in cols}
    save_json(RAW / "correlations.json", {"date": d, "method": f"Pearson on daily returns (1Y, last {len(ret)} trading days)", "pairs": pairs})
    save_json(RAW / "corr_matrix.json", {"date": d, "matrix": matrix})
    HISTORY.mkdir(parents=True, exist_ok=True)
    save_json(HISTORY / f"corr_matrix_{d}.json", {"date": d, "matrix": matrix}, indent=None)

    # shifts vs newest snapshot older than 6 days
    cutoff = (datetime.now() - timedelta(days=6)).date().isoformat()
    olds = sorted(p for p in HISTORY.glob("corr_matrix_*.json") if p.stem[-10:] < cutoff)
    shifts, base = [], None
    if olds:
        base = olds[-1]
        old = load_json(base)["matrix"]
        for a, b in combinations(sorted(cols), 2):
            if a in old and b in old[a]:
                o, n = old[a][b], matrix[a][b]
                if abs(n - o) > THRESH:
                    shifts.append({"pair": f"{a}-{b}", "old": o, "new": n, "delta": round(n - o, 4)})
        shifts.sort(key=lambda s: -abs(s["delta"]))
    save_json(RAW / "corr_shifts.json", {"date": d, "threshold": THRESH,
              "baseline_snapshot": base.stem[-10:] if base else None,
              "note": None if base else "no snapshot older than 6 days yet; shifts available after a week of history",
              "shifts": shifts})
    log(f"correlations: {len(cols)} tickers, {len(pairs)} pairs, {len(shifts)} shifts vs {base.stem[-10:] if base else 'n/a'}")


if __name__ == "__main__":
    run_main(main)
