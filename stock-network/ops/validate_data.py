#!/usr/bin/env python
"""Data-quality validator for the stock-network recommender.  READ-ONLY on all data.

    python -X utf8 ops/validate_data.py [--no-spot] [--vault PATH]

Writes
    ops/logs/validation_report.md      human readable, grouped ERROR / WARN / INFO
    raw_data/validation_flags.json     {ticker: [flag strings], "_global": [...]}
Always exits 0 (it is a report).  Deterministic: same data in -> same report out (the optional
network spot check uses a fixed random seed; its result depends on live quotes).

Severity convention
    ERROR  value is impossible / contradicts another file by a wide margin / violates a hard rule
    WARN   suspicious, probably wrong or stale, needs a human look
    INFO   expected gaps (e.g. tickers from the newest universe wave still being collected), notes
"""
import csv
import glob
import json
import math
import os
import random
import re
import sys
import time
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
RAW = ROOT / "raw_data"
OUT_REPORT = ROOT / "ops" / "logs" / "validation_report.md"
OUT_FLAGS = RAW / "validation_flags.json"
VAULT = Path(r"C:/Users/David/Documents/Obsidian Vault")
for i, a in enumerate(sys.argv):
    if a == "--vault" and i + 1 < len(sys.argv):
        VAULT = Path(sys.argv[i + 1])
SPOT = "--no-spot" not in sys.argv
NOTES = VAULT / "stock-network"

BENCH = ["SPY", "QQQ", "SOXX"]
PLACEHOLDER_RE = re.compile(
    r"\bTBD\b|\bTODO\b|lorem ipsum|placeholder|to be determined|coming soon|"
    r"a Technology company in our AI/data[- ]center supply chain|\"N/A\"|:\s*N/A\b|\bN/A\b", re.I)
EDGE_STRENGTH = {"critical", "strong", "significant", "moderate", "weak"}
EDGE_CONF = {"high", "medium", "low"}
DIRECTED_TYPES = {"customer", "supplier", "components", "foundry", "equipment", "cloud", "networking", "packaging",
                  "memory", "software", "licensing", "power", "infrastructure", "manufacturing"}
SYMMETRIC_TYPES = {"partner", "competitor", "shared_customer", "other"}
# rough sanity bands for USD per 1 unit of foreign currency (only used to catch a wrong/unconverted fx)
FX_BANDS = {"JPY": (0.003, 0.015), "TWD": (0.015, 0.06), "EUR": (0.7, 1.6), "SEK": (0.05, 0.2), "CNY": (0.08, 0.25),
            "GBP": (1.0, 1.8), "KRW": (0.0004, 0.003), "HKD": (0.09, 0.16), "CHF": (0.8, 1.6), "CAD": (0.55, 0.95),
            "DKK": (0.1, 0.25), "INR": (0.008, 0.02), "ILS": (0.2, 0.5), "AUD": (0.5, 0.9), "SGD": (0.6, 1.0)}

# ------------------------------------------------------------------ findings
FINDINGS = []          # dicts
FLAGS = defaultdict(list)
GLOBAL = []


def add(sev, check, file, ticker, field, value, why, origin=""):
    v = value
    if isinstance(v, float):
        v = round(v, 6)
    v = str(v)
    if len(v) > 160:
        v = v[:157] + "..."
    FINDINGS.append(dict(sev=sev, check=check, file=str(file), ticker=ticker or "", field=field or "", value=v,
                         why=why, origin=origin))
    flag = f"{sev}:{check}:{field}={v}" if field else f"{sev}:{check}"
    if ticker:
        if flag not in FLAGS[ticker]:
            FLAGS[ticker].append(flag)
    else:
        GLOBAL.append(f"{sev}:{check}:{file}:{field}={v} -- {why}")


def jload(path, default=None):
    p = Path(path)
    if not p.exists():
        return default
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        add("ERROR", "file_unreadable", p.relative_to(ROOT) if str(p).startswith(str(ROOT)) else p, None, "json", repr(e)[:100],
            "file does not parse as JSON")
        return default


def num(x):
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


def rel(a, b):
    """relative difference |a-b|/max(|a|,|b|)"""
    if not (num(a) and num(b)):
        return None
    d = max(abs(a), abs(b))
    return 0.0 if d == 0 else abs(a - b) / d


def parse_money(s):
    """'5.04T' -> 5.04e12 ; '812.31B'; '8.99B'; numbers pass through"""
    if num(s):
        return float(s)
    if not isinstance(s, str):
        return None
    m = re.match(r"^\s*~?\$?([\d,]*\.?\d+)\s*([KMBT]?)\s*$", s)
    if not m:
        return None
    return float(m.group(1).replace(",", "")) * {"": 1, "K": 1e3, "M": 1e6, "B": 1e9, "T": 1e12}[m.group(2)]


# ------------------------------------------------------------------ load
t0 = time.time()
TODAY = date.today()
U = jload(RAW / "universe.json", {}) or {}
UNI = list(U.get("tickers") or [])
UNI_SET = set(UNI)
CORE = set(U.get("core") or [])
ADD = jload(RAW / "universe_additions.json", {}) or {}
WAVES = ADD.get("waves") or []
REMOVED = {t for w in WAVES for t in (w.get("removed") or [])}
LAST_WAVE = set(WAVES[-1]["tickers"]) if WAVES else set()
NEW = LAST_WAVE & UNI_SET                      # tickers whose data is "being collected right now" -> missing = INFO
STATUS_D = jload(ROOT / "status.json", {}) or {}
STATUS = STATUS_D.get("tickers") or {}
PD = jload(RAW / "price_data.json", {}) or {}
PRICES = PD.get("tickers") or {}
GRAPH = jload(RAW / "graph.json", {}) or {}
RELS_D = jload(RAW / "relationships.json", {}) or {}
RELS = RELS_D.get("relationships") or []
CORR = jload(RAW / "correlations.json", {}) or {}
CMAT = jload(RAW / "corr_matrix.json", {}) or {}
EDGE_STATS = jload(RAW / "edge_stats.json", {}) or {}
SEC = jload(RAW / "sec_signals.json", {}) or {}
EVENTS = jload(RAW / "events.json", {}) or {}
NEWS = jload(RAW / "news.json", {}) or {}
T100 = jload(RAW / "tech100_index.json", {}) or {}
CFG = jload(ROOT / "engine" / "model_config.json", {}) or {}
CUR = jload(ROOT / "monthly_recommendations" / "current.json", {}) or {}
FUND, CLASS = {}, {}
for p in sorted((RAW / "fundamentals").glob("*.json")):
    if not p.name.startswith("_"):
        FUND[p.stem] = jload(p, {})
for p in sorted((RAW / "classical").glob("*.json")):
    if not p.name.startswith("_"):
        CLASS[p.stem] = jload(p, {})
OHLCV = {p.stem: p for p in sorted((RAW / "ohlcv").glob("*.csv"))}
FEAT_PATH = None
fc = sorted(glob.glob(str(ROOT / "engine" / "output" / "features_*.csv")))
if fc:
    FEAT_PATH = fc[-1]
FEAT = pd.read_csv(FEAT_PATH, index_col=0) if FEAT_PATH else pd.DataFrame()

SER = {}                                         # ticker -> pd.Series(close) from price_data.json
for t, d in PRICES.items():
    try:
        s = pd.Series({pd.Timestamp(k): v for k, v in d.items()}, dtype=float).sort_index()
        SER[t] = s
    except Exception as e:
        add("ERROR", "price_parse", "raw_data/price_data.json", t, "series", repr(e)[:80], "cannot parse price series")
LAST_PX = {t: (s.dropna().iloc[-1] if len(s.dropna()) else None) for t, s in SER.items()}
ALLDATES = sorted({d for s in SER.values() for d in s.index})
REF_DATE = ALLDATES[-1] if ALLDATES else pd.Timestamp(TODAY)


def is_new(t):
    return t in NEW


def miss_sev(t):
    return "INFO" if is_new(t) else "ERROR"


# ------------------------------------------------------------------ file ownership
def file_ownership():
    """Which repo scripts reference each data file; files nobody references are 'probably stocky'."""
    scripts = []
    for d in ("collectors", "engine", "ops", "monthly_learner"):
        scripts += [s for s in glob.glob(str(ROOT / d / "*.py")) if not s.endswith("validate_data.py")]
    texts = {}
    for s in scripts:
        try:
            texts[s] = Path(s).read_text(encoding="utf-8", errors="replace")
        except Exception:
            pass
    cands = [(f"raw_data/{p.name}", p.name) for p in RAW.glob("*") if p.is_file() and p.name != "validation_flags.json"]
    cands += [(f"raw_data/{d}/", d) for d in ("fundamentals", "classical", "ohlcv", "history", "alerts", "sec_cache")]
    cands += [("status.json", "status.json"), ("monthly_recommendations/current.json", "current.json"),
              ("monthly_recommendations/2027-01.json", "2027-01"), ("monthly_recommendations/ledger.json", "ledger.json")]
    rows = []
    for label, key in cands:
        if re.match(r"last_(daily|weekly)_run\.json", key):
            key = "last_{label}_run"
        k = key[:-5] if key.endswith(".json") and key not in ("status.json", "current.json") else key
        refs, writers = [], []
        for s, tx in texts.items():
            if k in tx:
                refs.append(os.path.basename(s))
                for ln in tx.splitlines():
                    if k in ln and re.search(r"save_json|write_text|json\.dump|to_csv|\.write\(|open\(.*[\"']w", ln):
                        writers.append(os.path.basename(s))
                        break
        rows.append((label, sorted(set(refs)), sorted(set(writers))))
    return rows


OWN = file_ownership()
STOCKY_FILES = [lab for lab, refs, w in OWN if not refs and lab.startswith(("raw_data/", "monthly"))]
for lab in STOCKY_FILES:
    add("INFO", "unowned_file", lab, None, "writer", "none in repo",
        "no script in collectors/ engine/ ops/ monthly_learner references this file -> probably written by stocky; treated as untrusted", "stocky?")

