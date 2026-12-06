"""SEC signals (weekly) and earnings/dividend events (daily).
  python collectors/sec_events.py            -> raw_data/sec_signals.json  (edgartools: Form 4, 10-K concentration, 8-Ks)
  python collectors/sec_events.py --events   -> raw_data/events.json       (yfinance earnings / ex-dividend)
Env SEC_IDENTITY overrides the SEC User-Agent identity. Parsed filings are cached in raw_data/sec_cache/.
Per-ticker failures are recorded in the output, never raised. Foreign (20-F/ADR) filers have no 10-K/Form 4: handled."""
import sys, os, re, time, json
sys.path.insert(0, os.path.dirname(__file__))
from common import *
from datetime import date, datetime, timedelta

IDENTITY = os.environ.get("SEC_IDENTITY") or "StockNetwork Research Bot research-bot@example.com"
CACHE = RAW / "sec_cache"
SLEEP = 0.15  # ~6 req/s max incl. overhead; SEC limit is 10/s
INSIDER_DAYS, EIGHTK_DAYS = 90, 60
FLAG_ITEMS = {"5.02": "officer_change_8k", "1.01": "material_agreement_8k", "1.02": "agreement_termination_8k"}


def _cache_get(name):
    return load_json(CACHE / name)


def _cache_put(name, obj):
    save_json(CACHE / name, obj, indent=None)


# ---------------------------------------------------------------- insider
def parse_form4(f):
    """Return list of open-market trades [{name,date,code,shares,price}] for one Form 4 filing (cached)."""
    key = f"f4_{f.accession_no}.json"
    c = _cache_get(key)
    if c is not None:
        return c
    o = f.obj()
    time.sleep(SLEEP)
    rows = []
    df = o.market_trades
    if df is not None and len(df):
        for _, r in df.iterrows():
            code = str(r.get("Code", ""))
            if code not in ("P", "S"):
                continue
            try:
                sh, px = float(r["Shares"]), float(r["Price"])
            except Exception:
                continue
            rows.append({"name": str(o.insider_name), "date": str(r.get("Date"))[:10], "code": code,
                         "shares": sh, "price": px})
    _cache_put(key, rows)
    return rows


def insider_summary(co, start):
    fl = co.get_filings(form="4").filter(date=f"{start}:")
    buys = sells = 0.0
    nb = ns = 0
    buyers = set()
    n = 0
    for f in fl:
        try:
            rows = parse_form4(f)
        except Exception:
            continue
        n += 1
        for r in rows:
            v = r["shares"] * r["price"]
            if r["code"] == "P":
                buys += v; nb += 1; buyers.add(r["name"])
            else:
                sells += v; ns += 1
    return {"form4_filings": n, "buy_count": nb, "buy_value": round(buys), "sell_count": ns,
            "sell_value": round(sells), "net_value": round(buys - sells), "distinct_buyers": len(buyers),
            "buyers": sorted(buyers), "cluster_buy": len(buyers) >= 3, "window_days": INSIDER_DAYS}


# ---------------------------------------------------------------- customer concentration
_SENT = re.compile(r"(?<=[.;])\s+(?=[A-Z(])")
_PCT = re.compile(r"(\d{1,2}(?:\.\d+)?)\s?%|\b(ten|eleven|twelve|thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|twenty)\s+percent", re.I)


def extract_concentration(text, limit=3):
    text = re.sub(r"\s+", " ", text)
    cands = []
    for s in _SENT.split(text):
        sl = s.lower()
        if len(s) > 700 or "customer" not in sl and "distributor" not in sl:
            continue
        if not re.search(r"revenue|net sales|receivable|sales", sl):
            continue
        pcts = []
        for m in _PCT.finditer(s):
            if m.group(1):
                pcts.append(float(m.group(1)))
            else:
                pcts.append(float({"ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14, "fifteen": 15,
                                   "sixteen": 16, "seventeen": 17, "eighteen": 18, "nineteen": 19, "twenty": 20}[m.group(2).lower()]))
        big = [p for p in pcts if p >= 10]
        if not big:
            continue
        score = (3 if re.search(r"accounted for|represented|more than 10|10% or more|ten percent|exceed", sl) else 0) \
            + (2 if re.search(r"customer [a-z]\b|direct customer|indirect customer|largest customer", sl) else 0) \
            + (1 if "revenue" in sl else 0)
        cands.append((score, s.strip()[:320], max(big)))
    cands.sort(key=lambda x: -x[0])
    out, seen = [], set()
    for sc, s, p in cands:
        k = s[:80]
        if k in seen:
            continue
        seen.add(k)
        out.append({"percent": p, "snippet": s})
        if len(out) >= limit:
            break
    return out


def concentration(co):
    fl = co.get_filings(form="10-K")
    if len(fl) == 0:
        return None, [], None
    f = fl.latest(1)
    key = f"k10_{f.accession_no}.json"
    c = _cache_get(key)
    if c is None:
        txt = f.text() or ""
        time.sleep(SLEEP)
        c = {"filing_date": str(f.filing_date), "snippets": extract_concentration(txt)}
        _cache_put(key, c)
    return c["filing_date"], c["snippets"], f.accession_no


# ---------------------------------------------------------------- 8-K / metadata
def eightks(co, start):
    out = []
    for f in co.get_filings(form="8-K").filter(date=f"{start}:"):
        items = f.items
        if isinstance(items, str):
            items = [i.strip() for i in items.split(",") if i.strip()]
        items = [str(i) for i in (items or [])]
        out.append({"date": str(f.filing_date), "items": items,
                    "flags": sorted({FLAG_ITEMS[i] for i in items if i in FLAG_ITEMS})})
    return out


