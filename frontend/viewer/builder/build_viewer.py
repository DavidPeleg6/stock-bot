import json, os, re, sqlite3, collections, datetime, hashlib

BASE = r"C:/Users/David/Desktop/stock-bot/stock-network"
VAULT = r"C:/Users/David/Documents/Obsidian Vault/stock-network"
OUT = os.path.join(VAULT, "viewer")
os.makedirs(OUT, exist_ok=True)
now = datetime.datetime.now().isoformat(timespec="seconds")

uni = json.load(open(BASE + "/raw_data/universe.json", encoding="utf-8"))
core = list(uni.get("core", [])); tickers = list(uni.get("tickers", []))
graph = json.load(open(BASE + "/raw_data/graph.json", encoding="utf-8"))
edges = graph.get("edges", []) or []
plan = json.load(open(BASE + "/monthly_recommendations/current.json", encoding="utf-8"))

degree = collections.Counter(); etypes = collections.Counter(); estrength = collections.Counter()
for e in edges:
    if isinstance(e, dict):
        a, b = e.get("from"), e.get("to")
        if a: degree[a] += 1
        if b: degree[b] += 1
        etypes[str(e.get("type", "?"))] += 1
        estrength[str(e.get("strength", "?"))] += 1

notes_dir = os.path.join(VAULT, "companies")
sec_re = re.compile(r"^### New data collected — (\d{4}-\d{2}-\d{2})", re.M)
comp_re = re.compile(r'^company:\s*"?([^"\n]+)"?', re.M)
TIERS = ["CONFIRMED", "REPORTED", "UNCONFIRMED", "RUMOR", "UNRESOLVED"]
info = {}
tier_total = collections.Counter()
for t in tickers:
    path = os.path.join(notes_dir, f"{t}.md")
    rec = {"ticker": t, "company": "", "note": False, "lines": 0, "sections": 0, "last": "", "validation": 0, "tiers": {}}
    if os.path.exists(path):
        try:
            txt = open(path, encoding="utf-8", errors="replace").read()
        except Exception:
            txt = ""
        rec["note"] = True
        rec["lines"] = txt.count("\n") + 1
        m = comp_re.search(txt[:2000])
        if m: rec["company"] = m.group(1).strip()
        dates = sec_re.findall(txt)
        rec["sections"] = len(dates)
        rec["last"] = max(dates) if dates else ""
        rec["validation"] = txt.count("(validation)")
        for tier in TIERS:
            c = txt.count("[" + tier)
            if c: rec["tiers"][tier] = c; tier_total[tier] += c
    if not rec["company"]:
        fp = os.path.join(BASE, "raw_data", "fundamentals", f"{t}.json")
        try:
            fj = json.load(open(fp, encoding="utf-8"))
            rec["company"] = str((fj.get("profile") or {}).get("name") or fj.get("name") or "")
        except Exception:
            pass
    rec["degree"] = degree.get(t, 0)
    rec["bucket"] = "core" if t in core else "supply_chain"
    info[t] = rec

positions = plan.get("positions", []) or []
pos_by_ticker = {p.get("ticker"): p for p in positions if isinstance(p, dict)}
for t in tickers:
    info[t]["in_plan"] = t in pos_by_ticker

db_path = os.path.join(OUT, "stocky.db")
if os.path.exists(db_path): os.remove(db_path)
con = sqlite3.connect(db_path)
cur = con.cursor()
cur.execute("CREATE TABLE tickers (ticker TEXT PRIMARY KEY, company TEXT, bucket TEXT, degree INTEGER, note INTEGER, last_section TEXT)")
cur.execute("CREATE TABLE edges (src TEXT, dst TEXT, rel_type TEXT, strength TEXT)")
cur.execute("CREATE TABLE plan_positions (month TEXT, ticker TEXT, weight REAL, dollars REAL, shares REAL, composite REAL, scores_json TEXT, position_json TEXT, actual_weight REAL, entry_price REAL, entry_date TEXT, conviction REAL, cluster INTEGER, thesis TEXT, catalyst TEXT, risk TEXT, in_llm_call INTEGER, reviewed_by_llm INTEGER)")
# DB-DEPTH step 2 (PORTFOLIO_PLAN §9 #2): import live current.json fully so
# the DB alone answers why-in / why-out (e.g. MU in, SNDK despite negative
# spillover, NVDA out). Structured rationale columns on plan_positions plus
# plan_meta / plan_candidates / plan_excluded / plan_hypotheses tables;
# position_json retained verbatim for backward compatibility.
cur.execute("CREATE TABLE plan_meta (month TEXT, asof TEXT, created_at TEXT, capital REAL, simulated INTEGER, cash REAL, invested REAL, model_config_json TEXT, llm_review_json TEXT)")
cur.execute("CREATE TABLE plan_candidates (ticker TEXT, rank INTEGER, composite0 REAL, composite REAL, conviction REAL, cluster INTEGER, in_llm_call INTEGER, excluded INTEGER, selected INTEGER, scores_json TEXT, candidate_json TEXT)")
cur.execute("CREATE TABLE plan_excluded (ticker TEXT, conviction REAL, reason TEXT)")
cur.execute("CREATE TABLE plan_hypotheses (ticker TEXT, idx INTEGER, text TEXT, check_text TEXT, test_json TEXT)")
cur.execute("CREATE TABLE sections (ticker TEXT, section_date TEXT, validation INTEGER)")
cur.execute("CREATE TABLE batches (source TEXT, rows INTEGER, imported_at TEXT)")
# DB-DEPTH step 1 (PORTFOLIO_PLAN §9): claims parsed from notes survive rebuilds
# (this script deletes/recreates the DB each run, so claims are regenerated here
# deterministically; standalone import_claims.py uses identical keys/logic).
# dedupe_key = sha1(ticker|source_url|normalized-text-prefix160): same URL +
# same text = duplicate (skipped). supersedes_claim_id links a claim to the
# most recent prior claim for the same ticker+URL when BOTH hold: word-set
# Jaccard >=0.8 AND identical first-6-token subject opener (a revised
# re-statement of the same fact). URL alone, or template similarity alone,
# is not supersession (e.g. Q4 guidance vs FY guidance in one release).
# Sections are processed in date order so supersedes chains follow chronology
# even though note sections may appear out of order in the file.
cur.execute("""CREATE TABLE claims (
    claim_id INTEGER PRIMARY KEY AUTOINCREMENT,
    ticker TEXT, section_date TEXT, published_at TEXT, tier TEXT,
    text TEXT, has_source INTEGER, source_url TEXT,
    dedupe_key TEXT UNIQUE, supersedes_claim_id INTEGER, imported_at TEXT)""")
cur.execute("CREATE INDEX idx_claims_ticker ON claims(ticker)")
cur.execute("CREATE INDEX idx_claims_dedupe ON claims(dedupe_key)")
# DB-DEPTH step 3 (PORTFOLIO_PLAN §9 #3): nightly outcome/test evaluation from prices.
# Price source: raw_data/ohlcv/<T>.csv daily closes (pipeline price files).
# status.json prices are NOT used: for current positions they equal entry_price
# exactly (stale 2026-12-04 snapshot), which would fabricate 0% returns.
# Anchor: position entry_date/entry_price from current.json; universe/candidate
# benchmarks anchor at the plan-asof close (exact-date close required).
# Endpoint: latest available close per series. Tests resolve only at/after
# their check_date (derived: hypothesis text/check say "1-month"/"next month"
# -> entry_date + 1 calendar month, stored in check_date); before that they
# are PENDING with an interim observed value and is_pass NULL (never scored
# early). Expired with no resolving price = EXPIRED_UNRESOLVED, is_pass 0
# (counts as a miss) per PORTFOLIO_PLAN §4.
import csv, calendar
cur.execute("CREATE TABLE prices (ticker TEXT, date TEXT, close REAL)")
cur.execute("CREATE INDEX idx_prices_ticker_date ON prices(ticker, date)")
cur.execute("CREATE TABLE position_outcomes (ticker TEXT, entry_date TEXT, entry_price REAL, latest_date TEXT, latest_close REAL, return_since_entry REAL, weight REAL, contribution REAL)")
cur.execute("CREATE TABLE test_outcomes (ticker TEXT, idx INTEGER, test_type TEXT, a TEXT, b TEXT, op TEXT, threshold REAL, check_date TEXT, status TEXT, is_pass INTEGER, a_return REAL, b_return REAL, observed REAL, evaluated_date TEXT)")
cur.execute("CREATE TABLE plan_outcome (asof TEXT, entry_date TEXT, latest_date TEXT, portfolio_return REAL, ew_universe_return REAL, ew_n INTEGER, soxx_return REAL, spy_return REAL, qqq_return REAL, ranks13_30_return REAL, n_tests INTEGER, n_resolved INTEGER, n_pending INTEGER)")
# DB-DEPTH step 4 (PORTFOLIO_PLAN §9 #4): decision pages + calibration dashboard.
# decisions = one row per candidate considered (IN / OUT_EXCLUDED / OUT_NOT_SELECTED),
# materialised from plan_candidates + plan_positions + plan_excluded so the DB
# alone answers why-in/why-out per ticker. calibration_metrics = descriptive
# build-time aggregates (tests, conviction buckets, claims tiers, coverage);
# rows carry n and a note; pending tests are never scored as passes/fails.
cur.execute("CREATE TABLE decisions (ticker TEXT, rank INTEGER, decision TEXT, composite0 REAL, composite REAL, conviction REAL, cluster INTEGER, weight REAL, scores_json TEXT, thesis TEXT, catalyst TEXT, risk TEXT, reason TEXT, return_since_entry REAL, latest_date TEXT)")
cur.execute("CREATE TABLE calibration_metrics (metric TEXT, value TEXT, n INTEGER, note TEXT)")
# C-20261208-15 (PORTFOLIO_PLAN §7 item 2): tests parsed from claims'
# "Falsifiable:" lines. Parsed at claim-insert time from the FULL bullet
# (claims.text is truncated at 600 chars, which loses many falsifiable
# tails). status: pending/pass/fail/unresolvable. Only unambiguous
# close-to-close band tests are price-graded (see grading block below);
# non-price lines stay pending (hand-check with a source only, never
# guessed). lane is NULL: lanes do not sign note sections, so by-lane
# reporting is an explicit "unknown" bucket, not an inference.
cur.execute("CREATE TABLE tests (test_id INTEGER PRIMARY KEY AUTOINCREMENT, claim_id INTEGER, ticker TEXT, tier TEXT, lane TEXT, text TEXT, check_date TEXT, kind TEXT, status TEXT, observed TEXT, evaluated_date TEXT)")
cur.execute("CREATE INDEX idx_tests_claim ON tests(claim_id)")
cur.execute("CREATE INDEX idx_tests_ticker ON tests(ticker)")
ohlcv_dir = os.path.join(BASE, "raw_data", "ohlcv")
closes = {}
if os.path.isdir(ohlcv_dir):
    for _fn in os.listdir(ohlcv_dir):
        if not _fn.endswith(".csv"):
            continue
        _tkf = _fn[:-4]
        _series = []
        try:
            with open(os.path.join(ohlcv_dir, _fn), encoding="utf-8", errors="replace", newline="") as _fh:
                for _row in csv.DictReader(_fh):
                    try:
                        _series.append((_row["Date"], float(_row["Close"])))
                    except Exception:
                        continue
        except Exception:
            pass
        if _series:
            _series.sort()
            closes[_tkf] = _series
def _close_on_or_before(_tk, _date):
    _s = closes.get(_tk)
    if not _s or not _date:
        return None, None
    _out = (None, None)
    for _d, _c in _s:
        if _d <= _date:
            _out = (_d, _c)
        else:
            break
    return _out
def _ret_to(_tk, _start_price, _end_date):
    _d, _c = _close_on_or_before(_tk, _end_date)
    if _c is None or not _start_price:
        return None, _d, _c
    return _c / _start_price - 1.0, _d, _c
def _start_close(_tk, _date):
    _d, _c = _close_on_or_before(_tk, _date)
    return (_c if _d == _date else None), _d
def _add_months(_dstr, _months):
    _y, _m, _d = int(_dstr[:4]), int(_dstr[5:7]), int(_dstr[8:10])
    _m2 = _m + _months
    _y += (_m2 - 1) // 12
    _m = (_m2 - 1) % 12 + 1
    _d = min(_d, calendar.monthrange(_y, _m)[1])
    return f"{_y:04d}-{_m:02d}-{_d:02d}"
def _apply_op(_obs, _op, _thr):
    if _obs is None or _thr is None:
        return None
    if _op == ">":
        return int(_obs > _thr)
    if _op == ">=":
        return int(_obs >= _thr)
    if _op == "<":
        return int(_obs < _thr)
    if _op == "<=":
        return int(_obs <= _thr)
    return None
_entry_anchor = str(plan.get("asof") or "")
_latest_global = max((_s[-1][0] for _s in closes.values()), default="")
_price_tickers = set(tickers)
for _p in positions:
    if isinstance(_p, dict):
        if _p.get("ticker"):
            _price_tickers.add(_p["ticker"])
        for _h in (_p.get("hypotheses") or []):
            _t = (_h.get("test") or {}) if isinstance(_h, dict) else {}
            if _t.get("a"):
                _price_tickers.add(_t["a"])
            if _t.get("b"):
                _price_tickers.add(_t["b"])
for _c in (plan.get("candidates_considered") or []):
    if isinstance(_c, dict) and _c.get("ticker"):
        _price_tickers.add(_c["ticker"])
_price_tickers |= {k for k in (plan.get("benchmarks") or {}) if k in closes}
_prices_inserted = 0
for _tkp in sorted(_price_tickers):
    for _d, _c in closes.get(_tkp, []):
        cur.execute("INSERT INTO prices VALUES (?,?,?)", (_tkp, _d, _c))
        _prices_inserted += 1
_pos_out = []
_wsum = 0.0
_csum = 0.0
for _p in positions:
    if not isinstance(_p, dict):
        continue
    _tk = _p.get("ticker")
    _ed = str(_p.get("entry_date") or _entry_anchor)
    _ep = _p.get("entry_price")
    if _ep is None:
        _ep = _close_on_or_before(_tk, _ed)[1]
    _r, _ld, _lc = _ret_to(_tk, _ep, _latest_global)
    _w = _p.get("actual_weight")
    if _w is None:
        _w = _p.get("weight")
    _contrib = (_w * _r) if (_r is not None and _w is not None) else None
    if _r is not None and _w is not None:
        _wsum += _w
        _csum += _contrib
    _pos_out.append({"ticker": _tk, "entry_date": _ed, "entry_price": _ep, "latest_date": _ld or "", "latest_close": _lc, "return": _r, "weight": _w, "contribution": _contrib})
    cur.execute("INSERT INTO position_outcomes VALUES (?,?,?,?,?,?,?,?)", (_tk, _ed, _ep, _ld, _lc, _r, _w, _contrib))
_portfolio_return = (_csum / _wsum) if _wsum else None
def _ew_return(_tk_list, _anchor):
    _rs = []
    for _tk in _tk_list:
        _sp, _sd = _start_close(_tk, _anchor)
        if _sp is None:
            continue
        _r, _ld, _lc = _ret_to(_tk, _sp, _latest_global)
        if _r is not None:
            _rs.append(_r)
    return ((sum(_rs) / len(_rs)) if _rs else None, len(_rs))
_ew_ret, _ew_n = _ew_return(tickers, _entry_anchor)
def _bench_ret(_tk):
    _sp, _sd = _start_close(_tk, _entry_anchor)
    if _sp is None:
        return None
    _r, _ld, _lc = _ret_to(_tk, _sp, _latest_global)
    return _r