# ================================================================== 1. UNIVERSE
def check_universe():
    f = "raw_data/universe.json"
    dups = [t for t, c in Counter(UNI).items() if c > 1]
    for t in dups:
        add("ERROR", "universe_duplicate", f, t, "tickers", "dup", "ticker listed more than once")
    if U.get("date") and U["date"] < str(TODAY - timedelta(days=10)):
        add("WARN", "universe_stale", f, None, "date", U["date"], "universe.json date is >10d old")
    if not CORE <= UNI_SET:
        add("ERROR", "universe_core", f, None, "core", sorted(CORE - UNI_SET), "core tickers not in tickers")
    sc = set(U.get("supply_chain") or [])
    if sc | CORE != UNI_SET:
        add("WARN", "universe_partition", f, None, "supply_chain+core", len((sc | CORE) ^ UNI_SET),
            "core + supply_chain does not equal tickers")
    addt = set(ADD.get("tickers") or [])
    miss = addt - UNI_SET
    if miss:
        add("ERROR", "universe_additions", "raw_data/universe_additions.json", None, "tickers", sorted(miss),
            "listed as added but not in universe.json")
    for t in sorted(REMOVED):
        where = []
        if t in UNI_SET: where.append("universe.json")
        if t in PRICES: where.append("price_data.json")
        if t in STATUS: where.append("status.json")
        if t in FUND: where.append("fundamentals/")
        if t in CLASS: where.append("classical/")
        if t in (GRAPH.get("universe") or []): where.append("graph.universe")
        if t in OHLCV: where.append("ohlcv/")
        if t in (SEC.get("tickers") or {}): where.append("sec_signals.json")
        if t in (EVENTS.get("tickers") or {}): where.append("events.json")
        if t in (NEWS.get("tickers") or {}): where.append("news.json")
        if t in (CMAT.get("matrix") or {}): where.append("corr_matrix.json")
        if any(e["from"] == t or e["to"] == t for e in GRAPH.get("edges", [])): where.append("graph.edges")
        if any(t in k.split("->") for k in EDGE_STATS if "->" in k): where.append("edge_stats.json")
        if any(t in k.split("-") for k in (CORR.get("pairs") or {})): where.append("correlations.json")
        if any(r["from"] == t or r["to"] == t for r in RELS): where.append("relationships.json")
        if (NOTES / "companies" / f"{t}.md").exists() and "in_tech100: false" not in (NOTES / "companies" / f"{t}.md").read_text(encoding="utf-8", errors="replace"):
            where.append("vault companies/")
        where = [w for w in where if w != "sec_signals.json"] + (["sec_signals.json (rebuilt weekly)"] if "sec_signals.json" in where else [])
        live = [w for w in where if "rebuilt weekly" not in w]
        if where and not live:
            add("INFO", "removed_ticker_stale_weekly", "universe_additions.json waves[].removed", t, "present_in", where, "only in weekly-rebuilt files")
            where = []
        if where:
            add("ERROR", "removed_ticker_live", "universe_additions.json waves[].removed", t, "present_in", where,
                "ticker was removed from the universe (delisted/merged) but still appears in live data")
    # files count
    gu = set(GRAPH.get("universe") or [])
    for fn, d, n in (("raw_data/graph.json", gu, len(gu)),):
        if gu != UNI_SET:
            add("INFO", "universe_vs_graph", fn, None, "universe", f"{len(gu)} vs {len(UNI_SET)}",
                f"graph.universe has {len(gu)} tickers, universe.json has {len(UNI_SET)}; {len(UNI_SET-gu)} missing from graph "
                f"(expected until build_graph is rerun after the new wave)")
    for fn, n in (("raw_data/relationships.json", RELS_D.get("total_tickers")), ("raw_data/sec_signals.json", len(SEC.get("tickers") or {})),
                  ("status.json", len(STATUS)), ("raw_data/corr_matrix.json", len(CMAT.get("matrix") or {})),
                  ("raw_data/events.json", len(EVENTS.get("tickers") or {})), ("raw_data/tech100_index.json", T100.get("n_universe"))):
        if n is not None and n != len(UNI_SET):
            add("INFO", "file_covers_fewer_tickers", fn, None, "n_tickers", f"{n} vs universe {len(UNI_SET)}",
                "file has not been regenerated for the expanded universe (expected while collection runs)")
    for t in UNI:
        s = SER.get(t)
        # prices
        if s is None or not len(s.dropna()):
            add(miss_sev(t), "missing_prices", "raw_data/price_data.json", t, "series", "absent", "universe ticker has no price series")
        elif len(s.dropna()) < 250:
            add("INFO" if is_new(t) else "WARN", "short_price_history", "raw_data/price_data.json", t, "rows", len(s.dropna()),
                "<250 rows (acceptable only for a newly listed company)")
        if t not in OHLCV:
            add(miss_sev(t), "missing_ohlcv", "raw_data/ohlcv/", t, "csv", "absent", "no ohlcv csv")
        if t not in FUND:
            add(miss_sev(t), "missing_fundamentals", "raw_data/fundamentals/", t, "file", "absent", "no fundamentals file")
        if t not in CLASS:
            add(miss_sev(t), "missing_classical", "raw_data/classical/", t, "file", "absent", "no classical file")
        if t not in STATUS:
            add(miss_sev(t), "missing_status", "status.json", t, "entry", "absent", "no status.json entry")
        if t not in (SEC.get("tickers") or {}):
            add(miss_sev(t), "missing_sec_signals", "raw_data/sec_signals.json", t, "entry", "absent", "no sec_signals entry")
        if t not in (CMAT.get("matrix") or {}):
            add(miss_sev(t), "missing_corr", "raw_data/corr_matrix.json", t, "row", "absent", "ticker missing from correlation matrix")
        if t not in gu:
            add(miss_sev(t), "missing_in_graph", "raw_data/graph.json", t, "universe", "absent", "ticker not in graph.universe")
    for b in BENCH:
        if b not in PRICES:
            add("ERROR", "missing_benchmark", "raw_data/price_data.json", b, "series", "absent", "benchmark has no prices")
    # orphans (data for tickers that are not in the universe)
    ok = UNI_SET | set(BENCH)
    for lab, keys in (("price_data.json", PRICES.keys()), ("ohlcv/", OHLCV.keys()), ("fundamentals/", FUND.keys()),
                      ("classical/", CLASS.keys()), ("status.json", STATUS.keys()), ("sec_signals.json", (SEC.get("tickers") or {}).keys())):
        for t in keys:
            if t not in ok and t not in REMOVED:
                add("WARN", "orphan_data", lab, t, "ticker", t, "data exists for a ticker that is not in the universe")


# ================================================================== 2. PRICES
def check_prices():
    f = "raw_data/price_data.json"
    if PD.get("date") and str(REF_DATE.date()) < PD["date"][:10] and np.busday_count(REF_DATE.date(), date.fromisoformat(PD["date"][:10])) > 3:
        add("WARN", "price_file_date", f, None, "date", PD["date"], f"file header date later than last data row {REF_DATE.date()}")
    for t, s in SER.items():
        s = s.dropna()
        if not len(s):
            continue
        last = s.index[-1]
        lag = int(np.busday_count(last.date(), REF_DATE.date()))
        if lag > 5:
            add("WARN" if t not in REMOVED else "ERROR", "stale_prices", f, t, "last_date",
                f"{last.date()} ({lag} bdays behind {REF_DATE.date()})", "last price date is >5 trading days older than the freshest ticker (halted/delisted/failed refresh?)")
        bad = s[s <= 0]
        if len(bad):
            add("ERROR", "nonpositive_price", f, t, "close", f"{len(bad)} rows, first {bad.index[0].date()}={bad.iloc[0]}", "zero/negative close")
        r = s[s > 0].pct_change().dropna()
        big = r[r.abs() > 0.6]
        for d, v in big.items():
            vol_note = ""
            sev = "ERROR"
            if t in OHLCV:
                try:
                    od = pd.read_csv(OHLCV[t], parse_dates=["Date"]).set_index("Date")
                    vv = od["Volume"]
                    pos = vv.index.get_loc(d) if d in vv.index else None
                    if pos is not None and pos > 20:
                        mult = vv.iloc[pos] / max(vv.iloc[pos - 20:pos].median(), 1)
                        vol_note = f" (volume {mult:.1f}x 20d median)"
                        if mult >= 3:
                            sev = "WARN"
                            vol_note += " -> volume spike suggests a real event (earnings/news), not a split artefact"
                except Exception:
                    pass
            add(sev, "absurd_daily_move", f, t, "return", f"{d.date()} {v:+.1%}{vol_note}",
                "|daily move| >60%: likely unadjusted split / ADR ratio change / bad tick (breaks momentum, vol, correlations)")
        # long flat stretches
        eq = (s.diff() == 0).astype(int)
        run = best = 0
        end = None
        for d, e in eq.items():
            run = run + 1 if e else 0
            if run > best:
                best, end = run, d
        if best >= 10:
            add("WARN", "flat_price_stretch", f, t, "flat_days", f"{best} identical closes ending {end.date()}",
                "price unchanged for >=10 sessions: stale/forward-filled data or halted stock")
        # calendar holes
        gaps = s.index.to_series().diff().dt.days.dropna()
        if len(gaps) and gaps.max() > 10:
            d = gaps.idxmax()
            add("WARN", "price_gap", f, t, "gap_days", f"{int(gaps.max())}d before {d.date()}", "gap >10 calendar days inside series")
        if len(s) < 250 and not is_new(t):
            pass
    # ohlcv csv checks + consistency with price_data
    for t, p in OHLCV.items():
        try:
            df = pd.read_csv(p, parse_dates=["Date"]).dropna(subset=["Close"])
        except Exception as e:
            add("ERROR", "ohlcv_unreadable", f"raw_data/ohlcv/{p.name}", t, "csv", repr(e)[:80], "cannot read csv")
            continue
        if not len(df):
            add("ERROR", "ohlcv_empty", f"raw_data/ohlcv/{p.name}", t, "rows", 0, "empty csv")
            continue
        badhl = df[(df.High < df.Low - 1e-9)]
        if len(badhl):
            add("ERROR", "ohlc_inconsistent", f"raw_data/ohlcv/{p.name}", t, "High<Low", f"{len(badhl)} rows, first {badhl.Date.iloc[0].date()}", "high below low")
        outc = df[(df.Close > df.High * 1.01) | (df.Close < df.Low * 0.99)]
        if len(outc) > 3:
            add("WARN", "close_outside_range", f"raw_data/ohlcv/{p.name}", t, "Close", f"{len(outc)} rows outside [Low,High] by >1%", "close outside day range")
        if (df[["Open", "High", "Low", "Close"]] <= 0).any().any():
            add("ERROR", "ohlcv_nonpositive", f"raw_data/ohlcv/{p.name}", t, "ohlc", "<=0", "non-positive OHLC value")
        zv = (df.Volume == 0).sum() if "Volume" in df else 0
        if zv > 10 and t not in BENCH:
            add("WARN", "zero_volume", f"raw_data/ohlcv/{p.name}", t, "Volume", f"{zv} zero-volume days", "many zero-volume sessions (illiquid/halted/bad data)")
        s = SER.get(t)
        if s is not None and len(s.dropna()):
            lc, lp = df.Close.iloc[-1], LAST_PX.get(t)
            if num(lp) and rel(lc, lp) is not None and rel(lc, lp) > 0.02 and df.Date.iloc[-1].date() == s.dropna().index[-1].date():
                add("WARN", "ohlcv_vs_price_data", f"raw_data/ohlcv/{p.name}", t, "last_close", f"csv {lc:.2f} vs price_data {lp:.2f}",
                    "same date, different close (>2%): two price stores disagree")
            if df.Date.iloc[-1] != s.dropna().index[-1]:
                lag = int(np.busday_count(min(df.Date.iloc[-1].date(), s.dropna().index[-1].date()), max(df.Date.iloc[-1].date(), s.dropna().index[-1].date())))
                if lag > 2:
                    add("WARN", "ohlcv_date_mismatch", f"raw_data/ohlcv/{p.name}", t, "last_date",
                        f"csv {df.Date.iloc[-1].date()} vs price_data {s.dropna().index[-1].date()}", "price stores end on different dates")


# ================================================================== 3. FUNDAMENTALS / CLASSICAL
def g(d, *path):
    for k in path:
        if not isinstance(d, dict):
            return None
        d = d.get(k)
    return d


