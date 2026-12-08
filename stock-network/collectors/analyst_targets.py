"""Analyst price-target history (yfinance upgrades_downgrades) -> raw_data/analyst_history.parquet.

Feeds engine/features.py `target_revision` (point-in-time consensus target change over 30 days), the analyst signal
that tested positive in engine/study_analyst.py (2026-12-08). Full refresh of the universe each run (~306 calls).
Run: python collectors/analyst_targets.py
"""
import sys, time
sys.path.insert(0, __import__("os").path.dirname(__file__))
from common import RAW, load_universe, log
import pandas as pd
import yfinance as yf

OUT = RAW / "analyst_history.parquet"


def main():
    uni = load_universe()
    tickers = uni if isinstance(uni, list) else list(uni.get("tickers", uni))
    old = pd.read_parquet(OUT) if OUT.exists() else pd.DataFrame()
    rows, failed = [], []
    for t in tickers:
        try:
            u = yf.Ticker(t).upgrades_downgrades
            if u is not None and len(u):
                u = u.reset_index()[["GradeDate", "Firm", "currentPriceTarget", "ToGrade", "Action"]]
                u["ticker"] = t
                rows.append(u)
        except Exception:
            failed.append(t)
        time.sleep(0.15)
    if not rows:
        log("analyst_targets: nothing fetched; keeping the old file")
        return
    df = pd.concat(rows, ignore_index=True)
    df["GradeDate"] = pd.to_datetime(df["GradeDate"]).dt.tz_localize(None)
    if len(old):   # keep history for tickers that failed this run
        df = pd.concat([df, old[old["ticker"].isin(failed)]], ignore_index=True)
    df.to_parquet(OUT)
    log(f"analyst_targets: {df['ticker'].nunique()} tickers, {len(df)} rows, last {df['GradeDate'].max().date()}; failed {len(failed)}")


if __name__ == "__main__":
    main()
