"""Universe expansion by supply-chain linkage ("common denominators"), in waves.
Scores graph.json `expansion_candidates` (out-of-universe counterparties found by agy research), filters them with yfinance
Ticker.info (cached in raw_data/expansion_cache.json), selects the top N and writes raw_data/expansion_plan.json.
Only with --apply are the selected tickers appended to raw_data/universe_additions.json (then run universe.py + agy_relationships.py).
Run: python collectors/expand_universe.py [--max-wave 25] [--cap 100] [--apply] [--refresh]"""
import sys, time, argparse
sys.path.insert(0, __import__("os").path.dirname(__file__))
from common import *

STRENGTH = {"critical": 3, "strong": 2, "significant": 1.5, "moderate": 1, "weak": 0.5}
CONF = {"high": 1.0, "medium": 0.7, "low": 0.4}
DISTINCT_BONUS = 1.5
US_EXCH = {"NMS", "NGM", "NCM", "NYQ", "ASE", "PCX", "BTS"}
OTC_EXCH = {"PNK", "OQX", "OQB", "OEM"}   # US OTC ADRs of foreign leaders (Infineon, Tokyo Electron...); allowed with --allow-otc
TECH_SECTORS = {"Technology", "Communication Services"}
MIN_CAP, MIN_DOLLAR_VOL = 5e9, 20e6
CACHE_FILE = RAW / "expansion_cache.json"
CACHE_DAYS = 7
INFO_KEYS = ("quoteType", "exchange", "marketCap", "averageDailyVolume3Month", "averageVolume", "currentPrice",
             "regularMarketPrice", "previousClose", "sector", "industry", "shortName", "longName")


def score(c):
    """sum(strength x confidence) over links (competitor links half) + 1.5 per distinct linked ticker (competitor-only half)."""
    s, by_t = 0.0, {}
    for l in c.get("links", []):
        comp = l.get("type") == "competitor"
        s += STRENGTH.get((l.get("strength") or "").lower(), 0.5) * CONF.get((l.get("confidence") or "").lower(), 0.4) * (0.5 if comp else 1)
        by_t[l["universe_ticker"]] = by_t.get(l["universe_ticker"], False) or not comp
    s += DISTINCT_BONUS * sum(1.0 if non_comp else 0.5 for non_comp in by_t.values())
    return round(s, 3)


def fetch_info(t, cache, refresh):
    ent = cache.get(t)
    if ent and not refresh and ent.get("fetched", "") >= (date.fromordinal(date.today().toordinal() - CACHE_DAYS)).isoformat() and ent.get("info"):
        return ent["info"]
    import yfinance as yf
    info = {}
    for attempt in (1, 2):
        try:
            raw = yf.Ticker(t).info or {}
            if len(raw) > 5:
                info = {k: raw.get(k) for k in INFO_KEYS}
                break
        except Exception as e:
            log(f"  {t}: info attempt {attempt} failed: {e}")
        time.sleep(1.0)
    time.sleep(0.3)
    cache[t] = {"fetched": today(), "info": info}
    return info


OPTS = {"min_cap": MIN_CAP, "allow_otc": False, "min_dollar_vol": MIN_DOLLAR_VOL}


def check(c, info):
    """Return None if eligible, else a rejection reason."""
    MIN_CAP, MIN_DOLLAR_VOL = OPTS["min_cap"], OPTS["min_dollar_vol"]
    if not info:
        return "no yfinance info"
    if info.get("quoteType") != "EQUITY":
        return f"quoteType {info.get('quoteType')}"
    if info.get("exchange") not in US_EXCH and not (OPTS["allow_otc"] and info.get("exchange") in OTC_EXCH):
        return f"exchange {info.get('exchange')} not a major US exchange"
    cap = info.get("marketCap") or 0
    if cap < MIN_CAP:
        return f"market cap ${cap / 1e9:.1f}B < ${MIN_CAP / 1e9:.0f}B"
    px = info.get("currentPrice") or info.get("regularMarketPrice") or info.get("previousClose") or 0
    vol = info.get("averageDailyVolume3Month") or info.get("averageVolume") or 0
    otc = info.get("exchange") in OTC_EXCH
    # DP rule (2026-12-08): foreign names only as USD ADRs with 3-month ADV >= $20M; OTC gets no lower bar (was $1M until 2026-12-23)
    if otc and str(info.get("symbol") or (c.get("ticker") if isinstance(c, dict) else c) or "").upper().endswith("F"):
        return "local OTC ordinary (F suffix), not a USD ADR"
    if vol * px < MIN_DOLLAR_VOL:
        return f"avg dollar volume ${vol * px / 1e6:.1f}M < $20M"
    sec = info.get("sector")
    if sec in TECH_SECTORS:
        return None
    # David 2026-12-08: scope is not tech-only. Every other sector is admitted on real supply-chain linkage.
    n_t = len(set(l["universe_ticker"] for l in c["links"]))
    non_comp = any(l.get("type") != "competitor" for l in c["links"])
    if n_t >= 2 and non_comp:
        return None
    return f"sector {sec} needs >=2 linked universe tickers and a non-competitor link (has {n_t}, non-competitor={non_comp})"