def check_fundamentals():
    for t, d in FUND.items():
        if not d:
            continue
        f = f"raw_data/fundamentals/{t}.json"
        fx = d.get("fx_to_usd")
        cur, fcur = d.get("currency"), d.get("financial_currency")
        val, rat, ttm, sc = d.get("valuation") or {}, d.get("ratios") or {}, d.get("ttm") or {}, d.get("scores") or {}
        mcap = val.get("market_cap_usd")
        px_last = LAST_PX.get(t)
        # ---- currency
        if fcur and cur and fcur != cur:
            if not num(fx) or fx <= 0:
                add("ERROR", "currency_no_fx", f, t, "fx_to_usd", fx, f"financial_currency {fcur} != price currency {cur} but no usable fx rate")
                fx = None
            else:
                lo, hi = FX_BANDS.get(fcur, (0, 1e9))
                if fx == 1.0 or not (lo <= fx <= hi):
                    add("ERROR", "currency_fx_implausible", f, t, "fx_to_usd", f"{fcur}->USD {fx}",
                        f"expected roughly {lo}-{hi}; a 1.0 means local-currency statements are being treated as USD")
        elif fcur and cur and fcur == cur == "USD" and num(fx) and fx != 1.0:
            add("ERROR", "currency_fx_implausible", f, t, "fx_to_usd", fx, "USD statements with fx != 1")
        fxe = fx if num(fx) and fx > 0 else 1.0
        # ---- price / market cap
        vp = val.get("price")
        if num(vp) and num(px_last):
            r = rel(vp, px_last)
            if r is not None and r > 0.15:
                add("ERROR" if r > 0.4 else "WARN", "fund_price_vs_price_data", f, t, "valuation.price", f"{vp} vs price_data {px_last:.2f}",
                    f"fundamentals price differs {r:.0%} from price_data last close (currency/ADR ratio/stale?)")
        sh = g(ttm, "balance", "shares_outstanding")
        if not num(sh):
            so = (d.get("annual_aux") or {}).get("shares_outstanding") or []
            sh = next((x for x in reversed(so) if num(x)), None)
        if num(mcap) and num(vp) and num(sh) and sh > 0 and vp > 0:
            impl = vp * sh
            r = rel(impl, mcap)
            ratio = impl / mcap if mcap else 0
            if r is not None and r > 0.30 and ratio > 1.5 and abs(ratio - round(ratio)) < 0.12 * round(ratio):
                add("INFO", "adr_ratio", f, t, "price*shares/mcap", f"{ratio:.2f}", "ordinary share count x ADR price overstates cap by an integer ADR ratio; market_cap_usd itself is plausible")
            elif r is not None and r > 0.30:
                add("WARN", "mcap_vs_price_x_shares", f, t, "market_cap_usd", f"{mcap:.3e} vs price*shares {impl:.3e}",
                    "market cap differs >30% from price*shares (ADR ratio, multi-class shares or wrong share count)")
        if num(mcap) and mcap <= 0:
            add("ERROR", "mcap_nonpositive", f, t, "market_cap_usd", mcap, "market cap <= 0")
        st = STATUS.get(t) or {}
        if num(st.get("market_cap")) and num(mcap):
            r = rel(st["market_cap"], mcap)
            if r is not None and r > 0.30:
                add("WARN", "mcap_status_vs_fund", f, t, "market_cap_usd", f"fund {mcap:.3e} vs status {st['market_cap']:.3e}",
                    "two files disagree on market cap by >30%")
        # ---- statements
        rev = ttm.get("revenue")
        if num(rev) and rev <= 0:
            add("ERROR", "revenue_nonpositive", f, t, "ttm.revenue", rev, "TTM revenue <= 0")
        for i, x in enumerate((d.get("annual") or {}).get("revenue") or []):
            if num(x) and x <= 0:
                add("WARN", "revenue_nonpositive", f, t, f"annual.revenue[{i}]", x, "annual revenue <= 0 (pre-revenue company? growth/margin ratios for that year are meaningless)")
        ar = [x for x in ((d.get("annual") or {}).get("revenue") or [])]
        for a, b, i in zip(ar, ar[1:], range(1, 9)):
            if num(a) and num(b) and a > 0 and b / a > 6:
                add("WARN", "revenue_jump", f, t, f"annual.revenue[{i}]/[{i-1}]", f"{b/a:.1f}x", "annual revenue grew >6x in a year (restated / currency / units?)")
        ys = (d.get("annual") or {}).get("revenue") or []
        if num(rev) and ys and num(ys[-1]) and ys[-1] > 0 and (rev / ys[-1] > 5 or rev / ys[-1] < 0.2):
            add("WARN", "ttm_vs_annual_revenue", f, t, "ttm.revenue/annual[-1]", f"{rev/ys[-1]:.2f}", "TTM and last fiscal-year revenue differ by >5x")
        # margins
        ml = {f"ttm_margins.{k}": v for k, v in (rat.get("ttm_margins") or {}).items()}
        for k in ("gross_margin", "operating_margin", "net_margin", "fcf_margin"):
            for i, x in enumerate(rat.get(k) or []):
                ml[f"{k}[{i}]"] = x
        badm = {k: x for k, x in ml.items() if num(x) and not (-3 <= x <= 1)}
        if badm:
            hard = any(x > 1 and ("gross" in k or "operating" in k) for k, x in badm.items())
            add("ERROR" if hard else "WARN", "margin_out_of_range", f, t, "ratios.margins",
                "; ".join(f"{k}={x:.2f}" for k, x in list(badm.items())[:6]) + (f" (+{len(badm)-6})" if len(badm) > 6 else ""),
                "margin outside [-3, 1]: " + ("gross/operating margin >100% is impossible" if hard else
                "pre-revenue / tiny-revenue denominator (real but unusable as a quality signal) or units/currency mix-up"))
        tm = rat.get("ttm_margins") or {}
        if num(tm.get("operating")) and num(tm.get("gross")) and tm["operating"] > tm["gross"] + 0.001:
            add("WARN", "opmargin_gt_grossmargin", f, t, "ttm_margins", f"op {tm['operating']} > gross {tm['gross']}", "operating margin above gross margin")
        # valuation multiples
        pe, evx, fy = val.get("pe_ttm"), val.get("ev_ebitda"), val.get("fcf_yield")
        if num(pe) and (pe > 1000):
            add("WARN", "pe_extreme", f, t, "pe_ttm", pe, "P/E > 1000 (arithmetically valid on near-zero earnings, but not meaningful; keep out of valuation ranks)")
        if num(pe) and pe < 0:
            add("WARN", "pe_negative", f, t, "pe_ttm", pe, "negative P/E stored as a number (loss-making; should be null/flagged)")
        if num(evx) and (evx > 1000 or evx < 0):
            add("WARN", "ev_ebitda_extreme", f, t, "ev_ebitda", evx, "EV/EBITDA >1000 or negative")
        if num(fy) and not (-0.5 <= fy <= 0.5):
            add("WARN", "fcf_yield_extreme", f, t, "fcf_yield", fy, "FCF yield outside [-50%, +50%] (cash burn >> market cap; real but not a usable valuation input)")
        roic = rat.get("roic")
        if num(roic) and roic > 2:
            add("WARN", "roic_extreme", f, t, "roic", roic, "ROIC > 200% (tiny invested capital denominator?)")
        for k in ("revenue_cagr_3y", "eps_cagr_3y"):
            if num(rat.get(k)) and rat[k] > 5:
                add("WARN", "growth_extreme", f, t, f"ratios.{k}", rat[k], "growth > 500%")
        for k in ("earnings_growth_yf", "revenue_growth_yf"):
            x = (d.get("profile") or {}).get(k)
            if num(x) and x > 5:
                add("WARN", "growth_extreme", f, t, f"profile.{k}", x, "growth > 500%")
        # scores
        pf = sc.get("piotroski_f")
        if pf is not None and (not isinstance(pf, int) or not 0 <= pf <= 9):
            add("ERROR", "piotroski_range", f, t, "piotroski_f", pf, "Piotroski F-score must be an integer 0..9")
        az = sc.get("altman_z")
        if num(az) and not (-30 <= az <= 100):
            add("WARN", "altman_extreme", f, t, "altman_z", az, "Altman Z absurd (<-30 or >100)")
        dcf = val.get("dcf") or {}
        up = dcf.get("upside_pct")
        floored = up == -1.0 and "floored" in str(dcf.get("note", ""))   # equity <= 0 on the DCF: floored by design
        if num(up) and not floored and not (-0.99 <= up <= 10):
            add("ERROR", "dcf_upside_range", f, t, "dcf.upside_pct", up, "DCF upside outside [-99%, +1000%]")
        if num(up) and num(dcf.get("fcf_base")) and dcf["fcf_base"] <= 0:
            add("WARN", "dcf_on_negative_fcf", f, t, "dcf.fcf_base", dcf["fcf_base"], "DCF computed on non-positive FCF base")
        # ---- internal consistency of multiples (catches unconverted currency)
        ev = val.get("ev_usd")
        def cmp(name, stored, calc, tol=0.30):
            if num(stored) and num(calc) and stored != 0 and calc != 0:
                r = rel(stored, calc)
                if r is not None and r > tol:
                    add("ERROR" if fxe != 1.0 and r > 0.6 else "WARN", "multiple_inconsistent", f, t, name, f"stored {stored} vs recomputed {calc:.4g}",
                        f"stored multiple differs {r:.0%} from market_cap/EV over statement value x fx_to_usd ({fcur}->USD {fxe}); unconverted currency?")
        if num(ev) and num(rev) and rev > 0: cmp("ev_sales", val.get("ev_sales"), ev / (rev * fxe))
        ebitda = ttm.get("ebitda")
        if num(ev) and num(ebitda) and ebitda > 0: cmp("ev_ebitda", evx, ev / (ebitda * fxe))
        fcf = ttm.get("free_cash_flow")
        if num(mcap) and num(fcf) and mcap > 0: cmp("fcf_yield", fy, fcf * fxe / mcap, 0.5)
        ni = ttm.get("net_income")
        if num(mcap) and num(ni) and ni > 0: cmp("pe_ttm", pe, mcap / (ni * fxe), 0.5)
        # absurd absolute size: revenue in USD vs market cap
        if num(rev) and num(mcap) and mcap > 0 and rev * fxe / mcap > 50:
            add("ERROR", "revenue_vs_mcap", f, t, "ttm.revenue*fx / market_cap", f"{rev*fxe/mcap:.0f}x",
                "revenue is >50x market cap: statement units/currency not converted")
        if num(rev) and fxe == 1.0 and fcur and fcur != "USD" and rev > 1e12:
            add("ERROR", "revenue_unconverted", f, t, "ttm.revenue", rev, f"{fcur} revenue in the trillions treated as USD")
        # flags semantic
        view = (CLASS.get(t) or {}).get("classical_view")
        if view == "undervalued":
            if (num(ni) and ni < 0) or (num(fcf) and fcf < 0) or (num(pe) and pe < 0):
                add("WARN", "cheap_but_negative", f, t, "classical_view", f"undervalued with NI={ni} FCF={fcf} PE={pe}",
                    "labelled undervalued although earnings/FCF are negative (negative multiples are not 'cheap')")
        if d.get("as_of") and str(d["as_of"])[:10] < str(TODAY - timedelta(days=21)):
            add("WARN", "fund_stale", f, t, "as_of", d["as_of"], "fundamentals older than 3 weeks")
        # vs status
        for sk, fk in (("gross_margin_pct", "gross"), ("operating_margin_pct", "operating")):
            a, b = st.get(sk), tm.get(fk)
            if num(a) and num(b) and abs(a - b * 100) > 8:
                add("WARN", "margin_status_vs_fund", f, t, sk, f"status {a}% vs fundamentals {b*100:.1f}%",
                    "status.json (yfinance info) and fundamentals (statements) margins differ >8pp")


CLASS_VIEWS = {"overvalued", "fairly valued", "undervalued"}