def last_date(co, form):
    fl = co.get_filings(form=form)
    return str(fl[0].filing_date) if len(fl) else None


def process(t):
    from edgar import Company
    r = {}
    co = Company(t)
    time.sleep(SLEEP)
    today_d = date.today()
    r["cik"] = co.cik
    k10 = last_date(co, "10-K")
    f20 = last_date(co, "20-F") if not k10 else None
    r["filer_type"] = "domestic_10K" if k10 else ("foreign_20F" if f20 else "unknown")
    r["last_10k"] = k10
    r["last_10q"] = last_date(co, "10-Q")
    if f20:
        r["last_20f"] = f20
    if k10:
        cd, sn, acc = concentration(co)
        r["customer_concentration"] = sn
        r["customer_concentration_source"] = {"form": "10-K", "filed": cd, "accession": acc}
        try:
            r["insider"] = insider_summary(co, (today_d - timedelta(days=INSIDER_DAYS)).isoformat())
        except Exception as e:
            r["insider"] = None
            r.setdefault("errors", []).append(f"insider: {str(e)[:120]}")
        r["recent_8k"] = eightks(co, (today_d - timedelta(days=EIGHTK_DAYS)).isoformat())
    else:
        r["customer_concentration"] = []
        r["insider"] = None
        r["recent_8k"] = []
        r["note"] = "foreign private issuer (20-F/6-K): no 10-K, Form 4 or 8-K" if f20 else "no 10-K found"
    fl = set()
    if r.get("insider") and r["insider"]["cluster_buy"]:
        fl.add("cluster_buy")
    for e in r["recent_8k"]:
        fl.update(e["flags"])
    r["flags"] = sorted(fl)
    return r


def run_sec():
    from edgar import set_identity
    set_identity(IDENTITY)
    tickers = load_universe()["tickers"]
    CACHE.mkdir(parents=True, exist_ok=True)
    out = {}
    for t in tickers:
        try:
            out[t] = process(t)
        except Exception as e:
            out[t] = {"error": f"{type(e).__name__}: {str(e)[:200]}", "flags": []}
        i = out[t].get("insider")
        log(f"  {t}: {out[t].get('filer_type', 'ERR')} insider={'-' if not i else i['form4_filings']} "
            f"conc={len(out[t].get('customer_concentration', []))} 8k={len(out[t].get('recent_8k', []))} {out[t].get('error', '')}")
    save_json(RAW / "sec_signals.json", {
        "date": today(),
        "identity_note": "SEC identity from env SEC_IDENTITY or generic default; no personal email used",
        "tickers": out})
    log(f"sec_signals: {sum(1 for v in out.values() if 'error' not in v)}/{len(out)} ok, "
        f"{sum(1 for v in out.values() if v.get('insider'))} with insider data")


# ---------------------------------------------------------------- events (yfinance)
def _d(x):
    if x is None:
        return None
    try:
        if hasattr(x, "to_pydatetime"):
            x = x.to_pydatetime()
        if isinstance(x, datetime):
            return x.date()
        if isinstance(x, date):
            return x
        return datetime.fromisoformat(str(x)[:10]).date()
    except Exception:
        return None


def run_events():
    import yfinance as yf
    import math
    tickers = load_universe()["tickers"]
    td = date.today()
    out, upcoming = {}, []
    for t in tickers:
        r = {"next_earnings": None, "days_to_earnings": None, "last_earnings": None, "eps_surprise_pct": None,
             "ex_dividend": None}
        try:
            tk = yf.Ticker(t)
            try:
                cal = tk.calendar or {}
            except Exception:
                cal = {}
            ne = None
            ed = cal.get("Earnings Date")
            for x in (ed if isinstance(ed, (list, tuple)) else [ed]):
                d = _d(x)
                if d and d >= td and (ne is None or d < ne):
                    ne = d
            xd = _d(cal.get("Ex-Dividend Date"))
            r["ex_dividend"] = xd.isoformat() if xd else None
            try:
                df = tk.get_earnings_dates(limit=8)
            except Exception:
                df = None
            if df is not None and len(df):
                for idx, row in df.iterrows():
                    d = _d(idx)
                    if d is None:
                        continue
                    sp = row.get("Surprise(%)")
                    if d >= td:
                        if ne is None or d < ne:
                            ne = d
                    elif r["last_earnings"] is None and not (isinstance(row.get("Reported EPS"), float) and math.isnan(row.get("Reported EPS"))):
                        r["last_earnings"] = d.isoformat()
                        r["eps_surprise_pct"] = None if sp is None or (isinstance(sp, float) and math.isnan(sp)) else round(float(sp), 2)
            if ne:
                r["next_earnings"] = ne.isoformat()
                r["days_to_earnings"] = (ne - td).days
                if 0 <= r["days_to_earnings"] <= 7:
                    upcoming.append({"ticker": t, "type": "earnings", "date": r["next_earnings"], "days": r["days_to_earnings"]})
            if xd and 0 <= (xd - td).days <= 7:
                upcoming.append({"ticker": t, "type": "ex_dividend", "date": xd.isoformat(), "days": (xd - td).days})
        except Exception as e:
            r["error"] = f"{type(e).__name__}: {str(e)[:150]}"
        out[t] = r
        time.sleep(0.2)
    upcoming.sort(key=lambda x: (x["days"], x["ticker"]))
    save_json(RAW / "events.json", {"date": today(), "tickers": out, "upcoming_7d": upcoming})
    log(f"events: {sum(1 for v in out.values() if v['next_earnings'])}/{len(out)} with next earnings, "
        f"{len(upcoming)} upcoming in 7d, {sum(1 for v in out.values() if 'error' in v)} errors")


def main():
    run_events() if "--events" in sys.argv else run_sec()


if __name__ == "__main__":
    run_main(main)