def write_audit(tickers, plan, source):
    """Permanent record of one applied wave: what was admitted, the checks behind it and what was rejected."""
    d = RAW / "expansion_audit"
    d.mkdir(exist_ok=True)
    chosen = set(tickers)
    save_json(d / f"wave_{time.strftime('%Y%m%d_%H%M%S')}.json", {
        "date": today(), "source": source, "tickers": tickers, "argv": sys.argv[1:], "plan_date": plan.get("date"),
        "checks": "US exchange or OTC ADR; min market cap; 3-month dollar volume >= $20M; no F-suffix OTC ordinary; "
                  "sector/link rule; traded in the last 10 days",
        "selected": [r for r in plan.get("selected", []) if r["ticker"] in chosen], "rejected": plan.get("rejected", [])})


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--max-wave", type=int, default=25)
    ap.add_argument("--cap", type=int, default=100)
    ap.add_argument("--apply", action="store_true", help="append selected tickers to raw_data/universe_additions.json")
    ap.add_argument("--refresh", action="store_true", help="ignore the yfinance info cache")
    ap.add_argument("--min-cap", type=float, default=MIN_CAP / 1e9, help="minimum market cap in $B (default 5)")
    ap.add_argument("--allow-otc", action="store_true", help="also admit US OTC ADRs (foreign supply-chain leaders)")
    ap.add_argument("--exclude", nargs="*", default=[], help="tickers never to select (out of scope)")
    ap.add_argument("--force", nargs="*", default=[], help="tickers to admit even if the sector/link rule rejects them")
    ap.add_argument("--extra", nargs="*", default=[], help="extra candidate tickers (e.g. companies already in the vault)")
    ap.add_argument("--replan", action="store_true",
                    help="with --apply: re-rank instead of applying the saved expansion_plan.json")
    a = ap.parse_args()
    OPTS.update(min_cap=a.min_cap * 1e9, allow_otc=a.allow_otc)

    # --apply applies exactly the reviewed (and possibly already researched) dry-run plan, so a graph
    # rebuilt in between cannot silently swap the selection.
    saved = load_json(RAW / "expansion_plan.json", None)
    if a.apply and not a.replan and saved and saved.get("selected"):
        adds = load_json(RAW / "universe_additions.json", {"tickers": [], "waves": []}) or {}
        if isinstance(adds, list):
            adds = {"tickers": adds, "waves": []}
        current = set(load_universe()["tickers"]) | {str(t).upper() for t in adds.get("tickers", [])}
        tk = [r["ticker"] for r in saved["selected"] if r["ticker"] not in current][:max(0, a.cap - len(current))]
        adds["tickers"] = list(dict.fromkeys(list(adds.get("tickers", [])) + tk))
        adds.setdefault("waves", []).append({"date": today(), "tickers": tk, "source": "graph expansion (saved plan)"})
        save_json(RAW / "universe_additions.json", adds)
        write_audit(tk, saved, "graph expansion (saved plan)")
        log(f"applied saved plan from {saved.get('date')}: +{len(tk)} -> universe_additions.json {len(adds['tickers'])} tickers")
        return

    uni = load_universe()
    adds = load_json(RAW / "universe_additions.json", {"tickers": [], "waves": []}) or {}
    if isinstance(adds, list):
        adds = {"tickers": adds, "waves": []}
    current = set(uni["tickers"]) | {str(t).upper() for t in adds.get("tickers", [])}
    # tickers deliberately removed in an earlier wave (delisted, merged, out of scope) never come back
    current |= {str(t).upper() for w in adds.get("waves", []) for t in w.get("removed", [])}
    current |= {str(t).upper() for t in adds.get("removed", [])}
    current |= {str(t).upper() for t in a.exclude}
    current |= set((load_json(RAW / "universe_exclusions.json", {}) or {}).get("excluded", {}))   # permanent out-of-scope list
    cands = load_json(RAW / "graph.json", {}).get("expansion_candidates", [])
    have = {c["ticker"] for c in cands}
    cands += [{"ticker": t.upper(), "links": [], "n_universe_links": 0} for t in a.extra if t.upper() not in have]
    cache = load_json(CACHE_FILE, {}) or {}

    rows, rejected = [], []
    for c in cands:
        t = c["ticker"]
        if t in current or t in BENCHMARKS:
            continue
        sc = score(c)
        info = fetch_info(t, cache, a.refresh)
        reason = check(c, info)
        if reason and t in {x.upper() for x in a.force} and info and info.get("quoteType") == "EQUITY":
            reason = None   # analyst override (data-center power/cooling/real estate, recorded in the wave)
        if reason:
            rejected.append({"ticker": t, "reason": reason})
            continue
        links = sorted(c["links"], key=lambda l: -STRENGTH.get((l.get("strength") or "").lower(), 0.5)
                       * CONF.get((l.get("confidence") or "").lower(), 0.4) * (0.5 if l.get("type") == "competitor" else 1))
        rows.append({"ticker": t, "name": info.get("shortName") or info.get("longName") or t, "sector": info.get("sector"),
                     "market_cap": info.get("marketCap"), "score": sc,
                     "linked_universe_tickers": sorted(set(l["universe_ticker"] for l in c["links"])),
                     "top_links": [l["what"] for l in links[:2]], "_n": len(c["links"])})
    save_json(CACHE_FILE, cache)

    n = max(0, min(a.max_wave, a.cap - len(current)))
    rows.sort(key=lambda r: (-r["score"], -r["_n"], -(r["market_cap"] or 0)))
    # Ticker.info can still report a market cap for an acquired/delisted company (SKYT, 2026-12): require recent trades
    import yfinance as yf
    live = []
    for r in rows:
        if len(live) >= n:
            break
        try:
            h = yf.Ticker(r["ticker"]).history(period="10d")
            ok = len(h) > 0 and float(h["Volume"].fillna(0).sum()) > 0
        except Exception:
            ok = False
        if ok:
            live.append(r)
        else:
            rejected.append({"ticker": r["ticker"], "reason": "no trades in the last 10 days (delisted/acquired?)"})
    selected = live
    for r in rows:
        r.pop("_n")
    plan = {"date": today(), "current_size": len(current), "cap": a.cap, "selected": selected,
            "rejected": rejected, "remaining_candidates_count": len(rows) - len(selected)}
    save_json(RAW / "expansion_plan.json", plan)
    log(f"expand_universe: {len(cands)} candidates, {len(rows)} eligible, {len(rejected)} rejected, selected {len(selected)} (size {len(current)} -> {len(current) + len(selected)}/{a.cap})")
    for r in selected:
        log(f"  {r['ticker']:6} {r['score']:6.2f} {(r['sector'] or '?'):24} links={','.join(r['linked_universe_tickers'])}")

    if a.apply and selected:
        tk = [r["ticker"] for r in selected]
        adds["tickers"] = list(dict.fromkeys(list(adds.get("tickers", [])) + tk))
        adds.setdefault("waves", []).append({"date": today(), "tickers": tk, "source": "graph expansion",
                                             "rules": {"min_cap_b": a.min_cap, "allow_otc": a.allow_otc,
                                                       "forced": a.force, "excluded": a.exclude}})
        save_json(RAW / "universe_additions.json", adds)
        write_audit(tk, plan, "graph expansion")
        log(f"  applied: universe_additions.json now {len(adds['tickers'])} tickers. Next: universe.py, agy_relationships.py, refresh_prices.py, signals.py --force, build_graph.py")


if __name__ == "__main__":
    run_main(main)