def check_classical():
    for t, d in CLASS.items():
        f = f"raw_data/classical/{t}.json"
        if not d:
            continue
        for k in ("classical_view", "confidence", "summary", "business_model", "valuation", "verdict", "bull_case", "bear_case", "risks"):
            if d.get(k) in (None, "", []):
                add("WARN", "classical_missing_field", f, t, k, d.get(k), "required narrative field empty")
        if d.get("classical_view") not in CLASS_VIEWS:
            add("ERROR", "classical_view_vocab", f, t, "classical_view", d.get("classical_view"), f"not one of {sorted(CLASS_VIEWS)}")
        c = d.get("confidence")
        if not (num(c) and 0 <= c <= 1):
            add("ERROR", "classical_confidence", f, t, "confidence", c, "confidence outside [0,1]")
        txt = json.dumps(d, ensure_ascii=False)
        if PLACEHOLDER_RE.search(txt):
            add("WARN", "placeholder_text", f, t, "text", PLACEHOLDER_RE.search(txt).group(0), "placeholder wording in narrative")
        fd = FUND.get(t)
        if not fd:
            add("WARN", "classical_without_fundamentals", f, t, "file", "no fundamentals", "classical narrative has no fundamentals file backing it")
            continue
        if d.get("as_of") != fd.get("as_of"):
            add("WARN", "classical_asof_mismatch", f, t, "as_of", f"{d.get('as_of')} vs fundamentals {fd.get('as_of')}", "narrative generated from a different fundamentals snapshot")
        summ = (d.get("summary") or "") + " " + (d.get("valuation") or "") + " " + (d.get("profitability") or "")
        val = fd.get("valuation") or {}
        rat = fd.get("ratios") or {}
        checks = (("P/E", r"(-?[\d,]+(?:\.\d+)?)x TTM P/E", val.get("pe_ttm")), ("EV/EBITDA", r"(-?[\d,]+(?:\.\d+)?)x EV/EBITDA", val.get("ev_ebitda")),
                  ("ROIC", r"ROIC of (-?\d+(?:\.\d+)?)%", rat.get("roic") * 100 if num(rat.get("roic")) else None),
                  ("Piotroski", r"Piotroski F-score of (\d)", g(fd, "scores", "piotroski_f")),
                  ("DCF upside", r"\(-?\$?[\d.]+/share, ([+-]?\d+(?:\.\d+)?)% upside\)", val.get("dcf", {}).get("upside_pct") * 100 if num(g(val, "dcf", "upside_pct")) else None))
        for nm, rx, ref in checks:
            m = re.search(rx, summ)
            if m and num(ref):
                x = float(m.group(1).replace(',', ''))
                if abs(x - ref) > max(1.0, 0.15 * abs(ref)):
                    add("WARN", "classical_number_mismatch", f, t, nm, f"text {x} vs data {ref:.2f}", "number quoted in the LLM narrative disagrees with the fundamentals JSON (hallucination/stale)")


# ================================================================== 4. STATUS / SIGNALS / FEATURES
def momentum_from_prices(t):
    s = SER.get(t)
    if s is None:
        return None
    s = s.dropna()
    n = len(s)
    lb = min(252, n - 1)
    if lb <= 41:
        return None
    return s.iloc[-1 - 21] / s.iloc[-1 - lb] - 1.0


def check_status():
    f = "status.json"
    if STATUS_D.get("total_analyzed") not in (None, len(STATUS)):
        add("WARN", "status_total_mismatch", f, None, "total_analyzed", f"{STATUS_D.get('total_analyzed')} vs {len(STATUS)} entries", "header count != entries")
    for t, s in STATUS.items():
        a = s.get("analyst") or {}
        sg = s.get("signals") or {}
        px = s.get("price")
        # nulls where numbers are expected
        for k in ("price", "market_cap", "beta", "gross_margin_pct", "operating_margin_pct", "revenue_growth_pct", "trailing_pe", "forward_pe"):
            if s.get(k) is None and not (k in ("trailing_pe",) ):
                add("INFO" if k in ("gross_margin_pct", "operating_margin_pct", "revenue_growth_pct", "forward_pe") else "WARN", "status_null_field", f, t, k, None,
                    "expected a number (feeds quality/analyst z-scores)")
            elif s.get(k) is not None and not num(s.get(k)):
                add("ERROR", "status_nonnumeric", f, t, k, s.get(k), "non-numeric / NaN where a number is expected")
        for k in ("n_analysts", "target_mean", "upside_pct", "recommendation_mean"):
            if a.get(k) is None:
                add("WARN", "status_null_analyst", f, t, f"analyst.{k}", None, "analyst field missing -> ticker gets 'no_analyst_data' and z-score 0")
            elif not num(a.get(k)):
                add("ERROR", "status_nonnumeric", f, t, f"analyst.{k}", a.get(k), "non-numeric / NaN where a number is expected")
        u = a.get("upside_pct")
        if num(u) and u > 300:
            add("ERROR", "analyst_upside_extreme", f, t, "analyst.upside_pct", u, "analyst upside >300%")
        if num(u) and u < -90:
            add("WARN", "analyst_upside_extreme", f, t, "analyst.upside_pct", u, "analyst downside >90%")
        if num(a.get("target_mean")) and num(px) and px > 0:
            calc = (a["target_mean"] / px - 1) * 100
            if num(u) and abs(calc - u) > 3:
                add("WARN", "upside_inconsistent", f, t, "analyst.upside_pct", f"stored {u} vs target/price-1 = {calc:.1f}", "upside does not match target_mean/price")
        for k in ("target_low", "target_high"):
            pass
        if num(a.get("target_low")) and num(a.get("target_high")) and num(a.get("target_mean")) and not (a["target_low"] <= a["target_mean"] <= a["target_high"]):
            add("WARN", "analyst_target_order", f, t, "analyst.targets", f"{a['target_low']}/{a['target_mean']}/{a['target_high']}", "target_mean outside [low, high]")
        if num(s.get("beta")) and not (-1 <= s["beta"] <= 4.5):
            add("WARN", "beta_extreme", f, t, "beta", s["beta"], "beta outside [-1, 4.5]")
        if num(sg.get("rsi14")) and not (0 <= sg["rsi14"] <= 100):
            add("ERROR", "rsi_range", f, t, "signals.rsi14", sg["rsi14"], "RSI outside 0..100")
        if num(s.get("trailing_pe")) and (s["trailing_pe"] > 1000 or s["trailing_pe"] < 0):
            add("WARN", "status_pe_extreme", f, t, "trailing_pe", s["trailing_pe"], "P/E >1000 or negative")
        if num(s.get("gross_margin_pct")) and not (-300 <= s["gross_margin_pct"] <= 100):
            add("ERROR", "status_margin_range", f, t, "gross_margin_pct", s["gross_margin_pct"], "gross margin outside [-300%, 100%]")
        if num(s.get("revenue_growth_pct")) and s["revenue_growth_pct"] > 500:
            add("WARN", "status_growth_extreme", f, t, "revenue_growth_pct", s["revenue_growth_pct"], "revenue growth > 500%")
        # price vs price_data
        lp = LAST_PX.get(t)
        if num(px) and num(lp):
            r = rel(px, lp)
            if r > 0.10:
                add("ERROR" if r > 0.3 else "WARN", "status_price_vs_prices", f, t, "price", f"status {px} vs price_data {lp:.2f}",
                    f"{r:.0%} apart (status.price is yfinance info, price_data is the close series)")
        if num(sg.get("price_last")) and num(lp) and rel(sg["price_last"], lp) > 0.02:
            add("WARN", "signals_price_vs_prices", f, t, "signals.price_last", f"{sg['price_last']} vs price_data {lp:.2f}", "signals block built from a different price than price_data")
        if sg.get("price_date") and str(REF_DATE.date()) != sg["price_date"] and np.busday_count(date.fromisoformat(sg["price_date"]), REF_DATE.date()) > 5:
            add("WARN", "signals_stale", f, t, "signals.price_date", sg["price_date"], "signals computed >5 bdays ago")
        # returns recomputation
        ser = SER.get(t)
        if ser is not None and len(ser.dropna()) > 130:
            sd = ser.dropna()
            for key, n in (("ret_1m", 21), ("ret_3m", 63), ("ret_6m", 126), ("ret_12m", 252)):
                if num(sg.get(key)) and len(sd) > n:
                    calc = (sd.iloc[-1] / sd.iloc[-1 - n] - 1) * 100
                    if abs(calc - sg[key]) > max(6, 0.15 * abs(calc)):
                        add("WARN", "return_mismatch", f, t, f"signals.{key}", f"stored {sg[key]} vs recomputed {calc:.1f} (from price_data)",
                            "stored return disagrees with prices")
            if num(sg.get("dist_52w_high_pct")) and sg["dist_52w_high_pct"] > 0.5:
                add("WARN", "dist_high_positive", f, t, "dist_52w_high_pct", sg["dist_52w_high_pct"], "price above its own 52w high")
        # llm_research
        lr = s.get("llm_research")
        if lr and num(px):
            tp = parse_money(lr.get("target_price"))
            upm = re.match(r"([+-]?\d+(?:\.\d+)?)%", str(lr.get("upside", "")))
            if tp and upm and abs((tp / px - 1) * 100 - float(upm.group(1))) > 6:
                add("WARN", "llm_upside_inconsistent", f, t, "llm_research", f"target {lr.get('target_price')} / price {px} = {(tp/px-1)*100:+.1f}% but upside {lr.get('upside')}",
                    "LLM-written target/upside inconsistent with the actual price")
            if tp and tp / px > 4:
                add("WARN", "llm_target_extreme", f, t, "llm_research.target_price", lr.get("target_price"), "LLM target >4x price")
    # features csv: z-scores and momentum
    if len(FEAT):
        zc = ["analyst_upside", "momentum_12_1", "customer_spillover", "quality", "llm_conviction", "target_revision", "composite0", "composite"]
        for t, r in FEAT.iterrows():
            for c in zc:
                v = r.get(c)
                if c in FEAT.columns and (v is None or (isinstance(v, float) and not math.isfinite(v))):
                    add("WARN" if t not in NEW else "INFO", "feature_nan", os.path.basename(FEAT_PATH), t, c, v, "NaN z-score/composite")
                elif c in FEAT.columns and num(v) and abs(v) > 6:
                    add("ERROR", "zscore_out_of_range", os.path.basename(FEAT_PATH), t, c, v, "|z| > 6")
                elif c in ("analyst_upside", "momentum_12_1", "customer_spillover", "quality", "target_revision") and num(v) and abs(v) > 3.0001:
                    add("ERROR", "zscore_beyond_winsor", os.path.basename(FEAT_PATH), t, c, v, "|z| exceeds the winsor limit of 3 (features.winsor_z)")
            m_stored = r.get("momentum_12_1_raw")
            m_calc = momentum_from_prices(t)
            if num(m_stored) and num(m_calc) and abs(m_stored - m_calc) > 0.02:
                add("WARN", "momentum_mismatch", os.path.basename(FEAT_PATH), t, "momentum_12_1_raw", f"csv {m_stored:.3f} vs recomputed {m_calc:.3f}",
                    "features momentum disagrees with price_data 12-1 momentum (features file stale vs price_data?)")
            if bool(r.get("has_price")) is False and t not in NEW:
                add("ERROR", "feature_no_price", os.path.basename(FEAT_PATH), t, "has_price", False, "established ticker has no price in the features file")
            if num(r.get("price")) and num(LAST_PX.get(t)) and rel(r["price"], LAST_PX[t]) > 0.03:
                add("WARN", "feature_price_vs_prices", os.path.basename(FEAT_PATH), t, "price", f"{r['price']:.2f} vs price_data {LAST_PX[t]:.2f}", "features price differs from price_data (>3%)")
        if len(FEAT) != len(UNI_SET):
            add("INFO", "features_coverage", os.path.basename(FEAT_PATH), None, "rows", f"{len(FEAT)} vs universe {len(UNI_SET)}", "features file built for an older universe")


