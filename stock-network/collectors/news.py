"""Daily news headlines (yfinance Ticker.news): last 7 days, <=10 per ticker, deduped across tickers.
Output raw_data/news.json {date, tickers{T:[{title,publisher,link,published}]}}. No sentiment here.
Run: python collectors/news.py"""
import sys, os, time
sys.path.insert(0, os.path.dirname(__file__))
from common import *
from datetime import datetime, timedelta, timezone

DAYS, MAXN = 7, 10


def parse_item(it):
    c = it.get("content") if isinstance(it.get("content"), dict) else it
    title = c.get("title") or it.get("title")
    pub = c.get("pubDate") or c.get("displayTime")
    if not pub and it.get("providerPublishTime"):
        pub = datetime.fromtimestamp(it["providerPublishTime"], timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    link = ((c.get("canonicalUrl") or {}).get("url") or (c.get("clickThroughUrl") or {}).get("url")
            or it.get("link") or "")
    prov = c.get("provider")
    publisher = prov.get("displayName") if isinstance(prov, dict) else (prov or it.get("publisher"))
    if not title or not pub:
        return None
    return {"title": title.strip(), "publisher": publisher, "link": link, "published": pub}


def main():
    import yfinance as yf
    tickers = load_universe()["tickers"]
    cutoff = datetime.now(timezone.utc) - timedelta(days=DAYS)
    seen, out, errs = set(), {}, {}
    for t in tickers:
        try:
            raw = yf.Ticker(t).news or []
        except Exception as e:
            errs[t] = str(e)[:150]
            out[t] = []
            continue
        items = [p for p in (parse_item(i) for i in raw) if p]
        items = [p for p in items if datetime.fromisoformat(p["published"].replace("Z", "+00:00")) >= cutoff]
        items.sort(key=lambda p: p["published"], reverse=True)
        keep = []
        for p in items:
            key = p["link"] or p["title"].lower()
            if key in seen or p["title"].lower() in seen:
                continue
            seen.add(key); seen.add(p["title"].lower())
            keep.append(p)
            if len(keep) >= MAXN:
                break
        out[t] = keep
        time.sleep(0.2)
    res = {"date": today(), "window_days": DAYS, "tickers": out}
    if errs:
        res["errors"] = errs
    save_json(RAW / "news.json", res)
    log(f"news: {sum(1 for v in out.values() if v)}/{len(out)} tickers with headlines, {sum(len(v) for v in out.values())} total, {len(errs)} errors")


if __name__ == "__main__":
    run_main(main)
