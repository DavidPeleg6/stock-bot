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
    ticker TEXT, section_date TEXT, tier TEXT,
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
claims_inserted = claims_skipped = claims_superseding = 0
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
            cur.execute("INSERT OR IGNORE INTO claims (ticker, section_date, tier, text, has_source, source_url, dedupe_key, supersedes_claim_id, imported_at) VALUES (?,?,?,?,?,?,?,?,?)",
                        (t, date, tier, s[:600], has_src, url, dkey, sup, now))
            if cur.rowcount:
                claims_inserted += 1
                claims_tier[tier] += 1
                if sup: claims_superseding += 1
                if url:
                    h = hist_by_ticker_url.setdefault((t, url), [])
                    h.append((cur.lastrowid, _toks(s), _subj(s)))
                    del h[:-20]
            else:
                claims_skipped += 1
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
for _b in _conv_buckets:
    _cal_rows.append(("conviction_bucket_" + _b["bucket"] + "_mean_return", str(_b["mean_return"]), _b["n"], "descriptive only; n small, not a calibration claim"))
for _m, _v, _n, _note in _cal_rows:
    cur.execute("INSERT INTO calibration_metrics VALUES (?,?,?,?)", (_m, _v, _n, _note))
cur.execute("INSERT INTO batches VALUES (?,?,?)", ("universe+graph+plan+notes snapshot", len(tickers), now))
con.commit()
counts = {tname: cur.execute(f"SELECT COUNT(*) FROM {tname}").fetchone()[0] for tname in ("tickers", "edges", "plan_positions", "plan_meta", "plan_candidates", "plan_excluded", "plan_hypotheses", "sections", "claims", "prices", "position_outcomes", "test_outcomes", "plan_outcome", "decisions", "calibration_metrics")}
print("decisions:", counts.get("decisions"), "| calibration_metrics:", counts.get("calibration_metrics"))
print("claims superseding:", claims_superseding, "| duplicates skipped:", claims_skipped, "| by tier:", dict(claims_tier))
print("outcomes: latest", _latest_global, "| portfolio", _portfolio_return, "| SOXX", _soxx_ret, "| SPY", _spy_ret, "| EW universe", _ew_ret, f"(n={_ew_n})", "| ranks13-30", _ranks_ret, f"(n={_ranks_n})", "| tests resolved/pending/expired/nodata:", _n_res, _n_pen, _n_exp, _n_nodata, "| prices rows:", _prices_inserted)
con.close()
print("db:", db_path, counts)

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
payload = json.dumps(DATA).replace("</script", "<\\/script")