# ================================================================== 5. GRAPH / RELATIONSHIPS / CORRELATIONS
def check_graph():
    ok = UNI_SET | set(GRAPH.get("universe") or []) | {c["ticker"] for c in GRAPH.get("expansion_candidates") or []} | set(BENCH)
    ok_plan = ok
    edges = GRAPH.get("edges") or []
    f = "raw_data/graph.json"

    def scan(label, lst, fname, origin_note=""):
        seen = {}
        for e in lst:
            a, b = e.get("from"), e.get("to")
            typ = e.get("type")
            if a == b:
                add("ERROR", "self_edge", fname, a, "from/to", f"{a}->{b}", "edge from a company to itself")
            for x in (a, b):
                if x not in ok_plan:
                    add("ERROR", "edge_unknown_ticker", fname, x, "endpoint", f"{a}->{b}", "endpoint is neither in the universe nor an expansion candidate")
                if x in REMOVED:
                    add("ERROR", "edge_removed_ticker", fname, x, "endpoint", f"{a}->{b}", "edge touches a removed ticker")
            st = (e.get("strength") or "")
            if st not in EDGE_STRENGTH:
                add("ERROR", "edge_strength_vocab", fname, a, "strength", f"{a}->{b}: {st!r}", f"not in {sorted(EDGE_STRENGTH)}")
            cf = e.get("confidence")
            if cf is None:
                pass
            elif cf not in EDGE_CONF:
                add("ERROR", "edge_confidence_vocab", fname, a, "confidence", f"{a}->{b}: {cf!r}", f"not in {sorted(EDGE_CONF)}")
            if not str(e.get("what") or "").strip():
                add("WARN", "edge_empty_what", fname, a, "what", f"{a}->{b} ({typ}, origin={e.get('origin')})", "relationship description ('what') is empty (role text may exist)")
            if not str(e.get("role") or "").strip() and not str(e.get("what") or "").strip():
                add("ERROR", "edge_no_text", fname, a, "role+what", f"{a}->{b}", "no role and no what")
            if not typ:
                add("ERROR", "edge_type_missing", fname, a, "type", f"{a}->{b}", "missing type")
            key = (a, b, typ)
            if key in seen:
                add("WARN", "edge_duplicate", fname, a, "edge", f"{a}->{b} ({typ}) x2", "same directed edge listed twice")
            seen[key] = e
            if PLACEHOLDER_RE.search(str(e.get("what") or "") + str(e.get("hypothesis") or "")):
                add("WARN", "placeholder_text", fname, a, "what/hypothesis", f"{a}->{b}", "placeholder wording in edge text")
        # contradictory direction
        for (a, b, typ), e in seen.items():
            if typ in DIRECTED_TYPES and (b, a, typ) in seen and a < b:
                add("WARN", "edge_contradictory_direction", fname, a, "edge", f"{a}->{b} and {b}->{a} both '{typ}'",
                    "both directions claim the same directed relationship type (A sells to B AND B sells to A as the same 'type')")

    scan("graph", edges, f)
    dd = defaultdict(set)
    for e in edges:
        if e.get("type") in DIRECTED_TYPES:
            dd[(e["from"], e["to"])].add(e["type"])
    bi = sorted((a, b) for (a, b) in dd if (b, a) in dd and a < b)
    if bi:
        add("INFO", "bidirectional_supply_edges", f, None, "pairs", f"{len(bi)} e.g. " + ", ".join(f"{a}<->{b}" for a, b in bi[:4]),
            "both A->B and B->A carry a directed supply type (different types, so not a strict contradiction, but check direction semantics)")
    scan("relationships", RELS, "raw_data/relationships.json")
    # edges missing from relationships / unknown origin
    for e in edges:
        if e.get("origin") not in ("agy", "seed", "discovery"):
            add("WARN", "edge_origin", f, e["from"], "origin", e.get("origin"), "unknown origin tag")
        st = e.get("stats") or {}
        if num(st.get("corr_1y")) and abs(st["corr_1y"]) > 1:
            add("ERROR", "edge_corr_range", f, e["from"], "stats.corr_1y", st["corr_1y"], "|corr| > 1")
    n_nostat = sum(1 for e in edges if e.get("directed") and not e.get("stats"))
    if n_nostat:
        add("INFO", "edges_without_stats", f, None, "stats", n_nostat, "directed edges with no edge_stats yet (expected for new tickers)")
    if len(edges) and not any(e.get("from") in NEW or e.get("to") in NEW for e in edges) and NEW:
        add("INFO", "graph_missing_new_tickers", f, None, "edges", "0 edges touch the newest wave", f"graph not rebuilt for {len(NEW)} new tickers yet")
    # edge_stats
    for k, v in EDGE_STATS.items():
        if "->" not in k:
            continue
        a, b = k.split("->", 1)
        if a not in ok or b not in ok:
            add("WARN", "edge_stats_unknown", "raw_data/edge_stats.json", a, "key", k, "edge_stats key references a ticker outside the universe")
        for fld in ("corr_1y", "corr_3m", "excess_corr_1y"):
            if num(v.get(fld)) and abs(v[fld]) > 1.0:
                add("ERROR", "edge_corr_range", "raw_data/edge_stats.json", a, fld, f"{k}={v[fld]}", "|corr| > 1")
        if num(v.get("n_1y")) and v["n_1y"] < 120:
            add("WARN", "edge_stats_short", "raw_data/edge_stats.json", a, "n_1y", f"{k}: {v['n_1y']}", "correlation computed on <120 observations")
    # relationships.json header
    if RELS_D.get("total_tickers") != len(UNI_SET):
        pass  # reported in check_universe
    # correlations + matrix
    pairs = CORR.get("pairs") or {}
    for k, v in pairs.items():
        r = v.get("r")
        if not (num(r) and -1 <= r <= 1):
            add("ERROR", "corr_range", "raw_data/correlations.json", k.split("-")[0], "r", f"{k}={r}", "correlation outside [-1,1] or not a number")
    mat = CMAT.get("matrix") or {}
    bad_diag = [t for t, row in mat.items() if num(row.get(t)) and abs(row[t] - 1) > 1e-3]
    for t in bad_diag:
        add("WARN" if is_new(t) else "ERROR", "corr_diag", "raw_data/corr_matrix.json", t, "diag", mat[t][t],
            "diagonal != 1: ticker has too few price rows for a correlation (all its correlations are 0/NaN)")
    asym = 0
    ex = None
    for a, row in mat.items():
        for b, v in row.items():
            w = (mat.get(b) or {}).get(a)
            if num(v) and num(w) and abs(v - w) > 1e-3:
                asym += 1
                ex = ex or f"{a}/{b}: {v} vs {w}"
            if num(v) and abs(v) > 1.0001:
                add("ERROR", "corr_range", "raw_data/corr_matrix.json", a, b, v, "|corr|>1")
    if asym:
        add("ERROR", "corr_asymmetric", "raw_data/corr_matrix.json", None, "matrix", f"{asym} cells, e.g. {ex}", "correlation matrix not symmetric")
    if CORR.get("date") and (CMAT.get("date") != CORR.get("date")):
        add("WARN", "corr_dates", "raw_data/correlations.json", None, "date", f"{CORR.get('date')} vs matrix {CMAT.get('date')}", "correlations.json and corr_matrix.json from different days")
    # recompute sample of correlations from price_data
    try:
        rets = pd.DataFrame({t: s.pct_change(fill_method=None) for t, s in SER.items()}).iloc[-252:]
        rnd = random.Random(7)
        keys = [k for k in pairs if all(x in rets.columns for x in k.split("-"))]
        rnd.shuffle(keys)
        nbad = 0
        for k in keys[:60]:
            a, b = k.split("-")
            c = rets[a].corr(rets[b])
            if num(c) and num(pairs[k].get("r")) and abs(c - pairs[k]["r"]) > 0.08:
                nbad += 1
                if nbad <= 15:
                    add("WARN", "corr_recompute", "raw_data/correlations.json", a, "r", f"{k}: stored {pairs[k]['r']} vs recomputed {c:.3f}",
                        "stored correlation differs from correlation recomputed on the current price_data window")
        if nbad > 15:
            add("WARN", "corr_recompute", "raw_data/correlations.json", None, "r", f"{nbad}/60 sampled pairs differ >0.08", "correlation file out of sync with price_data")
    except Exception as e:
        add("INFO", "corr_recompute_skipped", "raw_data/correlations.json", None, "err", repr(e)[:80], "could not recompute")
    # relationships.json vs graph.json
    rel_pairs = {(r["from"], r["to"]) for r in RELS}
    graph_pairs = {(e["from"], e["to"]) for e in edges if e.get("origin") in ("agy", "seed")}
    only_rel = rel_pairs - graph_pairs
    if only_rel:
        add("WARN", "rels_not_in_graph", "raw_data/relationships.json", None, "edges", f"{len(only_rel)} e.g. {sorted(only_rel)[:3]}", "relationships.json edges missing from graph.json (graph not rebuilt)")
    # stocky relationship side files
    rbt = jload(RAW / "rel_by_ticker.json", {}) or {}
    cron = jload(RAW / "cron_relationships.json", {}) or {}
    pairs_known = rel_pairs | graph_pairs
    n_unk = 0
    for owner, lst in cron.items():
        for r in lst:
            if (r.get("from"), r.get("to")) not in pairs_known:
                n_unk += 1
    add("WARN" if n_unk else "INFO", "stocky_relationship_files", "raw_data/cron_relationships.json", None, "edges not in graph", n_unk,
        "side file written by no repo script (stocky); its edges that do not exist in relationships/graph are not used by the pipeline and should not be trusted", "stocky")
    add("INFO", "stocky_relationship_files", "raw_data/rel_by_ticker.json", None, "tickers", f"{len(rbt)} keys",
        "unowned, covers 30 tickers only; duplicates edges as free text ('A->B (type/strength) - text')", "stocky")
    # expansion candidates in universe now
    ec = {c["ticker"] for c in GRAPH.get("expansion_candidates") or []}
    nowin = ec & UNI_SET
    if nowin:
        add("INFO", "expansion_candidates_promoted", f, None, "expansion_candidates", f"{len(nowin)} are now universe members", "graph.json still lists them as external candidates until rebuilt")


