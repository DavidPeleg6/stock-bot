"""Daily price refresh: 2y daily OHLCV (auto_adjust) for universe + benchmarks, plus latest 1h intraday bars.
Writes raw_data/price_data.json, raw_data/ohlcv/<T>.csv, raw_data/intraday.json. Safe to run several times a day.
Run: python collectors/refresh_prices.py"""
import sys, time
sys.path.insert(0, __import__("os").path.dirname(__file__))
from common import *
import pandas as pd
import yfinance as yf


def _download(tickers, **kw):
    for attempt in (1, 2):
        try:
            df = yf.download(tickers, group_by="ticker", progress=False, threads=True, **kw)
            if df is not None and not df.empty:
                return df
            log(f"  download attempt {attempt}: empty result")
        except Exception as e:
            log(f"  download attempt {attempt} failed: {e}")
        time.sleep(3)
    return None


def _extract(df, t, single=False):
    try:
        sub = df if single else df[t]
    except KeyError:
        return None
    sub = sub.dropna(subset=["Close"]) if "Close" in sub else None
    return sub if sub is not None and len(sub) else None


def main():
    uni = load_universe()
    allt = uni["tickers"] + [b for b in uni["benchmarks"] if b not in uni["tickers"]]
    log(f"refresh_prices: downloading {len(allt)} tickers (2y daily)")
    df = _download(allt, period="2y", interval="1d", auto_adjust=True)
    daily, failed = {}, []
    for t in allt:
        sub = _extract(df, t) if df is not None else None
        if sub is None:
            failed.append(t)
        else:
            daily[t] = sub
    # individual retry for failures
    for t in list(failed):
        try:
            sub = yf.Ticker(t).history(period="2y", interval="1d", auto_adjust=True)
            sub = sub.dropna(subset=["Close"])
            if len(sub):
                sub.index = sub.index.tz_localize(None) if sub.index.tz is not None else sub.index
                daily[t] = sub
                failed.remove(t)
        except Exception as e:
            log(f"  {t}: individual retry failed: {e}")
    if failed:
        log(f"  FAILED tickers: {failed}")
    if not daily:
        raise RuntimeError("no price data downloaded; keeping existing files")

    OHLCV.mkdir(parents=True, exist_ok=True)
    prices = {}
    for t, sub in daily.items():
        idx = pd.to_datetime(sub.index)
        if getattr(idx, "tz", None) is not None:
            idx = idx.tz_localize(None)
        sub = sub.copy(); sub.index = idx.normalize()
        sub = sub[~sub.index.duplicated(keep="last")]
        out = sub[["Open", "High", "Low", "Close", "Volume"]]
        out.index.name = "Date"
        tmp = OHLCV / f"{t}.csv.tmp"
        out.to_csv(tmp, encoding="utf-8")
        os.replace(tmp, OHLCV / f"{t}.csv")
        prices[t] = {d.strftime("%Y-%m-%d"): float(c) for d, c in out["Close"].items()}
    # keep order: universe then benchmarks
    prices = {t: prices[t] for t in allt if t in prices}
    save_json(RAW / "price_data.json", {"date": today(), "tickers": prices}, indent=None)
    log(f"  price_data.json: {len(prices)} tickers, last bar {max(max(v) for v in prices.values())}")

    # intraday
    intr = {}
    idf = _download(allt, period="5d", interval="60m", auto_adjust=True)
    if idf is not None:
        for t in allt:
            sub = _extract(idf, t)
            if sub is None or t not in prices:
                continue
            sd = sub.index.tz_convert("America/New_York").date if sub.index.tz is not None else sub.index.date
            last_day = max(sd)
            sess = sub[sd == last_day]
            prev_dates = sorted(d for d in prices[t] if d < last_day.isoformat())
            prev_close = prices[t][prev_dates[-1]] if prev_dates else float(sess["Open"].iloc[0])
            last = float(sess["Close"].iloc[-1])
            intr[t] = {"session_date": last_day.isoformat(), "last": round(last, 4),
                       "prev_close": round(prev_close, 4),
                       "session_pct": round((last / prev_close - 1) * 100, 3),
                       "open": round(float(sess["Open"].iloc[0]), 4),
                       "high": round(float(sess["High"].max()), 4), "low": round(float(sess["Low"].min()), 4),
                       "volume": int(sess["Volume"].fillna(0).sum()), "bars": int(len(sess)),
                       "last_bar": str(sess.index[-1])}
    else:
        log("  intraday download failed; keeping previous intraday.json if any")
    if intr:
        save_json(RAW / "intraday.json", {"updated": pd.Timestamp.now().isoformat(timespec="seconds"), "tickers": intr})
    log(f"  intraday.json: {len(intr)} tickers")
    if failed:
        log(f"refresh_prices done WITH FAILURES: {failed}")


if __name__ == "__main__":
    run_main(main)