_soxx_ret = _bench_ret("SOXX")
_spy_ret = _bench_ret("SPY")
_qqq_ret = _bench_ret("QQQ")
_cand_tickers = [c.get("ticker") for c in (plan.get("candidates_considered") or []) if isinstance(c, dict) and c.get("ticker")]
_ranks_ret, _ranks_n = _ew_return(_cand_tickers[12:30], _entry_anchor)
_test_out = []
for _p in positions:
    if not isinstance(_p, dict):
        continue
    _tk = _p.get("ticker")
    _ed = str(_p.get("entry_date") or _entry_anchor)
    _ep = _p.get("entry_price")
    if _ep is None:
        _ep = _close_on_or_before(_tk, _ed)[1]
    for _hi, _h in enumerate(_p.get("hypotheses") or []):
        if not isinstance(_h, dict):
            continue
        _t = _h.get("test") or {}
        _type = _t.get("type", "")
        _a = _t.get("a", _tk)
        _b = _t.get("b")
        _op = _t.get("op", ">")
        _thr = _t.get("value")
        _txtlow = ((_h.get("text", "") + " " + _h.get("check", "")).lower())
        _check = _add_months(_ed, 1) if ("month" in _txtlow and _ed) else ""
        _a_start = _ep if _a == _tk else _start_close(_a, _ed)[0]
        _b_start = _start_close(_b, _ed)[0] if _b else None
        _a_ret0, _a_ld0, _tmpa = _ret_to(_a, _a_start, _latest_global)
        _b_ret0, _b_ld0, _tmpb = _ret_to(_b, _b_start, _latest_global) if _b else (None, None, None)
        _eval_end = _latest_global
        if _a_ld0 and _b_ld0:
            _eval_end = min(_a_ld0, _b_ld0)
        elif _a_ld0:
            _eval_end = _a_ld0
        elif _b_ld0:
            _eval_end = _b_ld0
        _a_ret, _a_ld, _a_lc = _ret_to(_a, _a_start, _eval_end)
        _b_ret, _b_ld, _b_lc = _ret_to(_b, _b_start, _eval_end) if _b else (None, None, None)
        if _type == "relative_return":
            _obs = (_a_ret - _b_ret) if (_a_ret is not None and _b_ret is not None) else None
            _cmp_thr = 0.0
        else:
            _obs = _a_ret
            _cmp_thr = _thr
        _resolved_now = bool(_check and _eval_end >= _check and _obs is not None)
        _expired = bool(_check and _latest_global >= _check and not _resolved_now)
        if _resolved_now:
            _status = "RESOLVED"
            _pass = _apply_op(_obs, _op, _cmp_thr)
        elif _expired:
            _status = "EXPIRED_UNRESOLVED"
            _pass = 0
        elif _obs is None:
            _status = "NO_DATA"
            _pass = None
        else:
            _status = "PENDING"
            _pass = None
        cur.execute("INSERT INTO test_outcomes VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (_tk, _hi, _type, _a, _b, _op, _thr, _check, _status, _pass, _a_ret, _b_ret, _obs, _eval_end if _obs is not None else ""))
        _test_out.append({"ticker": _tk, "idx": _hi, "type": _type, "a": _a, "b": _b, "op": _op, "threshold": _thr, "check_date": _check, "status": _status, "is_pass": _pass, "a_return": _a_ret, "b_return": _b_ret, "observed": _obs, "evaluated_date": _eval_end})
_n_res = sum(1 for _x in _test_out if _x["status"] == "RESOLVED")
_n_pen = sum(1 for _x in _test_out if _x["status"] == "PENDING")
_n_exp = sum(1 for _x in _test_out if _x["status"] == "EXPIRED_UNRESOLVED")
_n_nodata = sum(1 for _x in _test_out if _x["status"] == "NO_DATA")
cur.execute("INSERT INTO plan_outcome VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", (_entry_anchor, _entry_anchor, _latest_global, _portfolio_return, _ew_ret, _ew_n, _soxx_ret, _spy_ret, _qqq_ret, _ranks_ret, len(_test_out), _n_res, _n_pen))
cur.execute("INSERT INTO batches VALUES (?,?,?)", ("ohlcv prices + outcomes", _prices_inserted, now))
for t in tickers:
    r = info[t]
    cur.execute("INSERT INTO tickers VALUES (?,?,?,?,?,?)", (t, r["company"], r["bucket"], r["degree"], int(r["note"]), r["last"]))
for e in edges:
    if isinstance(e, dict):
        cur.execute("INSERT INTO edges VALUES (?,?,?,?)", (e.get("from"), e.get("to"), str(e.get("type", "")), str(e.get("strength", ""))))
for p in positions:
    if isinstance(p, dict):
        cur.execute("INSERT INTO plan_positions VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (str(plan.get("month", "")), p.get("ticker"), p.get("weight"), p.get("dollars"), p.get("shares"), p.get("composite"), json.dumps(p.get("scores", {})), json.dumps(p), p.get("actual_weight"), p.get("entry_price"), p.get("entry_date"), p.get("conviction"), p.get("cluster"), p.get("thesis"), p.get("catalyst"), p.get("risk"), int(bool(p.get("in_llm_call"))), int(bool(p.get("reviewed_by_llm")))))
        for hi, h in enumerate(p.get("hypotheses", []) or []):
            if isinstance(h, dict):
                cur.execute("INSERT INTO plan_hypotheses VALUES (?,?,?,?,?)", (p.get("ticker"), hi, h.get("text", ""), h.get("check", ""), json.dumps(h.get("test", {}))))
cur.execute("INSERT INTO plan_meta VALUES (?,?,?,?,?,?,?,?,?)", (str(plan.get("month", "")), str(plan.get("asof", "")), str(plan.get("created_at", "")), plan.get("capital"), int(bool(plan.get("simulated"))), plan.get("cash"), plan.get("invested"), json.dumps(plan.get("model_config_snapshot", {})), json.dumps(plan.get("llm_review", {}))))
for rank, c in enumerate(plan.get("candidates_considered", []) or []):
    if isinstance(c, dict):
        cur.execute("INSERT INTO plan_candidates VALUES (?,?,?,?,?,?,?,?,?,?,?)", (c.get("ticker"), rank, c.get("composite0"), c.get("composite"), c.get("conviction"), c.get("cluster"), int(bool(c.get("in_llm_call"))), int(bool(c.get("excluded"))), int(bool(c.get("selected"))), json.dumps(c.get("scores", {})), json.dumps(c)))
for x in plan.get("excluded_by_conviction", []) or []:
    if isinstance(x, dict):
        cur.execute("INSERT INTO plan_excluded VALUES (?,?,?)", (x.get("ticker"), x.get("conviction"), x.get("reason", "")))
for t in tickers:
    path = os.path.join(notes_dir, f"{t}.md")
    if os.path.exists(path):
        txt = open(path, encoding="utf-8", errors="replace").read()
        for d in sec_re.findall(txt):
            cur.execute("INSERT INTO sections VALUES (?,?,?)", (t, d, 1 if "(validation)" in txt else 0))
tier_re = re.compile(r"\[(CONFIRMED|REPORTED|UNCONFIRMED|RUMOR|UNRESOLVED)")
url_re = re.compile(r"https?://[^\s)]+")
def _published_at(s, section_date=None):
    # C-20261208-9: publication date from the bullet's Source: part
    # ("Source: <publisher>, YYYY-MM-DD"); NULL when absent/invalid.
    # Guard: a date after the section (collection) date cannot be a
    # publication date (it is an event/contested date in the Source text).
    idx = s.find("Source:")
    if idx < 0:
        return None
    m = re.search(r"\b(\d{4})-(\d{2})-(\d{2})\b", s[idx:])
    if not m:
        return None
    try:
        datetime.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None
    if section_date and m.group(0) > section_date:
        return None
    return m.group(0)
claims_inserted = claims_skipped = claims_superseding = 0
_test_candidates = []
claims_tier = collections.Counter()
def _toks(x):
    return set(re.findall(r"[a-z0-9]+", x.lower()))
def _subj(x):
    return tuple(re.findall(r"[a-z0-9]+", x.lower())[:6])
hist_by_ticker_url = {}
for t in tickers:
    path = os.path.join(notes_dir, f"{t}.md")
    if not os.path.exists(path):
        continue
    txt = open(path, encoding="utf-8", errors="replace").read()
    parts = sec_re.split(txt)
    sections = sorted([(parts[i], parts[i + 1]) for i in range(1, len(parts) - 1, 2)])
    for date, body in sections:
        for line in body.splitlines():
            s = line.strip()
            if not s.startswith("-"):
                continue
            m = tier_re.search(s)
            tier = m.group(1) if m else "UNTAGGED"
            has_src = 1 if "Source:" in s else 0
            um = url_re.search(s)
            url = um.group(0) if um else ""
            norm_text = re.sub(r"\s+", " ", s[:160].lower())
            dkey = hashlib.sha1(f"{t}|{url}|{norm_text}".encode("utf-8")).hexdigest()
            sup = None
            if url:
                tk = _toks(s); subj = _subj(s)
                for pid, ptoks, psubj in reversed(hist_by_ticker_url.get((t, url), [])):
                    if psubj != subj:
                        continue
                    union = tk | ptoks
                    if union and len(tk & ptoks) / len(union) >= 0.8:
                        sup = pid
                        break
            cur.execute("INSERT OR IGNORE INTO claims (ticker, section_date, published_at, tier, text, has_source, source_url, dedupe_key, supersedes_claim_id, imported_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                        (t, date, _published_at(s, date), tier, s[:600], has_src, url, dkey, sup, now))
            if cur.rowcount:
                claims_inserted += 1
                claims_tier[tier] += 1
                if "Falsifiable" in s:
                    _test_candidates.append((cur.lastrowid, t, tier, s, date))
                if sup: claims_superseding += 1
                if url:
                    h = hist_by_ticker_url.setdefault((t, url), [])
                    h.append((cur.lastrowid, _toks(s), _subj(s)))
                    del h[:-20]
            else:
                claims_skipped += 1
# C-20261208-15: parse + grade falsifiable-line tests (nightly = every
# build_viewer rebuild recomputes grading from closes, latest to
# _latest_global). check_date: first ISO date in the segment that is
# >= section_date (earlier ISO dates are past references), else a
# month-day ("Dec 18" / "December 18") at the section year, rolled +1y
# if before the section. Bare months/"next earnings"/"mid-2027" = NULL.
# Price grading is deliberately narrow: only "close-to-close" segments
# with a parseable % band (±X-Y% or X%-Y% band) grade pass/fail from
# daily closes on the check_date; once a price check_date is reached
# without a band/close the row is unresolvable. Everything else stays
# pending. Brier is None: claims state no probability and tier is a
# certainty tag, not p(event) -- inventing p from tier would fabricate it.
_MON = {"jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6, "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12}
def _fals_seg(_s):
    _m = re.search(r"Falsifiable(?:\s+line)?\s*[:\-]?\s*", _s, re.I)
    if not _m:
        return ""
    _seg = _s[_m.end():]
    _cut = re.search(r"\s+Sources?:\s", _seg)
    if _cut:
        _seg = _seg[:_cut.start()]
    return re.sub(r"\s+", " ", _seg).strip()
def _fals_check(_seg, _sec):
    for _mm in re.finditer(r"\b(\d{4})-(\d{2})-(\d{2})\b", _seg):
        try:
            datetime.date(int(_mm.group(1)), int(_mm.group(2)), int(_mm.group(3)))
        except ValueError:
            continue
        if not _sec or _mm.group(0) >= _sec:
            return _mm.group(0)
    _mm = re.search(r"\b(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?\s+(\d{1,2})(?:st|nd|rd|th)?\b", _seg, re.I)
    if _mm and _sec:
        _mon = _MON.get(_mm.group(1)[:3].lower())
        _day = int(_mm.group(2))
        _yr = int(_sec[:4])
        try:
            _d = datetime.date(_yr, _mon, _day)
        except (ValueError, TypeError):
            return None
        if _d.isoformat() < _sec:
            try:
                _d = datetime.date(_yr + 1, _mon, _day)
            except ValueError:
                return None
        return _d.isoformat()
    return None
def _price_band(_seg):
    _m = re.search(r"±\s*(\d+(?:\.\d+)?)\s*[-–—]\s*(\d+(?:\.\d+)?)\s*%", _seg)
    if _m:
        return float(_m.group(1)), float(_m.group(2))
    _m = re.search(r"(\d+(?:\.\d+)?)\s*%\s*[-–—]\s*(\d+(?:\.\d+)?)\s*%\s*band", _seg, re.I)
    if _m:
        return float(_m.group(1)), float(_m.group(2))
    return None
def _ct_new():
    return {"total": 0, "price": 0, "pending": 0, "pass": 0, "fail": 0, "unresolvable": 0, "with_check_date": 0, "graded": 0, "hit_rate": None, "brier": None}
_claim_tests = {"total": 0, "price": 0, "pending": 0, "pass": 0, "fail": 0, "unresolvable": 0, "with_check_date": 0, "latest_price_date": _latest_global, "by_tier": {}, "by_lane": {"unknown": _ct_new()}, "brier_note": "not computable: claims state no probability; tier is a certainty tag, not p(event)"}
for _cid, _ctk, _ctier, _cs, _csec in _test_candidates:
    _seg = _fals_seg(_cs)
    _chk = _fals_check(_seg, _csec) if _seg else None
    _kind = "price" if re.search(r"close-to-close", _seg, re.I) else "non_price"
    _status = "pending"; _obs = ""; _eval = ""
    if _kind == "price" and _chk:
        _series = closes.get(_ctk) or []
        _latest_tk = _series[-1][0] if _series else ""
        if _latest_tk and _latest_tk >= _chk:
            _eval = _latest_tk
            _band = _price_band(_seg)
            _idxmap = {_d: _i for _i, (_d, _c) in enumerate(_series)}
            _idx = _idxmap.get(_chk)
            if _band and _idx is not None and _idx > 0 and _series[_idx - 1][1]:
                _mv = _series[_idx][1] / _series[_idx - 1][1] - 1.0
                _pct = abs(_mv) * 100.0
                _status = "pass" if _band[0] <= _pct <= _band[1] else "fail"
                _obs = f"close-to-close {_chk} {_mv * 100:.2f}% vs band {_band[0]:g}-{_band[1]:g}% (prices to {_latest_tk})"
            else:
                _status = "unresolvable"
                _obs = "price check_date reached but no parseable band and/or no close on check_date in prices"
    elif len(_seg) < 10:
        _status = "unresolvable"; _obs = "falsifiable segment empty/too short after parse"
    cur.execute("INSERT INTO tests VALUES (?,?,?,?,?,?,?,?,?,?,?)", (None, _cid, _ctk, _ctier, None, (_seg or _cs)[:600], _chk or "", _kind, _status, _obs, _eval))
    _claim_tests["total"] += 1
    if _kind == "price": _claim_tests["price"] += 1
    if _chk: _claim_tests["with_check_date"] += 1
    _claim_tests[_status if _status in ("pending", "pass", "fail") else "unresolvable"] += 1
    _bt = _claim_tests["by_tier"].setdefault(_ctier, _ct_new())
    _bl = _claim_tests["by_lane"]["unknown"]
    for _agg in (_bt, _bl):
        _agg["total"] += 1
        if _kind == "price": _agg["price"] += 1
        if _chk: _agg["with_check_date"] += 1
        _agg[_status if _status in ("pending", "pass", "fail") else "unresolvable"] += 1
for _agg in list(_claim_tests["by_tier"].values()) + list(_claim_tests["by_lane"].values()):
    _agg["graded"] = _agg["pass"] + _agg["fail"]
    _agg["hit_rate"] = (_agg["pass"] / _agg["graded"]) if _agg["graded"] else None
# DB-DEPTH step 4: decisions + calibration (computed here, after claims, so
# every input table/list above is populated; inserted before commit).
_decisions = []
_excl_reason = {x.get("ticker"): (x.get("reason") or "") for x in (plan.get("excluded_by_conviction") or []) if isinstance(x, dict)}
_pos_ret = {x.get("ticker"): x for x in _pos_out}
for _rank, _c in enumerate(plan.get("candidates_considered") or [], 1):
    if not isinstance(_c, dict):
        continue
    _tk = _c.get("ticker")
    _p = pos_by_ticker.get(_tk) or {}
    if _c.get("selected"):
        _dec = "IN"; _reason = ""
    elif _c.get("excluded"):
        _dec = "OUT_EXCLUDED"; _reason = _excl_reason.get(_tk, "")
    else:
        _dec = "OUT_NOT_SELECTED"; _reason = "not in positions and not in excluded_by_conviction"
    _scores = _p.get("scores") if _p.get("scores") else (_c.get("scores") or {})
    _ro = _pos_ret.get(_tk) or {}
    _w = _p.get("actual_weight")
    if _w is None:
        _w = _p.get("weight")
    _drow = {"ticker": _tk, "rank": _rank, "decision": _dec, "composite0": _c.get("composite0"), "composite": (_p.get("composite") if _p.get("composite") is not None else _c.get("composite")), "conviction": _c.get("conviction"), "cluster": _c.get("cluster"), "weight": _w, "scores": _scores, "thesis": _p.get("thesis") or "", "catalyst": _p.get("catalyst") or "", "risk": _p.get("risk") or "", "reason": _reason, "return": _ro.get("return"), "latest_date": _ro.get("latest_date") or ""}
    _decisions.append(_drow)
    cur.execute("INSERT INTO decisions VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (_tk, _rank, _dec, _c.get("composite0"), _drow["composite"], _c.get("conviction"), _c.get("cluster"), _w, json.dumps(_scores), _drow["thesis"], _drow["catalyst"], _drow["risk"], _reason, _ro.get("return"), _ro.get("latest_date") or ""))
_resolved_scored = [x for x in _test_out if x["status"] == "RESOLVED" and x["is_pass"] is not None]
_tests_pass = sum(1 for x in _resolved_scored if x["is_pass"] == 1)
_tests_fail = sum(1 for x in _resolved_scored if x["is_pass"] == 0)
_pass_rate = (_tests_pass / len(_resolved_scored)) if _resolved_scored else None
_pending = [x for x in _test_out if x["status"] == "PENDING"]
_interim_vals = [_apply_op(x["observed"], x["op"], 0.0 if x["type"] == "relative_return" else x["threshold"]) for x in _pending]
_interim_pass = sum(1 for v in _interim_vals if v == 1)
_interim_rate = (_interim_pass / len(_pending)) if _pending else None
_conv_buckets = []
for _label, _lo, _hi in ((">=0.40", 0.40, None), ("0.20-0.39", 0.20, 0.40), ("<0.20", None, 0.20)):
    _rs = []
    for _p in positions:
        if not isinstance(_p, dict):
            continue
        _cv = _p.get("conviction")
        _r = (_pos_ret.get(_p.get("ticker")) or {}).get("return")
        if _cv is None or _r is None:
            continue
        if (_lo is None or _cv >= _lo) and (_hi is None or _cv < _hi):
            _rs.append(_r)
    _conv_buckets.append({"bucket": _label, "n": len(_rs), "mean_return": (sum(_rs) / len(_rs)) if _rs else None})
_claims_src, _claims_tot = cur.execute("SELECT COALESCE(SUM(has_source),0), COUNT(*) FROM claims").fetchone()
_calibration = {
    "asof": _entry_anchor, "latest_date": _latest_global,
    "tests": {"total": len(_test_out), "resolved": _n_res, "pass": _tests_pass, "fail": _tests_fail, "pending": _n_pen, "expired_unresolved": _n_exp, "no_data": _n_nodata, "pass_rate_resolved": _pass_rate, "interim_pass": _interim_pass, "interim_n": len(_pending), "interim_rate": _interim_rate},
    "returns": {"portfolio": _portfolio_return, "ew_universe": _ew_ret, "ew_n": _ew_n, "soxx": _soxx_ret, "spy": _spy_ret, "qqq": _qqq_ret, "ranks13_30": _ranks_ret, "ranks_n": _ranks_n},
    "conviction_buckets": _conv_buckets,
    "claims": {"total": _claims_tot, "by_tier": dict(claims_tier), "sourced": _claims_src, "sourced_pct": (round(100.0 * _claims_src / _claims_tot, 1) if _claims_tot else None), "superseding": claims_superseding},
    "coverage": {"dived": sum(1 for t in tickers if info[t]["sections"] > 0), "total": len(tickers), "pct": round(100.0 * sum(1 for t in tickers if info[t]["sections"] > 0) / max(1, len(tickers)), 1)},
    "decisions": {"in": sum(1 for d in _decisions if d["decision"] == "IN"), "out_excluded": sum(1 for d in _decisions if d["decision"] == "OUT_EXCLUDED"), "out_not_selected": sum(1 for d in _decisions if d["decision"] == "OUT_NOT_SELECTED"), "total": len(_decisions)},
    "claim_tests": _claim_tests,
}
_cal_rows = [
    ("tests_total", str(len(_test_out)), len(_test_out), "hypothesis tests from plan_positions"),
    ("tests_resolved_pass", str(_tests_pass), len(_resolved_scored), "RESOLVED with is_pass=1"),
    ("tests_resolved_fail", str(_tests_fail), len(_resolved_scored), "RESOLVED with is_pass=0"),
    ("tests_pass_rate_resolved", str(_pass_rate), len(_resolved_scored), "RESOLVED scored tests only; pending/excluded not scored"),
    ("tests_pending_interim_pass_rate", str(_interim_rate), len(_pending), "interim direction only, NOT scored"),
    ("portfolio_return", str(_portfolio_return), len(_pos_out), "weighted ex-cash since entry to latest close " + _latest_global),
    ("ew_universe_return", str(_ew_ret), _ew_n, "equal-weight universe since plan asof " + _entry_anchor),
    ("ranks13_30_return", str(_ranks_ret), _ranks_n, "equal-weight candidates ranks 13-30 since plan asof"),
    ("soxx_return", str(_soxx_ret), 1, "benchmark since plan asof"),
    ("spy_return", str(_spy_ret), 1, "benchmark since plan asof"),
    ("claims_total", str(_claims_tot), _claims_tot, "deduped claims from notes"),
    ("claims_sourced_pct", str(_calibration["claims"]["sourced_pct"]), _claims_tot, "share of claims with Source:"),
    ("coverage_dived_pct", str(_calibration["coverage"]["pct"]), len(tickers), "tickers with a dated New data collected section"),
    ("decisions_in", str(_calibration["decisions"]["in"]), len(_decisions), "candidates selected into positions"),
    ("decisions_out_excluded", str(_calibration["decisions"]["out_excluded"]), len(_decisions), "candidates excluded_by_conviction"),
    ("decisions_out_not_selected", str(_calibration["decisions"]["out_not_selected"]), len(_decisions), "not in positions and not in excluded_by_conviction"),
]
for _tn in ("CONFIRMED", "REPORTED"):
    _ta = _claim_tests["by_tier"].get(_tn) or _ct_new()
    _cal_rows.append(("claim_tests_" + _tn + "_total", str(_ta["total"]), _ta["total"], "Falsifiable-line tests (DB tests) by tier"))
    _cal_rows.append(("claim_tests_" + _tn + "_graded", str(_ta["graded"]), _ta["graded"], "price-graded pass+fail only; pending/unresolvable not scored"))
    _cal_rows.append(("claim_tests_" + _tn + "_hit_rate", str(_ta["hit_rate"]), _ta["graded"], "pass/(pass+fail); None when nothing graded yet"))
    _cal_rows.append(("claim_tests_" + _tn + "_brier", str(_ta["brier"]), _ta["graded"], "not computable: claims state no probability; tier is a certainty tag, not p(event)"))
_cal_rows.append(("claim_tests_total", str(_claim_tests["total"]), _claim_tests["total"], "tests parsed from Falsifiable lines in full claim bullets"))
_cal_rows.append(("claim_tests_price", str(_claim_tests["price"]), _claim_tests["price"], "close-to-close price tests; only banded ones grade from prices"))
_cal_rows.append(("claim_tests_pending", str(_claim_tests["pending"]), _claim_tests["pending"], "not yet checkable (check_date future/unstated, or non-price)"))
_cal_rows.append(("claim_tests_unresolvable", str(_claim_tests["unresolvable"]), _claim_tests["unresolvable"], "price check_date reached with no band/close, or empty segment"))
_cal_rows.append(("claim_tests_lane_unknown_graded", str(_claim_tests["by_lane"]["unknown"]["graded"]), _claim_tests["by_lane"]["unknown"]["graded"], "lanes do not sign sections; by-lane = unknown bucket"))
for _b in _conv_buckets:
    _cal_rows.append(("conviction_bucket_" + _b["bucket"] + "_mean_return", str(_b["mean_return"]), _b["n"], "descriptive only; n small, not a calibration claim"))
for _m, _v, _n, _note in _cal_rows:
    cur.execute("INSERT INTO calibration_metrics VALUES (?,?,?,?)", (_m, _v, _n, _note))
cur.execute("INSERT INTO batches VALUES (?,?,?)", ("universe+graph+plan+notes snapshot", len(tickers), now))
con.commit()
counts = {tname: cur.execute(f"SELECT COUNT(*) FROM {tname}").fetchone()[0] for tname in ("tickers", "edges", "plan_positions", "plan_meta", "plan_candidates", "plan_excluded", "plan_hypotheses", "sections", "claims", "prices", "position_outcomes", "test_outcomes", "plan_outcome", "decisions", "calibration_metrics", "tests")}
print("decisions:", counts.get("decisions"), "| calibration_metrics:", counts.get("calibration_metrics"))
print("claims superseding:", claims_superseding, "| duplicates skipped:", claims_skipped, "| by tier:", dict(claims_tier))
print("outcomes: latest", _latest_global, "| portfolio", _portfolio_return, "| SOXX", _soxx_ret, "| SPY", _spy_ret, "| EW universe", _ew_ret, f"(n={_ew_n})", "| ranks13-30", _ranks_ret, f"(n={_ranks_n})", "| tests resolved/pending/expired/nodata:", _n_res, _n_pen, _n_exp, _n_nodata, "| prices rows:", _prices_inserted)
con.close()
print("db:", db_path, counts)

# DB-DEPTH step 12 (§9 item 4): this rebuild recreates stocky.db, so restore
# the imp_* layer BEFORE rendering. import_current.py is idempotent and its
# failure is non-fatal: the viewer then builds without the step-12 surfaces.
try:
    import subprocess as _sp, sys as _sy
    _imp = os.path.join(os.path.dirname(os.path.abspath(__file__)), "import_current.py")
    _r = _sp.run([_sy.executable, _imp, "--db", db_path], capture_output=True, text=True, timeout=900)
    _l = [x for x in (_r.stdout or "").splitlines() if x.strip()]
    print("importer (pre-render):", _r.returncode, (_l[-1] if _l else "")[:200])
    if _r.returncode != 0:
        print("importer stderr:", (_r.stderr or "")[-800:])
except Exception as _e:
    print("importer pre-render FAILED (non-fatal):", _e)

# 2026-12-24 (Claude, Stocky S-20261224-2): a partial import must not be silent. imp_manifest.json remembers every imp_
# object ever built; if one is missing, re-run the importer once, then exit 3 after the page is written.
# (If a surface is removed on purpose, delete imp_manifest.json.)
_IMP_MISSING = []
try:
    import sqlite3 as _sq
    _mf = os.path.join(os.path.dirname(os.path.abspath(__file__)), "imp_manifest.json")
    def _imp_names():
        c = _sq.connect(db_path)
        try:
            return {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE name LIKE 'imp\\_%' ESCAPE '\\' AND type IN ('table','view')")}
        finally:
            c.close()
    _want = set(json.load(open(_mf, encoding="utf-8"))) if os.path.exists(_mf) else set()
    if _want - _imp_names():
        _sp.run([_sy.executable, _imp, "--db", db_path], capture_output=True, text=True, timeout=900)
    _have = _imp_names()
    _IMP_MISSING = sorted(_want - _have)
    json.dump(sorted(_want | _have), open(_mf, "w", encoding="utf-8"), indent=0)
    if _IMP_MISSING:
        print("!!! IMPORT INCOMPLETE, missing:", ", ".join(_IMP_MISSING))
except Exception as _e:
    print("!!! import check failed:", _e)

dived = sum(1 for t in tickers if info[t]["sections"] > 0)
DATA = {
    "generated": now,
    "uni_count": len(tickers), "core": core,
    "plan_meta": {k: plan.get(k) for k in ("month", "asof", "created_at", "capital", "simulated", "cash", "invested", "candidates_considered")},
    "positions": positions,
    "candidates": plan.get("candidates_considered", []),
    "excluded": plan.get("excluded_by_conviction", []),
    "data_gaps": plan.get("data_gaps", []),
    "model_config": plan.get("model_config_snapshot", {}),
    "tickers": [info[t] for t in tickers],
    "coverage": {"dived": dived, "pct": round(100.0 * dived / max(1, len(tickers)), 1), "tiers": dict(tier_total)},
    "claims": {"total": claims_inserted, "duplicates_skipped": claims_skipped, "superseding": claims_superseding, "by_tier": dict(claims_tier)},
    "outcomes": {"asof": _entry_anchor, "latest_date": _latest_global, "portfolio_return": _portfolio_return, "ew_universe_return": _ew_ret, "ew_n": _ew_n, "soxx_return": _soxx_ret, "spy_return": _spy_ret, "qqq_return": _qqq_ret, "ranks13_30_return": _ranks_ret, "ranks_n": _ranks_n, "n_tests": len(_test_out), "n_resolved": _n_res, "n_pending": _n_pen, "n_expired_unresolved": _n_exp, "n_no_data": _n_nodata, "interim_pass": sum(1 for _x in _test_out if _x["status"] == "PENDING" and _apply_op(_x["observed"], _x["op"], 0.0 if _x["type"] == "relative_return" else _x["threshold"])), "positions": _pos_out, "tests": _test_out},
    "graph": {"edges": len(edges), "types": dict(etypes.most_common(12)), "strengths": dict(estrength), "top_degree": degree.most_common(25)},
    "decisions": _decisions,
    "calibration": _calibration,
}
# --- DB-DEPTH step 12 viewer display (§9 item 4) ---
# The two step-12 surfaces are views over imp_*; they exist only after the
# importer has run (called just above), so embed them here before the payload.
try:
    _c2 = sqlite3.connect(db_path)
    _c2.row_factory = sqlite3.Row
    _dps = [dict(x) for x in _c2.execute("SELECT * FROM imp_position_decision_page").fetchall()]
    _cd = [dict(x) for x in _c2.execute("SELECT * FROM imp_calibration_dashboard").fetchall()]
    _c2.close()
    DATA["decision_pages"] = _dps
    DATA["calibration_dashboard"] = _cd
    print("decision_pages:", len(_dps), "| calibration_dashboard:", len(_cd))
except Exception as _e:
    print("imp_ views unavailable (non-fatal):", _e)
# --- Viewer v2 extras (visual redesign, display-only; nothing here touches the DB) ---
# edge_list: compact [from, to, type, strength, role] for the interactive network.
# node_meta: per-ticker industry / market cap / rating / returns from graph.json nodes.
# spark: recent daily closes on a shared date axis for sparklines and the basket chart.
_edge_list = []
for _e in edges:
    if isinstance(_e, dict) and _e.get("from") and _e.get("to"):
        _role = str(_e.get("role") or _e.get("what") or "")
        _edge_list.append([_e.get("from"), _e.get("to"), str(_e.get("type", "")), str(_e.get("strength", "")), _role[:170]])
_node_meta = {}
_gnodes = graph.get("nodes") or {}
if isinstance(_gnodes, list):
    _gnodes = {(_n.get("ticker") or _n.get("id")): _n for _n in _gnodes if isinstance(_n, dict)}
for _tk, _n in (_gnodes.items() if isinstance(_gnodes, dict) else []):
    if not isinstance(_n, dict):
        continue
    _sg = _n.get("signals") or {}
    _an = _n.get("analyst") or {}
    _node_meta[_tk] = {"ind": _n.get("industry") or "", "sec": _n.get("sector") or "", "mc": _n.get("market_cap"),
                       "rating": _n.get("rating") or "", "up": _an.get("upside_pct"), "r1m": _sg.get("ret_1m"),
                       "r3m": _sg.get("ret_3m"), "r12m": _sg.get("ret_12m"), "rsi": _sg.get("rsi14"), "fpe": _n.get("forward_pe")}
_axis_src = closes.get("SPY") or (max(closes.values(), key=len) if closes else [])
_axis = [_d for _d, _c in _axis_src[-70:]]
_spark_c = {}
_want = set(tickers) | {"SOXX", "SPY", "QQQ"}
for _p in positions:
    if isinstance(_p, dict) and _p.get("ticker"):
        _want.add(_p["ticker"])
for _tk in _want:
    _m = dict(closes.get(_tk) or [])
    if not _m:
        continue
    _row = [(round(_m[_d], 2) if _d in _m else None) for _d in _axis]
    if any(_x is not None for _x in _row):
        _spark_c[_tk] = _row
DATA["edge_list"] = _edge_list
DATA["node_meta"] = _node_meta
DATA["spark"] = {"dates": _axis, "c": _spark_c}

# --- Paper books / trade / forecast display data (C-20261208-6/7; display-only, DB schema unchanged) ---
_pb = plan.get("paper_books") or {}
_pb_books = {}
for _name, _b in ((_pb.get("books") or {}).items() if isinstance(_pb.get("books"), dict) else []):
    if not isinstance(_b, dict):
        continue
    _plist = _b.get("positions") or []
    _pb_books[_name] = {"desc": _b.get("desc") or "", "conservative_pct": _b.get("conservative_pct"),
        "dd_test": _b.get("dd_test") or "", "n": len(_plist),
        "positions": [{"ticker": _q.get("ticker"), "weight": _q.get("weight")} for _q in _plist if isinstance(_q, dict)]}
DATA["paper_books"] = {"asof": _pb.get("asof"), "entry_date": _pb.get("entry_date"), "note": _pb.get("note") or "", "books": _pb_books}
_books_live = {}
try:
    _bf = json.load(open(BASE + "/monthly_recommendations/" + str(plan.get("month", "")) + ".books.json", encoding="utf-8"))
    for _name, _b in ((_bf.get("books") or {}).items() if isinstance(_bf, dict) and isinstance(_bf.get("books"), dict) else []):
        if isinstance(_b, dict):
            _books_live[_name] = {k: _b.get(k) for k in ("return_pct", "max_drawdown_pct", "gross", "n_positions", "n_stopped", "sleeve_dd")}
    _books_meta = {k: _bf.get(k) for k in ("month", "entry_date", "as_of", "finalized", "main_book_pct", "spy_pct", "updated_at")} if isinstance(_bf, dict) else {}
except Exception:
    _books_meta = {}
DATA["books_live"] = {"meta": _books_meta, "books": _books_live}
_ls = plan.get("long_short") or {}
def _ls_rows(_rows):
    _out = []
    for _q in (_rows or []):
        if not isinstance(_q, dict):
            continue
        _t = _q.get("trade") or {}
        _out.append({"ticker": _q.get("ticker"), "weight": _q.get("weight"), "dollars": _q.get("dollars"),
                     "shares": _q.get("shares"), "composite": _q.get("composite"), "why": _q.get("why") or "",
                     "entry_limit": _t.get("entry_limit"), "entry_valid_trading_days": _t.get("entry_valid_trading_days"),
                     "stop_loss": _t.get("stop_loss"), "stop_loss_pct": _t.get("stop_loss_pct"),
                     "stop_order": _t.get("stop_order") or "", "order": _t.get("order") or ""})
    return _out
DATA["long_short"] = {"name": _ls.get("name") or "", "asof": _ls.get("asof"), "capital": _ls.get("capital"),
    "long_gross": _ls.get("long_gross"), "short_gross": _ls.get("short_gross"), "net_exposure": _ls.get("net_exposure"),
    "construction": _ls.get("construction") or "", "evidence": _ls.get("evidence") or "",
    "expected_month_return_pct": _ls.get("expected_month_return_pct"),
    "longs": _ls_rows(_ls.get("longs")), "shorts": _ls_rows(_ls.get("shorts"))}
DATA["trade_rules"] = plan.get("trade_rules") or {}
DATA["forecast_1m_portfolio"] = plan.get("forecast_1m_portfolio") or {}

# --- model_config v5 / target_revision display data (C-20261208-11; display-only, DB schema unchanged) ---
# The frozen snapshot in DATA["model_config"] is what the current plan was built with;
# engine/model_config.json is what the NEXT build will use (read-only here, never written).
try:
    _mc_next = json.load(open(BASE + "/engine/model_config.json", encoding="utf-8"))
except Exception:
    _mc_next = {}
DATA["model_config_next"] = {"version": _mc_next.get("version"), "updated": _mc_next.get("updated") or "",
    "signal_weights": _mc_next.get("signal_weights") or {}}
try:
    _astudy = json.load(open(BASE + "/engine/output/analyst_study.json", encoding="utf-8"))
except Exception:
    _astudy = {}
_ic = _astudy.get("ic") or {}
def _ic_row(_k):
    _r = _ic.get(_k) or {}
    return {"mean": _r.get("mean"), "t_stat": _r.get("t_stat"), "n": _r.get("n")}
DATA["analyst_study"] = {"period": _astudy.get("period") or [], "months": _astudy.get("months"),
    "analyst_upside": _ic_row("analyst_upside"), "target_revision": _ic_row("target_revision")}


# --- Summary tab data (Claude 2026-12-08, display-only, DB schema unchanged) ---
# Live per-position marks from <month>.tracking.json plus plan provenance; the tab text is in the HTML template.
try:
    _trk = json.load(open(BASE + "/monthly_recommendations/" + str(plan.get("month", "")) + ".tracking.json", encoding="utf-8"))
except Exception:
    _trk = {}
_trk_pos = {}
for _q in (_trk.get("positions") or []):
    if isinstance(_q, dict) and _q.get("ticker"):
        _trk_pos[_q["ticker"]] = {"last": _q.get("last"), "pnl_pct": _q.get("pnl_pct"), "pnl": _q.get("pnl")}
_sum_pos = []
for _q in (plan.get("positions") or []):
    if not isinstance(_q, dict):
        continue
    _t = _q.get("trade") or {}; _f = _q.get("forecast_1m") or {}
    _sum_pos.append({"ticker": _q.get("ticker"), "w": _q.get("actual_weight", _q.get("weight")), "shares": _q.get("shares"),
        "entry": _q.get("entry_price"), "limit": _t.get("entry_limit"), "stop": _t.get("stop_loss"), "stop_pct": _t.get("stop_loss_pct"),
        "review": _t.get("review_level"), "exp": _f.get("exp_return_pct"), "p10": _f.get("p10_pct"), "p90": _f.get("p90_pct"),
        "pbeat": _f.get("p_beat_spy"), "catalyst": _q.get("catalyst") or "", "risk": _q.get("risk") or "",
        "live": _trk_pos.get(_q.get("ticker"))})
DATA["summary"] = {"month": plan.get("month"), "created_at": plan.get("created_at"), "asof": plan.get("asof"),
    "model_version": (plan.get("model_config_snapshot") or {}).get("version"),
    "positions": _sum_pos,
    "tracking": {k: _trk.get(k) for k in ("as_of", "value", "pnl", "pnl_pct", "benchmarks_pct", "alpha_spy_pp", "alpha_tech100_pp", "max_drawdown_pct", "capital")},
    "rationale": plan.get("rationale") or ""}


# Latest findings on the current picks/shorts (Claude 2026-12-09): newest sourced CONFIRMED/REPORTED claims, read-only.
try:
    _lf_tk = [q.get("ticker") for q in (plan.get("positions") or []) if isinstance(q, dict)] + [q.get("ticker") for q in ((plan.get("long_short") or {}).get("shorts") or []) if isinstance(q, dict)]
    _lf_tk = [t for t in _lf_tk if t]
    _lf_con = sqlite3.connect(db_path)
    _lf_cut = (datetime.date.today() - datetime.timedelta(days=10)).isoformat()
    _lf = []
    for _tk in _lf_tk:
        _rows = _lf_con.execute("SELECT section_date, published_at, tier, text, source_url FROM claims WHERE ticker=? AND tier IN ('CONFIRMED','REPORTED') "
            "AND has_source=1 AND COALESCE(published_at, section_date) >= ? AND text NOT LIKE '%Validation finding%' AND text NOT LIKE '%Missed by both%' "
            "AND text NOT LIKE '%our data:%' ORDER BY COALESCE(published_at, section_date) DESC, section_date DESC, claim_id DESC LIMIT 12", (_tk, _lf_cut)).fetchall()
        _seen = set(); _keep = []
        for _sd, _pa, _tier, _tx, _url in _rows:
            _t = re.sub(r"^\s*-\s*\[[^\]]*\]\s*", "", _tx or "")
            _t = re.split(r"\s*Source:\s", _t)[0].strip()
            _t = re.split(r"\s*(Materiality|Falsifiable)\s*:", _t)[0].strip()
            _ws = set(w for w in re.findall(r"[a-z0-9]{4,}", _t.lower()))
            if not _t or any(len(_ws & _o) / max(1, min(len(_ws), len(_o))) > 0.45 for _o in _seen):
                continue
            _seen.add(frozenset(_ws)); _keep.append({"d": _pa or _sd, "tier": _tier, "t": _t[:420], "u": _url or ""})
            if len(_keep) >= 2:
                break
        if _keep:
            _lf.append({"ticker": _tk, "items": _keep, "n": len(_rows)})
    _lf_con.close()
except Exception as _e:
    _lf = []
    print("latest_findings failed:", _e)
DATA["summary"]["latest_findings"] = _lf

payload = json.dumps(DATA).replace("</script", "<\\/script")

HTML = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Stocky · Portfolio Viewer</title>
<meta name="color-scheme" content="dark">
<style>
:root{
 --bg:#05070f;--bg2:#0a0f1e;--glass:rgba(14,20,40,.82);--glass2:rgba(24,33,60,.72);--line:rgba(140,170,255,.13);--line2:rgba(140,170,255,.26);
 --fg:#eef2ff;--mut:#8d98b8;--dim:#5b6687;
 --cy:#22d3ee;--vi:#a78bfa;--pk:#f472b6;--am:#fbbf24;--up:#34f5a4;--dn:#ff5c7a;
 --grad:linear-gradient(120deg,#22d3ee 0%,#a78bfa 50%,#f472b6 100%);
 --mono:"JetBrains Mono","Cascadia Code","Consolas","SFMono-Regular",monospace;
 --sans:"Inter","Segoe UI Variable Text","Segoe UI",system-ui,-apple-system,sans-serif;
}
*{box-sizing:border-box}html{scroll-behavior:smooth}
body{margin:0;background:var(--bg);color:var(--fg);font:14.5px/1.55 var(--sans);overflow-x:hidden;font-variant-numeric:tabular-nums}
::selection{background:rgba(167,139,250,.45)}
::-webkit-scrollbar{width:10px;height:10px}::-webkit-scrollbar-thumb{background:#1e2950;border-radius:10px;border:2px solid var(--bg)}::-webkit-scrollbar-track{background:transparent}
a{color:var(--cy)}
.aurora{position:fixed;inset:0;z-index:-2;overflow:hidden;pointer-events:none}
.aurora i{position:absolute;width:70vmax;height:70vmax;border-radius:50%;opacity:.55;will-change:transform;animation:drift 26s ease-in-out infinite alternate}
.aurora i:nth-child(1){background:radial-gradient(circle,rgba(29,78,216,.55),rgba(29,78,216,0) 65%);left:-15vmax;top:-20vmax}
.aurora i:nth-child(2){background:radial-gradient(circle,rgba(124,58,237,.5),rgba(124,58,237,0) 65%);right:-20vmax;top:10vmax;animation-duration:32s;animation-delay:-8s}
.aurora i:nth-child(3){background:radial-gradient(circle,rgba(14,116,144,.5),rgba(14,116,144,0) 65%);left:20vmax;bottom:-30vmax;animation-duration:38s;animation-delay:-14s}
@keyframes drift{0%{transform:translate(0,0) scale(1)}50%{transform:translate(8vmax,6vmax) scale(1.15)}100%{transform:translate(-6vmax,10vmax) scale(.95)}}
.grid-bg{position:fixed;inset:0;z-index:-1;pointer-events:none;background-image:linear-gradient(rgba(120,150,255,.05) 1px,transparent 1px),linear-gradient(90deg,rgba(120,150,255,.05) 1px,transparent 1px);background-size:48px 48px;mask-image:radial-gradient(ellipse at 50% 0%,#000 20%,transparent 75%)}
/* hero */
.hero{position:relative;padding:28px 34px 0;overflow:hidden}
#bgnet{position:absolute;inset:0;width:100%;height:100%;z-index:0;opacity:.75}
.hero>*{position:relative;z-index:1}
.brand{display:flex;align-items:center;gap:18px;flex-wrap:wrap}
.logo{width:54px;height:54px;border-radius:16px;background:var(--grad);display:grid;place-items:center;box-shadow:0 0 40px rgba(167,139,250,.55),inset 0 0 0 1px rgba(255,255,255,.25);}
.logo svg{width:30px;height:30px}
@keyframes spinhue{to{filter:hue-rotate(360deg)}}
h1{margin:0;font:800 40px/1 var(--sans);letter-spacing:-.03em;background:var(--grad);-webkit-background-clip:text;background-clip:text;color:transparent;background-size:200% 100%;animation:sheen 8s linear infinite}
@keyframes sheen{to{background-position:200% 0}}
h1 small{display:block;font:500 12px/1.4 var(--mono);letter-spacing:.32em;text-transform:uppercase;color:var(--mut);-webkit-text-fill-color:var(--mut);margin-top:6px}
.live{margin-left:auto;display:flex;align-items:center;gap:10px;font:12px var(--mono);color:var(--mut);background:var(--glass);border:1px solid var(--line);padding:8px 14px;border-radius:999px}
.pulse{width:9px;height:9px;border-radius:50%;background:var(--up);box-shadow:0 0 0 0 rgba(52,245,164,.7);animation:pulse 1.8s infinite}
@keyframes pulse{70%{box-shadow:0 0 0 12px rgba(52,245,164,0)}100%{box-shadow:0 0 0 0 rgba(52,245,164,0)}}
.planmeta{color:var(--mut);font-size:13px;margin-top:14px;max-width:900px}
.planmeta b{color:var(--fg);font-weight:600}
.herokpis{display:grid;grid-template-columns:minmax(260px,1.4fr) repeat(auto-fit,minmax(150px,1fr));gap:14px;margin:22px 0 22px}
.hk{position:relative;background:var(--glass);border:1px solid var(--line);border-radius:18px;padding:16px 18px;overflow:hidden;transition:transform .25s,border-color .25s}
.hk:hover{transform:translateY(-3px);border-color:var(--line2)}
.hk::before{content:"";position:absolute;inset:0;background:radial-gradient(120px 60px at var(--mx,80%) 0%,rgba(167,139,250,.18),transparent 70%);pointer-events:none}
.hk .v{font:700 28px/1.1 var(--mono);letter-spacing:-.02em}
.hk .l{color:var(--mut);font-size:11.5px;text-transform:uppercase;letter-spacing:.12em;margin-top:6px}
.hk.big .v{font-size:46px}
.hk.big .sub{font:12px var(--mono);color:var(--mut);margin-top:8px}
.hk.big .sub b{font-weight:700}
.tape{position:relative;border-top:1px solid var(--line);border-bottom:1px solid var(--line);background:rgba(5,8,18,.7);overflow:hidden;white-space:nowrap;margin:0 -34px;mask-image:linear-gradient(90deg,transparent,#000 6%,#000 94%,transparent)}
.tape .track{display:inline-flex;gap:38px;padding:10px 0;animation:tape 48s linear infinite;font:13px var(--mono)}
.tape:hover .track{animation-play-state:paused}
.tape .it{display:inline-flex;gap:8px;align-items:center;cursor:pointer}
.tape .it b{color:var(--fg)}
@keyframes tape{to{transform:translateX(-50%)}}
/* nav */
nav{position:sticky;top:0;z-index:20;display:flex;gap:4px;padding:12px 34px;background:rgba(5,7,15,.78);backdrop-filter:blur(16px) saturate(1.4);border-bottom:1px solid var(--line);overflow-x:auto}
nav button{position:relative;z-index:1;background:none;border:0;color:var(--mut);font:600 13.5px var(--sans);padding:9px 16px;border-radius:12px;cursor:pointer;white-space:nowrap;transition:color .2s}
nav button:hover{color:var(--fg)}
nav button.on{color:#fff}
nav button kbd{font:10px var(--mono);color:var(--dim);margin-left:7px;border:1px solid var(--line);border-radius:5px;padding:0 4px}
nav .ink{position:absolute;z-index:0;top:12px;height:38px;border-radius:12px;background:linear-gradient(120deg,rgba(34,211,238,.22),rgba(167,139,250,.28),rgba(244,114,182,.22));border:1px solid rgba(167,139,250,.45);box-shadow:0 0 24px rgba(167,139,250,.35);transition:left .35s cubic-bezier(.2,.9,.2,1.1),width .35s cubic-bezier(.2,.9,.2,1.1)}
main{padding:26px 34px 70px;max-width:1500px;margin:0 auto}
section{display:none}section.on{display:block;animation:fadeup .5s ease both}
@keyframes fadeup{from{opacity:0;transform:translateY(14px)}to{opacity:1;transform:none}}
h2{font:700 24px/1.2 var(--sans);letter-spacing:-.02em;margin:6px 0 4px}
h2 .g{background:var(--grad);-webkit-background-clip:text;background-clip:text;color:transparent}
h3{font:600 13px var(--mono);text-transform:uppercase;letter-spacing:.14em;color:var(--mut);margin:0 0 12px;display:flex;align-items:center;gap:10px}
h3::before{content:"";width:8px;height:8px;border-radius:2px;background:var(--grad);box-shadow:0 0 10px rgba(167,139,250,.8)}
.lede{color:var(--mut);margin:0 0 20px;max-width:880px}
.card{position:relative;background:var(--glass);border:1px solid var(--line);border-radius:20px;padding:20px 22px;margin-bottom:18px}
.card.glow::after{content:"";position:absolute;inset:-1px;border-radius:21px;padding:1px;background:var(--grad);-webkit-mask:linear-gradient(#000 0 0) content-box,linear-gradient(#000 0 0);-webkit-mask-composite:xor;mask-composite:exclude;opacity:.55;pointer-events:none}
.row{display:grid;gap:18px}.r2{grid-template-columns:1fr 1fr}.r3{grid-template-columns:repeat(3,1fr)}.r12{grid-template-columns:minmax(320px,1fr) 2fr}.r21{grid-template-columns:2fr minmax(300px,1fr)}
@media(max-width:1000px){.r2,.r3,.r12,.r21,.herokpis{grid-template-columns:1fr}}
.reveal{opacity:0;transform:translateY(18px);transition:opacity .7s ease,transform .7s cubic-bezier(.2,.8,.2,1)}
.reveal.in{opacity:1;transform:none}
.up{color:var(--up)}.dn{color:var(--dn)}.am{color:var(--am)}.mut{color:var(--mut)}.mono{font-family:var(--mono)}
.chip{display:inline-flex;align-items:center;gap:6px;border:1px solid var(--line2);border-radius:999px;padding:3px 11px;margin:3px 4px 3px 0;font:12px var(--mono);background:rgba(20,28,52,.7);cursor:default;transition:all .2s}
.chip.click{cursor:pointer}.chip.click:hover{border-color:var(--cy);box-shadow:0 0 14px rgba(34,211,238,.35);color:#fff}
.chip.on{background:linear-gradient(120deg,rgba(34,211,238,.25),rgba(167,139,250,.3));border-color:rgba(167,139,250,.7);color:#fff}
.chip .n{color:var(--mut)}
.pill{display:inline-block;font:700 10.5px var(--mono);letter-spacing:.08em;padding:3px 9px;border-radius:999px;text-transform:uppercase}
.p-in{background:rgba(52,245,164,.14);color:var(--up);border:1px solid rgba(52,245,164,.4)}
.p-ex{background:rgba(255,92,122,.13);color:var(--dn);border:1px solid rgba(255,92,122,.4)}
.p-ns{background:rgba(251,191,36,.12);color:var(--am);border:1px solid rgba(251,191,36,.4)}
.p-pend{background:rgba(167,139,250,.14);color:var(--vi);border:1px solid rgba(167,139,250,.4)}
.p-core{background:rgba(34,211,238,.13);color:var(--cy);border:1px solid rgba(34,211,238,.4)}
/* donut + bars */
.donutwrap{display:flex;align-items:center;justify-content:center;position:relative}
.donutwrap svg{width:100%;max-width:340px;overflow:visible}
.donut-c{position:absolute;text-align:center;pointer-events:none}
.donut-c .t{font:800 30px var(--mono)}.donut-c .s{color:var(--mut);font-size:12px}
.seg{transition:transform .25s,filter .25s;transform-origin:center;cursor:pointer}
.seg:hover,.seg.hot{transform:scale(1.06);filter:drop-shadow(0 0 10px currentColor) brightness(1.25)}
.race{display:grid;gap:12px}
.race .r{display:grid;grid-template-columns:150px 1fr 80px;align-items:center;gap:12px;font-size:13px}
.race .track2{position:relative;height:26px;background:rgba(255,255,255,.04);border-radius:8px;overflow:hidden}
.race .zero{position:absolute;top:0;bottom:0;width:1px;background:var(--line2)}
.race .fill{position:absolute;top:3px;bottom:3px;border-radius:6px;transition:all 1.4s cubic-bezier(.2,.9,.2,1);width:0}
.race .r.me .lbl{font-weight:700;color:#fff}
.race .val{font:700 13px var(--mono);text-align:right}
/* position cards */
.pgrid{display:grid;grid-template-columns:repeat(auto-fill,minmax(285px,1fr));gap:16px}
.pc{position:relative;background:linear-gradient(160deg,rgba(26,36,66,.85),rgba(12,17,34,.85));border:1px solid var(--line);border-radius:18px;padding:16px 16px 14px;cursor:pointer;overflow:hidden;transition:transform .3s cubic-bezier(.2,.9,.2,1),border-color .3s,box-shadow .3s;transform-style:preserve-3d}
.pc:hover{border-color:rgba(167,139,250,.55);box-shadow:0 18px 50px -18px rgba(124,58,237,.6)}
.pc .shine{position:absolute;inset:0;pointer-events:none;background:radial-gradient(260px circle at var(--x,50%) var(--y,50%),rgba(167,139,250,.18),transparent 60%);opacity:0;transition:opacity .3s}
.pc:hover .shine{opacity:1}
.pc .top{display:flex;justify-content:space-between;align-items:flex-start}
.pc .tk{font:800 22px var(--mono);letter-spacing:-.02em}
.pc .rk{font:11px var(--mono);color:var(--dim)}
.pc .ret{font:700 18px var(--mono);text-align:right}
.pc .ret small{display:block;font:11px var(--mono);color:var(--mut)}
.pc .spark{margin:8px -4px 6px;height:58px}
.pc .meta2{display:flex;justify-content:space-between;font:12px var(--mono);color:var(--mut)}
.pc .meta2 b{color:var(--fg)}
.sig{display:grid;grid-template-columns:78px 1fr 40px;gap:8px;align-items:center;font:11px var(--mono);color:var(--mut);margin-top:5px}
.sig .b{position:relative;height:6px;background:rgba(255,255,255,.06);border-radius:4px}
.sig .b i{position:absolute;top:0;bottom:0;border-radius:4px}
.sig .b .mid{position:absolute;left:50%;top:-2px;bottom:-2px;width:1px;background:var(--line2)}
.conv{height:5px;border-radius:4px;background:rgba(255,255,255,.07);margin-top:10px;overflow:hidden}
.conv i{display:block;height:100%;background:var(--grad);border-radius:4px}
.pc .more{max-height:0;overflow:hidden;transition:max-height .5s ease;font-size:12.5px;color:#c9d2ee}
.pc.open .more{max-height:900px}
.pc .more p{margin:10px 0 0}.pc .more b{color:var(--cy);font:600 11px var(--mono);text-transform:uppercase;letter-spacing:.1em}
.badge-ev{position:absolute;top:12px;right:50%;transform:translateX(50%);font:10px var(--mono);color:var(--am)}
/* summary tab */
.sumban{display:flex;gap:14px;align-items:flex-start;padding:14px 16px;border-radius:14px;border:1px solid rgba(251,191,36,.35);background:rgba(251,191,36,.07);margin-bottom:16px;font-size:13.5px;color:#e6ebff}
.sumban.ok{border-color:rgba(52,245,164,.4);background:rgba(52,245,164,.07)}
.sumban .ic{font:800 18px var(--mono);color:var(--am)}.sumban.ok .ic{color:var(--up)}
.skpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:12px;margin-bottom:16px}
.skpis div{background:rgba(255,255,255,.035);border:1px solid var(--line);border-radius:14px;padding:12px 14px}
.skpis b{display:block;font:800 22px var(--mono)}.skpis>div>span{color:var(--mut);font-size:11.5px;text-transform:uppercase;letter-spacing:.08em}
.tl{position:relative;margin-left:8px;padding-left:22px;border-left:1px solid var(--line2)}
.tl .ev{position:relative;padding:0 0 16px}
.tl .ev::before{content:"";position:absolute;left:-28px;top:5px;width:11px;height:11px;border-radius:50%;background:var(--grad);box-shadow:0 0 10px rgba(167,139,250,.7)}
.tl .d{font:600 11px var(--mono);color:var(--cy);letter-spacing:.08em;text-transform:uppercase}
.tl .t{font-weight:700;margin:2px 0}.tl .x{color:#c9d2ee;font-size:12.8px}
.stopbar{position:relative;height:6px;width:110px;border-radius:4px;background:rgba(255,255,255,.07);display:inline-block;vertical-align:middle}
.stopbar i{position:absolute;top:-3px;width:3px;height:12px;border-radius:2px;background:#fff;box-shadow:0 0 8px #fff}
.ul{margin:0;padding-left:18px;color:#c9d2ee;font-size:13px}.ul li{margin:5px 0}
/* tables */
.tbl{width:100%;border-collapse:separate;border-spacing:0;font-size:13px}
.tbl th{background:rgba(10,14,28,.96);color:var(--mut);font:600 11px var(--mono);text-transform:uppercase;letter-spacing:.1em;text-align:left;padding:10px 10px;border-bottom:1px solid var(--line2);cursor:pointer;white-space:nowrap;user-select:none}
.tbl th:hover{color:var(--fg)}.tbl th.sorted{color:var(--cy)}
.tbl td{padding:9px 10px;border-bottom:1px solid var(--line);vertical-align:middle}
.tbl tr.rw{transition:background .15s;cursor:pointer}.tbl tr.rw:hover td{background:rgba(124,58,237,.10)}
.tbl td.num,.tbl th.num{text-align:right;font-family:var(--mono)}
.tbl .tk{font:700 13.5px var(--mono)}
.tbl tr.det td{background:rgba(10,14,30,.6);color:#c9d2ee;font-size:12.5px}
.minibar{display:inline-block;width:70px;height:6px;border-radius:4px;background:rgba(255,255,255,.07);vertical-align:middle;margin-left:8px;overflow:hidden}
.minibar i{display:block;height:100%;background:var(--grad)}
.stack{display:flex;height:8px;border-radius:5px;overflow:hidden;background:rgba(255,255,255,.05);min-width:90px}
.stack i{display:block;height:100%}
.toolbar{display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin-bottom:14px}
input[type=search]{background:rgba(12,18,36,.85);color:var(--fg);border:1px solid var(--line2);border-radius:12px;padding:10px 14px 10px 38px;font:14px var(--sans);width:min(380px,100%);outline:none;transition:border-color .2s,box-shadow .2s;background-image:url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='16' height='16' fill='none' stroke='%238d98b8' stroke-width='2'%3E%3Ccircle cx='7' cy='7' r='5'/%3E%3Cpath d='M11 11l4 4'/%3E%3C/svg%3E");background-repeat:no-repeat;background-position:13px center}
input[type=search]:focus{border-color:var(--vi);box-shadow:0 0 0 4px rgba(167,139,250,.18)}
/* funnel */
.funnel{display:grid;gap:10px}
.funnel .f{position:relative;height:46px;margin:0 auto;border-radius:12px;display:flex;align-items:center;justify-content:space-between;padding:0 18px;font:600 13px var(--sans);overflow:hidden;transition:width 1.2s cubic-bezier(.2,.9,.2,1)}
.funnel .f b{font:800 20px var(--mono)}
/* rings */
.rings{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:16px}
.ring{text-align:center}
.ring svg{width:130px;height:130px}
.ring .rv{font:800 22px var(--mono)}
.ring .rl{color:var(--mut);font-size:12px;margin-top:4px;line-height:1.35}
/* drawer */
#scrim{position:fixed;inset:0;background:rgba(2,4,10,.55);backdrop-filter:blur(3px);opacity:0;pointer-events:none;transition:opacity .3s;z-index:40}
#scrim.on{opacity:1;pointer-events:auto}
#drawer{position:fixed;top:0;right:0;bottom:0;width:min(520px,100vw);z-index:41;background:linear-gradient(180deg,rgba(14,20,40,.97),rgba(7,10,22,.98));border-left:1px solid var(--line2);box-shadow:-30px 0 80px rgba(0,0,0,.6);transform:translateX(105%);transition:transform .45s cubic-bezier(.2,.9,.2,1);overflow-y:auto;padding:26px 26px 60px}
#drawer.on{transform:none}
#drawer .x{position:absolute;top:16px;right:16px;background:rgba(255,255,255,.06);border:1px solid var(--line2);color:var(--fg);width:34px;height:34px;border-radius:10px;cursor:pointer;font-size:16px}
#drawer .x:hover{background:rgba(255,92,122,.2)}
.dtk{font:800 40px var(--mono);letter-spacing:-.03em;background:var(--grad);-webkit-background-clip:text;background-clip:text;color:transparent}
.dco{color:var(--mut);margin-bottom:12px}
.kv{display:grid;grid-template-columns:repeat(3,1fr);gap:10px;margin:14px 0}
.kv div{background:rgba(255,255,255,.035);border:1px solid var(--line);border-radius:12px;padding:10px}
.kv b{display:block;font:700 16px var(--mono)}.kv span{color:var(--mut);font-size:11px;text-transform:uppercase;letter-spacing:.08em}
.nb{display:flex;gap:10px;padding:8px 0;border-bottom:1px solid var(--line);font-size:12.5px;cursor:pointer}
.nb:hover .nt{color:var(--cy)}
.nb .nt{font:700 12.5px var(--mono);min-width:64px}
.nb .ty{font:10.5px var(--mono);color:var(--vi);min-width:80px;text-transform:uppercase}
.nb .rl2{color:#b9c3e0}
/* tooltip */
#tip{position:fixed;z-index:60;pointer-events:none;background:rgba(10,14,30,.96);border:1px solid var(--line2);border-radius:12px;padding:10px 12px;font-size:12.5px;max-width:320px;box-shadow:0 12px 40px rgba(0,0,0,.5);opacity:0;transform:translateY(6px);transition:opacity .15s,transform .15s}
#tip.on{opacity:1;transform:none}
#tip b{font-family:var(--mono)}
/* graph */
.gwrap{position:relative;height:72vh;min-height:520px;border-radius:20px;overflow:hidden;border:1px solid var(--line);background:radial-gradient(ellipse at 50% 40%,rgba(30,40,90,.55),rgba(5,7,15,.9))}
#gcv{width:100%;height:100%;display:block;cursor:grab}
#gcv:active{cursor:grabbing}
.gctl{position:absolute;top:14px;left:14px;right:14px;display:flex;gap:8px;flex-wrap:wrap;align-items:center;pointer-events:none}
.gctl>*{pointer-events:auto}
.glegend{position:absolute;bottom:14px;left:14px;font:11.5px var(--mono);color:var(--mut);background:rgba(8,12,26,.8);border:1px solid var(--line);border-radius:12px;padding:10px 12px}
.glegend span{display:inline-flex;align-items:center;gap:6px;margin-right:12px}
.glegend i{width:10px;height:10px;border-radius:50%;display:inline-block}
.ghint{position:absolute;bottom:14px;right:14px;font:11px var(--mono);color:var(--dim)}
.btn{background:rgba(20,28,52,.85);border:1px solid var(--line2);color:var(--fg);border-radius:10px;padding:8px 12px;font:600 12px var(--sans);cursor:pointer;transition:all .2s}
.btn:hover{border-color:var(--cy);box-shadow:0 0 14px rgba(34,211,238,.3)}
.hbars .hb{display:grid;grid-template-columns:110px 1fr 54px;gap:10px;align-items:center;font:12px var(--mono);margin:6px 0;color:var(--mut)}
.hbars .hb .t{height:8px;background:rgba(255,255,255,.05);border-radius:5px;overflow:hidden}
.hbars .hb .t i{display:block;height:100%;border-radius:5px;width:0;transition:width 1.2s cubic-bezier(.2,.9,.2,1)}
.hbars .hb .v{text-align:right;color:var(--fg)}
.tests .t1{display:grid;grid-template-columns:70px 1fr 90px 120px;gap:12px;align-items:center;padding:10px 0;border-bottom:1px solid var(--line);font-size:12.5px}
.prog{height:6px;background:rgba(255,255,255,.06);border-radius:4px;overflow:hidden}.prog i{display:block;height:100%;background:linear-gradient(90deg,var(--vi),var(--cy))}
details{margin-top:8px}summary{cursor:pointer;color:var(--mut);font:12px var(--mono)}
pre{white-space:pre-wrap;word-break:break-word;font:11.5px/1.5 var(--mono);color:#b9c3e0;background:rgba(0,0,0,.25);border-radius:10px;padding:12px;border:1px solid var(--line)}
.lc{width:100%;height:280px}
.foot{color:var(--dim);font:11.5px var(--mono);text-align:center;padding:30px 0 10px}
@media (prefers-reduced-motion:reduce){*{animation:none!important;transition:none!important}.reveal{opacity:1;transform:none}}
</style></head><body>
<div class="aurora"><i></i><i></i><i></i></div><div class="grid-bg"></div>
<header class="hero">
<canvas id="bgnet"></canvas>
<div class="brand">
 <div class="logo"><svg viewBox="0 0 24 24" fill="none" stroke="#fff" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M3 17l5-5 4 4 8-9"/><path d="M15 7h5v5"/></svg></div>
 <h1>Stocky<small>portfolio intelligence · paper simulation</small></h1>
 <div class="live"><span class="pulse"></span><span id="gen"></span></div>
</div>
<div class="planmeta" id="planmeta"></div>
<div class="herokpis" id="herokpis"></div>
<div class="tape"><div class="track" id="tape"></div></div>
</header>
<nav id="tabs"><span class="ink" id="ink"></span></nav>
<main>
<section id="s-summary"></section>
<section id="s-plan"></section>
<section id="s-books"></section>
<section id="s-decisions"></section>
<section id="s-calibration"></section>
<section id="s-tickers"></section>
<section id="s-coverage"></section>
<section id="s-graph"></section>
<div class="foot" id="foot"></div>
</main>
<div id="scrim"></div><aside id="drawer" aria-live="polite"></aside><div id="tip"></div>
<script>
const D = __DATA_JSON__;
(function(){
"use strict";
const $ = id => document.getElementById(id);
const ESC = {"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"};
const esc = s => String(s == null ? "" : s).replace(/[&<>"']/g, c => ESC[c]);
const fmt = x => x == null ? "—" : (typeof x === "number" ? (Math.abs(x) >= 100 ? x.toFixed(0) : x.toFixed(2)) : String(x));
const pct = (v, d) => v == null || isNaN(v) ? "—" : (v > 0 ? "+" : "") + (v * 100).toFixed(d == null ? 2 : d) + "%";
const pr = v => v == null ? "—" : (v * 100).toFixed(1) + "%";
const cls = v => v == null ? "mut" : (v >= 0 ? "up" : "dn");
const money = v => v == null ? "—" : "$" + Number(v).toLocaleString(undefined, {maximumFractionDigits: 2});
const big = v => v == null ? "—" : (v >= 1e12 ? (v/1e12).toFixed(2) + "T" : v >= 1e9 ? (v/1e9).toFixed(1) + "B" : v >= 1e6 ? (v/1e6).toFixed(0) + "M" : String(v));
const PAL = ["#22d3ee","#a78bfa","#f472b6","#34f5a4","#fbbf24","#60a5fa","#fb923c","#c084fc","#2dd4bf","#f87171","#a3e635","#e879f9","#38bdf8","#facc15"];
const TIERC = {CONFIRMED:"#34f5a4",REPORTED:"#22d3ee",UNCONFIRMED:"#fbbf24",UNRESOLVED:"#a78bfa",RUMOR:"#ff5c7a",UNTAGGED:"#5b6687"};
const SIGS = [["momentum_12_1","momentum"],["analyst_upside","upside"],["target_revision","target rev"],["quality","quality"],["llm_conviction","LLM conv"],["customer_spillover","spillover"]];
const pm = D.plan_meta || {}, O = D.outcomes || {}, CAL = D.calibration || {};
const positions = D.positions || [], decisions = D.decisions || [];
const TK = {}; (D.tickers || []).forEach(t => TK[t.ticker] = t);
const DEC = {}; decisions.forEach(d => DEC[d.ticker] = d);
const POSO = {}; (O.positions || []).forEach(p => POSO[p.ticker] = p);
const NM = D.node_meta || {};
const SP = D.spark || {dates: [], c: {}};
const EDGES = D.edge_list || [];
const ADJ = {}; EDGES.forEach(e => { (ADJ[e[0]] = ADJ[e[0]] || []).push([e[1], e[2], e[3], e[4], "out"]); (ADJ[e[1]] = ADJ[e[1]] || []).push([e[0], e[2], e[3], e[4], "in"]); });
const COLOR = {}; positions.forEach((p, i) => COLOR[p.ticker] = PAL[i % PAL.length]);
const tip = $("tip");
function showTip(html, ev){ tip.innerHTML = html; tip.classList.add("on"); moveTip(ev); }
function moveTip(ev){ const w = tip.offsetWidth, h = tip.offsetHeight; let x = ev.clientX + 16, y = ev.clientY + 16; if (x + w > innerWidth - 8) x = ev.clientX - w - 16; if (y + h > innerHeight - 8) y = ev.clientY - h - 16; tip.style.left = x + "px"; tip.style.top = y + "px"; }
function hideTip(){ tip.classList.remove("on"); }
function bindTip(el, fn){ el.addEventListener("mousemove", ev => showTip(fn(), ev)); el.addEventListener("mouseleave", hideTip); }

/* sparkline */
function sparkSVG(tk, w, h, opt){
  opt = opt || {};
  const arr = (SP.c || {})[tk]; if (!arr) return '<svg width="' + w + '" height="' + h + '"></svg>';
  const pts = arr.map((v, i) => [i, v]).filter(p => p[1] != null);
  if (pts.length < 2) return '<svg width="' + w + '" height="' + h + '"></svg>';
  const vs = pts.map(p => p[1]); const mn = Math.min(...vs), mx = Math.max(...vs); const n = arr.length - 1 || 1;
  const X = i => (i / n) * (w - 4) + 2, Y = v => h - 3 - ((v - mn) / ((mx - mn) || 1)) * (h - 8);
  const col = opt.color || (vs[vs.length-1] >= vs[0] ? "#34f5a4" : "#ff5c7a");
  const d = pts.map((p, k) => (k ? "L" : "M") + X(p[0]).toFixed(1) + "," + Y(p[1]).toFixed(1)).join("");
  const gid = "g" + Math.random().toString(36).slice(2, 8);
  let marker = "";
  if (opt.entry){ const ei = (SP.dates || []).indexOf(opt.entry); if (ei >= 0){ marker = '<line x1="' + X(ei) + '" x2="' + X(ei) + '" y1="0" y2="' + h + '" stroke="rgba(251,191,36,.6)" stroke-dasharray="3 3"/>'; if (opt.entryPrice) marker += '<line x1="' + X(ei) + '" x2="' + (w-2) + '" y1="' + Y(opt.entryPrice) + '" y2="' + Y(opt.entryPrice) + '" stroke="rgba(251,191,36,.35)" stroke-dasharray="2 4"/>'; } }
  const last = pts[pts.length-1];
  return '<svg viewBox="0 0 ' + w + ' ' + h + '" width="100%" height="' + h + '" preserveAspectRatio="none"><defs><linearGradient id="' + gid + '" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="' + col + '" stop-opacity=".35"/><stop offset="1" stop-color="' + col + '" stop-opacity="0"/></linearGradient></defs>' +
    '<path d="' + d + 'L' + X(last[0]).toFixed(1) + ',' + h + 'L' + X(pts[0][0]).toFixed(1) + ',' + h + 'Z" fill="url(#' + gid + ')"/>' + marker +
    '<path d="' + d + '" fill="none" stroke="' + col + '" stroke-width="1.8" vector-effect="non-scaling-stroke" stroke-linejoin="round"/>' +
    (opt.dot === false ? "" : '<circle cx="' + X(last[0]) + '" cy="' + Y(last[1]) + '" r="2.8" fill="' + col + '"><animate attributeName="r" values="2.8;5;2.8" dur="1.8s" repeatCount="indefinite"/></circle>') + '</svg>';
}

/* count-up */
function countUp(el){
  const to = parseFloat(el.dataset.to), dec = +el.dataset.dec || 0, pre = el.dataset.pre || "", suf = el.dataset.suf || "", sign = el.dataset.sign === "1";
  if (isNaN(to)) return; const t0 = performance.now(), dur = 1400;
  (function step(t){ const k = Math.min(1, (t - t0) / dur), e = 1 - Math.pow(1 - k, 4), v = to * e;
    el.textContent = pre + (sign && v > 0 ? "+" : "") + v.toLocaleString(undefined, {minimumFractionDigits: dec, maximumFractionDigits: dec}) + suf;
    if (k < 1) requestAnimationFrame(step); })(t0);
}
const cnt = (v, o) => { o = o || {}; return '<span class="cu" data-to="' + v + '" data-dec="' + (o.dec || 0) + '" data-pre="' + (o.pre || "") + '" data-suf="' + (o.suf || "") + '" data-sign="' + (o.sign ? 1 : 0) + '">0</span>'; };
const io = new IntersectionObserver(es => es.forEach(e => { if (e.isIntersecting){ e.target.classList.add("in"); e.target.querySelectorAll(".cu").forEach(countUp); e.target.querySelectorAll("[data-w]").forEach(x => x.style.width = x.dataset.w); e.target.querySelectorAll("[data-fill]").forEach(f => { f.style.left = f.dataset.l; f.style.width = f.dataset.fill; }); io.unobserve(e.target); } }), {threshold: 0, rootMargin: "0px 0px -30px 0px"});
function arm(root){ root.querySelectorAll(".reveal").forEach((r, i) => { r.style.transitionDelay = Math.min(i * 60, 360) + "ms"; io.observe(r); }); }

/* header */
$("gen").textContent = "generated " + String(D.generated || "").replace("T", " ");
$("planmeta").innerHTML = "Engine plan <b>" + esc(pm.month || "") + "</b> · as of <b>" + esc(pm.asof || "") + "</b> · simulated <b>" + money(pm.capital) + "</b>" + (pm.simulated ? " (paper)" : "") + " · universe <b>" + D.uni_count + "</b> tickers · deep-dive coverage <b>" + (D.coverage || {}).pct + "%</b> · prices through <b>" + esc(O.latest_date || "—") + "</b>";
(function hero(){
  const pr_ = O.portfolio_return, alpha = (pr_ != null && O.soxx_return != null) ? pr_ - O.soxx_return : null;
  const k = [];
  k.push('<div class="hk big"><div class="v ' + cls(pr_) + '">' + (pr_ == null ? "—" : cnt((pr_ * 100).toFixed(2), {dec: 2, suf: "%", sign: 1})) + '</div><div class="l">Portfolio since entry · weighted ex-cash</div><div class="sub">vs SOXX <b class="' + cls(alpha) + '">' + (alpha == null ? "—" : (alpha > 0 ? "+" : "") + (alpha * 100).toFixed(2) + " pp") + '</b> · SPY <b class="' + cls(O.spy_return) + '">' + pct(O.spy_return) + '</b> · QQQ <b class="' + cls(O.qqq_return) + '">' + pct(O.qqq_return) + '</b></div></div>');
  const items = [[cnt(pm.invested || 0, {pre: "$"}), "invested of " + money(pm.capital)], [cnt(positions.length), "positions"], [cnt(D.uni_count), "tickers tracked"], [cnt((D.graph || {}).edges || 0), "supply-chain links"], [cnt((D.claims || {}).total || 0), "sourced claims"], [cnt(((D.coverage || {}).pct) || 0, {dec: 1, suf: "%"}), "deep-dive coverage"]];
  items.forEach(([v, l]) => k.push('<div class="hk"><div class="v">' + v + '</div><div class="l">' + esc(l) + '</div></div>'));
  $("herokpis").innerHTML = k.join("");
  $("herokpis").querySelectorAll(".hk").forEach(h => h.addEventListener("mousemove", e => { const r = h.getBoundingClientRect(); h.style.setProperty("--mx", ((e.clientX - r.left) / r.width * 100) + "%"); }));
  setTimeout(() => $("herokpis").querySelectorAll(".cu").forEach(countUp), 250);
  const tape = [];
  (O.positions || []).forEach(p => tape.push('<span class="it" data-tk="' + esc(p.ticker) + '"><b>' + esc(p.ticker) + '</b><span class="' + cls(p.return) + '">' + (p.return == null ? "—" : (p.return >= 0 ? "▲ " : "▼ ") + pct(p.return)) + '</span><span class="mut">' + (p.latest_close != null ? fmt(p.latest_close) : "") + '</span></span>'));
  [["SOXX", O.soxx_return], ["SPY", O.spy_return], ["QQQ", O.qqq_return], ["EW universe", O.ew_universe_return]].forEach(([n, v]) => tape.push('<span class="it"><b class="am">' + n + '</b><span class="' + cls(v) + '">' + pct(v) + '</span></span>'));
  $("tape").innerHTML = tape.join("") + tape.join("");
  $("tape").querySelectorAll("[data-tk]").forEach(x => x.onclick = () => openDrawer(x.dataset.tk));
})();

/* background particle net */
(function bg(){
  const cv = $("bgnet"), cx = cv.getContext("2d"); let W, H, P = [];
  const fit = () => { const r = cv.getBoundingClientRect(), d = devicePixelRatio || 1; W = r.width; H = r.height; cv.width = W * d; cv.height = H * d; cx.setTransform(d, 0, 0, d, 0, 0); };
  fit(); addEventListener("resize", fit);
  const names = positions.map(p => p.ticker);
  for (let i = 0; i < 55; i++) P.push({x: Math.random() * W, y: Math.random() * H, vx: (Math.random() - .5) * .35, vy: (Math.random() - .5) * .35, r: Math.random() * 1.8 + .6, t: i < names.length ? names[i] : null});
  let mouse = {x: -999, y: -999};
  cv.parentElement.addEventListener("mousemove", e => { const r = cv.getBoundingClientRect(); mouse = {x: e.clientX - r.left, y: e.clientY - r.top}; });
  let lastF = 0;
  (function loop(now){
    if (now - lastF > 32 && !document.hidden && window.scrollY < H + 50){ lastF = now;
      cx.clearRect(0, 0, W, H);
      for (const p of P){ p.x += p.vx; p.y += p.vy; if (p.x < 0 || p.x > W) p.vx *= -1; if (p.y < 0 || p.y > H) p.vy *= -1; }
      for (let i = 0; i < P.length; i++) for (let j = i + 1; j < P.length; j++){ const a = P[i], b = P[j], dx = a.x - b.x, dy = a.y - b.y, d = dx * dx + dy * dy; if (d < 16000){ cx.strokeStyle = "rgba(140,160,255," + (0.16 * (1 - d / 16000)) + ")"; cx.lineWidth = 1; cx.beginPath(); cx.moveTo(a.x, a.y); cx.lineTo(b.x, b.y); cx.stroke(); } }
      for (const p of P){ const dm = Math.hypot(p.x - mouse.x, p.y - mouse.y), near = dm < 140; cx.fillStyle = p.t ? "rgba(52,245,164,.9)" : (near ? "rgba(34,211,238,.95)" : "rgba(167,139,250,.6)"); cx.beginPath(); cx.arc(p.x, p.y, p.t ? 2.6 : p.r * (near ? 1.8 : 1), 0, 7); cx.fill();
        if (p.t){ cx.fillStyle = "rgba(200,220,255,.35)"; cx.font = "10px Consolas,monospace"; cx.fillText(p.t, p.x + 5, p.y - 5); }
        if (near){ cx.strokeStyle = "rgba(34,211,238," + (0.5 * (1 - dm / 140)) + ")"; cx.beginPath(); cx.moveTo(p.x, p.y); cx.lineTo(mouse.x, mouse.y); cx.stroke(); } }
    }
    requestAnimationFrame(loop);
  })();
})();

/* tabs */
const TABS = [["summary","Summary"],["plan","Current plan"],["books","Paper books"],["decisions","Decisions"],["calibration","Calibration"],["tickers","Tickers"],["coverage","Coverage & signals"],["graph","Network"]];
const RENDER = {}, DONE = {};
TABS.forEach(([id, label], i) => { const b = document.createElement("button"); b.id = "tab-" + id; b.innerHTML = esc(label) + "<kbd>" + (i + 1) + "</kbd>"; b.onclick = () => show(id); $("tabs").appendChild(b); });
let current = null;
function show(id){
  current = id;
  TABS.forEach(([t]) => { $("s-" + t).classList.toggle("on", t === id); $("tab-" + t).classList.toggle("on", t === id); });
  const b = $("tab-" + id), ink = $("ink"); ink.style.left = b.offsetLeft + "px"; ink.style.width = b.offsetWidth + "px";
  if (!DONE[id] && RENDER[id]){ DONE[id] = 1; RENDER[id]($("s-" + id)); arm($("s-" + id)); }
  if (id === "graph" && G.start) G.start();
  try { history.replaceState(null, "", "#" + id); } catch (e) {}
}
addEventListener("resize", () => current && show(current));
addEventListener("keydown", e => { if (e.target.tagName === "INPUT") return; if (e.key === "Escape") closeDrawer(); const n = +e.key; if (n >= 1 && n <= TABS.length) show(TABS[n - 1][0]); });

/* helpers */
function donut(items, size, inner, center){
  const tot = items.reduce((s, x) => s + x.v, 0) || 1; let a0 = -Math.PI / 2; const R = size / 2, r = R * inner, c = R;
  const segs = items.map((it, i) => { const a1 = a0 + (it.v / tot) * Math.PI * 2 - 0.012; const large = (a1 - a0) > Math.PI ? 1 : 0;
    const p = (a, rr) => [c + rr * Math.cos(a), c + rr * Math.sin(a)];
    const [x0, y0] = p(a0, R), [x1, y1] = p(a1, R), [x2, y2] = p(a1, r), [x3, y3] = p(a0, r);
    const d = "M" + x0 + "," + y0 + "A" + R + "," + R + " 0 " + large + " 1 " + x1 + "," + y1 + "L" + x2 + "," + y2 + "A" + r + "," + r + " 0 " + large + " 0 " + x3 + "," + y3 + "Z";
    a0 = a1 + 0.012;
    return '<path class="seg" data-i="' + i + '" d="' + d + '" fill="' + it.c + '" style="color:' + it.c + ';opacity:0;animation:fadeup .6s ' + (i * 70) + 'ms forwards"/>'; });
  return '<div class="donutwrap"><svg viewBox="-10 -10 ' + (size + 20) + ' ' + (size + 20) + '">' + segs.join("") + '</svg><div class="donut-c">' + center + '</div></div>';
}
function hbars(rows, max, color){ return '<div class="hbars">' + rows.map(([l, v, txt], i) => '<div class="hb"><span>' + esc(l) + '</span><div class="t"><i data-w="' + Math.max(1.5, (Math.abs(v) / (max || 1)) * 100) + '%" style="background:' + (typeof color === "function" ? color(l, v, i) : color || "var(--grad)") + '"></i></div><span class="v">' + esc(txt == null ? v : txt) + '</span></div>').join("") + '</div>'; }
function race(rows){
  const vals = rows.map(r => r[1]).filter(v => v != null); const mx = Math.max(0.0001, ...vals.map(Math.abs));
  const hasNeg = vals.some(v => v < 0), hasPos = vals.some(v => v > 0); const z = hasNeg && hasPos ? 50 : (hasNeg ? 100 : 0); const span = hasNeg && hasPos ? 50 : 100;
  return '<div class="race">' + rows.map(([l, v, me, extra]) => { const w = v == null ? 0 : Math.abs(v) / mx * span; const left = v == null ? z : (v < 0 ? z - w : z);
    const bg = v == null ? "transparent" : (v < 0 ? "linear-gradient(90deg,#ff5c7a,#f472b6)" : "linear-gradient(90deg,#22d3ee,#34f5a4)");
    return '<div class="r' + (me ? " me" : "") + '"><span class="lbl">' + esc(l) + (extra ? ' <span class="mut mono" style="font-size:11px">' + esc(extra) + '</span>' : "") + '</span><div class="track2"><div class="zero" style="left:' + z + '%"></div><div class="fill" data-l="' + left + '%" data-fill="' + w + '%" style="left:' + z + '%;background:' + bg + (me ? ";box-shadow:0 0 18px rgba(255,92,122,.5)" : "") + '"></div></div><span class="val ' + cls(v) + '">' + pct(v) + '</span></div>'; }).join("") + '</div>';
}
function ring(val, label, color){
  const v = val == null ? 0 : Math.max(0, Math.min(1, val)), C = 2 * Math.PI * 52;
  return '<div class="ring reveal"><svg viewBox="0 0 130 130"><circle cx="65" cy="65" r="52" fill="none" stroke="rgba(255,255,255,.07)" stroke-width="10"/><circle cx="65" cy="65" r="52" fill="none" stroke="' + color + '" stroke-width="10" stroke-linecap="round" stroke-dasharray="' + C + '" stroke-dashoffset="' + C + '" transform="rotate(-90 65 65)" style="transition:stroke-dashoffset 1.6s cubic-bezier(.2,.9,.2,1);filter:drop-shadow(0 0 6px ' + color + ')" data-off="' + (C * (1 - v)) + '"/><text x="65" y="72" text-anchor="middle" fill="#eef2ff" font-family="Consolas,monospace" font-weight="800" font-size="22">' + (val == null ? "—" : (val * 100).toFixed(1) + "%") + '</text></svg><div class="rl">' + label + '</div></div>';
}
const ringIO = new IntersectionObserver(es => es.forEach(e => { if (e.isIntersecting){ e.target.querySelectorAll("[data-off]").forEach(c => c.style.strokeDashoffset = c.dataset.off); ringIO.unobserve(e.target); } }), {threshold: .3});
function sigRow(lbl, v){ const x = v == null ? 0 : Math.max(-3, Math.min(3, v)); const w = Math.abs(x) / 3 * 50; const left = x < 0 ? 50 - w : 50;
  return '<div class="sig"><span>' + esc(lbl) + '</span><div class="b"><div class="mid"></div><i style="left:' + left + '%;width:' + w + '%;background:' + (x < 0 ? "linear-gradient(90deg,#ff5c7a,#f472b6)" : "linear-gradient(90deg,#22d3ee,#34f5a4)") + '"></i></div><span style="text-align:right;color:' + (v == null ? "var(--dim)" : "var(--fg)") + '">' + fmt(v) + '</span></div>'; }
function tilt(el){ el.addEventListener("mousemove", e => { const r = el.getBoundingClientRect(), x = (e.clientX - r.left) / r.width, y = (e.clientY - r.top) / r.height; el.style.setProperty("--x", x * 100 + "%"); el.style.setProperty("--y", y * 100 + "%"); el.style.transform = "perspective(800px) rotateX(" + ((0.5 - y) * 7) + "deg) rotateY(" + ((x - 0.5) * 9) + "deg) translateY(-4px)"; }); el.addEventListener("mouseleave", () => el.style.transform = ""); }

/* basket chart: current weights back-cast over the spark window vs benchmarks */
function basketChart(){
  const dates = SP.dates || [], C = SP.c || {}; if (dates.length < 5) return "";
  const norm = arr => { if (!arr) return null; const b = arr.find(v => v != null); if (b == null) return null; let last = b; return arr.map(v => { if (v != null) last = v; return last / b - 1; }); };
  let wsum = 0; const bask = dates.map(() => 0); positions.forEach(p => { const n = norm(C[p.ticker]); const w = p.actual_weight != null ? p.actual_weight : p.weight; if (n && w){ wsum += w; n.forEach((v, i) => bask[i] += w * v); } });
  const series = [["Plan basket", wsum ? bask.map(v => v / wsum) : null, "#f472b6", 3], ["SOXX", norm(C.SOXX), "#22d3ee", 1.8], ["QQQ", norm(C.QQQ), "#a78bfa", 1.6], ["SPY", norm(C.SPY), "#fbbf24", 1.6]].filter(s => s[1]);
  const W = 900, H = 280, pl = 46, pb = 26, pt = 14; const all = series.flatMap(s => s[1]); const mn = Math.min(0, ...all), mx = Math.max(0, ...all);
  const X = i => pl + (i / (dates.length - 1)) * (W - pl - 10), Y = v => pt + (1 - (v - mn) / ((mx - mn) || 1)) * (H - pt - pb);
  let g = '<svg class="lc" viewBox="0 0 ' + W + ' ' + H + '" preserveAspectRatio="none" id="bchart">';
  for (let k = 0; k <= 4; k++){ const v = mn + (mx - mn) * k / 4; g += '<line x1="' + pl + '" x2="' + W + '" y1="' + Y(v) + '" y2="' + Y(v) + '" stroke="rgba(140,170,255,.08)"/><text x="' + (pl - 6) + '" y="' + (Y(v) + 4) + '" text-anchor="end" fill="#5b6687" font-size="10" font-family="Consolas,monospace">' + (v * 100).toFixed(0) + '%</text>'; }
  g += '<line x1="' + pl + '" x2="' + W + '" y1="' + Y(0) + '" y2="' + Y(0) + '" stroke="rgba(140,170,255,.3)"/>';
  [0, Math.floor(dates.length / 3), Math.floor(2 * dates.length / 3), dates.length - 1].forEach(i => g += '<text x="' + X(i) + '" y="' + (H - 6) + '" text-anchor="middle" fill="#5b6687" font-size="10" font-family="Consolas,monospace">' + esc(dates[i]) + '</text>');
  const ei = dates.indexOf(pm.asof); if (ei >= 0) g += '<rect x="' + X(ei) + '" y="' + pt + '" width="' + (W - 10 - X(ei)) + '" height="' + (H - pt - pb) + '" fill="rgba(251,191,36,.06)"/><line x1="' + X(ei) + '" x2="' + X(ei) + '" y1="' + pt + '" y2="' + (H - pb) + '" stroke="#fbbf24" stroke-dasharray="4 4"/><text x="' + (X(ei) + 6) + '" y="' + (pt + 12) + '" fill="#fbbf24" font-size="10.5" font-family="Consolas,monospace">ENTRY ' + esc(pm.asof) + '</text>';
  series.forEach(([n, s, c, sw], k) => { const d = s.map((v, i) => (i ? "L" : "M") + X(i).toFixed(1) + "," + Y(v).toFixed(1)).join(""); g += '<path d="' + d + '" fill="none" stroke="' + c + '" stroke-width="' + sw + '" stroke-linejoin="round" style="stroke-dasharray:3000;stroke-dashoffset:3000;animation:draw 2.2s ' + (k * .2) + 's forwards;' + (k === 0 ? "filter:drop-shadow(0 0 6px " + c + ")" : "") + '"/>'; });
  g += '<line id="bcx" x1="0" x2="0" y1="' + pt + '" y2="' + (H - pb) + '" stroke="rgba(255,255,255,.25)" style="display:none"/></svg><style>@keyframes draw{to{stroke-dashoffset:0}}</style>';
  const legend = series.map(([n, , c]) => '<span class="chip"><i style="width:10px;height:3px;background:' + c + ';display:inline-block;border-radius:2px"></i>' + n + '</span>').join("");
  setTimeout(() => { const sv = $("bchart"); if (!sv) return; sv.addEventListener("mousemove", e => { const r = sv.getBoundingClientRect(); const xi = Math.round(((e.clientX - r.left) / r.width * W - pl) / (W - pl - 10) * (dates.length - 1)); if (xi < 0 || xi >= dates.length) return; const l = $("bcx"); l.style.display = ""; l.setAttribute("x1", X(xi)); l.setAttribute("x2", X(xi));
    showTip("<b>" + esc(dates[xi]) + "</b><br>" + series.map(([n, s, c]) => '<span style="color:' + c + '">●</span> ' + n + ' <b class="' + cls(s[xi]) + '">' + pct(s[xi]) + "</b>").join("<br>"), e); }); sv.addEventListener("mouseleave", () => { hideTip(); $("bcx").style.display = "none"; }); }, 50);
  return g + '<div style="margin-top:8px">' + legend + '</div>';
}

/* ---------- PLAN ---------- */
RENDER.plan = s => {
  const items = positions.map(p => ({v: (p.actual_weight != null ? p.actual_weight : p.weight) || 0, c: COLOR[p.ticker], t: p.ticker}));
  if (pm.cash) items.push({v: pm.cash / (pm.capital || 1), c: "#334155", t: "cash"});
  const center = '<div class="t" id="dc-t">' + positions.length + '</div><div class="s" id="dc-s">positions · ' + money(pm.invested) + ' invested<br>' + money(pm.cash) + ' cash</div>';
  const raceRows = [["Portfolio", O.portfolio_return, true, "weighted"], ["SOXX", O.soxx_return], ["QQQ", O.qqq_return], ["SPY", O.spy_return], ["EW universe", O.ew_universe_return, false, "n=" + O.ew_n], ["Ranks 13–30 EW", O.ranks13_30_return, false, "n=" + O.ranks_n]];
  let h = '<h2>December book · <span class="g">' + esc(pm.month || "") + '</span></h2><p class="lede">Twelve paper positions sized by the engine. Hover the ring to light up a position, click any card to read its thesis, catalyst, risk and the hypotheses it will be graded on.</p>';
  h += '<div class="row r12"><div class="card glow reveal"><h3>Allocation</h3>' + donut(items, 300, .64, center) + '<div class="hbars" style="margin-top:18px">' + items.map(it => '<div class="hb" data-lg="' + esc(it.t) + '" style="cursor:pointer"><span style="color:' + it.c + ';font-weight:700">' + esc(it.t) + '</span><div class="t"><i data-w="' + (it.v / Math.max(...items.map(x => x.v)) * 100) + '%" style="background:' + it.c + '"></i></div><span class="v">' + (it.v * 100).toFixed(1) + '%</span></div>').join('') + '</div></div>';
  h += '<div class="card reveal"><h3>Since entry · ' + esc(O.asof || "") + ' → ' + esc(O.latest_date || "") + '</h3>' + race(raceRows) + '<div style="margin-top:16px;border-top:1px solid var(--line);padding-top:14px"><h3>Plan basket vs benchmarks · last ' + (SP.dates || []).length + ' sessions</h3>' + basketChart() + '<div class="mut" style="font-size:11.5px;margin-top:6px">Basket = today\'s weights applied back over the window (illustrative back-cast; only the shaded area after entry is the live plan).</div></div></div></div>';
  h += '<h3 style="margin-top:8px">Positions</h3><div class="pgrid" id="pgrid"></div>';
  // contributions
  const contrib = (O.positions || []).filter(p => p.contribution != null).sort((a, b) => a.contribution - b.contribution);
  const cmax = Math.max(0.0001, ...contrib.map(p => Math.abs(p.contribution)));
  h += '<div class="row r2" style="margin-top:18px"><div class="card reveal"><h3>Contribution to return</h3>' + hbars(contrib.map(p => [p.ticker, p.contribution, pct(p.contribution, 2)]), cmax, (l, v) => v < 0 ? "linear-gradient(90deg,#ff5c7a,#f472b6)" : "linear-gradient(90deg,#22d3ee,#34f5a4)") + '</div>';
  // tests
  const tests = O.tests || [];
  const start = O.asof ? new Date(O.asof) : null, now = O.latest_date ? new Date(O.latest_date) : null;
  h += '<div class="card reveal"><h3>Hypothesis tests · ' + (O.n_resolved || 0) + ' resolved · ' + (O.n_pending || 0) + ' pending</h3><div class="mut" style="font-size:12px;margin-bottom:6px">Interim direction pass ' + (O.interim_pass || 0) + '/' + (O.n_pending || 0) + ' — pending is NOT scored.</div><div class="tests">' +
    tests.map(t => { const cd = t.check_date ? new Date(t.check_date) : null; const prog = (start && now && cd) ? Math.max(0, Math.min(1, (now - start) / (cd - start))) : 0;
      return '<div class="t1"><span class="tk mono" style="font-weight:700">' + esc(t.ticker) + '</span><span>' + esc(t.type) + ' ' + esc(t.a) + (t.b ? ' vs ' + esc(t.b) : '') + ' <span class="mut">' + esc(t.op || "") + (t.threshold != null ? " " + pct(t.threshold, 1) : "") + '</span><div class="prog" style="margin-top:5px"><i style="width:' + (prog * 100) + '%"></i></div></span><span class="mono ' + cls(t.observed) + '" style="text-align:right">' + pct(t.observed) + '</span><span style="text-align:right"><span class="pill ' + (t.status === "PENDING" ? "p-pend" : (t.is_pass ? "p-in" : "p-ex")) + '">' + esc(t.status) + '</span><div class="mut mono" style="font-size:10.5px;margin-top:3px">check ' + esc(t.check_date || "—") + '</div></span></div>'; }).join("") + '</div></div></div>';
  // excluded
  if ((D.excluded || []).length){
    h += '<div class="card reveal"><h3>Excluded by conviction gate</h3><div class="pgrid">' + D.excluded.map(x => { const tk = typeof x === "string" ? x : x.ticker; const cand = (D.candidates || []).find(y => y.ticker === tk) || {};
      return '<div class="pc" data-tk="' + esc(tk) + '" style="padding:14px"><div class="top"><div><div class="tk" style="font-size:18px">' + esc(tk) + '</div><div class="rk">' + esc((TK[tk] || {}).company || "") + '</div></div><span class="pill p-ex">OUT</span></div><div style="font-size:12.5px;color:#c9d2ee;margin:8px 0">' + esc(typeof x === "string" ? "" : (x.reason || "")) + '</div><div class="meta2"><span>conv <b class="' + cls(x.conviction) + '">' + fmt(x.conviction) + '</b></span><span>comp0 <b>' + fmt(cand.composite0) + '</b> → <b>' + fmt(cand.composite) + '</b></span></div></div>'; }).join("") + '</div></div>';
  }
  h += '<div class="card reveal"><h3>Tier framework</h3><div style="color:#c9d2ee">Tier framework (30% conservative / 70% aggressive) applies to the new plan system (Phase D). The live engine plan above is shown as-is.</div></div>';
  // engine + gaps
  const mc = D.model_config || {}, sw = mc.signal_weights || {};
  const swr = Object.entries(sw).sort((a, b) => b[1] - a[1]);
  const params = Object.entries(mc).filter(([k, v]) => typeof v !== "object");
  const mcn = D.model_config_next || {}, swNext = mcn.signal_weights || {};
  const swNextR = Object.entries(swNext).sort((a, b) => b[1] - a[1]);
  const ast = D.analyst_study || {}, icU = ast.analyst_upside || {}, icR = ast.target_revision || {};
  const icFmt = r => r && r.mean != null ? Number(r.mean).toFixed(3) + " (t " + Number(r.t_stat).toFixed(2) + ", n=" + (r.n != null ? r.n : "—") + ")" : "—";
  const hasTR = sw && sw.target_revision != null;
  const mcNextHtml = (mcn.version != null && swNextR.length) ? '<div style="margin-top:12px;border-top:1px solid var(--line);padding-top:10px"><b>Next build · model_config v' + esc(mcn.version) + '</b> <span class="mut">(engine/model_config.json, updated ' + esc(mcn.updated || "—") + ')</span><div style="margin-top:8px">' + swNextR.map(([k, v]) => '<span class="chip">' + esc(k.replace(/_/g, " ")) + ' <b>' + (v * 100).toFixed(0) + '%</b></span>').join("") + '</div><div class="mut" style="font-size:12px;margin-top:8px">' + (hasTR ? "target_revision is in this plan's frozen snapshot above." : "This plan's frozen snapshot predates that config — no target_revision in its scores (shown as — in the score waterfalls) until the next engine build uses the weights above.") + ' Analyst study (engine/output/analyst_study.json, ' + esc(ast.months || "—") + ' months ' + esc((ast.period || []).join(" → ") || "") + '): analyst_upside IC ' + esc(icFmt(icU)) + ' · target_revision IC ' + esc(icFmt(icR)) + '.</div></div>' : "";
  h += '<div class="row r2"><div class="card reveal"><h3>Engine signal weights · frozen snapshot</h3>' + hbars(swr.map(([k, v]) => [k.replace(/_/g, " "), v, (v * 100).toFixed(0) + "%"]), Math.max(...swr.map(x => x[1]), .01), (l, v, i) => PAL[i % PAL.length]) +
    '<div style="margin-top:12px">' + params.map(([k, v]) => '<span class="chip">' + esc(k) + ' <b>' + esc(v) + '</b></span>').join("") + '</div><details><summary>raw model_config</summary><pre>' + esc(JSON.stringify(mc, null, 1)) + '</pre></details>' + mcNextHtml + '</div>';
  const gaps = D.data_gaps; let gh = "";
  if (gaps && (Array.isArray(gaps) ? gaps.length : Object.keys(gaps).length)){
    if (Array.isArray(gaps)) gh = gaps.map(x => '<span class="chip">' + esc(typeof x === "string" ? x : JSON.stringify(x)) + '</span>').join("");
    else { const by = {}; Object.entries(gaps).forEach(([tk, arr]) => (Array.isArray(arr) ? arr : [arr]).forEach(g => (by[g] = by[g] || []).push(tk)));
      gh = Object.entries(by).map(([g, tks]) => '<div style="margin-bottom:10px"><span class="pill p-ns">' + esc(g) + ' · ' + tks.length + '</span><div style="margin-top:6px">' + tks.map(t => '<span class="chip click" data-tk="' + esc(t) + '">' + esc(t) + '</span>').join("") + '</div></div>').join(""); }
  }
  h += '<div class="card reveal"><h3>Data gaps</h3>' + (gh || '<span class="mut">none</span>') + '</div></div>';
  s.innerHTML = h;
  // cards
  const pg = $("pgrid");
  pg.innerHTML = positions.map((p, i) => { const o = POSO[p.ticker] || {}; const sc = p.scores || {}; const w = p.actual_weight != null ? p.actual_weight : p.weight; const d = DEC[p.ticker] || {};
    const hyp = (p.hypotheses || []).map(hh => '<li>' + esc(hh.text || "") + (hh.check ? ' <span class="mut">(' + esc(hh.check) + ')</span>' : '') + '</li>').join("");
    return '<div class="pc reveal" data-i="' + i + '" style="border-top:2px solid ' + COLOR[p.ticker] + '"><div class="shine"></div><div class="top"><div><div class="tk" style="color:' + COLOR[p.ticker] + '">' + esc(p.ticker) + '</div><div class="rk">#' + (d.rank || i + 1) + ' · ' + esc((TK[p.ticker] || {}).company || "") + '</div></div><div class="ret ' + cls(o.return) + '">' + pct(o.return) + '<small>' + (o.latest_close != null ? fmt(o.latest_close) + " · " + esc(o.latest_date || "") : "") + '</small></div></div>' +
      (sc.event_risk ? '<div class="badge-ev">⚡ earnings ' + esc(sc.earnings_date || "") + '</div>' : '') +
      '<div class="spark">' + sparkSVG(p.ticker, 260, 58, {entry: p.entry_date, entryPrice: p.entry_price}) + '</div>' +
      '<div class="meta2"><span>weight <b>' + (w != null ? (w * 100).toFixed(1) + "%" : "—") + '</b></span><span><b>' + money(p.dollars) + '</b> · ' + (p.shares != null ? p.shares : "—") + ' sh</span><span>entry <b>' + fmt(p.entry_price) + '</b></span></div>' +
      '<div class="meta2" style="margin-top:4px"><span>composite <b>' + fmt(p.composite) + '</b></span><span>conviction <b>' + fmt(p.conviction) + '</b></span><span>cluster <b>' + (p.cluster != null ? p.cluster : "—") + '</b></span></div>' +
      '<div class="conv"><i style="width:' + Math.max(0, Math.min(1, p.conviction || 0)) * 100 + '%"></i></div>' +
      SIGS.map(([k, l]) => sigRow(l, sc[k])).join("") +
      '<div class="more">' + (p.thesis ? '<p><b>Thesis</b><br>' + esc(p.thesis) + '</p>' : '') + (p.catalyst ? '<p><b>Catalyst</b><br>' + esc(p.catalyst) + '</p>' : '') + (p.risk ? '<p><b>Risk</b><br>' + esc(p.risk) + '</p>' : '') + tradeLine(p) + (hyp ? '<p><b>Hypotheses</b></p><ul style="margin:4px 0 0;padding-left:18px">' + hyp + '</ul>' : '') + '<p><span class="btn" data-open="' + esc(p.ticker) + '">Open in network ↗</span></p></div></div>'; }).join("");
  pg.querySelectorAll(".pc").forEach(c => { tilt(c); c.onclick = e => { if (e.target.dataset.open){ openDrawer(e.target.dataset.open); return; } c.classList.toggle("open"); }; });
  const segs = s.querySelectorAll(".seg");
  const hl = i => { segs.forEach((g, k) => g.classList.toggle("hot", k === i)); pg.querySelectorAll(".pc").forEach((c, k) => c.style.opacity = (i == null || k === i) ? "" : ".35"); const it = items[i];
    if (it){ $("dc-t").textContent = it.t; $("dc-s").innerHTML = (it.v * 100).toFixed(1) + "% of capital" + (POSO[it.t] ? '<br><span class="' + cls(POSO[it.t].return) + '">' + pct(POSO[it.t].return) + " since entry</span>" : ""); } else { $("dc-t").textContent = positions.length; $("dc-s").innerHTML = "positions · " + money(pm.invested) + " invested<br>" + money(pm.cash) + " cash"; } };
  segs.forEach(g => { g.addEventListener("mouseenter", () => hl(+g.dataset.i)); g.addEventListener("mouseleave", () => hl(null)); g.addEventListener("click", () => { const it = items[+g.dataset.i]; if (it && it.t !== "cash") openDrawer(it.t); }); });
  s.querySelectorAll("[data-lg]").forEach((r, k) => { r.addEventListener("mouseenter", () => hl(k)); r.addEventListener("mouseleave", () => hl(null)); r.onclick = () => { if (items[k].t !== "cash") openDrawer(items[k].t); }; });
  pg.querySelectorAll(".pc").forEach((c, k) => { c.addEventListener("mouseenter", () => segs.forEach((g, j) => g.classList.toggle("hot", j === k))); c.addEventListener("mouseleave", () => segs.forEach(g => g.classList.remove("hot"))); });
  s.querySelectorAll(".pc[data-tk],.chip[data-tk]").forEach(c => c.onclick = () => openDrawer(c.dataset.tk));
};

/* ---------- PAPER BOOKS, TRADE & FORECAST (C-20261208-6/7) ---------- */
function tradeLine(p){
  const t = p.trade || {}, f = p.forecast_1m || {};
  if (!t.order && f.exp_return_pct == null) return "";
  let h = "<p><b>Trade</b><br>";
  if (t.order) h += esc(t.order) + " <b>$" + fmt(t.entry_limit) + "</b> · valid " + esc(t.entry_valid_trading_days || "—") + " trading days · " + esc(t.stop_order || "stop") + " <b>$" + fmt(t.stop_loss) + "</b> (" + (t.stop_loss_pct == null ? "—" : (t.stop_loss_pct > 0 ? "+" : "") + t.stop_loss_pct + "%") + ") · review <b>$" + fmt(t.review_level) + "</b> — re-check thesis, not an automatic sell";
  if (f.exp_return_pct != null) h += "<br><b>Forecast 1m</b> exp <b>" + (f.exp_return_pct > 0 ? "+" : "") + f.exp_return_pct + "%</b> · 80% interval " + f.p10_pct + "% … " + f.p90_pct + "% · P(beat SPY) " + (f.p_beat_spy == null ? "—" : (f.p_beat_spy * 100).toFixed(1) + "%") + " <span class=\"mut\">(graded at month end)</span>";
  return h + "</p>";
}
RENDER.books = s => {
  const PB = D.paper_books || {}, PBK = PB.books || {}, BL = D.books_live || {}, BLB = BL.books || {}, BLM = BL.meta || {};
  const LS = D.long_short || {}, TR = D.trade_rules || {}, FP = D.forecast_1m_portfolio || {};
  const pc = v => v == null ? "—" : (v > 0 ? "+" : "") + Number(v).toFixed(2) + "%";
  let h = '<h2>Paper books · <span class="g">trade &amp; forecast</span></h2><p class="lede">Display only — the engine owns the books (engine/paper_books.py). Live marks from monthly_recommendations/' + esc(BLM.month || pm.month || "") + '.books.json as of <b>' + esc(BLM.as_of || "—") + '</b> (entry ' + esc(BLM.entry_date || PB.entry_date || "") + ', updated ' + esc(BLM.updated_at || "—") + '). Plan book ' + pc(BLM.main_book_pct) + ' vs SPY ' + pc(BLM.spy_pct) + '.</p>';
  const order = ["sleeves_30_70","momentum_top12","engine_no_ai","main_with_stops","long_short_130_30","ew_universe"];
  const names = order.filter(n => PBK[n] || BLB[n]).concat(Object.keys(PBK).filter(n => order.indexOf(n) < 0));
  h += '<div class="card reveal"><h3>Books compared · return / max drawdown</h3><table class="tbl"><tr><th>Book</th><th class="num">Return</th><th class="num">Max DD</th><th class="num">Gross</th><th class="num">Positions</th><th class="num">Stopped</th><th>Notes</th></tr>' + names.map(n => {
    const live = BLB[n] || {}, def = PBK[n] || {};
    let note = esc(def.desc || "");
    if (live.sleeve_dd){ const sd = live.sleeve_dd; note += "<br>Sleeves: conservative " + pc(sd.conservative && sd.conservative.return_pct) + " / aggressive " + pc(sd.aggressive && sd.aggressive.return_pct) + " · DD ratio " + (sd.dd_ratio == null ? "—" : Number(sd.dd_ratio).toFixed(2)) + " (test ≤0.60: " + (sd.dd_test_pass == null ? "—" : (sd.dd_test_pass ? "PASS" : "FAIL")) + ")"; }
    if (n === "engine_no_ai") note += "<br>Main − engine_no_ai = what the AI review adds, measured live (card below).";
    if (def.conservative_pct != null) note += "<br>Conservative sleeve " + esc(def.conservative_pct) + "% / aggressive " + (100 - def.conservative_pct) + "% (±10 flex recorded in raw_data/sleeve_flex.json when used)";
    return '<tr><td class="tk">' + esc(n) + '</td><td class="num ' + cls(live.return_pct) + '">' + pc(live.return_pct) + '</td><td class="num ' + cls(live.max_drawdown_pct) + '">' + pc(live.max_drawdown_pct) + '</td><td class="num">' + (live.gross == null ? "—" : Number(live.gross).toFixed(2) + "×") + '</td><td class="num">' + esc(live.n_positions != null ? live.n_positions : def.n) + '</td><td class="num">' + esc(live.n_stopped != null ? live.n_stopped : "—") + '</td><td style="font-size:12.5px;color:#c9d2ee">' + note + '</td></tr>';
  }).join("") + '</table>' + (PB.note ? '<div class="mut" style="font-size:12px;margin-top:8px">' + esc(PB.note) + '</div>' : '') + '</div>';
  const enaDef = PBK.engine_no_ai || {}, enaLive = BLB.engine_no_ai || {}, enaPos = enaDef.positions || [];
  const aiDiff = (BLM.main_book_pct != null && enaLive.return_pct != null) ? BLM.main_book_pct - enaLive.return_pct : null;
  if (enaPos.length || aiDiff != null) {
    const mainT = positions.map(p => p.ticker), enaT = enaPos.map(p => p.ticker);
    const onlyMain = mainT.filter(t => enaT.indexOf(t) < 0), onlyEna = enaT.filter(t => mainT.indexOf(t) < 0);
    const wpa = {}; enaPos.forEach(p => { wpa[p.ticker] = p.weight; });
    const chipE = (t, w) => '<span class="chip click" data-tk="' + esc(t) + '">' + esc(t) + (w == null ? "" : " " + (w * 100).toFixed(1) + "%") + '</span>';
    h += '<div class="card reveal"><h3>What the AI review adds · main − engine_no_ai</h3><p class="lede" style="margin:0 0 10px"><b>engine_no_ai</b>: top 12 by the quant composite before AI conviction, equal weight (no AI review). Main book minus engine_no_ai = what the AI review adds, measured live (per C-20261208-14). ' + (aiDiff == null ? "No live pair to diff yet." : "At the live mark as of <b>" + esc(BLM.as_of || "—") + "</b>: main " + pc(BLM.main_book_pct) + " − engine_no_ai " + pc(enaLive.return_pct) + " = <b>" + (aiDiff > 0 ? "+" : "") + Number(aiDiff).toFixed(2) + " pp</b> — one mark is not a score; falsification is at the 12-month early-warning check, net of costs (PORTFOLIO_PLAN §7). The learner also logs llm_conviction IC monthly (n=30 candidates, per C-20261208-14).") + '</p>' + (enaPos.length ? '<div style="margin-bottom:8px"><span class="mut" style="font-size:12px">engine_no_ai positions: </span>' + enaPos.map(p => chipE(p.ticker, p.weight)).join("") + '</div><div><span class="mut" style="font-size:12px">Overlap with main: ' + mainT.filter(t => enaT.indexOf(t) >= 0).length + '/' + mainT.length + ' · only in main: </span>' + (onlyMain.length ? onlyMain.map(t => chipE(t, null)).join("") : '<span class="mut">—</span>') + '<span class="mut" style="font-size:12px"> · only in engine_no_ai: </span>' + (onlyEna.length ? onlyEna.map(t => chipE(t, wpa[t])).join("") : '<span class="mut">—</span>') + '</div>' : "") + '</div>';
  }
  h += '<div class="card reveal"><h3>Per-position trade &amp; 1-month forecast · plan as of ' + esc(pm.asof || "") + '</h3><div style="margin-bottom:8px">' + (TR.entry ? '<span class="chip">entry <b>' + esc(TR.entry) + '</b></span>' : '') + (TR.stop ? '<span class="chip">stop <b>' + esc(TR.stop) + '</b></span>' : '') + (TR.take_profit ? '<span class="chip">take-profit <b>' + esc(TR.take_profit) + '</b></span>' : '') + (FP.exp_return_pct != null ? '<span class="chip">portfolio exp 1m <b>' + pc(FP.exp_return_pct) + '</b></span>' : '') + '</div><table class="tbl"><tr><th>Ticker</th><th>Order</th><th class="num">Entry limit</th><th class="num">Stop</th><th class="num">Review</th><th class="num">Exp 1m</th><th class="num">80% interval</th><th class="num">P(beat SPY)</th></tr>' +
    positions.map(p => { const t = p.trade || {}, f = p.forecast_1m || {};
      return '<tr class="rw" data-tk="' + esc(p.ticker) + '"><td class="tk">' + esc(p.ticker) + '</td><td>' + esc(t.order || "—") + (t.stop_order ? '<div class="mut" style="font-size:11px">' + esc(t.stop_order) + '</div>' : '') + '</td><td class="num">$' + fmt(t.entry_limit) + '<div class="mut" style="font-size:11px">valid ' + esc(t.entry_valid_trading_days || "—") + 'd</div></td><td class="num">$' + fmt(t.stop_loss) + '<div class="mut" style="font-size:11px">' + (t.stop_loss_pct == null ? "" : (t.stop_loss_pct > 0 ? "+" : "") + t.stop_loss_pct + "%") + '</div></td><td class="num">$' + fmt(t.review_level) + '</td><td class="num ' + cls(f.exp_return_pct) + '">' + pc(f.exp_return_pct) + '</td><td class="num">' + (f.p10_pct == null ? "—" : f.p10_pct + "% … " + f.p90_pct + "%") + '</td><td class="num">' + (f.p_beat_spy == null ? "—" : (f.p_beat_spy * 100).toFixed(1) + "%") + '</td></tr>'; }).join("") + '</table><div class="mut" style="font-size:12px;margin-top:8px">Forecasts graded at month end (interval coverage, pinball loss, Brier). Review level = re-check the thesis, not an automatic sell.</div></div>';
  if ((LS.shorts || []).length){
    h += '<div class="card reveal"><h3>Long/short 130/30 · ' + esc(LS.name || "") + '</h3><p class="lede" style="margin:0 0 10px">' + esc(LS.construction || "") + (LS.expected_month_return_pct != null ? ' Expected month return ' + pc(LS.expected_month_return_pct) + '.' : '') + '</p><table class="tbl"><tr><th>Short</th><th class="num">Weight</th><th class="num">Entry limit</th><th class="num">Cover stop</th><th>Why</th></tr>' +
      LS.shorts.map(x => '<tr class="rw" data-tk="' + esc(x.ticker) + '"><td class="tk">' + esc(x.ticker) + '</td><td class="num">' + (x.weight == null ? "—" : (x.weight * 100).toFixed(1) + "%") + '</td><td class="num">$' + fmt(x.entry_limit) + '</td><td class="num">$' + fmt(x.stop_loss) + '<div class="mut" style="font-size:11px">' + esc(x.stop_order || "") + '</div></td><td style="font-size:12.5px;color:#c9d2ee">' + esc(x.why || "") + '</td></tr>').join("") + '</table>' +
      '<div style="margin-top:10px"><span class="mut" style="font-size:12px">Longs (main plan scaled ' + esc(LS.long_gross || "1.3") + '×): </span>' + (LS.longs || []).map(x => '<span class="chip click" data-tk="' + esc(x.ticker) + '">' + esc(x.ticker) + " " + (x.weight == null ? "" : (x.weight * 100).toFixed(1) + "%") + '</span>').join("") + '</div>' +
      (LS.evidence ? '<div class="mut" style="font-size:12px;margin-top:8px">' + esc(LS.evidence) + '</div>' : '') + '</div>';
  }
  s.innerHTML = h;
  s.querySelectorAll("[data-tk]").forEach(c => c.onclick = () => openDrawer(c.dataset.tk));
};

/* ---------- SUMMARY (Claude 2026-12-08) ---------- */
RENDER.summary = s => {
  const SM = D.summary || {}, TRK = SM.tracking || {}, BM = TRK.benchmarks_pct || {};
  const BL = D.books_live || {}, BLB = BL.books || {}, BLM = BL.meta || {}, LS = D.long_short || {}, FP = D.forecast_1m_portfolio || {};
  const pc = v => v == null || isNaN(v) ? "—" : (v > 0 ? "+" : "") + Number(v).toFixed(2) + "%";
  const pcc = v => '<span class="' + cls(v) + '">' + pc(v) + '</span>';
  const created = String(SM.created_at || "");
  const fromReplan = created >= "2026-12-10";
  const today = String(D.generated || "").slice(0, 10);
  let h = '<h2>What Stocky built · <span class="g">summary &amp; current picks</span></h2><p class="lede">Stocky moved to low capacity on 8 Dec 2026. This tab records what it and the Claude threads built, what is live in the simulation now, and what still runs on its own. Paper simulation only: nothing here places trades or is investment advice.</p>';

  // ---- current recommendation ----
  h += '<div class="card glow reveal"><h3>Current recommendation · ' + esc(SM.month || "") + ' monthly pick set</h3>';
  h += '<div class="sumban' + (fromReplan ? ' ok' : '') + '"><span class="ic">' + (fromReplan ? '●' : '!') + '</span><div>' +
    (fromReplan
      ? '<b>New pick set.</b> Built ' + esc(created.replace("T", " ")) + ' by the funding-day re-plan (prices as of ' + esc(SM.asof || "") + '). The previous set is archived in monthly_recommendations/_superseded/.'
      : '<b>No new weekly or monthly pick set yet.</b> The live set is the December plan: prices as of <b>' + esc(SM.asof || "") + '</b>, built ' + esc(created.replace("T", " ")) + ' under model v4 (max expected monthly return). There is no weekly pick list: the Monday job only refreshes signals, and weekly reviews can only trim (±2pp), never add names. <b>Next new set:</b> the funding-day re-plan, scheduled for <b>Thu 10 Dec 2026, 08:00 Israel time</b> (fresh prices, model v5 weights). After that, the monthly run on <b>1 Jan 2027, 08:00</b>.') +
    '</div></div>';
  const ls3 = LS.expected_month_return_pct;
  h += '<div class="skpis">' +
    '<div><b class="' + cls(FP.exp_return_pct) + '">' + pc(FP.exp_return_pct) + '</b><span>Forecast, 1 month (long book)</span></div>' +
    '<div><b class="' + cls(ls3) + '">' + pc(ls3) + '</b><span>Forecast, 1 month (130/30)</span></div>' +
    '<div><b class="' + cls(TRK.pnl_pct) + '">' + pc(TRK.pnl_pct) + '</b><span>Live since entry · ' + esc(TRK.as_of || "—") + '</span></div>' +
    '<div><b class="' + cls(BM.SPY) + '">' + pc(BM.SPY) + '</b><span>SPY same period</span></div>' +
    '<div><b class="' + cls(BM.TECH100) + '">' + pc(BM.TECH100) + '</b><span>TECH100 same period</span></div>' +
    '<div><b>' + money(TRK.value) + '</b><span>Paper value of ' + money(TRK.capital || pm.capital) + '</span></div></div>';
  h += '<div style="overflow-x:auto"><table class="tbl"><tr><th>Long</th><th class="num">Weight</th><th class="num">Entry (fill)</th><th class="num">Buy limit</th><th class="num">Stop-loss</th><th class="num">Review</th><th class="num">Forecast 1m</th><th class="num">80% range</th><th class="num">P(beat SPY)</th><th class="num">Last</th><th class="num">Live P&amp;L</th><th>Room to stop</th></tr>' +
    (SM.positions || []).map(p => {
      const lv = p.live || {}, last = lv.last;
      let room = '—';
      if (last != null && p.stop != null && p.entry != null && p.entry > p.stop){
        const k = Math.max(0, Math.min(1, (last - p.stop) / (p.entry - p.stop)));
        room = '<span class="stopbar" title="stop $' + fmt(p.stop) + ' · entry $' + fmt(p.entry) + '"><i style="left:' + (k * 100).toFixed(0) + '%;background:' + (k < .35 ? '#ff5c7a' : '#34f5a4') + '"></i></span> <span class="mono mut" style="font-size:11px">' + ((last / p.stop - 1) * 100).toFixed(1) + '% above</span>';
      }
      return '<tr class="rw" data-tk="' + esc(p.ticker) + '" title="' + esc((p.catalyst ? "Catalyst: " + p.catalyst : "") + (p.risk ? "\nRisk: " + p.risk : "")) + '"><td class="tk" style="color:' + (COLOR[p.ticker] || "#fff") + '">' + esc(p.ticker) + '</td><td class="num">' + (p.w == null ? "—" : (p.w * 100).toFixed(1) + "%") + '</td><td class="num">$' + fmt(p.entry) + '<div class="mut" style="font-size:11px">' + esc(p.shares) + ' sh</div></td><td class="num">$' + fmt(p.limit) + '</td><td class="num dn">$' + fmt(p.stop) + '<div class="mut" style="font-size:11px">' + (p.stop_pct == null ? "" : p.stop_pct + "%") + '</div></td><td class="num">$' + fmt(p.review) + '</td><td class="num ' + cls(p.exp) + '">' + pc(p.exp) + '</td><td class="num">' + (p.p10 == null ? "—" : p.p10 + "% … +" + p.p90 + "%") + '</td><td class="num">' + (p.pbeat == null ? "—" : (p.pbeat * 100).toFixed(0) + "%") + '</td><td class="num">' + (last == null ? "—" : "$" + fmt(last)) + '</td><td class="num">' + pcc(lv.pnl_pct) + '</td><td>' + room + '</td></tr>';
    }).join("") + '</table></div>';
  if ((LS.shorts || []).length){
    h += '<h3 style="margin-top:18px">Short leg · 130/30 paper book</h3><div style="overflow-x:auto"><table class="tbl"><tr><th>Short</th><th class="num">Weight</th><th class="num">Sell-short limit</th><th class="num">Cover stop</th><th>Why</th></tr>' +
      LS.shorts.map(x => '<tr class="rw" data-tk="' + esc(x.ticker) + '"><td class="tk dn">' + esc(x.ticker) + '</td><td class="num">' + (x.weight == null ? "—" : (x.weight * 100).toFixed(1) + "%") + '</td><td class="num">$' + fmt(x.entry_limit) + '</td><td class="num">$' + fmt(x.stop_loss) + '</td><td style="font-size:12.5px;color:#c9d2ee">' + esc(x.why || "") + '</td></tr>').join("") + '</table></div>';
  }
  h += '<div class="mut" style="font-size:12px;margin-top:10px">Buy limit = last close + 0.25 daily sigma, good for 3 trading days. Stop-loss = 2 × one-month sigma, clamped to 8–30%. Review level = re-check the thesis, not an automatic sell. No take-profit (the backtest showed take-profits cut return). Forecasts are graded at month end. Hover a row for its catalyst and risk; click it for the company drawer.</div></div>';

  // ---- paper books scoreboard ----
  const order = [["main", null, "Main plan (max-return)"], ["main_with_stops"], ["engine_no_ai"], ["momentum_top12"], ["sleeves_30_70"], ["long_short_130_30"], ["ew_universe"]];
  const rows = order.map(([n, v, label]) => [label || n, n === "main" ? (BLM.main_book_pct == null ? null : BLM.main_book_pct / 100) : (BLB[n] && BLB[n].return_pct != null ? BLB[n].return_pct / 100 : null), n === "main"]).filter(r => r[1] != null);
  const best = rows.slice().sort((a, b) => b[1] - a[1])[0];
  rows.push(["SPY", BLM.spy_pct == null ? null : BLM.spy_pct / 100, false]);
  const ai = (BLM.main_book_pct != null && BLB.engine_no_ai && BLB.engine_no_ai.return_pct != null) ? BLM.main_book_pct - BLB.engine_no_ai.return_pct : null;
  const sd = (BLB.sleeves_30_70 || {}).sleeve_dd || {};
  h += '<div class="row r2"><div class="card reveal"><h3>Paper books race · entry ' + esc(BLM.entry_date || "") + ' → ' + esc(BLM.as_of || "—") + '</h3>' + race(rows) +
    '<ul class="ul" style="margin-top:14px">' +
    '<li>Best paper book so far: <b>' + esc(best ? best[0] : "—") + '</b> (' + (best ? pct(best[1]) : "—") + ').</li>' +
    (ai == null ? '' : '<li>AI review effect (main − no-AI control): <b class="' + cls(ai) + '">' + (ai > 0 ? "+" : "") + ai.toFixed(2) + ' pp</b>. One week is noise; the test is the 12-month check.</li>') +
    (sd.dd_ratio == null ? '' : '<li>30/70 sleeves drawdown test: ratio ' + Number(sd.dd_ratio).toFixed(2) + ' vs limit 0.60 → <b class="' + (sd.dd_test_pass ? "up" : "dn") + '">' + (sd.dd_test_pass ? "PASS" : "FAIL so far") + '</b>.</li>') +
    '<li>DP decision (8 Dec): track the max-return book and the 30/70 sleeves side by side and choose after about 3 months (around March 2027).</li></ul></div>';
  h += '<div class="card reveal"><h3>Honest read · first week</h3><ul class="ul">' +
    (fromReplan ? '' : '<li>The December book is concentrated in semis, memory and storage (MU, SNDK, WDC, STX, AMD, MRVL, ASX, LITE) because v4 removed the correlation penalty and cluster caps to maximise expected return. That made it fall harder than the market in the early-December chip selloff (SOXX ' + pc(BM.SOXX) + ').</li>') +
    '<li>The engine’s own 1-month forecast is modest (' + pc(FP.exp_return_pct) + ') with wide ranges (roughly −40% to +50% per name), so a bad first week is within the expected spread, not a verdict.</li>' +
    (fromReplan ? '' : '<li>Catalysts on the plan’s own watchlist: the Fed meeting on 8–9 Dec and MU earnings on 17 Dec.</li>') +
    '<li>The strategy has pre-set ways to be proven wrong: losing to SPY / the equal-weight universe over 36 months (warning check at 12), losing to the plain momentum shadow, or the AI review failing to beat the no-AI control.</li>' +
    '</ul>' + (SM.rationale ? '<details><summary>Engine rationale for this month</summary><p style="color:#c9d2ee;font-size:12.8px">' + esc(SM.rationale) + '</p></details>' : '') + '</div></div>';

  // ---- latest findings ----
  const LF = SM.latest_findings || [];
  if (LF.length){
    h += '<div class="card reveal"><h3>Latest findings on the picks · last 10 days</h3><p class="lede" style="margin:0 0 12px">Newest sourced facts from Stocky’s research lanes on each long and short (CONFIRMED = filing or company release; REPORTED = two independent outlets). Up to two distinct items per name, newest first. Click a ticker for the full drawer.</p><div class="row r2">' +
      LF.map(f => '<div style="border:1px solid var(--line);border-radius:14px;padding:12px 14px;background:rgba(255,255,255,.025)"><div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:6px"><span class="tk chip click" data-tk="' + esc(f.ticker) + '" style="font-weight:800">' + esc(f.ticker) + '</span><span class="mut mono" style="font-size:11px">' + esc(f.n) + ' recent claims</span></div>' +
        f.items.map(it => '<div style="font-size:12.6px;color:#c9d2ee;margin:7px 0;line-height:1.45"><span class="pill ' + (it.tier === "CONFIRMED" ? "p-in" : "p-core") + '" style="margin-right:6px">' + esc(it.tier) + '</span><span class="mono mut" style="font-size:11px">' + esc(it.d) + '</span> ' + esc(it.t) + (/^https?:\/\//.test(it.u || "") ? ' <a href="' + esc(it.u) + '" target="_blank" rel="noopener" style="color:var(--cy);font-size:11px">source ↗</a>' : '') + '</div>').join("") + '</div>').join("") + '</div></div>';
  }

  // ---- timeline ----
  const EV = [
    ["4 Dec", "First December plan", "v1 built from a 100-ticker universe; tracked one day (+2.19%) before being replaced."],
    ["5 Dec", "Data audit and plan v2", "Universe expanded to 166 companies with a full data audit; a premature January plan Stocky wrote by hand was archived."],
    ["6 Dec", "Model v4: maximum expected return", "Per DP, the correlation penalty and cluster caps were removed; the December plan was re-issued on 4 Dec prices (the live set)."],
    ["7 Dec", "Stocky’s Master Plan v2", "100 hourly enrichment lanes writing sourced, tier-tagged deep dives; universe expansion waves to 306 names; SQLite DB and viewer v1."],
    ["8 Dec", "Claude review: B−, then fixes (plan v2.1)", "Removed stale cluster-cap rules, switched benchmarks to SPY + equal-weight universe, 36-month falsification with a 12-month early warning, universe frozen at ~306 until 3 months of live signal data exist."],
    ["8 Dec", "Entry, stop-loss and forecast per pick", "Every pick has a buy limit, a stop-loss, a review level and a 1-month forecast with an 80% range, graded at month end."],
    ["8 Dec", "Paper books, including 130/30 long/short", "Six books tracked daily: main with stops, 30/70 sleeves, momentum shadow, no-AI control, 130/30 long/short (6 shorts with cover-stops), equal-weight universe."],
    ["8 Dec", "Analyst signal swap (model v5, next build)", "Point-in-time study over 59 months: analyst upside had no edge (IC −0.02) and was cut from 22% to 5%; analyst target revisions (IC +0.03, not yet significant) now carry 17%."],
    ["8 Dec", "AI conviction gets a control", "The 30% AI-conviction weight can’t be backtested honestly, so the no-AI paper book measures what it adds, live. Run-to-run repeatability: rank correlation 0.68–0.92."],
    ["8 Dec", "Foreign listings rule", "USD-priced ADRs only, with 3-month average daily volume ≥ $20M; never local suffixed tickers."],
    ["8 Dec", "Stocky’s notes feed the picks", "Up to 2 recent CONFIRMED/REPORTED facts per candidate go into the AI review; 10,900+ sourced claims and falsifiable tests are in the DB."],
    ["8 Dec", "Viewer v2 and speed fix", "Neon redesign with charts, company drawer and supply-chain network; removed the animated blur that made it slow."],
    ["8 Dec", "Rebuild kit on GitHub", "Everything needed to rebuild the bot is synced to DavidPeleg6/stock-bot."]
  ];
  h += '<div class="row r21"><div class="card reveal"><h3>Timeline · what got built</h3><div class="tl">' + EV.map(([d, t, x]) => '<div class="ev"><div class="d">' + esc(d) + ' 2026</div><div class="t">' + esc(t) + '</div><div class="x">' + esc(x) + '</div></div>').join("") + '</div></div>';
  h += '<div><div class="card reveal"><h3>By the numbers</h3><div class="skpis" style="grid-template-columns:1fr 1fr">' +
    '<div><b>' + cnt(D.uni_count || 0) + '</b><span>tickers tracked</span></div>' +
    '<div><b>' + cnt((D.graph || {}).edges || 0) + '</b><span>supply-chain links</span></div>' +
    '<div><b>' + cnt((D.claims || {}).total || 0) + '</b><span>sourced claims</span></div>' +
    '<div><b>' + cnt(((D.coverage || {}).pct) || 0, {dec: 1, suf: "%"}) + '</b><span>deep-dive coverage</span></div>' +
    '<div><b>6</b><span>paper books</span></div><div><b>v5</b><span>model for next build</span></div></div></div>';
  h += '<div class="card reveal"><h3>Still runs on its own</h3><ul class="ul">' +
    '<li>Daily prices, tracking and stop checks: Tue–Sat 07:00</li>' +
    '<li>Intraday alerts: Mon–Fri 17:30 and 21:30</li>' +
    '<li>Weekly signal refresh: Mon 08:00 (no new picks)</li>' +
    '<li><b>Funding-day re-plan: Thu 10 Dec 08:00</b></li>' +
    '<li>Monthly close → learn → new plan: 1st of the month, 08:00</li>' +
    '<li>Supervisor and this page’s rebuild: every 20–40 min</li></ul><div class="mut" style="font-size:11.5px;margin-top:8px">Times are Israel time, from the Hermes cron setup as of 8 Dec. All of these except the supervisor are plain scripts, so they keep running even with Stocky at low capacity, as long as the PC and Hermes scheduler are on.</div></div>';
  h += '<div class="card reveal"><h3>Open questions</h3><ul class="ul">' +
    '<li>Max-return book vs 30/70 sleeves: decide around March 2027.</li>' +
    '<li>Does AI conviction add anything? Watch main vs no-AI control.</li>' +
    '<li>Universe growth stays frozen at ~306 until 3 months of live signal data.</li>' +
    '<li>Learner starts moving weights only after 3 months of live IC.</li></ul></div></div></div>';

  s.innerHTML = h;
  s.querySelectorAll("[data-tk]").forEach(c => c.onclick = () => openDrawer(c.dataset.tk));
};

/* ---------- DECISIONS ---------- */
RENDER.decisions = s => {
  const dc = CAL.decisions || {}; const nIn = dc.in != null ? dc.in : decisions.filter(d => d.decision === "IN").length, nEx = dc.out_excluded != null ? dc.out_excluded : decisions.filter(d => d.decision === "OUT_EXCLUDED").length, nNs = dc.out_not_selected != null ? dc.out_not_selected : decisions.filter(d => d.decision === "OUT_NOT_SELECTED").length, tot = dc.total != null ? dc.total : decisions.length;
  let h = '<h2>Who made the cut, and <span class="g">why</span></h2><p class="lede">One row per candidate considered, from DB decisions (plan_candidates + plan_positions + plan_excluded). IN shows engine thesis/catalyst/risk verbatim; OUT_EXCLUDED shows the gate reason; OUT_NOT_SELECTED = not in positions and not in excluded_by_conviction. Read-only display of the engine plan — no allocations are made here.' + (decisions.some(d => d.scores && d.scores.target_revision != null) ? "" : " Scores include target_revision only when the plan provides it (model_config v5) — the current plan predates it, so target rev shows —.") + '</p>';
  h += '<div class="row r12"><div class="card glow reveal"><h3>Selection funnel</h3><div class="funnel">' +
    [[tot, "candidates considered", "linear-gradient(90deg,rgba(34,211,238,.35),rgba(167,139,250,.35))", 100], [nIn, "IN · selected", "linear-gradient(90deg,rgba(52,245,164,.4),rgba(34,211,238,.3))", 30 + 70 * nIn / (tot || 1)], [nEx, "OUT · excluded by conviction gate", "linear-gradient(90deg,rgba(255,92,122,.4),rgba(244,114,182,.3))", 30 + 70 * nEx / (tot || 1)], [nNs, "OUT · not selected", "linear-gradient(90deg,rgba(251,191,36,.35),rgba(251,146,60,.25))", 30 + 70 * nNs / (tot || 1)]]
      .map(([n, l, bg, w]) => '<div class="f" data-w="' + w + '%" style="width:20%;background:' + bg + ';border:1px solid var(--line2)"><span>' + esc(l) + '</span><b>' + cnt(n) + '</b></div>').join("") + '</div></div>';
  h += '<div class="card reveal"><h3>Composite vs conviction · bubble = weight</h3><div id="scat"></div></div></div>';
  h += '<div class="card reveal"><div class="toolbar"><span class="chip click on" data-f="ALL">All <span class="n">' + decisions.length + '</span></span><span class="chip click" data-f="IN">IN <span class="n">' + nIn + '</span></span><span class="chip click" data-f="OUT_EXCLUDED">Excluded <span class="n">' + nEx + '</span></span><span class="chip click" data-f="OUT_NOT_SELECTED">Not selected <span class="n">' + nNs + '</span></span><span class="mut" style="font-size:12px;margin-left:auto">click a row to expand</span></div><div style="overflow-x:auto"><table class="tbl" id="dtbl"></table></div></div>';
  // step-12 dossiers (DB: imp_position_decision_page) — structural read-out only
  const dps = (D.decision_pages || []).slice().sort((a, b) => (a.rank || 0) - (b.rank || 0));
  if (dps.length){
    const fw = x => x == null ? '—' : (x ? '<b class="up">OK</b>' : '<b class="dn">BREACH</b>');
    const nn = x => x == null ? '—' : x.toLocaleString();
    const pv = x => x == null ? '—' : (x > 0 ? '+' : '') + x.toFixed(1) + '%';
    const sha = (dps[0].plan_sha256 || '').slice(0, 16);
    h += '<div class="card reveal"><h3>Position decision dossiers · DB view <code>imp_position_decision_page</code> (' + dps.length + ')</h3><p class="lede" style="margin:0 0 10px">One row per position, 1:1, pinned to plan snapshot sha256 <span class="mono">' + esc(sha) + '…</span> (verbatim engine payloads). Structural read-out only: no stance, score, weight, driver label or severity is recomputed here — the engine owns the plan.</p><div style="overflow-x:auto"><table class="tbl"><tr><th>#</th><th>Ticker</th><th>Decision</th><th class="num">Firewall OK</th><th class="num">T2 2 domains</th><th class="num">Due items</th><th class="num">Overdue</th><th class="num">Claims decayed</th><th class="num">Claims expiring wk</th><th class="num">Ego nodes</th><th class="num">Hop1 / Hop2</th><th class="num">Ego pos / cands</th><th class="num">Waterfall comps (num)</th><th class="num">Return since entry</th><th class="num">Room to stop</th><th class="num">Stop touched</th></tr>' + dps.map(d => '<tr><td class="num">' + esc(d.rank != null ? d.rank : '—') + '</td><td class="tk">' + esc(d.ticker) + '</td><td><span class="pill p-in">' + esc(d.decision) + '</span></td><td class="num">' + fw(d.firewall_ok) + '</td><td class="num">' + (d.t2_two_domains == null ? '—' : (d.t2_two_domains ? 'yes' : 'no')) + '</td><td class="num">' + nn(d.n_due_items) + (d.earliest_due_date ? ' <span class="mut">(' + esc(d.earliest_due_date) + ')</span>' : '') + '</td><td class="num dn">' + nn(d.n_overdue_items) + '</td><td class="num">' + nn(d.n_claims_expired) + ' / ' + nn(d.n_claims_decay) + '</td><td class="num">' + nn(d.n_claims_expiring_week) + '</td><td class="num">' + nn(d.n_ego_nodes) + '</td><td class="num">' + nn(d.n_ego_hop1) + ' / ' + nn(d.n_ego_hop2) + '</td><td class="num">' + nn(d.n_ego_positions) + ' / ' + nn(d.n_ego_candidates) + '</td><td class="num">' + nn(d.n_waterfall_components) + ' (' + nn(d.n_numeric_components) + ')</td><td class="num ' + cls(d.return_since_entry) + '">' + pv(d.return_since_entry) + '</td><td class="num">' + (d.distance_to_stop_pct == null ? '—' : d.distance_to_stop_pct.toFixed(1) + '%') + '</td><td class="num">' + (d.stop_touched_since_entry ? '<b class="dn">yes</b>' : 'no') + '</td></tr>').join('') + '</table></div><div class="mut" style="font-size:12px;margin-top:8px">Claims decayed/expiring: query-time decay from half-life, never stored. Ego: depth-≤2 traversal from the position node over imp_edges — topology only (multi-edge fanout included, not economic exposure). Waterfall: verbatim scores_json components with value_kind (num/bool/str/null); text and flag dates never masquerade as scores. ' + (dps[0].latest_date ? 'Latest mark ' + esc(dps[0].latest_date) + (dps[0].latest_close != null ? ' close $' + dps[0].latest_close.toFixed(2) : '') : '') + '. Due/overdue counts are pre-aggregated by the view; no new arithmetic here.</div></div>';
  }
  s.innerHTML = h;
  // scatter
  const W = 640, H = 330, pl = 40, pb = 30; const xs = decisions.map(d => d.composite).filter(v => v != null), ys = decisions.map(d => d.conviction).filter(v => v != null);
  const xmn = Math.min(...xs, 0), xmx = Math.max(...xs, 1), ymn = Math.min(...ys, -0.4), ymx = Math.max(...ys, 0.8);
  const X = v => pl + (v - xmn) / ((xmx - xmn) || 1) * (W - pl - 16), Y = v => 12 + (1 - (v - ymn) / ((ymx - ymn) || 1)) * (H - 12 - pb);
  const col = d => d.decision === "IN" ? "#34f5a4" : d.decision === "OUT_EXCLUDED" ? "#ff5c7a" : "#fbbf24";
  let g = '<svg viewBox="0 0 ' + W + ' ' + H + '" style="width:100%;height:auto">';
  for (let k = 0; k <= 4; k++){ const yv = ymn + (ymx - ymn) * k / 4, xv = xmn + (xmx - xmn) * k / 4; g += '<line x1="' + pl + '" x2="' + W + '" y1="' + Y(yv) + '" y2="' + Y(yv) + '" stroke="rgba(140,170,255,.07)"/><text x="' + (pl - 6) + '" y="' + (Y(yv) + 3) + '" text-anchor="end" fill="#5b6687" font-size="9.5" font-family="Consolas,monospace">' + yv.toFixed(2) + '</text><text x="' + X(xv) + '" y="' + (H - 10) + '" text-anchor="middle" fill="#5b6687" font-size="9.5" font-family="Consolas,monospace">' + xv.toFixed(2) + '</text>'; }
  if (ymn < 0.2 && ymx > 0.2) g += '<line x1="' + pl + '" x2="' + W + '" y1="' + Y(0.2) + '" y2="' + Y(0.2) + '" stroke="#ff5c7a" stroke-dasharray="4 4" opacity=".6"/><text x="' + (W - 4) + '" y="' + (Y(0.2) - 5) + '" text-anchor="end" fill="#ff5c7a" font-size="10" font-family="Consolas,monospace">funding floor +0.20</text>';
  g += '<text x="' + (W / 2) + '" y="' + (H) + '" text-anchor="middle" fill="#8d98b8" font-size="10" font-family="Consolas,monospace">composite →</text>';
  decisions.forEach((d, i) => { if (d.composite == null || d.conviction == null) return; const r = 5 + Math.sqrt((d.weight || 0) * 100) * 3.2; g += '<g class="dot" data-i="' + i + '" style="cursor:pointer"><circle cx="' + X(d.composite) + '" cy="' + Y(d.conviction) + '" r="' + r + '" fill="' + col(d) + '" fill-opacity=".22" stroke="' + col(d) + '" stroke-width="1.5" style="transform-origin:' + X(d.composite) + 'px ' + Y(d.conviction) + 'px;animation:pop .6s ' + (i * 25) + 'ms both"/><text x="' + X(d.composite) + '" y="' + (Y(d.conviction) - r - 3) + '" text-anchor="middle" fill="#c9d2ee" font-size="9.5" font-family="Consolas,monospace" opacity="' + (d.decision === "IN" || d.ticker === "NVDA" ? 1 : 0) + '">' + esc(d.ticker) + '</text></g>'; });
  g += '</svg><style>@keyframes pop{from{transform:scale(0)}to{transform:scale(1)}}.dot:hover circle{fill-opacity:.6}.dot:hover text{opacity:1}</style>';
  $("scat").innerHTML = g;
  $("scat").querySelectorAll(".dot").forEach(el => { const d = decisions[+el.dataset.i]; bindTip(el, () => '<b>' + esc(d.ticker) + '</b> <span class="pill ' + (d.decision === "IN" ? "p-in" : d.decision === "OUT_EXCLUDED" ? "p-ex" : "p-ns") + '">' + esc(d.decision) + '</span><br>composite ' + fmt(d.composite0) + ' → ' + fmt(d.composite) + '<br>conviction ' + fmt(d.conviction) + (d.weight != null ? ' · weight ' + (d.weight * 100).toFixed(1) + '%' : '') + '<br>return <span class="' + cls(d.return) + '">' + pct(d.return) + '</span>'); el.onclick = () => openDrawer(d.ticker); });
  // table
  let filt = "ALL", sk = "rank", sd = 1; const open = {};
  const testsOf = tk => (O.tests || []).filter(t => t.ticker === tk);
  const cols = [["rank", "#", 1], ["ticker", "Ticker"], ["decision", "Decision"], ["composite", "Composite0 → Composite", 1], ["conviction", "Conviction", 1], ["weight", "Weight", 1], ["mom", "Scores (mom · spill · qual · upside · tgt rev)"], ["why", "Why (thesis / reason)"], ["return", "Return since entry", 1], ["tests", "Tests"]];
  function draw(){
    const t = $("dtbl"); const rows = decisions.filter(d => filt === "ALL" || d.decision === filt).slice();
    rows.sort((a, b) => { const x = a[sk], y = b[sk]; if (x == null) return 1; if (y == null) return -1; return (x < y ? -1 : x > y ? 1 : 0) * sd; });
    t.innerHTML = '<tr>' + cols.map(([k, l, n]) => '<th data-k="' + k + '" class="' + (n ? "num " : "") + (sk === k ? "sorted" : "") + '">' + esc(l) + (sk === k ? (sd > 0 ? " ▲" : " ▼") : "") + '</th>').join("") + '</tr>' +
      rows.map(d => { const sc = d.scores || {}; const ts = testsOf(d.ticker); const why = d.decision === "IN" ? (d.thesis || "") : (d.reason || "—");
        return '<tr class="rw" data-tk="' + esc(d.ticker) + '"><td class="num">' + esc(d.rank != null ? d.rank : "—") + '</td><td class="tk">' + esc(d.ticker) + '</td><td><span class="pill ' + (d.decision === "IN" ? "p-in" : d.decision === "OUT_EXCLUDED" ? "p-ex" : "p-ns") + '">' + esc(d.decision) + '</span></td><td class="num">' + fmt(d.composite0) + ' → <b>' + fmt(d.composite) + '</b></td><td class="num ' + cls(d.conviction) + '">' + fmt(d.conviction) + '</td><td class="num">' + (d.weight == null ? "—" : (d.weight * 100).toFixed(1) + "%") + '</td><td class="mono" style="font-size:12px">' + [sc.momentum_12_1, sc.customer_spillover, sc.quality, sc.analyst_upside, sc.target_revision].map(v => '<span class="' + (v == null ? "mut" : v >= 0 ? "" : "dn") + '">' + fmt(v) + '</span>').join(" · ") + '</td><td style="min-width:260px;max-width:380px;color:#c9d2ee">' + esc(why.length > 120 ? why.slice(0, 120) + "…" : why) + '</td><td class="num ' + cls(d.return) + '">' + pct(d.return) + '</td><td style="font-size:11.5px">' + (ts.length ? ts.map(x => '<span class="pill p-pend">' + esc(x.status) + '</span> <span class="mut">' + esc(x.check_date || "—") + '</span>').join("<br>") : "—") + '</td></tr>' +
          (open[d.ticker] ? '<tr class="det"><td></td><td colspan="9">' + (d.decision === "IN" ? '<b class="mono" style="color:var(--cy)">THESIS</b> ' + esc(d.thesis || "") + (d.catalyst ? '<br><b class="mono" style="color:var(--cy)">CATALYST</b> ' + esc(d.catalyst) : "") + (d.risk ? '<br><b class="mono" style="color:var(--pk)">RISK</b> ' + esc(d.risk) : "") : '<b class="mono" style="color:var(--pk)">REASON</b> ' + esc(d.reason || "—")) + ' <span class="btn" data-open="' + esc(d.ticker) + '" style="margin-left:8px">Details ↗</span></td></tr>' : ""); }).join("");
    t.querySelectorAll("th").forEach(th => th.onclick = () => { const k = th.dataset.k; if (k === "mom" || k === "why" || k === "tests") return; if (sk === k) sd *= -1; else { sk = k; sd = 1; } draw(); });
    t.querySelectorAll("tr.rw").forEach(r => r.onclick = () => { open[r.dataset.tk] = !open[r.dataset.tk]; draw(); });
    t.querySelectorAll("[data-open]").forEach(b => b.onclick = e => { e.stopPropagation(); openDrawer(b.dataset.open); });
  }
  s.querySelectorAll("[data-f]").forEach(c => c.onclick = () => { filt = c.dataset.f; s.querySelectorAll("[data-f]").forEach(x => x.classList.toggle("on", x === c)); draw(); });
  draw();
};

/* ---------- CALIBRATION ---------- */
RENDER.calibration = s => {
  const t = CAL.tests || {}, r = CAL.returns || {}, cl = CAL.claims || {}, cov = CAL.coverage || {}, dc = CAL.decisions || {};
  let h = '<h2>Is the model <span class="g">honest?</span></h2><p class="lede">Build-time calibration from the DB. Pending tests are never scored; interim direction is shown only to avoid false precision.</p>';
  h += '<div class="card glow"><div class="rings" id="rings">' + ring(t.pass_rate_resolved, "resolved-test pass rate<br>(n=" + ((t.pass || 0) + (t.fail || 0)) + " scored)", "#34f5a4") + ring(t.interim_rate, "pending interim pass<br>NOT scored (n=" + (t.interim_n || 0) + ")", "#a78bfa") + ring(cl.sourced_pct != null ? cl.sourced_pct / 100 : null, "claims with Source:<br>(" + (cl.total || 0).toLocaleString() + " claims)", "#22d3ee") + ring(cov.pct != null ? cov.pct / 100 : null, "deep-dive coverage<br>" + (cov.dived || 0) + "/" + (cov.total || 0), "#f472b6") + '</div></div>';
  h += '<div class="row r2"><div class="card reveal"><h3>Return since plan asof ' + esc(CAL.asof || "") + ' → ' + esc(CAL.latest_date || "") + '</h3>' + race([["Portfolio (weighted, ex-cash)", r.portfolio, true, "n=" + (O.positions || []).length], ["EW universe", r.ew_universe, false, "n=" + (r.ew_n != null ? r.ew_n : "—")], ["Ranks 13–30 EW (candidates)", r.ranks13_30, false, "n=" + (r.ranks_n != null ? r.ranks_n : "—")], ["SOXX", r.soxx, false, "n=1"], ["SPY", r.spy, false, "n=1"], ["QQQ", r.qqq, false, "n=1"]]) + '</div>';
  const cb = CAL.conviction_buckets || [];
  h += '<div class="card reveal"><h3>Conviction buckets vs return since entry</h3><div class="mut" style="font-size:12px;margin-bottom:10px">Descriptive, small n — not a calibration claim.</div>' + race(cb.map(b => [b.bucket, b.mean_return, false, "n=" + b.n])) + '</div></div>';
  h += '<div class="row r2"><div class="card reveal"><h3>Hypothesis tests (DB test_outcomes)</h3><div class="kv" style="grid-template-columns:repeat(3,1fr)">' + [["total", t.total], ["resolved", t.resolved], ["pass", t.pass], ["fail", t.fail], ["pending", t.pending], ["expired-unresolved", t.expired_unresolved], ["no-data", t.no_data]].map(([l, v]) => '<div><b>' + esc(v != null ? v : 0) + '</b><span>' + esc(l) + '</span></div>').join("") + '</div></div>';
  const ct = CAL.claim_tests || {}, ctb = ct.by_tier || {}, ctl = (ct.by_lane || {}).unknown || {};
  const ctRow = tn => { const a = ctb[tn] || {}; return '<tr><td class="tk">' + tn + '</td><td class="num">' + (a.total || 0).toLocaleString() + '</td><td class="num">' + (a.price || 0) + '</td><td class="num">' + (a.graded || 0) + '</td><td class="num">' + (a.pass || 0) + ' / ' + (a.fail || 0) + '</td><td class="num">' + (a.hit_rate != null ? (a.hit_rate * 100).toFixed(1) + "%" : "—") + '</td><td class="num">—</td></tr>'; };
  h += '<div class="card reveal"><h3>Falsifiable claim tests (DB tests) · prices to ' + esc(ct.latest_price_date || "") + '</h3><div class="kv" style="grid-template-columns:repeat(4,1fr)">' + [["total parsed", ct.total], ["price (close-to-close)", ct.price], ["with check_date", ct.with_check_date], ["pending", ct.pending], ["pass", ct.pass], ["fail", ct.fail], ["unresolvable", ct.unresolvable], ["lane unknown · graded", ctl.graded]].map(([l, v]) => '<div><b>' + esc(v != null ? v : 0) + '</b><span>' + esc(l) + '</span></div>').join("") + '</div><div style="overflow-x:auto"><table class="tbl"><tr><th>Tier</th><th class="num">Tests</th><th class="num">Price</th><th class="num">Graded</th><th class="num">Pass / Fail</th><th class="num">Hit rate</th><th class="num">Brier</th></tr>' + ctRow("CONFIRMED") + ctRow("REPORTED") + '</table></div><div class="mut" style="font-size:12.5px;margin-top:10px">Only banded close-to-close tests grade from prices (recomputed each build); non-price lines stay pending. Brier: — (not computable: claims state no probability; a tier is a certainty tag, not p(event)). By lane: unknown only — lanes do not sign note sections, so no per-lane split exists to report.</div></div>';
  const tiers = Object.entries(cl.by_tier || {}).sort((a, b) => b[1] - a[1]); const ttot = tiers.reduce((a, x) => a + x[1], 0) || 1;
  h += '<div class="card reveal"><h3>Enrichment corpus (DB claims)</h3><div class="stack" style="height:16px;border-radius:8px;margin-bottom:12px">' + tiers.map(([k, v]) => '<i data-w="' + (v / ttot * 100) + '%" style="width:0;transition:width 1.3s;background:' + (TIERC[k] || "#64748b") + '" title="' + esc(k) + ' ' + v + '"></i>').join("") + '</div>' + tiers.map(([k, v]) => '<span class="chip"><i style="width:8px;height:8px;border-radius:50%;background:' + (TIERC[k] || "#64748b") + ';display:inline-block"></i>' + esc(k) + ' <span class="n">' + v.toLocaleString() + '</span></span>').join("") + '<div class="mut" style="font-size:12.5px;margin-top:10px">sourced ' + (cl.sourced || 0).toLocaleString() + '/' + (cl.total || 0).toLocaleString() + ' (' + (cl.sourced_pct != null ? cl.sourced_pct : "—") + '%) · superseding ' + (cl.superseding || 0) + ' · coverage dived ' + (cov.dived || 0) + '/' + (cov.total || 0) + ' (' + (cov.pct != null ? cov.pct : "—") + '%)</div></div></div>';
  h += '<div class="card reveal"><h3>Decisions funnel (DB decisions)</h3>' + (dc.total || 0) + ' candidates → <b class="up">' + (dc.in || 0) + ' IN</b> · <b class="dn">' + (dc.out_excluded || 0) + ' OUT</b> excluded by conviction gate · <b class="am">' + (dc.out_not_selected || 0) + ' OUT</b> not selected. Full per-ticker rows on the Decisions tab.</div>';
  // step-12 calibration dashboard (DB: imp_calibration_dashboard) — 16 buckets, uncollapsed
  const cd = (D.calibration_dashboard || []).slice();
  if (cd.length){
    const nn2 = x => x == null ? '—' : x.toLocaleString();
    const mb = x => x == null ? '—' : (x > 0 ? '+' : '') + (x * 100).toFixed(1) + '%';
    h += '<div class="card reveal"><h3>Calibration dashboard · DB view <code>imp_calibration_dashboard</code> (' + cd.length + ' buckets, uncollapsed)</h3><p class="lede" style="margin:0 0 10px">Every bucket at its own grain: the (all) and non-tier rows keep NULL rather than a COALESCE-to-0, and there is no AVG rollup across buckets, so no Simpson’s paradox. Brier stays NULL — claims carry no probability and a tier is a certainty tag, not p(event). Overdue-unresolved counts as a miss in n_miss_incl_overdue. Hit rate is pass/(pass+fail) on resolved tests only.</p><div style="overflow-x:auto"><table class="tbl"><tr><th>Bucket type</th><th>Bucket</th><th class="num">Sample n</th><th class="num">Tests</th><th class="num">Pass</th><th class="num">Fail</th><th class="num">Hit rate</th><th class="num">Overdue unresolved</th><th class="num">Miss incl. overdue</th><th class="num">Miss rate</th><th class="num">Brier</th><th class="num">Claims tracked</th><th class="num">Claims expired</th></tr>' + cd.map(b => '<tr><td>' + esc(b.bucket_type) + '</td><td class="tk">' + esc(b.bucket) + '</td><td class="num">' + nn2(b.sample_n) + '</td><td class="num">' + nn2(b.n_tests) + '</td><td class="num">' + nn2(b.n_pass) + '</td><td class="num">' + nn2(b.n_fail) + '</td><td class="num">' + (b.hit_rate == null ? '—' : (b.hit_rate * 100).toFixed(1) + '%') + '</td><td class="num">' + nn2(b.n_overdue_unresolved) + '</td><td class="num">' + nn2(b.n_miss_incl_overdue) + '</td><td class="num">' + mb(b.miss_rate) + '</td><td class="num">—</td><td class="num">' + nn2(b.n_claims_tracked) + '</td><td class="num">' + nn2(b.n_claims_expired) + '</td></tr>').join('') + '</table></div><div class="mut" style="font-size:12px;margin-top:8px">Grains: horizon (due_14d / due_7d / future / no_check_date / overdue / past_graded), kind (non_price / price), lane (none), tier ((all) / CONFIRMED / REPORTED / RUMOR / UNCONFIRMED / UNRESOLVED / UNTAGGED). No COALESCE-to-0 on missing components; no thresholded verdicts; the ledger is not rolled up across buckets.</div></div>';
  }
  s.innerHTML = h;
  ringIO.observe($("rings")); s.querySelectorAll(".ring").forEach(x => x.classList.add("in"));
  setTimeout(() => s.querySelectorAll(".stack [data-w]").forEach(x => x.style.width = x.dataset.w), 300);
};

/* ---------- TICKERS ---------- */
RENDER.tickers = s => {
  const T = D.tickers || [];
  s.innerHTML = '<h2>The <span class="g">universe</span></h2><p class="lede">Every tracked company. Search, filter, sort by any column, and click a row for its full profile and supply-chain neighbours.</p><div class="card"><div class="toolbar"><input type="search" id="q" placeholder="Search ticker or company…"><span class="chip click on" data-tf="all">All</span><span class="chip click" data-tf="plan">★ In plan</span><span class="chip click" data-tf="core">Core</span><span class="chip click" data-tf="sc">Supply chain</span><span class="chip click" data-tf="none">No dives yet</span><span class="mut mono" id="tcount" style="margin-left:auto;font-size:12px"></span></div><div style="overflow-x:auto"><table class="tbl" id="ttbl"></table></div></div>';
  let sk = "degree", sd = -1, tf = "all"; const maxDeg = Math.max(1, ...T.map(t => t.degree || 0));
  const cols = [["ticker", "Ticker"], ["company", "Company"], ["bucket", "Bucket"], ["note", "Note"], ["last", "Last dive"], ["sections", "Sections", 1], ["degree", "#Links", 1], ["tiers", "Certainty mix"], ["r3m", "3M", 1], ["in_plan", "In plan"]];
  function draw(){
    const f = ($("q").value || "").toUpperCase();
    let rows = T.filter(r => (!f || r.ticker.includes(f) || (r.company || "").toUpperCase().includes(f)) && (tf === "all" || (tf === "plan" && r.in_plan) || (tf === "core" && r.bucket === "core") || (tf === "sc" && r.bucket !== "core") || (tf === "none" && !r.sections)));
    const val = (r, k) => k === "r3m" ? (NM[r.ticker] || {}).r3m : k === "note" ? (r.note ? r.lines : -1) : r[k];
    rows.sort((a, b) => { const x = val(a, sk), y = val(b, sk); if (x == null && y == null) return 0; if (x == null) return 1; if (y == null) return -1; return (x < y ? -1 : x > y ? 1 : 0) * sd; });
    $("tcount").textContent = rows.length + " shown of " + D.uni_count;
    const shown = rows.slice(0, 400);
    $("ttbl").innerHTML = '<tr>' + cols.map(([k, l, n]) => '<th data-k="' + k + '" class="' + (n ? "num " : "") + (sk === k ? "sorted" : "") + '">' + esc(l) + (sk === k ? (sd > 0 ? " ▲" : " ▼") : "") + '</th>').join("") + '<th>Trend</th></tr>' +
      shown.map(r => { const tt = r.tiers || {}; const ttot = Object.values(tt).reduce((a, b) => a + b, 0) || 1; const nm = NM[r.ticker] || {};
        return '<tr class="rw" data-tk="' + esc(r.ticker) + '"><td class="tk">' + esc(r.ticker) + '</td><td>' + esc(r.company || "—") + (nm.ind ? '<div class="mut" style="font-size:11px">' + esc(nm.ind) + '</div>' : '') + '</td><td>' + (r.bucket === "core" ? '<span class="pill p-core">core</span>' : '<span class="mut">supply chain</span>') + '</td><td class="mono" style="font-size:12px">' + (r.note ? r.lines + " lines" : '<span class="dn">missing</span>') + '</td><td class="mono" style="font-size:12px">' + esc(r.last || "—") + '</td><td class="num">' + esc(r.sections) + '</td><td class="num">' + esc(r.degree) + '<span class="minibar"><i style="width:' + ((r.degree || 0) / maxDeg * 100) + '%"></i></span></td><td><div class="stack">' + Object.entries(tt).map(([k, v]) => '<i style="width:' + (v / ttot * 100) + '%;background:' + (TIERC[k] || "#64748b") + '"></i>').join("") + '</div></td><td class="num ' + cls(nm.r3m) + '">' + (nm.r3m != null ? (nm.r3m > 0 ? "+" : "") + nm.r3m.toFixed(1) + "%" : "—") + '</td><td>' + (r.in_plan ? '<span class="pill p-in">★ plan</span>' : (DEC[r.ticker] ? '<span class="pill ' + (DEC[r.ticker].decision === "OUT_EXCLUDED" ? "p-ex" : "p-ns") + '">cand</span>' : "")) + '</td><td style="width:110px">' + sparkSVG(r.ticker, 110, 26, {dot: false}) + '</td></tr>'; }).join("");
    $("ttbl").querySelectorAll("th[data-k]").forEach(th => th.onclick = () => { const k = th.dataset.k; if (k === "tiers") return; if (sk === k) sd *= -1; else { sk = k; sd = (k === "ticker" || k === "company" || k === "bucket") ? 1 : -1; } draw(); });
    $("ttbl").querySelectorAll("tr.rw").forEach(r => r.onclick = () => openDrawer(r.dataset.tk));
  }
  $("q").addEventListener("input", draw);
  s.querySelectorAll("[data-tf]").forEach(c => c.onclick = () => { tf = c.dataset.tf; s.querySelectorAll("[data-tf]").forEach(x => x.classList.toggle("on", x === c)); draw(); });
  draw();
};

/* ---------- COVERAGE ---------- */
RENDER.coverage = s => {
  const T = D.tickers || [], cov = D.coverage || {}; const never = T.filter(r => !r.sections); const val = T.filter(r => r.validation).length;
  const tiers = Object.entries(cov.tiers || {}).sort((a, b) => b[1] - a[1]);
  const items = tiers.map(([k, v]) => ({v, c: TIERC[k] || "#64748b", t: k}));
  const tsum = tiers.reduce((a, x) => a + x[1], 0);
  let h = '<h2>Research <span class="g">depth</span></h2><p class="lede">How much of the universe Stocky has dug into, and how certain the gathered facts are.</p>';
  h += '<div class="herokpis" style="grid-template-columns:repeat(auto-fit,minmax(180px,1fr));margin-top:0">' + [[cnt(cov.dived || 0), "tickers with dated analysis sections"], [cnt(cov.pct || 0, {dec: 1, suf: "%"}), "coverage"], [cnt(val), "notes with validation sections"], [cnt(tsum), "certainty-tagged facts"]].map(([v, l]) => '<div class="hk reveal"><div class="v">' + v + '</div><div class="l">' + esc(l) + '</div></div>').join("") + '</div>';
  h += '<div class="row r12"><div class="card glow reveal"><h3>Certainty-tag counts across universe notes</h3>' + donut(items, 260, .6, '<div class="t" id="cv-t">' + tsum.toLocaleString() + '</div><div class="s" id="cv-s">tagged facts</div>') + '<div style="margin-top:12px;text-align:center">' + tiers.map(([k, v]) => '<span class="chip"><i style="width:8px;height:8px;border-radius:50%;background:' + (TIERC[k] || "#64748b") + ';display:inline-block"></i>' + esc(k) + ' <span class="n">' + v.toLocaleString() + '</span></span>').join("") + '</div></div>';
  // sections histogram
  const bins = {}; T.forEach(r => { const b = Math.min(r.sections || 0, 10); bins[b] = (bins[b] || 0) + 1; }); const bmax = Math.max(1, ...Object.values(bins));
  h += '<div class="card reveal"><h3>Dated sections per ticker</h3><div style="display:flex;align-items:flex-end;gap:8px;height:430px;padding-top:10px">' + Array.from({length: 11}, (_, i) => { const n = bins[i] || 0; return '<div style="flex:1;display:flex;flex-direction:column;align-items:center;gap:6px;height:100%;justify-content:flex-end"><span class="mono" style="font-size:11px;color:var(--mut)">' + n + '</span><div data-h="' + (n / bmax * 100) + '%" style="width:100%;height:0;border-radius:8px 8px 3px 3px;background:linear-gradient(180deg,#a78bfa,#22d3ee);transition:height 1.2s cubic-bezier(.2,.9,.2,1) ' + (i * 50) + 'ms;box-shadow:0 0 14px rgba(167,139,250,.35)"></div><span class="mono" style="font-size:11px;color:var(--dim)">' + (i === 10 ? "10+" : i) + '</span></div>'; }).join("") + '</div></div></div>';
  const recent = T.filter(r => r.last).sort((a, b) => b.last.localeCompare(a.last) || (b.sections - a.sections)).slice(0, 15);
  h += '<div class="row r2"><div class="card reveal"><h3>Latest dives</h3><table class="tbl"><tr><th>Ticker</th><th>Last dive</th><th class="num">Sections</th><th class="num">Validation sections</th></tr>' + recent.map(r => '<tr class="rw" data-tk="' + esc(r.ticker) + '"><td class="tk">' + esc(r.ticker) + '</td><td class="mono">' + esc(r.last) + '</td><td class="num">' + esc(r.sections) + '</td><td class="num">' + esc(r.validation) + '</td></tr>').join("") + '</table></div>';
  h += '<div class="card reveal"><h3>No dated sections yet (' + never.length + ')</h3>' + (never.length ? never.slice(0, 60).map(r => '<span class="chip click" data-tk="' + esc(r.ticker) + '">' + esc(r.ticker) + '</span>').join("") + (never.length > 60 ? ' <span class="mut">…</span>' : '') : '<div style="font-size:42px;margin:10px 0">🎯</div><div class="up">Every ticker has at least one dated deep-dive section.</div>') + '</div></div>';
  s.innerHTML = h;
  setTimeout(() => s.querySelectorAll("[data-h]").forEach(x => x.style.height = x.dataset.h), 200);
  s.querySelectorAll("[data-tk]").forEach(x => x.onclick = () => openDrawer(x.dataset.tk));
  const segs = s.querySelectorAll(".seg"); segs.forEach(g => { g.addEventListener("mouseenter", () => { const it = items[+g.dataset.i]; $("cv-t").textContent = it.v.toLocaleString(); $("cv-s").textContent = it.t + " · " + (it.v / (tsum || 1) * 100).toFixed(1) + "%"; }); g.addEventListener("mouseleave", () => { $("cv-t").textContent = tsum.toLocaleString(); $("cv-s").textContent = "tagged facts"; }); });
};

/* ---------- NETWORK ---------- */
const G = {};
RENDER.graph = s => {
  const gr = D.graph || {};
  const types = Object.entries(gr.types || {}); const tmax = Math.max(1, ...types.map(x => x[1]));
  const str = Object.entries(gr.strengths || {}).sort((a, b) => b[1] - a[1]); const smax = Math.max(1, ...str.map(x => x[1]));
  const TYC = {}; types.forEach(([k], i) => TYC[k] = PAL[i % PAL.length]);
  let h = '<h2>The supply-chain <span class="g">web</span></h2><p class="lede">' + (gr.edges || 0).toLocaleString() + ' researched links between ' + D.uni_count + ' companies. Scroll to zoom, drag to pan, hover to trace a company\'s links, click for its profile. Green glow = held this month.</p>';
  h += '<div class="gwrap card glow" style="padding:0"><canvas id="gcv"></canvas><div class="gctl"><input type="search" id="gq" placeholder="Find a company…" style="width:240px"><button class="btn" id="greset">Reset view</button><button class="btn" id="gplan">★ Plan only: off</button><span id="gtypes"></span></div><div class="glegend"><span><i style="background:#34f5a4;box-shadow:0 0 8px #34f5a4"></i>in plan</span><span><i style="background:#ff5c7a"></i>excluded</span><span><i style="background:#22d3ee"></i>core</span><span><i style="background:#a78bfa"></i>supply chain</span><span class="mut">size = links</span></div><div class="ghint" id="ghint"></div></div>';
  h += '<div class="row r3"><div class="card reveal"><h3>Link types · click to filter</h3><div class="hbars" id="tybars">' + types.map(([k, v]) => '<div class="hb" data-ty="' + esc(k) + '" style="cursor:pointer"><span>' + esc(k) + '</span><div class="t"><i data-w="' + (v / tmax * 100) + '%" style="background:' + TYC[k] + '"></i></div><span class="v">' + v + '</span></div>').join("") + '</div></div>';
  h += '<div class="card reveal"><h3>Strength mix</h3>' + hbars(str.map(([k, v]) => [k, v, v]), smax, (l) => ({critical: "#ff5c7a", strong: "#f472b6", significant: "#fbbf24", moderate: "#a78bfa", weak: "#5b6687"})[l] || "#22d3ee") + '</div>';
  h += '<div class="card reveal"><h3>Most connected</h3>' + (gr.top_degree || []).map(([t, n], i) => '<div class="nb" data-tk="' + esc(t) + '"><span class="mut mono" style="min-width:22px">' + (i + 1) + '</span><span class="nt">' + esc(t) + '</span><span class="rl2" style="flex:1"><span class="minibar" style="width:100%;margin:0"><i style="width:' + (n / ((gr.top_degree[0] || [0, 1])[1]) * 100) + '%"></i></span></span><span class="mono">' + n + '</span></div>').join("") + '</div></div>';
  s.innerHTML = h;
  s.querySelectorAll(".nb[data-tk]").forEach(x => x.onclick = () => { G.focus(x.dataset.tk); window.scrollTo({top: s.offsetTop - 60, behavior: "smooth"}); });
  // build graph
  const cv = $("gcv"), cx = cv.getContext("2d");
  const nodes = [], idx = {};
  const add = tk => { if (idx[tk] != null) return idx[tk]; const t = TK[tk] || {}; const n = {id: tk, deg: 0, plan: !!t.in_plan || !!POSO[tk], core: t.bucket === "core", ex: DEC[tk] && DEC[tk].decision === "OUT_EXCLUDED", x: 0, y: 0, vx: 0, vy: 0}; idx[tk] = nodes.length; nodes.push(n); return idx[tk]; };
  (D.tickers || []).forEach(t => add(t.ticker));
  const links = EDGES.map(e => ({s: add(e[0]), t: add(e[1]), ty: e[2], st: e[3]}));
  links.forEach(l => { nodes[l.s].deg++; nodes[l.t].deg++; });
  const nb = nodes.map(() => new Set()); links.forEach(l => { nb[l.s].add(l.t); nb[l.t].add(l.s); });
  nodes.forEach((n, i) => { const a = i * 2.39996, r = 14 * Math.sqrt(i + 1); n.x = Math.cos(a) * r; n.y = Math.sin(a) * r; n.r = 2.4 + Math.sqrt(n.deg) * 0.95; });
  let W = 0, H = 0, view = {k: 1, x: 0, y: 0}, alpha = 1, hover = -1, sel = -1, planOnly = false; const offTy = new Set();
  const fit = () => { const r = cv.getBoundingClientRect(), d = devicePixelRatio || 1; W = r.width; H = r.height; cv.width = W * d; cv.height = H * d; cx.setTransform(d, 0, 0, d, 0, 0); };
  const visL = l => !offTy.has(l.ty) && (!planOnly || nodes[l.s].plan || nodes[l.t].plan);
  function tick(){
    const N = nodes.length, rep = 520 * alpha;
    for (let i = 0; i < N; i++){ const a = nodes[i]; for (let j = i + 1; j < N; j++){ const b = nodes[j]; let dx = a.x - b.x, dy = a.y - b.y, d2 = dx * dx + dy * dy + 0.01; if (d2 > 90000) continue; const f = rep / Math.max(d2, 25); dx *= f; dy *= f; a.vx += dx; a.vy += dy; b.vx -= dx; b.vy -= dy; } }
    for (const l of links){ if (l.s === l.t) continue; const a = nodes[l.s], b = nodes[l.t]; const dx = b.x - a.x, dy = b.y - a.y, d = Math.sqrt(dx * dx + dy * dy) + 0.01; const f = (d - 45) * 0.02 * alpha / d; a.vx += dx * f; a.vy += dy * f; b.vx -= dx * f; b.vy -= dy * f; }
    for (const n of nodes){ n.vx -= n.x * 0.008 * alpha; n.vy -= n.y * 0.008 * alpha; n.vx *= 0.82; n.vy *= 0.82; const sp = Math.hypot(n.vx, n.vy); if (sp > 30 || !isFinite(sp)){ const k = isFinite(sp) ? 30 / sp : 0; n.vx *= k; n.vy *= k; } n.x += n.vx; n.y += n.vy; }
    alpha = Math.max(0, alpha * 0.985);
  }
  function autoFit(){ let x0 = 1e9, x1 = -1e9, y0 = 1e9, y1 = -1e9; nodes.forEach(n => { if (n.deg === 0) return; x0 = Math.min(x0, n.x); x1 = Math.max(x1, n.x); y0 = Math.min(y0, n.y); y1 = Math.max(y1, n.y); }); const k = Math.min(W / (x1 - x0 + 80), H / (y1 - y0 + 80)); view.k = Math.max(0.15, Math.min(3, k)); view.x = W / 2 - (x0 + x1) / 2 * view.k; view.y = H / 2 - (y0 + y1) / 2 * view.k; }
  let t0 = performance.now();
  function draw(){
    const t = (performance.now() - t0) / 1000;
    cx.clearRect(0, 0, W, H); cx.save(); cx.translate(view.x, view.y); cx.scale(view.k, view.k);
    const focus = hover >= 0 ? hover : sel; const fset = focus >= 0 ? nb[focus] : null;
    cx.lineWidth = 0.6 / view.k;
    for (const l of links){ if (!visL(l)) continue; const a = nodes[l.s], b = nodes[l.t]; const on = focus >= 0 && (l.s === focus || l.t === focus);
      if (focus >= 0 && !on){ cx.strokeStyle = "rgba(120,140,220,.025)"; } else if (on){ cx.strokeStyle = TYC[l.ty] || "#22d3ee"; cx.lineWidth = 1.6 / view.k; } else cx.strokeStyle = (a.plan || b.plan) ? "rgba(52,245,164,.22)" : "rgba(140,160,255,.14)";
      cx.beginPath(); cx.moveTo(a.x, a.y); cx.lineTo(b.x, b.y); cx.stroke(); if (on) cx.lineWidth = 0.6 / view.k; }
    if (focus >= 0){ // flowing particles along focused links
      for (const l of links){ if (!visL(l) || (l.s !== focus && l.t !== focus)) continue; const a = nodes[l.s], b = nodes[l.t]; const k = (t * 0.6 + (l.s * 7 + l.t) % 10 / 10) % 1; cx.fillStyle = "#fff"; cx.beginPath(); cx.arc(a.x + (b.x - a.x) * k, a.y + (b.y - a.y) * k, 1.6 / view.k, 0, 7); cx.fill(); } }
    nodes.forEach((n, i) => { const dim = (focus >= 0 && i !== focus && !fset.has(i)) || (planOnly && !n.plan && !(focus >= 0 && fset.has(i))) || (n.deg === 0 && !n.plan);
      const c = n.plan ? "#34f5a4" : n.ex ? "#ff5c7a" : n.core ? "#22d3ee" : "#a78bfa";
      cx.globalAlpha = dim ? 0.12 : 1;
      if (n.plan && !dim){ const pr = n.r + 4 + Math.sin(t * 3 + i) * 2; const g = cx.createRadialGradient(n.x, n.y, n.r * .5, n.x, n.y, pr * 2); g.addColorStop(0, "rgba(52,245,164,.55)"); g.addColorStop(1, "rgba(52,245,164,0)"); cx.fillStyle = g; cx.beginPath(); cx.arc(n.x, n.y, pr * 2, 0, 7); cx.fill(); }
      cx.fillStyle = c; cx.beginPath(); cx.arc(n.x, n.y, n.r * (i === focus ? 1.6 : 1), 0, 7); cx.fill();
      if (i === focus){ cx.strokeStyle = "#fff"; cx.lineWidth = 1.5 / view.k; cx.stroke(); }
      const showL = !dim && (n.plan || i === focus || (fset && fset.has(i)) || n.deg > 60 / Math.max(.6, view.k) || view.k > 2.2);
      if (showL){ cx.font = (i === focus ? "700 " : "") + (11 / view.k) + "px Consolas,monospace"; cx.fillStyle = i === focus ? "#fff" : n.plan ? "#bfffe3" : "rgba(220,228,255,.8)"; cx.fillText(n.id, n.x + n.r + 2 / view.k, n.y + 3.5 / view.k); }
    });
    cx.globalAlpha = 1; cx.restore();
  }
  let running = false, fitted = false;
  let dirty = true, lastPulse = 0;
  G.dirty = () => { dirty = true; };
  function loop(now){ if (current !== "graph"){ running = false; return; } let need = dirty; dirty = false; if (alpha > 0.02){ tick(); tick(); need = true; if (!fitted && alpha < 0.35){ autoFit(); fitted = true; } } if ((hover >= 0 || sel >= 0) || now - lastPulse > 80){ need = true; lastPulse = now; } if (need && !document.hidden) draw(); requestAnimationFrame(loop); }
  G.start = () => { fit(); if (!fitted && alpha < 0.35) { autoFit(); fitted = true; } if (!running){ running = true; if (!fitted){ view.k = 0.5; view.x = W / 2; view.y = H / 2; } requestAnimationFrame(loop); } };
  const toW = (px, py) => [(px - view.x) / view.k, (py - view.y) / view.k];
  const pick = (px, py) => { const [x, y] = toW(px, py); let best = -1, bd = 1e9; nodes.forEach((n, i) => { const d = (n.x - x) ** 2 + (n.y - y) ** 2, rr = (n.r + 5 / view.k) ** 2; if (d < rr && d < bd){ bd = d; best = i; } }); return best; };
  let drag = null;
  cv.addEventListener("mousedown", e => { drag = {x: e.clientX, y: e.clientY, vx: view.x, vy: view.y, moved: false}; });
  addEventListener("mouseup", e => { if (drag && !drag.moved && e.target === cv){ const r = cv.getBoundingClientRect(); const p = pick(e.clientX - r.left, e.clientY - r.top); if (p >= 0){ sel = p; openDrawer(nodes[p].id); } else sel = -1; } drag = null; });
  cv.addEventListener("mousemove", e => { const r = cv.getBoundingClientRect(); if (drag){ const dx = e.clientX - drag.x, dy = e.clientY - drag.y; if (Math.abs(dx) + Math.abs(dy) > 3) drag.moved = true; view.x = drag.vx + dx; view.y = drag.vy + dy; dirty = true; hideTip(); return; }
    const p = pick(e.clientX - r.left, e.clientY - r.top); if (p !== hover) dirty = true; hover = p;
    if (p >= 0){ const n = nodes[p], t = TK[n.id] || {}, m = NM[n.id] || {}, o = POSO[n.id]; showTip('<b style="font-size:14px">' + esc(n.id) + '</b> ' + (n.plan ? '<span class="pill p-in">plan</span>' : n.ex ? '<span class="pill p-ex">excluded</span>' : n.core ? '<span class="pill p-core">core</span>' : '') + '<br>' + esc(t.company || "") + (m.ind ? '<br><span class="mut">' + esc(m.ind) + '</span>' : '') + '<br>' + n.deg + ' links' + (m.mc ? ' · mcap ' + big(m.mc) : '') + (o ? '<br>since entry <b class="' + cls(o.return) + '">' + pct(o.return) + '</b>' : (m.r1m != null ? '<br>1M <b class="' + cls(m.r1m) + '">' + m.r1m.toFixed(1) + '%</b>' : '')), e); cv.style.cursor = "pointer"; }
    else { hideTip(); cv.style.cursor = ""; } });
  cv.addEventListener("mouseleave", () => { hover = -1; hideTip(); });
  cv.addEventListener("wheel", e => { e.preventDefault(); const r = cv.getBoundingClientRect(), px = e.clientX - r.left, py = e.clientY - r.top; const k2 = Math.max(0.1, Math.min(8, view.k * Math.exp(-e.deltaY * 0.0015))); view.x = px - (px - view.x) * k2 / view.k; view.y = py - (py - view.y) * k2 / view.k; view.k = k2; dirty = true; }, {passive: false});
  G.focus = tk => { const i = idx[tk]; if (i == null) return; sel = i; const n = nodes[i]; const k2 = Math.max(view.k, 1.6), tx = W / 2 - n.x * k2, ty = H / 2 - n.y * k2; const s0 = {...view}, tt = performance.now(); (function anim(now){ const k = Math.min(1, (now - tt) / 700), e = 1 - Math.pow(1 - k, 3); view.k = s0.k + (k2 - s0.k) * e; view.x = s0.x + (tx - s0.x) * e; view.y = s0.y + (ty - s0.y) * e; dirty = true; if (k < 1) requestAnimationFrame(anim); })(tt); };
  $("gq").addEventListener("keydown", e => { if (e.key === "Enter"){ const q = e.target.value.trim().toUpperCase(); const hit = nodes.find(n => n.id === q) || nodes.find(n => n.id.startsWith(q)) || nodes.find(n => ((TK[n.id] || {}).company || "").toUpperCase().includes(q)); if (hit) G.focus(hit.id); } });
  $("gq").addEventListener("input", e => { const q = e.target.value.trim().toUpperCase(); if (!q){ sel = -1; return; } const hit = nodes.find(n => n.id === q); if (hit) G.focus(hit.id); });
  $("greset").onclick = () => { sel = -1; autoFit(); dirty = true; };
  $("gplan").onclick = () => { planOnly = !planOnly; $("gplan").textContent = "★ Plan only: " + (planOnly ? "on" : "off"); $("gplan").classList.toggle("chip", false); $("gplan").style.borderColor = planOnly ? "#34f5a4" : ""; dirty = true; };
  s.querySelectorAll("#tybars .hb").forEach(b => b.onclick = () => { const ty = b.dataset.ty; if (offTy.has(ty)) offTy.delete(ty); else offTy.add(ty); b.style.opacity = offTy.has(ty) ? .3 : 1; dirty = true; });
  $("ghint").textContent = "scroll = zoom · drag = pan · click = profile";
  addEventListener("resize", () => { if (current === "graph"){ fit(); dirty = true; } });
};

/* ---------- DRAWER ---------- */
function openDrawer(tk){
  const t = TK[tk] || {ticker: tk}, m = NM[tk] || {}, d = DEC[tk], o = POSO[tk], p = positions.find(x => x.ticker === tk);
  const nbs = (ADJ[tk] || []).slice().sort((a, b) => ({critical: 0, strong: 1, significant: 2, moderate: 3, weak: 4}[a[2]] ?? 5) - ({critical: 0, strong: 1, significant: 2, moderate: 3, weak: 4}[b[2]] ?? 5));
  const tt = t.tiers || {}, ttot = Object.values(tt).reduce((a, b) => a + b, 0) || 1;
  let h = '<button class="x" id="dx">✕</button><div class="dtk">' + esc(tk) + '</div><div class="dco">' + esc(t.company || "") + (m.ind ? ' · ' + esc(m.ind) : '') + '</div><div>' + (t.in_plan || o ? '<span class="pill p-in">★ in plan</span> ' : '') + (d ? '<span class="pill ' + (d.decision === "IN" ? "p-in" : d.decision === "OUT_EXCLUDED" ? "p-ex" : "p-ns") + '">' + esc(d.decision) + ' · rank ' + esc(d.rank) + '</span> ' : '') + (t.bucket === "core" ? '<span class="pill p-core">core</span> ' : '') + (m.rating ? '<span class="pill p-pend">' + esc(m.rating) + '</span>' : '') + '</div>';
  h += '<div style="margin:16px -6px 0;height:120px">' + sparkSVG(tk, 460, 120, p ? {entry: p.entry_date, entryPrice: p.entry_price} : {}) + '</div><div class="mut mono" style="font-size:10.5px;display:flex;justify-content:space-between"><span>' + esc((SP.dates || [])[0] || "") + '</span><span>' + esc((SP.dates || []).slice(-1)[0] || "") + '</span></div>';
  h += '<div class="kv">' + [[o ? pct(o.return) : (m.r1m != null ? (m.r1m > 0 ? "+" : "") + m.r1m.toFixed(1) + "%" : "—"), o ? "since entry" : "1M return", o ? o.return : m.r1m], [m.r3m != null ? (m.r3m > 0 ? "+" : "") + m.r3m.toFixed(1) + "%" : "—", "3M return", m.r3m], [m.r12m != null ? (m.r12m > 0 ? "+" : "") + m.r12m.toFixed(1) + "%" : "—", "12M return", m.r12m], [big(m.mc), "market cap"], [m.up != null ? (m.up > 0 ? "+" : "") + m.up.toFixed(1) + "%" : "—", "analyst upside", m.up], [m.rsi != null ? m.rsi.toFixed(0) : "—", "RSI 14"], [t.degree != null ? t.degree : nbs.length, "links"], [t.sections != null ? t.sections : "—", "dated sections"], [t.last || "—", "last dive"]].map(([v, l, c]) => '<div><b class="' + (c === undefined ? "" : cls(c)) + '">' + esc(v) + '</b><span>' + esc(l) + '</span></div>').join("") + '</div>';
  if (Object.keys(tt).length) h += '<h3>Certainty mix · ' + (t.lines || 0) + ' note lines · ' + (t.validation || 0) + ' validation</h3><div class="stack" style="height:12px;margin-bottom:6px">' + Object.entries(tt).map(([k, v]) => '<i style="width:' + (v / ttot * 100) + '%;background:' + (TIERC[k] || "#64748b") + '" title="' + esc(k) + '"></i>').join("") + '</div><div style="margin-bottom:16px">' + Object.entries(tt).map(([k, v]) => '<span class="chip">' + esc(k) + ' <span class="n">' + v + '</span></span>').join("") + '</div>';
  if (d){ const sc = d.scores || {}; h += '<h3>Engine view</h3><div class="card" style="padding:14px"><div class="meta2 mono" style="display:flex;gap:16px;font-size:12px;color:var(--mut);flex-wrap:wrap"><span>composite <b style="color:var(--fg)">' + fmt(d.composite0) + ' → ' + fmt(d.composite) + '</b></span><span>conviction <b class="' + cls(d.conviction) + '">' + fmt(d.conviction) + '</b></span>' + (d.weight != null ? '<span>weight <b style="color:var(--fg)">' + (d.weight * 100).toFixed(1) + '%</b></span>' : '') + '</div>' + SIGS.map(([k, l]) => sigRow(l, sc[k])).join("") +
    (d.thesis ? '<p style="font-size:12.5px;color:#c9d2ee"><b class="mono" style="color:var(--cy);font-size:11px">THESIS</b><br>' + esc(d.thesis) + '</p>' : '') + (d.catalyst ? '<p style="font-size:12.5px;color:#c9d2ee"><b class="mono" style="color:var(--cy);font-size:11px">CATALYST</b><br>' + esc(d.catalyst) + '</p>' : '') + (d.risk ? '<p style="font-size:12.5px;color:#c9d2ee"><b class="mono" style="color:var(--pk);font-size:11px">RISK</b><br>' + esc(d.risk) + '</p>' : '') + (d.reason ? '<p style="font-size:12.5px;color:#c9d2ee"><b class="mono" style="color:var(--pk);font-size:11px">REASON</b><br>' + esc(d.reason) + '</p>' : '') + '</div>'; }
  h += '<h3>Supply-chain neighbours · ' + nbs.length + '</h3>' + (nbs.length ? nbs.slice(0, 80).map(([o2, ty, st, role, dir]) => '<div class="nb" data-tk="' + esc(o2) + '"><span class="nt">' + (dir === "out" ? "→ " : "← ") + esc(o2) + '</span><span class="ty">' + esc(ty) + '<br><span style="color:' + ({critical: "#ff5c7a", strong: "#f472b6", significant: "#fbbf24", moderate: "#a78bfa"}[st] || "#5b6687") + '">' + esc(st) + '</span></span><span class="rl2">' + esc(role || "") + '</span></div>').join("") + (nbs.length > 80 ? '<div class="mut" style="padding:8px 0">+' + (nbs.length - 80) + ' more</div>' : '') : '<div class="mut">No links in the current graph.</div>');
  const dr = $("drawer"); dr.innerHTML = h; dr.scrollTop = 0; dr.classList.add("on"); $("scrim").classList.add("on");
  $("dx").onclick = closeDrawer; dr.querySelectorAll(".nb[data-tk]").forEach(x => x.onclick = () => openDrawer(x.dataset.tk));
  if (current === "graph" && G.focus) G.focus(tk);
}
function closeDrawer(){ $("drawer").classList.remove("on"); $("scrim").classList.remove("on"); }
$("scrim").onclick = closeDrawer;

$("foot").textContent = "Stocky viewer · generated " + String(D.generated || "").replace("T", " ") + " · " + D.uni_count + " tickers · " + ((D.graph || {}).edges || 0) + " links · paper simulation only, nothing here places trades or is investment advice";
const start = (location.hash || "").slice(1);
show(TABS.some(t => t[0] === start) ? start : "summary");
})();
</script></body></html>
"""
html_out = HTML.replace("__DATA_JSON__", payload)
with open(os.path.join(OUT, "index.html"), "w", encoding="utf-8") as f:
    f.write(html_out)
print("viewer:", os.path.join(OUT, "index.html"), "| bytes:", len(html_out))
print("coverage dived:", dived, "/", len(tickers), "| tiers:", dict(tier_total))

# DB-DEPTH: imp_* was refreshed and the two step-12 surfaces embedded just
# before the render (see the block after con.close()), so no second importer
# run is needed after the write. The importer is idempotent if someone calls it.
if _IMP_MISSING:
    raise SystemExit(3)