# ================================================================== 6. RECOMMENDATIONS
def check_reco():
    def one(path, label, strict=True):
        d = jload(path, {}) or {}
        if not d:
            return d
        pos = d.get("positions") or []
        cap = d.get("capital") or d.get("total_budget")
        cash, inv = d.get("cash"), d.get("invested")
        if num(cap) and num(cash) and num(inv) and abs(cash + inv - cap) > max(2, 0.001 * cap):
            add("ERROR", "reco_cash_invested", label, None, "cash+invested", f"{cash}+{inv}={cash+inv:.2f} vs capital {cap}", "cash + invested does not equal capital")
        if num(cash) and cash < 0:
            add("ERROR", "reco_cash_negative", label, None, "cash", cash, "negative cash")
        if num(cap) and num(inv):
            pdollars = sum((p.get("dollars") if p.get("dollars") is not None else p.get("amount") or 0) for p in pos)
            if abs(pdollars - inv) > max(5, 0.002 * cap):
                add("ERROR", "reco_positions_sum", label, None, "sum(position $)", f"{pdollars:.2f} vs invested {inv}",
                    "positions do not add up to the reported invested amount")
        wsum = sum(p.get("weight", 0) or 0 for p in pos if "weight" in p)
        if any("weight" in p for p in pos) and abs(wsum - 1) > 0.02:
            add("ERROR", "reco_weight_sum", label, None, "sum(weight)", round(wsum, 4), "weights do not sum to ~1")
        for p in pos:
            t = p.get("ticker")
            sh = p.get("shares")
            px = p.get("entry_price") if p.get("entry_price") is not None else p.get("price_per_share")
            amt = p.get("dollars") if p.get("dollars") is not None else p.get("amount")
            if t not in UNI_SET:
                add("ERROR", "reco_ticker_outside_universe", label, t, "ticker", t, "recommended ticker not in universe")
            if num(sh) and num(px) and num(amt) and abs(sh * px - amt) > max(1.0, 0.005 * amt):
                add("ERROR", "reco_shares_x_price", label, t, "shares*price", f"{sh}*{px}={sh*px:.2f} vs amount {amt}", "share count x price does not equal the dollar amount")
            if num(p.get("weight")) and num(amt) and num(cap) and abs(amt / cap - p["weight"]) > 0.05:
                add("WARN", "reco_weight_vs_amount", label, t, "weight", f"{p['weight']} vs dollars/capital {amt/cap:.3f}", "target weight vs funded weight differ >5pp (share rounding)")
            if num(p.get("actual_weight")) and num(amt) and num(cap) and abs(amt / cap - p["actual_weight"]) > 0.005:
                add("WARN", "reco_actual_weight", label, t, "actual_weight", f"{p['actual_weight']} vs {amt/cap:.4f}", "actual_weight != dollars/capital")
            cv = p.get("conviction")
            if num(cv) and cv < 0:
                add("ERROR", "reco_negative_conviction_funded", label, t, "conviction", cv, "ticker funded despite negative LLM conviction")
            lp = LAST_PX.get(t)
            if num(px) and num(lp) and rel(px, lp) > 0.03:
                add("WARN" if rel(px, lp) < 0.1 else "ERROR", "reco_price_vs_prices", label, t, "entry price", f"{px} vs price_data {lp:.2f}", "entry price differs from latest close")
            if num(sh) and sh != int(sh):
                add("WARN", "reco_fractional_shares", label, t, "shares", sh, "fractional share count")
            if num(sh) and sh <= 0:
                add("ERROR", "reco_nonpositive_shares", label, t, "shares", sh, "share count <= 0")
        if CFG:
            mpc, mcw = CFG.get("max_per_cluster"), CFG.get("max_cluster_weight")
            cl = defaultdict(list)
            for p in pos:
                if p.get("cluster") is not None:
                    cl[p["cluster"]].append(p)
            for c, ps in cl.items():
                if mpc and len(ps) > mpc and not d.get("cluster_cap_relaxed"):
                    add("ERROR", "reco_cluster_count", label, None, f"cluster {c}", [p['ticker'] for p in ps], f"more than {mpc} positions in one cluster")
                w = sum((p.get("actual_weight") if p.get("actual_weight") is not None else p.get("weight") or 0) for p in ps)
                if mcw and w > mcw + 0.005 and not d.get("cluster_cap_relaxed"):
                    add("ERROR", "reco_cluster_weight", label, None, f"cluster {c}", f"{w:.3f} > {mcw}", "cluster weight above cap")
            if CFG.get("n_positions") and any("weight" in p for p in pos) and len(pos) != CFG["n_positions"]:
                add("WARN", "reco_n_positions", label, None, "n_positions", f"{len(pos)} vs config {CFG['n_positions']}", "number of positions != model_config.n_positions")
            for p in pos:
                if num(p.get("weight")) and (p["weight"] > CFG.get("max_weight", 1) + 0.005 or p["weight"] < CFG.get("min_weight", 0) - 0.005):
                    add("WARN", "reco_weight_bounds", label, p["ticker"], "weight", p["weight"], f"outside [{CFG.get('min_weight')}, {CFG.get('max_weight')}]")
            snap = d.get("model_config_snapshot") or {}
            for k in ("signal_weights", "max_weight", "max_per_cluster", "max_cluster_weight", "n_positions", "cluster_cut"):
                if k in snap and snap[k] != CFG.get(k):
                    add("INFO", "reco_config_drift", label, None, k, f"snapshot {snap[k]} vs model_config {CFG.get(k)}", "model_config.json changed after this recommendation was generated")
        exc = {x.get("ticker") for x in d.get("excluded_by_conviction") or []}
        for p in pos:
            if p.get("ticker") in exc:
                add("ERROR", "reco_excluded_but_funded", label, p["ticker"], "excluded_by_conviction", True, "ticker both excluded and funded")
        asof = d.get("asof")
        if asof and str(asof) > str(TODAY):
            add("ERROR", "reco_future_date", label, None, "asof", asof, "recommendation dated in the future")
        if d.get("created_at") and str(d["created_at"])[:10] > str(TODAY):
            add("ERROR", "reco_future_date", label, None, "created_at", d["created_at"], "file created_at is in the future (relative to today)")
        return d
    cur = one(ROOT / "monthly_recommendations" / "current.json", "monthly_recommendations/current.json")
    if CFG:
        sw = sum((CFG.get("signal_weights") or {}).values())
        if abs(sw - 1) > 0.01:
            add("ERROR", "config_weights", "engine/model_config.json", None, "signal_weights", round(sw, 4), "signal weights do not sum to 1")
    mf = sorted(glob.glob(str(ROOT / "monthly_recommendations" / "2???-??.json")))
    for p in mf:
        name = os.path.basename(p)
        d = one(p, f"monthly_recommendations/{name}")
        if name != "current.json" and cur and name[:7] == cur.get("month"):
            a = jload(p, {})
            if a.get("positions") != cur.get("positions"):
                add("WARN", "reco_current_vs_month", f"monthly_recommendations/{name}", None, "positions", "differ", "current.json and the month file disagree")
        if d and "month" in d and d.get("positions") and not d.get("model_config_snapshot"):
            add("WARN", "reco_unpipelined", f"monthly_recommendations/{name}", None, "model_config_snapshot", None,
                "recommendation lacks the engine's model_config_snapshot/selection_trace -> not produced by engine/recommend.py (stocky-written?)", "stocky?")
        # claims in stocky recs (excluded reasons with P/E)
        for x in (d or {}).get("excluded") or []:
            m = re.match(r"([A-Z.]+)\s*\(P/E ([\d.]+)", str(x))
            if m and m.group(1) in STATUS and num(STATUS[m.group(1)].get("trailing_pe")) and rel(float(m.group(2)), STATUS[m.group(1)]["trailing_pe"]) > 0.15:
                add("WARN", "reco_claim_mismatch", f"monthly_recommendations/{name}", m.group(1), "P/E", f"claimed {m.group(2)} vs status {STATUS[m.group(1)]['trailing_pe']}", "claimed P/E disagrees with status.json", "stocky?")
        alloc = (d or {}).get("sector_allocation")
        if isinstance(alloc, dict):
            tot = sum(float(str(v).strip("%")) for v in alloc.values() if re.match(r"^[\d.]+%?$", str(v).strip()))
            if abs(tot - 100) > 2:
                add("WARN", "reco_sector_alloc_sum", f"monthly_recommendations/{name}", None, "sector_allocation", f"sums to {tot:.1f}%", "sector allocation does not sum to 100%", "stocky?")
    # tech100
    if T100 and cur.get("tech100"):
        a, b = T100.get("last_level"), cur["tech100"].get("level")
        if num(a) and num(b) and rel(a, b) > 0.002:
            add("WARN", "tech100_vs_reco", "raw_data/tech100_index.json", None, "last_level", f"{a} vs current.json tech100.level {b}", "TECH100 level differs between index file and recommendation (computed on different universe/date)")
    if T100.get("series"):
        s = pd.Series(T100["series"])
        s.index = pd.to_datetime(s.index)
        r = s.pct_change().dropna()
        for d_, v in r[r.abs() > 0.12].items():
            add("WARN", "tech100_jump", "raw_data/tech100_index.json", None, "series", f"{d_.date()} {v:+.1%}", "index moved >12% in a day (constituent change / bad price?)")


# ================================================================== 7. STOCKY OVERVIEW FILES + NOTES
def check_overviews():
    srcs = [("raw_data/company_overview.json", jload(RAW / "company_overview.json", {}) or {}, "tickers"),
            ("raw_data/company_overview_30.json", jload(RAW / "company_overview_30.json", {}) or {}, "tickers"),
            ("raw_data/network_data.json", jload(RAW / "network_data.json", {}) or {}, "companies"),
            ("vault/company_overview.json", jload(NOTES / "company_overview.json", {}) or {}, "tickers"),
            ("vault/raw_data.json", jload(NOTES / "raw_data.json", {}) or {}, "companies"),
            ("vault/correlations/network_data.json", jload(NOTES / "correlations" / "network_data.json", {}) or {}, "companies")]
    for label, d, key in srcs:
        if not d:
            continue
        body = d.get(key) or {}
        txt = json.dumps(d, ensure_ascii=False)
        m = PLACEHOLDER_RE.search(txt)
        if m:
            add("WARN", "placeholder_text", label, None, "text", m.group(0), "placeholder wording", "stocky")
        n = len(body)
        add("WARN", "overview_coverage", label, None, "n_tickers", f"{n} vs universe {len(UNI_SET)}",
            f"file covers only {n} tickers (hand-built subset, never regenerated); anything reading it sees a 30-company network", "stocky")
        for t in body:
            if t not in UNI_SET:
                add("WARN", "overview_unknown_ticker", label, t, "ticker", t, "ticker not in universe", "stocky")
        bad = 0
        for t, v in body.items():
            px = v.get("current_price")
            lp = LAST_PX.get(t)
            st = STATUS.get(t) or {}
            if num(px) and num(lp):
                r = rel(px, lp)
                if r > 0.25:
                    add("ERROR", "overview_price_vs_prices", label, t, "current_price", f"{px} vs price_data {lp:.2f}", f"{r:.0%} off the latest close (>25%): stale or invented number", "stocky")
                elif r > 0.05:
                    add("WARN", "overview_price_vs_prices", label, t, "current_price", f"{px} vs price_data {lp:.2f}", f"{r:.0%} off the latest close", "stocky")
            mc = v.get("market_cap")
            mcv = parse_money(mc)
            if label.endswith("network_data.json") or label.endswith("raw_data.json"):
                mcv = mcv * 1e9 if num(mcv) else mcv      # stored in $B
            if mc is not None and mcv is None:
                add("ERROR", "overview_mcap_unparseable", label, t, "market_cap", mc, "market cap is not a number ('N/A', text...)", "stocky")
            ref = st.get("market_cap") or g(FUND.get(t) or {}, "valuation", "market_cap_usd")
            if num(mcv) and num(ref):
                r = rel(mcv, ref)
                if r > 0.25:
                    add("ERROR" if r > 0.5 else "WARN", "overview_mcap_vs_status", label, t, "market_cap", f"{mc} vs status {ref:.3e}", f"{r:.0%} off market cap in status.json/fundamentals", "stocky")
            pe = v.get("pe_ratio")
            if num(pe) and num(st.get("trailing_pe")) and rel(pe, st["trailing_pe"]) > 0.25:
                add("WARN", "overview_pe_vs_status", label, t, "pe_ratio", f"{pe} vs status {st['trailing_pe']}", "P/E differs >25% from status.json", "stocky")
            if v.get("sector") and st.get("sector") and v["sector"] != st["sector"]:
                add("INFO", "overview_sector", label, t, "sector", f"{v['sector']} vs status {st['sector']}", "sector label differs", "stocky")
        # header counts
        for k in ("total_tickers", "count"):
            if k in d and d[k] != len(body):
                add("WARN", "overview_count", label, None, k, f"{d[k]} vs {len(body)}", "header count inconsistent", "stocky")


def fm_parse(txt):
    m = re.match(r"^---\n(.*?)\n---", txt, re.S)
    out = {}
    if m:
        for ln in m.group(1).splitlines():
            mm = re.match(r"^\s*([A-Za-z_]+):\s*(.*)$", ln)
            if mm:
                out[mm.group(1)] = mm.group(2).strip().strip('"')
    return out


def first_number(s):
    m = re.search(r"([\d,]*\.?\d+)\s*([KMBT]?)", s.replace("~", "").replace("$", ""))
    if not m:
        return None
    try:
        return float(m.group(1).replace(",", "")) * {"": 1, "K": 1e3, "M": 1e6, "B": 1e9, "T": 1e12}[m.group(2)]
    except Exception:
        return None



def _cellnum(txt):
    t = re.sub(r"[*`]", "", txt.replace("≈", "~"))
    m = re.match(r"^[~>\s(]*(-)?\s*\$?\s*(-)?([\d,]*\.?\d+)\s*([KMBT](?![a-z]))?", t)
    if not m:
        return None
    try:
        v = float(m.group(3).replace(",", "")) * {None: 1, "K": 1e3, "M": 1e6, "B": 1e9, "T": 1e12}[m.group(4)]
        return -v if (m.group(1) or m.group(2)) else v
    except Exception:
        return None


