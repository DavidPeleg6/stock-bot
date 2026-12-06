"""Build status.json (project root): per-ticker fundamentals/analyst consensus (yfinance Ticker.info) + price-derived signals
(returns, 52w-high distance, 20d vol, RSI14) + LLM research ratings from raw_data/analyses_summary.json.
Backward-compatible keys per ticker: company, rating, target_price, upside. Run: python collectors/signals.py"""
import sys, time
sys.path.insert(0, __import__("os").path.dirname(__file__))
from common import *
import numpy as np
import pandas as pd
import yfinance as yf

RATING_MAP = {"strong_buy": "Strong Buy", "buy": "BUY", "hold": "HOLD", "underperform": "UNDERPERFORM", "sell": "SELL", "strong_sell": "STRONG SELL"}


def rsi14(c):
    d = c.diff().dropna()
    if len(d) < 15:
        return None
    up, dn = d.clip(lower=0), (-d).clip(lower=0)
    au, ad = up.ewm(alpha=1 / 14, adjust=False).mean().iloc[-1], dn.ewm(alpha=1 / 14, adjust=False).mean().iloc[-1]
    return round(float(100 - 100 / (1 + au / ad)) if ad else 100.0, 1)


def price_signals(c):
    c = c.dropna()
    if len(c) < 30:
        return {}
    last = float(c.iloc[-1])
    out = {"price_last": round(last, 2), "price_date": c.index[-1].strftime("%Y-%m-%d")}
    for name, n in (("ret_1m", 21), ("ret_3m", 63), ("ret_6m", 126), ("ret_12m", 252)):
        out[name] = round((last / float(c.iloc[-1 - n]) - 1) * 100, 2) if len(c) > n else None
    hi = float(c.tail(252).max()); lo = float(c.tail(252).min())
    out["dist_52w_high_pct"] = round((last / hi - 1) * 100, 2)
    out["dist_52w_low_pct"] = round((last / lo - 1) * 100, 2)
    out["vol_20d_ann_pct"] = round(float(c.pct_change().tail(20).std() * np.sqrt(252) * 100), 2)
    out["rsi14"] = rsi14(c)
    return out


def get_info(t):
    for attempt in (1, 2):
        try:
            info = yf.Ticker(t).info
            if info and len(info) > 5:
                return info
        except Exception as e:
            log(f"  {t}: info attempt {attempt} failed: {e}")
        time.sleep(1.5)
    return {}


def pct(x):
    return None if x is None else round(float(x) * 100, 2)


def main():
    uni = load_universe()
    prices = load_prices(False)
    llm = {}  # analyses_summary.json (unowned, stale LLM ratings) is no longer merged: it overwrote consensus targets
    # with wrong numbers (e.g. NFLX $950 at a $58 price). Ratings/targets come only from the analyst consensus.
    old = load_json(STATUS, {}).get("tickers", {})
    tickers, failed = {}, []
    for t in uni["tickers"]:
        info = get_info(t)
        if not info:
            failed.append(t)
        ps = price_signals(prices[t]) if t in prices.columns else {}
        price = info.get("currentPrice") or info.get("regularMarketPrice") or ps.get("price_last")
        tmean = info.get("targetMeanPrice")
        upside = round((tmean / price - 1) * 100, 1) if tmean and price else None
        e = {
            "company": info.get("shortName") or info.get("longName") or t,
            "sector": info.get("sector"), "industry": info.get("industry"),
            "is_core": t in uni["core"],
            "price": round(float(price), 2) if price else None,
            "market_cap": info.get("marketCap"),
            "trailing_pe": info.get("trailingPE"), "forward_pe": info.get("forwardPE"),
            "revenue_growth_pct": pct(info.get("revenueGrowth")),
            "gross_margin_pct": pct(info.get("grossMargins")), "operating_margin_pct": pct(info.get("operatingMargins")),
            "beta": info.get("beta"),
            "analyst": {"recommendation_key": info.get("recommendationKey"), "recommendation_mean": info.get("recommendationMean"),
                        "n_analysts": info.get("numberOfAnalystOpinions"), "target_mean": tmean,
                        "target_high": info.get("targetHighPrice"), "target_low": info.get("targetLowPrice"),
                        "upside_pct": upside},
            "signals": ps,
        }
        rk = (info.get("recommendationKey") or "").lower()
        cons_rating = RATING_MAP.get(rk)
        l = llm.get(t)
        if l and l.get("rating"):
            e["llm_research"] = {k: l[k] for k in ("rating", "target_price", "upside", "forward_pe", "revenue_growth", "sector") if k in l}
            e["rating"], e["target_price"], e["upside"] = l["rating"], l.get("target_price"), l.get("upside")
            e["rating_source"] = "llm_research"
        else:
            e["rating"] = cons_rating or (old.get(t, {}).get("rating") if t in old else None) or "N/A"
            e["target_price"] = f"${tmean:,.2f}" if tmean else None
            e["upside"] = f"{upside:+.1f}%" if upside is not None else None
            e["rating_source"] = "analyst_consensus" if cons_rating else "none"
        tickers[t] = e
        time.sleep(0.3)
    ups = [(t, v["analyst"]["upside_pct"]) for t, v in tickers.items() if v["analyst"]["upside_pct"] is not None]
    ratings = [v["rating"] for v in tickers.values()]
    summary = {
        "total": len(tickers), "info_failed": failed,
        "strong_buy_count": sum(r.lower() == "strong buy" for r in ratings),
        "buy_count": sum(r.lower() == "buy" for r in ratings),
        "hold_count": sum(r.lower() == "hold" for r in ratings),
        "sell_count": sum("sell" in r.lower() or "underperform" in r.lower() for r in ratings),
        "with_llm_research": sum("llm_research" in v for v in tickers.values()),
        "highest_upside": (lambda m: f"{m[0]} ({m[1]:+.1f}%)")(max(ups, key=lambda x: x[1])) if ups else None,
        "lowest_upside": (lambda m: f"{m[0]} ({m[1]:+.1f}%)")(min(ups, key=lambda x: x[1])) if ups else None,
        "sectors_covered": len({v["sector"] for v in tickers.values() if v["sector"]}),
    }
    save_json(STATUS, {"last_update": today(),
                       "source": "yfinance Ticker.info (analyst consensus, fundamentals) + price_data.json signals; analyst consensus only (no LLM ratings merged)",
                       "total_analyzed": len(tickers), "analyses_complete": not failed,
                       "tickers": tickers, "summary": summary})
    log(f"signals: {len(tickers)} tickers, info failed: {failed}, llm merged: {summary['with_llm_research']}")


if __name__ == "__main__":
    run_main(main)