HTML = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Stocky Portfolio Viewer</title>
<style>
:root{--fg:#e8e9ea;--mut:#9aa3ab;--acc:#ffb347;--bg:#17191c;--card:#1f2226;--line:#33383e;--good:#7fc97f;--bad:#e88a8a}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);font:15px/1.5 system-ui,Segoe UI,Arial,sans-serif}
header{padding:18px 22px 6px}h1{margin:0 0 4px;font-size:22px}h1 .sub{color:var(--mut);font-size:13px;font-weight:400}
nav{display:flex;gap:8px;flex-wrap:wrap;padding:10px 22px;border-bottom:1px solid var(--line)}
nav button{background:var(--card);color:var(--fg);border:1px solid var(--line);border-radius:20px;padding:7px 16px;cursor:pointer;font-size:14px}
nav button.on{background:var(--acc);color:#1a1a1a;border-color:var(--acc);font-weight:600}
main{padding:16px 22px 40px;max-width:1180px}section{display:none}section.on{display:block}
table{border-collapse:collapse;width:100%;margin:8px 0 18px;font-size:14px}
th,td{border-bottom:1px solid var(--line);padding:6px 8px;text-align:left;vertical-align:top}
th{color:var(--mut);font-weight:600;cursor:pointer;white-space:nowrap}td.num,th.num{text-align:right}
.bar{height:8px;background:var(--acc);border-radius:4px;min-width:2px}
.barwrap{background:#2a2e33;border-radius:4px;width:150px;height:8px;display:inline-block;vertical-align:middle;margin-left:8px}
.chip{display:inline-block;border:1px solid var(--line);border-radius:12px;padding:1px 9px;margin:2px 3px 2px 0;font-size:12.5px;background:var(--card)}
.meta{color:var(--mut);font-size:13px}.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px 16px;margin:10px 0}
input[type=search]{background:var(--card);color:var(--fg);border:1px solid var(--line);border-radius:8px;padding:8px 12px;font-size:15px;width:min(420px,90%)}
.pos{color:var(--good)}.neg{color:var(--bad)}.warn{color:var(--acc)}
.kpis{display:flex;gap:18px;flex-wrap:wrap;margin:6px 0 14px}.kpi{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:10px 16px}
.kpi b{font-size:20px;display:block}.kpi span{color:var(--mut);font-size:12px}
small{color:var(--mut)}
</style></head><body>
<header><h1>Stocky Portfolio Viewer <span class="sub" id="gen"></span></h1>
<div class="meta" id="planmeta"></div></header>
<nav id="tabs"></nav>
<main>
<section id="s-plan"></section>
<section id="s-tickers"><input type="search" id="q" placeholder="Search ticker or company…">
<div id="tickerwrap"></div></section>
<section id="s-coverage"></section>
<section id="s-decisions"></section>
<section id="s-calibration"></section>
<section id="s-graph"></section>
</main>
<script>
const D = __DATA_JSON__;
const $ = id => document.getElementById(id);
const el = (tag, txt, cls) => { const e = document.createElement(tag); if (txt != null) e.textContent = txt; if (cls) e.className = cls; return e; };
$("gen").textContent = "generated " + D.generated.replace("T", " ");
const pm = D.plan_meta;
$("planmeta").textContent = "Engine plan " + (pm.month||"") + " · as of " + (pm.asof||"") + " · simulated $" + (pm.capital||"") + (pm.simulated ? " (paper)" : "") + " · universe " + D.uni_count + " tickers · deep-dive coverage " + D.coverage.pct + "%";
const TABS = [["plan","Current plan"],["decisions","Decisions"],["calibration","Calibration"],["tickers","Tickers"],["coverage","Coverage & signals"],["graph","Graph"]];
TABS.forEach(([id,label]) => { const b = el("button", label); b.id = "tab-"+id; b.onclick = () => show(id); $("tabs").appendChild(b); });
function show(id){ TABS.forEach(([t]) => { $("s-"+t).classList.toggle("on", t===id); $("tab-"+t).classList.toggle("on", t===id); }); }
function fmt(x){ return (x==null ? "—" : (typeof x==="number" ? (Math.abs(x)>=100? x.toFixed(0) : x.toFixed(2)) : String(x))); }
(function renderPlan(){
  const s = $("s-plan");
  const k = el("div", null, "kpis");
  const invested = D.plan_meta.invested, cash = D.plan_meta.cash;
  [[D.positions.length + "", "positions"], [fmt(invested), "invested $"], [fmt(cash), "cash $"], [(Array.isArray(D.plan_meta.candidates_considered) ? D.plan_meta.candidates_considered.length : (D.plan_meta.candidates_considered ?? "—")), "candidates considered"]].forEach(([v,l]) => {
    const d = el("div", null, "kpi"); d.appendChild(el("b", v)); d.appendChild(el("span", l)); k.appendChild(d);
  });
  s.appendChild(k);
  const note = el("div", "Tier framework (30% conservative / 70% aggressive) applies to the new plan system (Phase D). The live engine plan below is shown as-is.", "card");
  s.appendChild(note);
  const tbl = el("table"); const tr = el("tr");
  ["Ticker","Weight","$","Shares","Entry","Composite","Scores (top signals)"].forEach(h => tr.appendChild(el("th", h)));
  tbl.appendChild(tr);
  D.positions.forEach(p => {
    const r = el("tr");
    r.appendChild(el("td", p.ticker));
    const wtd = el("td", null, "num"); wtd.textContent = (p.weight!=null ? (p.weight*100).toFixed(1)+"%" : "—");
    const bw = el("span", null, "barwrap"); const bar = el("span", null, "bar"); bar.style.width = ((p.weight||0)*100*3.2)+"%"; bar.style.display="block"; bw.appendChild(bar); wtd.appendChild(bw);
    r.appendChild(wtd);
    r.appendChild(el("td", fmt(p.dollars), "num"));
    r.appendChild(el("td", fmt(p.shares), "num"));
    r.appendChild(el("td", (p.entry_price??"—") + (p.entry_date ? " · "+p.entry_date : "")));
    r.appendChild(el("td", fmt(p.composite), "num"));
    const sc = p.scores||{}; const parts = [];
    ["momentum_12_1","analyst_upside","quality","llm_conviction","customer_spillover"].forEach(k2 => { if (sc[k2]!=null) parts.push(k2.replace(/_/g," ") + " " + fmt(sc[k2])); });
    r.appendChild(el("td", parts.join(" · ")));
    tbl.appendChild(r);
  });
  s.appendChild(tbl);
  if (D.excluded && D.excluded.length){ const c = el("div", null, "card"); c.appendChild(el("b", "Excluded by conviction gate: ")); D.excluded.forEach(x => c.appendChild(el("span", typeof x==="string"? x : (x.ticker || JSON.stringify(x)), "chip"))); s.appendChild(c); }
  { const c = el("div", null, "card"); c.appendChild(el("b", "Why in / why out (from DB — plan_positions + plan_candidates + plan_excluded):"));
    D.positions.forEach(p => { const d = el("div"); const sc=p.scores||{}; d.textContent = p.ticker + " IN · composite " + fmt(p.composite) + " · conviction " + fmt(p.conviction) + " · spillover " + fmt(sc.customer_spillover) + " · momentum " + fmt(sc.momentum_12_1) + " · quality " + fmt(sc.quality) + " — " + (p.thesis||""); c.appendChild(d); });
    (D.excluded||[]).forEach(x => { if (typeof x!=="string" && x && x.ticker){ const cand = (D.candidates||[]).find(y => y.ticker===x.ticker); const d = el("div"); d.textContent = x.ticker + " OUT · " + (x.reason||"") + (cand ? " · composite0 " + fmt(cand.composite0) + " → " + fmt(cand.composite) + " · scores " + JSON.stringify(cand.scores||{}) : ""); c.appendChild(d); } });
    s.appendChild(c); }
  { const o = D.outcomes; if (o){ const c = el("div", null, "card");
    c.appendChild(el("b", "Outcomes since entry (nightly evaluation from ohlcv closes, " + o.asof + " → " + o.latest_date + "): "));
    const pc = (v) => v==null ? "—" : (v*100).toFixed(2)+"%";
    c.appendChild(el("span", "portfolio (weighted, ex-cash) " + pc(o.portfolio_return) + " · SOXX " + pc(o.soxx_return) + " · SPY " + pc(o.spy_return) + " · QQQ " + pc(o.qqq_return) + " · EW universe " + pc(o.ew_universe_return) + " (n=" + o.ew_n + ") · ranks 13–30 EW " + pc(o.ranks13_30_return) + " (n=" + o.ranks_n + ")"));
    o.positions.forEach(p => { const d = el("div"); d.textContent = p.ticker + " " + pc(p.return) + (p.latest_close!=null ? " (close " + fmt(p.latest_close) + " on " + p.latest_date + ")" : ""); d.className = p.return==null ? "" : (p.return>=0 ? "pos" : "neg"); c.appendChild(d); });
    const tc = el("div"); tc.textContent = "Hypothesis tests: " + o.n_resolved + " resolved · " + o.n_pending + " pending (check dates in DB test_outcomes) · interim direction pass " + o.interim_pass + "/" + o.n_pending + " — pending is NOT scored"; c.appendChild(tc);
    o.tests.forEach(t => { const d = el("div", null, "meta"); d.textContent = t.ticker + " · " + t.type + " " + t.a + (t.b ? " vs " + t.b : "") + " · observed " + (t.observed==null ? "—" : (t.observed*100).toFixed(2)+"%") + " · " + t.status + " · check " + (t.check_date||"—"); c.appendChild(d); });
    s.appendChild(c); } }
  if (D.data_gaps && D.data_gaps.length){ const c = el("div", null, "card"); c.appendChild(el("b", "Data gaps: ")); c.appendChild(el("span", D.data_gaps.map(x => typeof x==="string"? x : JSON.stringify(x)).join("; "))); s.appendChild(c); }
  const mc = el("div", null, "card"); mc.appendChild(el("b", "Engine weights (frozen snapshot): ")); mc.appendChild(el("span", JSON.stringify(D.model_config))); s.appendChild(mc);
})();
let sortKey = "ticker", sortDir = 1;
function renderTickers(filter){
  const wrap = $("tickerwrap"); wrap.innerHTML = "";
  const tbl = el("table"); const tr = el("tr");
  [["ticker","Ticker"],["company","Company"],["bucket","Bucket"],["note","Note"],["last","Last dive"],["sections","Sections"],["degree","#Links"]].forEach(([k,h]) => {
    const th = el("th", h); th.onclick = () => { if (sortKey===k) sortDir*=-1; else { sortKey=k; sortDir=1; } renderTickers($("q").value); }; tr.appendChild(th);
  });
  const thp = el("th", "In plan"); tr.appendChild(thp);
  tbl.appendChild(tr);
  const f = (filter||"").toUpperCase();
  const rows = D.tickers.filter(r => !f || r.ticker.includes(f) || (r.company||"").toUpperCase().includes(f));
  rows.sort((a,b) => { const x=a[sortKey]??"", y=b[sortKey]??""; return (x<y?-1:x>y?1:0)*sortDir; });
  rows.forEach(r => {
    const row = el("tr");
    row.appendChild(el("td", r.ticker));
    row.appendChild(el("td", r.company || "—"));
    row.appendChild(el("td", r.bucket==="core" ? "core" : "supply chain"));
    row.appendChild(el("td", r.note ? (r.lines+" lines") : "missing"));
    row.appendChild(el("td", r.last || "—"));
    row.appendChild(el("td", r.sections, "num"));
    row.appendChild(el("td", r.degree, "num"));
    row.appendChild(el("td", r.in_plan ? "★ plan" : ""));
    tbl.appendChild(row);
  });
  wrap.appendChild(tbl);
  const m = el("div", rows.length + " shown of " + D.uni_count, "meta"); wrap.appendChild(m);
}
$("q").addEventListener("input", e => renderTickers(e.target.value));
renderTickers("");
(function renderCoverage(){
  const s = $("s-coverage");
  const k = el("div", null, "kpis");
  [[D.coverage.dived + "", "tickers with dated analysis sections"], [D.coverage.pct + "%", "coverage"], [D.tickers.filter(r=>r.validation).length + "", "notes with validation sections"]].forEach(([v,l]) => {
    const d = el("div", null, "kpi"); d.appendChild(el("b", v)); d.appendChild(el("span", l)); k.appendChild(d);
  });
  s.appendChild(k);
  const c = el("div", null, "card"); c.appendChild(el("b", "Certainty-tag counts across universe notes: "));
  Object.entries(D.coverage.tiers).forEach(([t,n]) => c.appendChild(el("span", t + " " + n, "chip")));
  s.appendChild(c);
  const never = D.tickers.filter(r => r.sections===0);
  const c2 = el("div", null, "card"); c2.appendChild(el("b", "No dated sections yet (" + never.length + "): ")); c2.appendChild(el("span", never.slice(0,60).map(r=>r.ticker).join(", ") + (never.length>60 ? " …" : ""))); s.appendChild(c2);
  const recent = D.tickers.filter(r=>r.last).sort((a,b)=> b.last.localeCompare(a.last)).slice(0,15);
  const t2 = el("table"); const tr = el("tr"); ["Ticker","Last dive","Sections","Validation sections"].forEach(h=>tr.appendChild(el("th",h))); t2.appendChild(tr);
  recent.forEach(r => { const row = el("tr"); row.appendChild(el("td", r.ticker)); row.appendChild(el("td", r.last)); row.appendChild(el("td", r.sections,"num")); row.appendChild(el("td", r.validation,"num")); t2.appendChild(row); });
  s.appendChild(t2);
})();
(function renderGraph(){
  const s = $("s-graph");
  const c = el("div", null, "card");
  c.appendChild(el("b", D.graph.edges + " edges. ")); c.appendChild(el("span", "Types: " + Object.entries(D.graph.types).map(([k,v])=>k+" "+v).join(" · ")));
  s.appendChild(c);
  const t2 = el("table"); const tr = el("tr"); ["Ticker","Links (degree)"].forEach(h=>tr.appendChild(el("th",h))); t2.appendChild(tr);
  D.graph.top_degree.forEach(([t,n]) => { const row = el("tr"); row.appendChild(el("td", t)); row.appendChild(el("td", n, "num")); t2.appendChild(row); });
  s.appendChild(t2);
  const c2 = el("div", null, "card"); c2.appendChild(el("span", "Strength mix: " + Object.entries(D.graph.strengths).map(([k,v])=>k+" "+v).join(" · ") + ".  Full ego-graph visualization is Phase E-2; v1 is list-based and read-only.")); s.appendChild(c2);
})();
(function renderDecisions(){
  const s = $("s-decisions");
  const decs = D.decisions || [];
  const cal = D.calibration || {};
  const dc = cal.decisions || {};
  const k = el("div", null, "kpis");
  [[String(dc.in ?? decs.filter(d=>d.decision==="IN").length), "IN (selected)"], [String(dc.out_excluded ?? decs.filter(d=>d.decision==="OUT_EXCLUDED").length), "OUT — excluded by conviction gate"], [String(dc.out_not_selected ?? decs.filter(d=>d.decision==="OUT_NOT_SELECTED").length), "OUT — not selected"], [String(dc.total ?? decs.length), "candidates considered"]].forEach(([v,l]) => {
    const d = el("div", null, "kpi"); d.appendChild(el("b", v)); d.appendChild(el("span", l)); k.appendChild(d);
  });
  s.appendChild(k);
  const note = el("div", "One row per candidate considered, from DB decisions (plan_candidates + plan_positions + plan_excluded). IN shows engine thesis/catalyst/risk verbatim; OUT_EXCLUDED shows the gate reason; OUT_NOT_SELECTED = not in positions and not in excluded_by_conviction. Read-only display of the engine plan — no allocations are made here.", "card");
  s.appendChild(note);
  const pc = (v) => v==null ? "—" : (v*100).toFixed(2)+"%";
  const testsOf = (tk) => ((D.outcomes && D.outcomes.tests) || []).filter(t => t.ticker===tk);
  const tbl = el("table"); const tr = el("tr");
  ["#","Ticker","Decision","Composite0 → Composite","Conviction","Weight","Scores (mom · spill · qual · upside)","Why (thesis / reason)","Return since entry","Tests"].forEach(h => tr.appendChild(el("th", h)));
  tbl.appendChild(tr);
  decs.forEach(d => {
    const r = el("tr");
    r.appendChild(el("td", String(d.rank ?? "—"), "num"));
    r.appendChild(el("td", d.ticker || "—"));
    const dc2 = el("td", d.decision || "—"); dc2.className = d.decision==="IN" ? "pos" : (d.decision==="OUT_EXCLUDED" ? "neg" : "warn"); r.appendChild(dc2);
    r.appendChild(el("td", fmt(d.composite0) + " → " + fmt(d.composite), "num"));
    r.appendChild(el("td", fmt(d.conviction), "num"));
    r.appendChild(el("td", d.weight==null ? "—" : (d.weight*100).toFixed(1)+"%", "num"));
    const sc = d.scores || {};
    r.appendChild(el("td", [fmt(sc.momentum_12_1), fmt(sc.customer_spillover), fmt(sc.quality), fmt(sc.analyst_upside)].join(" · ")));
    r.appendChild(el("td", d.decision==="IN" ? (d.thesis || "") : (d.reason || "—")));
    const rc = el("td", pc(d.return), "num"); if (d.return!=null) rc.className = d.return>=0 ? "pos" : "neg"; r.appendChild(rc);
    const ts = testsOf(d.ticker);
    r.appendChild(el("td", ts.length ? ts.map(t => t.status + " · check " + (t.check_date||"—")).join("; ") : "—"));
    tbl.appendChild(r);
  });
  s.appendChild(tbl);
})();
(function renderCalibration(){
  const s = $("s-calibration");
  const c = D.calibration || {};
  const t = c.tests || {}, r = c.returns || {}, cl = c.claims || {};
  const pc = (v) => v==null ? "—" : (v*100).toFixed(2)+"%";
  const pr = (v) => v==null ? "—" : (v*100).toFixed(1)+"%";
  const k = el("div", null, "kpis");
  [[pr(t.pass_rate_resolved), "resolved-test pass rate (n=" + ((t.pass||0)+(t.fail||0)) + " scored)"], [pr(t.interim_rate), "pending interim pass — NOT scored (n=" + (t.interim_n||0) + ")"], [pc(r.portfolio), "portfolio since entry (" + (c.asof||"") + " → " + (c.latest_date||"") + ")"], [String(cl.sourced_pct ?? "—") + "%", "claims with Source: (" + (cl.total||0) + " claims)"]].forEach(([v,l]) => {
    const d = el("div", null, "kpi"); d.appendChild(el("b", v)); d.appendChild(el("span", l)); k.appendChild(d);
  });
  s.appendChild(k);
  const mkTable = (heads, rows) => { const tb = el("table"); const tr = el("tr"); heads.forEach(h => tr.appendChild(el("th", h))); tb.appendChild(tr); rows.forEach(cells => { const row = el("tr"); cells.forEach((x,i) => row.appendChild(el("td", String(x), i>0 ? "num" : ""))); tb.appendChild(row); }); return tb; };
  const c1 = el("div", null, "card"); c1.appendChild(el("b", "Hypothesis tests (DB test_outcomes): "));
  c1.appendChild(el("span", "total " + (t.total||0) + " · resolved " + (t.resolved||0) + " (pass " + (t.pass||0) + " / fail " + (t.fail||0) + ") · pending " + (t.pending||0) + " · expired-unresolved " + (t.expired_unresolved||0) + " · no-data " + (t.no_data||0) + ". Pending tests are NOT scored; interim direction is shown only to avoid false precision."));
  s.appendChild(c1);
  s.appendChild(mkTable(["Return since plan asof " + (c.asof||""), "Value", "n"], [
    ["Portfolio (weighted, ex-cash)", pc(r.portfolio), String(((D.outcomes||{}).positions||[]).length)],
    ["EW universe", pc(r.ew_universe), String(r.ew_n ?? "—")],
    ["Ranks 13–30 EW (candidates)", pc(r.ranks13_30), String(r.ranks_n ?? "—")],
    ["SOXX", pc(r.soxx), "1"], ["SPY", pc(r.spy), "1"], ["QQQ", pc(r.qqq), "1"],
  ]));
  const c2 = el("div", null, "card"); c2.appendChild(el("b", "Conviction buckets vs return since entry (descriptive, small n — not a calibration claim):"));
  s.appendChild(c2);
  s.appendChild(mkTable(["Conviction bucket", "n", "Mean return"], (c.conviction_buckets||[]).map(b => [b.bucket, String(b.n), pc(b.mean_return)])));
  const c3 = el("div", null, "card"); c3.appendChild(el("b", "Enrichment corpus (DB claims): "));
  Object.entries(cl.by_tier || {}).forEach(([tk,n]) => c3.appendChild(el("span", tk + " " + n, "chip")));
  c3.appendChild(el("span", "sourced " + (cl.sourced||0) + "/" + (cl.total||0) + " (" + (cl.sourced_pct ?? "—") + "%) · superseding " + (cl.superseding ?? 0) + " · coverage dived " + ((c.coverage||{}).dived||0) + "/" + ((c.coverage||{}).total||0) + " (" + ((c.coverage||{}).pct ?? "—") + "%)"));
  s.appendChild(c3);
  const c4 = el("div", null, "card"); c4.appendChild(el("b", "Decisions funnel (DB decisions): "));
  const dc = c.decisions || {}; c4.appendChild(el("span", (dc.total||0) + " candidates → " + (dc.in||0) + " IN · " + (dc.out_excluded||0) + " OUT excluded by conviction gate · " + (dc.out_not_selected||0) + " OUT not selected. Full per-ticker rows on the Decisions tab."));
  s.appendChild(c4);
})();
show("plan");
</script></body></html>
"""
html_out = HTML.replace("__DATA_JSON__", payload)
with open(os.path.join(OUT, "index.html"), "w", encoding="utf-8") as f:
    f.write(html_out)
print("viewer:", os.path.join(OUT, "index.html"), "| bytes:", len(html_out))
print("coverage dived:", dived, "/", len(tickers), "| tiers:", dict(tier_total))