def stocky_metrics(sec):
    """Pull headline numbers out of a stocky-written note section (markdown table rows or the 'Price: ~$x' header line)."""
    out = {}
    for ln in sec.splitlines():
        cells = [c.strip() for c in ln.strip().strip("|").split("|")] if ln.strip().startswith("|") else []
        if len(cells) >= 2:
            lab, val = cells[0].lower(), cells[1]
            if re.search(r"stock price|^price|share price", lab) and "price" not in out: out["price"] = _cellnum(val)
            elif "market cap" in lab and "mcap" not in out: out["mcap"] = _cellnum(val)
            elif lab.startswith("revenue") and "ttm" in lab and "rev" not in out: out["rev"] = _cellnum(val)
            elif ("free cash flow" in lab or lab.startswith("fcf")) and "fcf" not in out: out["fcf"] = _cellnum(val)
            elif "gross margin" in lab and "gm" not in out: out["gm"] = _cellnum(val)
            elif "operating margin" in lab and "om" not in out: out["om"] = _cellnum(val)
            elif lab.startswith("p/e") and "pe" not in out: out["pe"] = _cellnum(val)
    if "price" not in out:
        m = re.search(r"Price:\s*~?\$?([\d,]+\.?\d*)(?:\s*[\u2013-]\s*\$?([\d,]+\.?\d*))?", sec)
        if m:
            lo = float(m.group(1).replace(",", "")); hi = float(m.group(2).replace(",", "")) if m.group(2) else lo
            out["price"] = (lo + hi) / 2
    if "mcap" not in out:
        m = re.search(r"Market Cap:\s*~?\$?([\d,.]+)\s*([KMBT])(?:\s*[\u2013-]\s*\$?([\d,.]+)\s*([KMBT])?)?", sec)
        if m:
            u = {"K": 1e3, "M": 1e6, "B": 1e9, "T": 1e12}
            lo = float(m.group(1).replace(",", "")) * u[m.group(2)]
            hi = float(m.group(3).replace(",", "")) * u[m.group(4) or m.group(2)] if m.group(3) else lo
            out["mcap"] = (lo + hi) / 2
    return {k: v for k, v in out.items() if v is not None}


_STOP = {"inc", "corp", "corporation", "co", "ltd", "limited", "plc", "holdings", "holding", "the", "group", "company", "technologies",
         "technology", "adr", "sa", "ag", "nv", "se", "systems", "international", "class", "a", "of", "and"}


def _toks(n):
    return {w for w in re.findall(r"[a-z0-9]+", (n or "").lower()) if w not in _STOP and len(w) > 1}


def check_identity(t, label, sec):
    """Stocky sometimes wrote a note for a different company that shares/looks like the ticker (e.g. SIMO written as Silicom)."""
    ref = (STATUS.get(t) or {}).get("company") or g(FUND.get(t) or {}, "profile", "name")
    if not ref:
        return
    cands = re.findall(r"^#{1,6}\s+\**" + re.escape(t) + r"\**\s*[-–—:]\s*(.+?)\s*$", sec, re.M)
    cands += re.findall(r"^company:\s*\"?(.+?)\"?\s*$", sec, re.M)
    for c in cands[:2]:
        if _toks(c) and _toks(ref) and not (_toks(c) & _toks(ref)):
            add("ERROR", "note_wrong_company", label, t, "company", f"note '{c}' vs data '{ref}'", "stocky note appears to describe a different company than the ticker's data", "stocky")
            return
    m = re.search(r"Vault alias:\s*`?([A-Z.]+)", sec)
    if m and m.group(1) == t:
        add("ERROR", "note_wrong_company", label, t, "exchange ticker", f"note says real ticker differs ('Vault alias: {t}')", "stocky note maps this ticker to a company trading under another symbol", "stocky")


def check_stocky_section(t, label, sec):
    check_identity(t, label, sec)
    mt = stocky_metrics(sec)
    if not mt:
        return 0
    st = STATUS.get(t) or {}
    fd = FUND.get(t) or {}
    fx = fd.get("fx_to_usd") if num(fd.get("fx_to_usd")) else 1.0
    tm = g(fd, "ratios", "ttm_margins") or {}
    refs = {"price": LAST_PX.get(t) if num(LAST_PX.get(t)) else st.get("price"),
            "mcap": st.get("market_cap") or g(fd, "valuation", "market_cap_usd"),
            "rev": g(fd, "ttm", "revenue") * fx if num(g(fd, "ttm", "revenue")) else None,
            "fcf": g(fd, "ttm", "free_cash_flow") * fx if num(g(fd, "ttm", "free_cash_flow")) else None,
            "pe": g(fd, "valuation", "pe_ttm") or st.get("trailing_pe"),
            "gm": tm.get("gross") * 100 if num(tm.get("gross")) else None,
            "om": tm.get("operating") * 100 if num(tm.get("operating")) else None}
    n = 0
    for k, v in mt.items():
        ref = refs.get(k)
        if not num(ref) or ref == 0:
            continue
        if k in ("gm", "om"):
            if abs(v - ref) > 8:
                add("WARN", "note_metric_vs_data", label, t, f"stocky {k}", f"{v:.1f}% vs data {ref:.1f}%", "margin quoted in the stocky text differs >8pp from fundamentals", "stocky")
                n += 1
            continue
        r = rel(v, ref)
        if r is not None and r > 0.25:
            add("ERROR" if r > 0.5 else "WARN", "note_metric_vs_data", label, t, f"stocky {k}", f"{v:.4g} vs data {ref:.4g}",
                f"number quoted in stocky text differs {r:.0%} from raw_data/fundamentals/status (threshold 25%)", "stocky")
            n += 1
    return n


def check_notes():
    cdir = NOTES / "companies"
    if not cdir.exists():
        add("WARN", "vault_missing", str(cdir), None, "dir", "absent", "Obsidian companies dir not found")
        return
    files = sorted(cdir.glob("*.md"))
    pos_t = {p["ticker"] for p in (CUR.get("positions") or [])}
    graph_nodes = set()
    for e in GRAPH.get("edges", []):
        graph_nodes |= {e["from"], e["to"]}
    graph_nodes |= {c["ticker"] for c in GRAPH.get("expansion_candidates") or []}
    graph_nodes |= {r["from"] for r in RELS} | {r["to"] for r in RELS}
    # link targets from builder-generated notes
    linked = set()
    notes = {}
    for p in files:
        try:
            tx = p.read_text(encoding="utf-8", errors="replace")
        except Exception:
            continue
        notes[p.stem] = tx
        builder = "stocknet:begin" in tx
        if builder:
            linked |= set(re.findall(r"\[\[([A-Z0-9.\-]+)(?:\|[^\]]*)?\]\]", tx))
    for t in UNI:
        if t not in notes:
            add("INFO" if is_new(t) else "WARN", "missing_note", f"vault companies/{t}.md", t, "note", "absent", "no Obsidian note for this universe ticker")
    n_stocky = 0
    nst = nst_free = 0
    for t, tx in notes.items():
        label = f"vault companies/{t}.md"
        builder = "stocknet:begin" in tx
        fm = fm_parse(tx.replace("# stocknet:begin frontmatter\n", "").replace("# stocknet:end frontmatter\n", ""))
        if fm.get("ticker") and fm["ticker"] != t:
            add("ERROR", "note_ticker_mismatch", label, t, "frontmatter.ticker", fm["ticker"], "frontmatter ticker != file name")
        # stocky enrichment sections: "### New data collected — YYYY-MM-DD" under "## Stocky notes", each with a Source line
        sn = tx.find("\n## Stocky notes")
        for em in re.finditer(r"^#{2,4} New data collected\b(.*)$", tx, re.M | re.I):
            body = tx[em.end(): em.end() + 3000]
            nxt = re.search(r"^#{1,4} ", body, re.M)
            body = body[: nxt.start()] if nxt else body
            if not re.search(r"\d{4}-\d{2}-\d{2}", em.group(1)):
                add("WARN", "enrichment_no_date", label, t, "heading", em.group(0)[:80], "enrichment heading lacks a YYYY-MM-DD collection date", "stocky")
            if not re.search(r"source", body, re.I):
                add("WARN", "enrichment_no_source", label, t, "section", em.group(0)[:80], "enrichment section has no Source line", "stocky")
            if sn < 0 or em.start() < sn:
                add("WARN", "enrichment_misplaced", label, t, "section", em.group(0)[:80], "enrichment section is not under '## Stocky notes' (moved there on the next build)", "stocky")
        m = PLACEHOLDER_RE.search(tx)
        if m:
            if builder and is_new(t) and m.group(0).lower() == "n/a":
                add("INFO", "note_na_new_ticker", label, t, "text", "n/a", "builder note rendered before data was collected (expected for the newest wave; rerun build_obsidian.py afterwards)")
            elif builder and m.group(0).lower() == "n/a":
                add("WARN", "note_na_established", label, t, "text", "n/a", "builder note shows n/a for an established ticker (missing data upstream)")
            else:
                add("WARN", "placeholder_text", label, t, "text", m.group(0), "placeholder / fabricated-boilerplate wording in note", "stocky" if not builder else "")
        if t in REMOVED:
            if builder and "in_tech100: false" in tx:
                add("INFO", "removed_ticker_linked_note", label, t, "note", "exists", "removed ticker kept as a linked (out-of-universe) company note")
            else:
                add("ERROR", "removed_ticker_live", label, t, "note", "exists", "note for a removed ticker is live")
        if t not in UNI_SET:
            if t not in graph_nodes and t not in linked:
                add("WARN", "orphan_note", label, t, "note", "no graph edge / expansion candidate / inbound link", "note for a ticker outside the universe that has no graph links", "stocky" if not builder else "")
            elif not builder:
                n_stocky += 1
        if not builder:
            n_stocky += 1 if t in UNI_SET else 0
        st = STATUS.get(t) or {}
        lp = LAST_PX.get(t)
        head = "\n".join(tx.splitlines()[:30])
        if "## Stocky notes" in tx:
            nst += 1
            check_stocky_section(t, label, tx.split("## Stocky notes", 1)[1])
        elif not builder:
            nst_free += 1
            check_stocky_section(t, label, tx)
        # numbers: builder header "price $347.50 · market cap $5.1T" ; stocky "Price: ~$285-$290 · Market Cap: ~$500B-$515B"
        mpx = re.search(r"[Pp]rice[: ]+~?\$?([\d,]+\.?\d*)(?:\s*[–-]\s*\$?([\d,]+\.?\d*))?", head)
        mmc = re.search(r"[Mm]arket [Cc]ap[: ]+~?\$?([\d.,]+)\s*([KMBT])?(?:\s*[–-]\s*\$?([\d.,]+)\s*([KMBT])?)?", head)
        if mpx:
            lo = float(mpx.group(1).replace(",", ""))
            hi = float(mpx.group(2).replace(",", "")) if mpx.group(2) else lo
            mid = (lo + hi) / 2
            ref = lp if num(lp) else st.get("price")
            if num(ref):
                r = rel(mid, ref)
                if r > 0.25:
                    add("ERROR", "note_price_vs_data", label, t, "note price", f"{mid:.2f} vs price_data {ref:.2f}", f"price in note differs {r:.0%} (>25%) from data", "stocky" if not builder else "")
                elif r > 0.10:
                    add("WARN", "note_price_vs_data", label, t, "note price", f"{mid:.2f} vs price_data {ref:.2f}", f"price in note differs {r:.0%} from data", "stocky" if not builder else "")
        if mmc:
            def mm(v, u):
                return float(v.replace(",", "")) * {None: 1, "K": 1e3, "M": 1e6, "B": 1e9, "T": 1e12}[u]
            try:
                lo = mm(mmc.group(1), mmc.group(2) or mmc.group(4)) if (mmc.group(2) or mmc.group(4)) else None
                hi = mm(mmc.group(3), mmc.group(4)) if mmc.group(3) and mmc.group(4) else lo
                ref = st.get("market_cap") or g(FUND.get(t) or {}, "valuation", "market_cap_usd")
                if lo and num(ref):
                    mid = (lo + (hi or lo)) / 2
                    r = rel(mid, ref)
                    if r > 0.25:
                        add("ERROR" if r > 0.5 else "WARN", "note_mcap_vs_data", label, t, "note market cap", f"{mid:.3e} vs data {ref:.3e}", f"market cap in note differs {r:.0%} from data", "stocky" if not builder else "")
            except Exception:
                pass
        if builder:
            tags = fm
            if tags.get("cluster") not in (None, "") and len(FEAT) and t in FEAT.index and str(FEAT.loc[t, "cluster"]) not in (tags["cluster"], tags["cluster"] + ".0"):
                add("WARN", "note_cluster_stale", label, t, "cluster", f"note {tags['cluster']} vs features {FEAT.loc[t,'cluster']}", "note cluster label differs from the latest features file")
            held = fm.get("held_in_plan")
            if held in ("true", "false") and (held == "true") != (t in pos_t):
                add("ERROR", "note_held_mismatch", label, t, "held_in_plan", held, f"note says held={held} but current.json positions say {t in pos_t}")
            cv = fm.get("classical_view")
            if cv and t in CLASS and CLASS[t].get("classical_view") != cv:
                add("WARN", "note_classical_stale", label, t, "classical_view", f"{cv} vs {CLASS[t].get('classical_view')}", "note out of date vs classical json")
    # stocky_bot.md etc
    sb = NOTES / "stocky_bot.md"
    if sb.exists():
        tx = sb.read_text(encoding="utf-8", errors="replace")
        m = re.search(r"Total Companies:\*\*\s*(\d+)", tx)
        if m and int(m.group(1)) != len(UNI_SET):
            add("WARN", "stocky_bot_stale", "vault stocky_bot.md", None, "Total Companies", f"{m.group(1)} vs universe {len(UNI_SET)}", "dashboard note claims a 30-company network (hand-written, never updated)", "stocky")
        m = re.search(r"Total Portfolio Value:\*\*\s*\$([\d,\.]+)", tx)
        if m:
            v = float(m.group(1).replace(",", ""))
            cap = CUR.get("capital")
            if cap and rel(v, cap) > 0.1:
                add("WARN", "stocky_bot_stale", "vault stocky_bot.md", None, "Total Portfolio Value", f"${v:,.2f} vs plan capital ${cap:,}", "portfolio value matches nothing in the pipeline", "stocky")
    cp = NOTES / "Current plan.md"
    if cp.exists():
        tx = cp.read_text(encoding="utf-8", errors="replace")
        for t in pos_t:
            if t not in tx:
                add("WARN", "plan_note_stale", "vault Current plan.md", t, "position", "missing", "position in current.json not found in the vault plan note")
    nb = sum(1 for tx in notes.values() if "stocknet:begin" in tx)
    add("INFO", "notes_summary", "vault companies/", None, "notes", f"{len(notes)} notes: {nb} builder-managed ({nst} of them carry an appended 'Stocky notes' section), {len(notes)-nb} fully unmanaged (stocky-written)",
        f"{len([t for t in notes if t not in UNI_SET])} notes are for tickers outside the {len(UNI_SET)}-ticker universe")
    # events/news/sec sanity
    for t, v in (EVENTS.get("tickers") or {}).items():
        ne, dte = v.get("next_earnings"), v.get("days_to_earnings")
        if ne and num(dte) and dte < -1:
            add("WARN", "events_past_earnings", "raw_data/events.json", t, "next_earnings", f"{ne} (days {dte})", "next earnings date is in the past")
        if num(v.get("eps_surprise_pct")) and abs(v["eps_surprise_pct"]) > 500:
            add("WARN", "eps_surprise_extreme", "raw_data/events.json", t, "eps_surprise_pct", v["eps_surprise_pct"], "|surprise| > 500%")
    for t, v in (SEC.get("tickers") or {}).items():
        cc = v.get("customer_concentration")
        if isinstance(cc, list):
            for c in cc:
                pct = c.get("pct") if isinstance(c, dict) else None
                if num(pct) and not (0 <= pct <= 100):
                    add("ERROR", "sec_concentration", "raw_data/sec_signals.json", t, "customer_concentration", pct, "customer concentration outside 0..100%")
        for k in ("last_10k", "last_10q"):
            x = v.get(k)
            xs = x if isinstance(x, str) else (x or {}).get("filed") if isinstance(x, dict) else None
            if xs and str(xs)[:10] > str(TODAY):
                add("ERROR", "sec_future_date", "raw_data/sec_signals.json", t, k, xs, "filing date in the future")
    for t, lst in (NEWS.get("tickers") or {}).items():
        if t not in UNI_SET and t not in BENCH:
            add("WARN", "news_unknown_ticker", "raw_data/news.json", t, "ticker", t, "news for ticker outside the universe")


# ================================================================== 8. SPOT CHECK
def spot_check():
    if not SPOT:
        add("INFO", "spot_check_skipped", "yfinance", None, "mode", "--no-spot", "network spot check disabled")
        return
    try:
        import yfinance as yf
    except Exception as e:
        add("INFO", "spot_check_skipped", "yfinance", None, "import", repr(e)[:60], "yfinance unavailable")
        return
    rnd = random.Random(20261205)
    pool = [t for t in UNI if t in STATUS and num(LAST_PX.get(t))]
    pick = rnd.sample(pool, min(10, len(pool)))
    start = time.time()
    n_ok = 0
    for t in pick:
        if time.time() - start > 90:
            add("INFO", "spot_check_timeout", "yfinance", None, "time", ">90s", "spot check aborted after 90s")
            break
        try:
            fi = yf.Ticker(t).fast_info
            lp, mc = fi["last_price"], fi["market_cap"]
        except Exception as e:
            add("INFO", "spot_check_failed", "yfinance", t, "fast_info", repr(e)[:60], "could not fetch")
            continue
        n_ok += 1
        mine = LAST_PX[t]
        if num(lp) and rel(lp, mine) > 0.15:
            add("WARN", "spot_price", "yfinance vs price_data.json", t, "price", f"yfinance {lp:.2f} vs stored {mine:.2f}", f"{rel(lp, mine):.0%} apart (>15%)")
        ref = STATUS[t].get("market_cap") or g(FUND.get(t) or {}, "valuation", "market_cap_usd")
        if num(mc) and num(ref) and rel(mc, ref) > 0.15:
            add("WARN", "spot_mcap", "yfinance vs status.json", t, "market_cap", f"yfinance {mc:.3e} vs stored {ref:.3e}", f"{rel(mc, ref):.0%} apart (>15%)")
    # notes for tickers we do not track at all: compare the stocky-written price/market cap with live quotes
    orph = []
    for p in sorted((NOTES / "companies").glob("*.md")):
        tx = p.read_text(encoding="utf-8", errors="replace")
        if p.stem not in UNI_SET and "stocknet:begin" not in tx and p.stem not in REMOVED:
            orph.append((p.stem, stocky_metrics(tx[:6000])))
    for t, mt in orph[:8]:
        if time.time() - start > 150:
            break
        try:
            fi = yf.Ticker(t).fast_info
            lp, mc = fi["last_price"], fi["market_cap"]
        except Exception as e:
            add("INFO", "spot_check_failed", "yfinance", t, "fast_info", repr(e)[:60], "could not fetch")
            continue
        if num(mt.get("price")) and num(lp) and rel(mt["price"], lp) > 0.25:
            add("WARN", "spot_note_price", f"vault companies/{t}.md", t, "note price", f"note {mt['price']:.2f} vs yfinance {lp:.2f}", f"stocky note price {rel(mt['price'], lp):.0%} off live quote", "stocky")
        if num(mt.get("mcap")) and num(mc) and rel(mt["mcap"], mc) > 0.25:
            add("WARN", "spot_note_mcap", f"vault companies/{t}.md", t, "note market cap", f"note {mt['mcap']:.3e} vs yfinance {mc:.3e}", f"stocky note market cap {rel(mt['mcap'], mc):.0%} off live quote", "stocky")
    add("INFO", "spot_check_done", "yfinance", None, "tickers", f"{n_ok}/{len(pick)} fetched: {', '.join(pick)}", "spot check summary (live quotes, so deviations also reflect market moves since the last refresh)")


# ================================================================== run
for fn in (check_universe, check_prices, check_fundamentals, check_classical, check_status, check_graph, check_reco, check_overviews, check_notes, spot_check):
    try:
        fn()
    except Exception as e:                                    # a validator bug must not hide the other checks
        import traceback
        add("ERROR", "validator_crash", fn.__name__, None, "exception", repr(e)[:150], "validator check crashed: " + traceback.format_exc().splitlines()[-3][:150])

# ------------------------------------------------------------------ report
SEV_ORDER = ["ERROR", "WARN", "INFO"]
cnt = Counter(f["sev"] for f in FINDINGS)
LIM = {"ERROR": 30, "WARN": 15, "INFO": 6}
lines = []
lines.append("# Data validation report")
lines.append("")
lines.append(f"- generated: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}  (runtime {time.time()-t0:.0f}s)  by `ops/validate_data.py` (read-only)")
lines.append(f"- universe: {len(UNI_SET)} tickers ({len(NEW)} in newest wave -> missing data reported as INFO); latest price date {REF_DATE.date()}; features file `{os.path.basename(FEAT_PATH) if FEAT_PATH else None}`")
lines.append(f"- findings: **{cnt['ERROR']} ERROR**, **{cnt['WARN']} WARN**, **{cnt['INFO']} INFO** across {len({f['ticker'] for f in FINDINGS if f['ticker']})} tickers  (full per-ticker list: `raw_data/validation_flags.json`)")
lines.append("")
lines.append("## Summary by check")
lines.append("")
lines.append("| severity | check | count | tickers (sample) |")
lines.append("|---|---|---|---|")
grp = defaultdict(list)
for f in FINDINGS:
    grp[(f["sev"], f["check"])].append(f)
for sev in SEV_ORDER:
    for (s, c), items in sorted(((k, v) for k, v in grp.items() if k[0] == sev), key=lambda kv: -len(kv[1])):
        tk = sorted({i["ticker"] for i in items if i["ticker"]})
        lines.append(f"| {sev} | {c} | {len(items)} | {', '.join(tk[:8])}{' ...' if len(tk) > 8 else ''} |")
lines.append("")
lines.append("## File ownership (static scan of collectors/ engine/ ops/ monthly_learner/)")
lines.append("")
lines.append("| file | referenced by | likely writer |")
lines.append("|---|---|---|")
for lab, refs, w in OWN:
    if lab.startswith("raw_data/") and lab.endswith("/") is False and lab.count("/") == 1 or lab in ("status.json",) or lab.startswith("monthly"):
        tag = ", ".join(w) if w else ("(read only: " + ", ".join(refs) + ")" if refs else "**NONE -> stocky?**")
        lines.append(f"| {lab} | {', '.join(refs) if refs else '-'} | {tag} |")
lines.append("")
for sev in SEV_ORDER:
    lines.append(f"## {sev} ({cnt[sev]})")
    lines.append("")
    chk = [(c, items) for (s, c), items in grp.items() if s == sev]
    for c, items in sorted(chk, key=lambda kv: (-len(kv[1]), kv[0])):
        lines.append(f"### {c}  ({len(items)})")
        lines.append(f"_{items[0]['why']}_")
        lines.append("")
        for it in items[:LIM[sev]]:
            org = f" [{it['origin']}]" if it["origin"] else ""
            tk = f"**{it['ticker']}** " if it["ticker"] else ""
            lines.append(f"- {tk}`{it['file']}` {it['field']} = {it['value']}{org}" + ("" if it["why"] == items[0]["why"] else f" -- {it['why']}"))
        if len(items) > LIM[sev]:
            lines.append(f"- ... +{len(items)-LIM[sev]} more (see validation_flags.json)")
        lines.append("")
OUT_REPORT.parent.mkdir(parents=True, exist_ok=True)
OUT_REPORT.write_text("\n".join(lines), encoding="utf-8")
flags_out = {t: sorted(v) for t, v in sorted(FLAGS.items())}
flags_out["_global"] = sorted(set(GLOBAL))
OUT_FLAGS.write_text(json.dumps(flags_out, indent=2, ensure_ascii=False), encoding="utf-8")
print(f"validation: {cnt['ERROR']} ERROR, {cnt['WARN']} WARN, {cnt['INFO']} INFO in {time.time()-t0:.0f}s -> {OUT_REPORT}")
sys.exit(0)
