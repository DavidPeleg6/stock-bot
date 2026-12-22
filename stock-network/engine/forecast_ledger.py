"""Stocky v6: forecast ledger. Resolvable 1-month sub-questions per name, each with a market-implied reference q
declared BEFORE forecasting (A3); forecaster slots give p; the signal is the gap (p - q) x payoff.

Files (raw_data/forecasts/):
  questions_<M>.json   question set, rules and q per question (written once, before any forecast)
  ledger.jsonl         one row per qid x slot-version x sample. APPEND-ONLY, rows never edited; chained ledger_hash (A4)
  resolutions.jsonl    outcome per qid (separate file, keyed by qid)
  scores_<M>.json      Brier / log loss / Brier of q / skill per version x class, Brier vs k samples (A7)
  pooled_<M>.json      pooled p per qid (tournament weights, calibration), dispersion, agreement
  flips_<M>.json       A9 blind mid-month re-ask: holdings whose view flipped
Classes: ret_up, beat_spy, tail_up (> +1 sigma_h), tail_dn (< -1 sigma_h), eps_beat (earnings inside the window),
         pt_rev_up (30-day consensus PT change > 0 at the end), event_llm (model-proposed, weight 0 until audited),
         ret_up_reask / beat_spy_reask (A9).
Month M window: close of the last trading day <= end of M-1  ->  close of the last trading day <= end of M.
A pilot month "YYYY-MM-pilot" runs from the last price date to the end of YYYY-MM.
Leakage (A4): a row is live only if created before the first US open after the window start; only live rows are scored.

CLI:
  --generate --month M [--tickers A B] [--slots s1 s2] [--samples N] [--max-parallel N] [--asof D]
  --resolve | --score --month M | --gap --month M | --pool --month M | --reask [--month M] | --questions --month M
"""
import argparse, hashlib, json, math, os, re, sys, threading, time, traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
from util import RAW, ROOT, STATUS, load_json, save_json, load_prices, load_config, log, month_end, prev_month, next_month  # noqa: E402
import market_implied as MI  # noqa: E402

FC = Path(os.environ.get("STOCKNET_FC_DIR") or (RAW / "forecasts"))   # env override = sandbox tests
LEDGER = FC / "ledger.jsonl"
RESOL = FC / "resolutions.jsonl"
CLASSES = ["ret_up", "beat_spy", "tail_up", "tail_dn", "eps_beat", "pt_rev_up", "event_llm"]
DEFAULT_CW = {"ret_up": 1, "beat_spy": 1, "tail_up": 0.5, "tail_dn": 0.5, "eps_beat": 1, "pt_rev_up": 0.5, "event_llm": 0}
P_MIN, P_MAX = 0.02, 0.98
_lock = threading.Lock()


# ------------------------------------------------------------------ io
class _FileLock:
    def __init__(self, path, stale_s=600):
        self.path, self.stale_s = Path(path), stale_s

    def __enter__(self):
        while True:
            try:
                self.fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                return self
            except FileExistsError:
                try:
                    if time.time() - self.path.stat().st_mtime > self.stale_s:
                        self.path.unlink()
                except FileNotFoundError:
                    pass
                time.sleep(0.1)

    def __exit__(self, *a):
        os.close(self.fd)
        self.path.unlink(missing_ok=True)


def _read_jsonl(p):
    out = []
    if Path(p).exists():
        for ln in Path(p).read_text(encoding="utf-8").splitlines():
            if ln.strip():
                try:
                    out.append(json.loads(ln))
                except json.JSONDecodeError:
                    pass
    return out


def load_ledger(month=None):
    rows = _read_jsonl(LEDGER)
    return [r for r in rows if month is None or r.get("month") == month]


def load_resolutions():
    return {r["qid"]: r for r in _read_jsonl(RESOL)}


def _last_hash():
    if not LEDGER.exists() or LEDGER.stat().st_size == 0:
        return "genesis"
    with LEDGER.open("rb") as f:
        f.seek(0, 2)
        size = f.tell()
        f.seek(max(0, size - 65536))
        lines = [ln for ln in f.read().decode("utf-8", "replace").splitlines() if ln.strip()]
    try:
        return json.loads(lines[-1]).get("ledger_hash", "genesis")
    except Exception:
        return "unknown"


def append_rows(rows):
    """Append with a chained hash: ledger_hash = sha1(prev_hash + canonical row)."""
    if not rows:
        return
    FC.mkdir(parents=True, exist_ok=True)
    with _lock, _FileLock(FC / "ledger.lock"):
        prev = _last_hash()
        with LEDGER.open("a", encoding="utf-8") as f:
            for r in rows:
                r = {k: v for k, v in r.items() if k != "ledger_hash"}
                body = json.dumps(r, sort_keys=True, ensure_ascii=False, default=str)
                r["prev_hash"] = prev
                r["ledger_hash"] = hashlib.sha1((prev + body).encode("utf-8")).hexdigest()
                prev = r["ledger_hash"]
                f.write(json.dumps(r, ensure_ascii=False, default=str) + "\n")


def verify_chain():
    prev, bad = "genesis", []
    for i, r in enumerate(_read_jsonl(LEDGER)):
        h, ph = r.get("ledger_hash"), r.get("prev_hash")
        body = json.dumps({k: v for k, v in r.items() if k not in ("ledger_hash", "prev_hash")}, sort_keys=True, ensure_ascii=False, default=str)
        if ph != prev or hashlib.sha1((ph + body).encode("utf-8")).hexdigest() != h:
            bad.append(i)
        prev = h
    return bad


# ------------------------------------------------------------------ windows / questions
def _last_bday(d):
    return pd.Timestamp(np.busday_offset(np.datetime64(str(d)[:10]), 0, roll="backward")).date()


def window(month, asof):
    if month.endswith("-pilot"):
        return str(asof), str(month_end(month[:7]))
    return str(month_end(prev_month(month))), str(month_end(month))


def live_cutoff(start_date):
    """First US open after the window start (14:30 UTC on the next business day)."""
    nb = pd.Timestamp(np.busday_offset(np.datetime64(str(start_date)[:10]), 1, roll="forward")).date()
    return datetime(nb.year, nb.month, nb.day, 14, 30, tzinfo=timezone.utc)


def qpath(month):
    return FC / f"questions_{month}.json"


def _qid(month, t, cls):
    return f"{month}|{t}|{cls}"


def make_questions(month, t, asof, start, end, events):
    px = MI.prices()
    if t not in px.columns or px[t].dropna().empty:
        return []
    spot = float(px[t].loc[: pd.Timestamp(asof)].dropna().iloc[-1])
    sig, src = MI.sigma_h(t, asof, end)
    srel = MI.sigma_rel(t, asof, end)
    base = {"month": month, "ticker": t, "asof": str(asof), "start_date": start, "end_date": end, "resolve_by": end, "spot": round(spot, 4),
            "sigma_h": None if sig is None else round(sig, 5), "sigma_src": src, "sigma_rel": None if srel is None else round(srel, 5)}
    qs = []
    win = f"from the close of the last trading day on/before {start} to the close of the last trading day on/before {end}"

    def add(cls, text, rule, **kw):
        q = dict(base, qid=_qid(month, t, cls), **{"class": cls, "text": text, "resolution_rule": rule}, **kw)
        q["market_q"], q["market_q_src"] = MI.market_q(q)
        qs.append(q)

    add("ret_up", f"Will {t} close higher {win}?", "close(end)/close(start)-1 > 0 (raw_data/price_data.json)", threshold=0.0)
    add("beat_spy", f"Will {t}'s price return beat SPY's price return {win}?", "r(T) > r(SPY) over the window (price_data.json)", threshold=0.0)
    if sig:
        add("tail_up", f"Will {t} rise more than {sig:+.1%} (one implied sigma) {win}?", f"r(T) > +{sig:.4f}", threshold=round(sig, 5))
        add("tail_dn", f"Will {t} fall more than {sig:.1%} (one implied sigma) {win}?", f"r(T) < -{sig:.4f}", threshold=round(-sig, 5))
    ne = ((events.get(t) or {}).get("next_earnings") or "")[:10]
    if ne and start < ne <= end:
        em = MI.earnings_move(t, asof)
        add("eps_beat", f"Will {t} report EPS above the consensus estimate at its earnings on ~{ne}?",
            "yfinance earnings_dates: Reported EPS > EPS Estimate for the report on/after the date; resolved earnings_date+3d",
            threshold=0.0, earnings_date=ne, earn_move=None if em is None else round(em, 5),
            resolve_by=str((pd.Timestamp(ne) + pd.Timedelta(days=3)).date()))
    if MI.consensus_pt(t, asof) is not None:
        add("pt_rev_up", f"Will {t}'s analyst consensus price target (median of each firm's latest, 120-day window) be higher at {end} than 30 days earlier?",
            "consensus_pt(end)/consensus_pt(end-30d)-1 > 0 (raw_data/analyst_history.parquet)", threshold=0.0)
    return qs


def build_questions(month, asof, tickers):
    """Declare (or extend) the question set for a month. Existing questions are never changed (A3/A4)."""
    start, end = window(month, asof)
    f = qpath(month)
    doc = load_json(f) or {"month": month, "asof": str(asof), "start_date": start, "end_date": end,
                           "created_at": datetime.now().isoformat(timespec="seconds"), "questions": [],
                           "rules": {"window": "close(last trading day <= start) -> close(last trading day <= end)",
                                     "q": "declared before forecasting; options digital/implied vol where available, else normal(0, hist vol); "
                                          "eps_beat = trailing beat rate (default 0.72); pt_rev_up = trailing PT-revision rate (default 0.5)",
                                     "live": "row counts only if created before the first US open after start"}}
    have = {q["ticker"] for q in doc["questions"]}
    ev = (load_json(RAW / "events.json", {}) or {}).get("tickers", {}) or {}
    new = [t for t in tickers if t not in have]
    for t in new:
        try:
            doc["questions"].extend(make_questions(month, t, doc["asof"], doc["start_date"], doc["end_date"], ev))
        except Exception as e:
            log(f"[forecast] questions for {t} failed: {e!r}")
    if new:
        doc["updated_at"] = datetime.now().isoformat(timespec="seconds")
        save_json(f, doc)
    return doc


# ------------------------------------------------------------------ dossier + prompt
def _fund_summary(t):
    f = load_json(RAW / "fundamentals" / f"{t}.json", {}) or {}
    if not f:
        return None
    tt, ra, va = f.get("ttm") or {}, f.get("ratios") or {}, f.get("valuation") or {}
    keep = lambda d, ks: {k: d.get(k) for k in ks if d.get(k) is not None}
    return {"as_of": str(f.get("as_of"))[:10], "ttm": keep(tt, ["revenue", "operating_income", "net_income", "free_cash_flow", "as_of"]),
            "ttm_margins": ra.get("ttm_margins"), "revenue_cagr_3y": ra.get("revenue_cagr_3y"), "roic": ra.get("roic"),
            "valuation": keep(va, ["pe_ttm", "pe_fwd", "ev_ebitda", "ev_sales", "fcf_yield"]), "flags": (f.get("flags") or [])[:6]}


VAULT_COMPANIES = Path.home() / "Documents" / "Obsidian Vault" / "stock-network" / "companies"
NL = "\n"


def _sections(text, level="## "):
    out, cur, buf = {}, None, []
    for ln in text.splitlines():
        if ln.startswith(level) and not ln.startswith(level + "#"):
            if cur:
                out[cur] = NL.join(buf).strip()
            cur, buf = ln[len(level):].strip(), []
        elif cur:
            buf.append(ln)
    if cur:
        out[cur] = NL.join(buf).strip()
    return out


def _clean(x):
    return re.sub(r"\n{2,}", NL, re.sub(r"[ \t]+", " ", x)).strip()


def note_excerpt(t, max_chars=4000, asof=None):
    """Trimmed Obsidian company note (read-only): supply-chain deep dive, classical verdict/bull-bear/risks/moat, and the newest
    dated Stocky deep-research sections (not after asof for historical runs). Empty if the note is missing."""
    f = VAULT_COMPANIES / f"{t}.md"
    if not f.exists():
        return ""
    try:
        txt = f.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    txt = re.sub(r"<!--.*?-->", "", txt, flags=re.S)
    top = _sections(txt)
    parts = []
    dd = top.get("Supply-chain deep dive", "")
    if dd:
        parts.append("SUPPLY-CHAIN DEEP DIVE: " + _clean(dd)[: int(max_chars * 0.3)])
    cl = _sections("## x" + NL + top.get("Classical analysis", ""), "### ")
    cls = " | ".join(f"{k}: {_clean(v)[:350]}" for k, v in cl.items() if k in ("Verdict", "Bull / Bear", "Risks", "Moat"))
    if cls:
        parts.append("CLASSICAL ANALYSIS: " + cls[: int(max_chars * 0.25)])
    live = asof is None or (datetime.now() - datetime.strptime(str(asof)[:10], "%Y-%m-%d")).days <= 5
    dated = []
    for k, v in _sections("## x" + NL + top.get("Stocky notes", ""), "### ").items():
        m = re.search(r"(\d{4}-\d{2}-\d{2})", k)
        if m and (live or m.group(1) <= str(asof)[:10]):
            dated.append((m.group(1), v))
    dated.sort(key=lambda x: x[0], reverse=True)
    budget = max_chars - sum(len(x) for x in parts) - 80
    notes = []
    for d, v in dated:
        if budget <= 200:
            break
        notes.append((f"[{d}] " + _clean(v))[:budget])
        budget -= len(notes[-1])
    if notes:
        parts.append("DEEP-RESEARCH NOTES (newest first; sourced bullets by Stocky): " + " || ".join(notes))
    return NL.join(parts)[:max_chars]


def dossier(t, asof, graph, status, events, news, ripple_preds):
    import recommend as R
    s = status.get(t) or {}
    row = {k: s.get(k) for k in ("company", "industry", "price", "market_cap", "forward_pe", "revenue_growth_pct", "gross_margin_pct",
                                  "operating_margin_pct", "beta", "analyst", "signals", "rating")}
    lo = (pd.Timestamp(asof) - pd.Timedelta(days=30)).strftime("%Y-%m-%d")
    rip = [{"date": p.get("asof"), "event": p.get("event_summary"), "sign": p.get("sign"), "exp_excess_bps": p.get("exp_bps"),
            "priced": p.get("priced"), "chain": (p.get("chain") or "")[:200]}
           for p in ripple_preds if p.get("ticker") == t and str(p.get("asof", "")) >= lo][:5]
    nw = [f'{str(n.get("published", ""))[:10]} {n.get("publisher")}: {n.get("title")}' for n in (news.get(t) or [])[:8]]
    return {"ticker": t, "status_json": row, "fundamentals": _fund_summary(t), "graph_edges": R.ticker_edges(graph, t, 10, 220),
            "obsidian_note": note_excerpt(t, 4000, asof),
            "ripple_last_30d": rip, "research_notes": R.stocky_claims(t, str(asof), k=6, chars=220, days=45),
            "news_headlines": nw, "event_dates": events.get(t)}


def forecast_prompt(t, questions, dos, today):
    ql = [{"qid": q["qid"], "class": q["class"], "question": q["text"], "market_q": q["market_q"], "q_source": q["market_q_src"],
           "resolves": q.get("resolve_by")} for q in questions]
    body = json.dumps({"dossier": dos, "questions": ql}, ensure_ascii=False, default=str, separators=(",", ":"))
    return f"""You are a calibrated forecaster for a SIMULATED (paper-trading, no real money) stock research system. Today is {today}.
Company: {t} ({(dos.get('status_json') or {}).get('company') or 'see dossier'}). Confirm the company identity from the dossier before searching.
Below are resolvable questions about the next ~month and, for each, market_q = the market-implied or base-rate probability
(options prices, historical vol, the company's own beat rate). Your job is to find EDGE: evidence the market price does not yet reflect.
Method for EACH question: (1) start from the base rate / market_q, (2) gather evidence (USE WEB SEARCH for news, guidance, filings,
supply-chain read-throughs of the last ~4 weeks; the dossier has our graph edges, research notes and headlines), (3) adjust, (4) give p.
Rules:
- p in [0.02, 0.98]. p == market_q is the right answer when you have no edge. Move away from market_q only for specific, checkable evidence.
- The dossier carries our own research: graph_edges (researched supply-chain links with hypotheses and lead-lag stats),
  obsidian_note (our supply-chain deep dive, classical analysis and dated deep-research notes) and research_notes. Use them as leads
  and check anything that would move your p; say in "evidence" when a note drove an adjustment.
- Every fact you found today needs a source (URL or document name and date) in "sources"; do not quote figures from memory.
- tail_up / tail_dn are about moves beyond one implied sigma; ret_up / beat_spy are about direction.
- Also give a short narrative for the investor report: "thesis" (exactly 2 sentences on the next month), "catalyst" (the key dated
  catalyst inside the window, or "none in window") and "risk" (the key risk). Same sourcing rules: no figures from memory.
- You may propose up to 2 extra yes/no questions ("proposed_events") about this company that resolve inside the window, with your p,
  a base rate and how to check them.
Output ONLY one JSON object:
{{"ticker":"{t}","thesis":"...","catalyst":"...","risk":"...","forecasts":[{{"qid":"...","base_rate":0.5,"evidence":"one or two sentences","adjustment":"why p differs from market_q (or 'none')","p":0.5,"sources":["..."]}}],
 "proposed_events":[{{"text":"...","p":0.3,"base_rate":0.2,"resolve_by":"YYYY-MM-DD","check":"how to verify"}}]}}

DATA:
{body}"""


# ------------------------------------------------------------------ generate
def _ctx_data():
    return (load_json(RAW / "graph.json", {}) or {}, (load_json(STATUS, {}) or {}).get("tickers", {}),
            (load_json(RAW / "events.json", {}) or {}).get("tickers", {}) or {},
            (load_json(RAW / "news.json", {}) or {}).get("tickers", {}) or {},
            _read_jsonl(RAW / "ripple" / "predictions.jsonl"))


def _done_keys(month):
    return {(r["ticker"], r["slot"], r["sample"]) for r in load_ledger(month) if not r["class"].endswith("_reask")}


def _rows_from(obj, qs, slot, info, sample, prompt, month, t, cutoff):
    now = datetime.now(timezone.utc)
    live = now < cutoff
    sha = hashlib.sha1(prompt.encode("utf-8")).hexdigest()
    by = {q["qid"]: q for q in qs}
    rows = []
    for f in (obj.get("forecasts") or []):
        if not isinstance(f, dict) or f.get("qid") not in by:
            continue
        try:
            p = float(f.get("p"))
        except (TypeError, ValueError):
            continue
        if not np.isfinite(p):
            continue
        q = by[f["qid"]]
        rows.append({"qid": q["qid"], "month": month, "ticker": t, "class": q["class"], "text": q["text"],
                     "created_at": now.isoformat(timespec="seconds"), "asof": q["asof"], "resolve_by": q.get("resolve_by"),
                     "threshold": q.get("threshold"), "market_q": q["market_q"], "market_q_src": q["market_q_src"],
                     "slot": slot["id"], "model": info.get("model") or slot.get("model"), "sample": sample,
                     "p": round(float(np.clip(p, P_MIN, P_MAX)), 4),
                     "rationale": " | ".join(str(f.get(k) or "") for k in ("base_rate", "evidence", "adjustment"))[:700],
                     "sources": [str(x)[:200] for x in (f.get("sources") or [])][:6], "prompt_sha1": sha, "live": live})
    for i, e in enumerate((obj.get("proposed_events") or [])[:2]):
        if not isinstance(e, dict) or not e.get("text"):
            continue
        try:
            p, br = float(e.get("p")), float(e.get("base_rate", 0.5))
        except (TypeError, ValueError):
            continue
        qid = f"{month}|{t}|event_llm|{slot['id']}|s{sample}|{i}"
        rows.append({"qid": qid, "month": month, "ticker": t, "class": "event_llm", "text": str(e["text"])[:300],
                     "created_at": now.isoformat(timespec="seconds"), "asof": qs[0]["asof"] if qs else None,
                     "resolve_by": str(e.get("resolve_by") or "")[:10], "threshold": None, "market_q": round(float(np.clip(br, P_MIN, P_MAX)), 4),
                     "market_q_src": "model_declared_base_rate", "slot": slot["id"], "model": info.get("model") or slot.get("model"),
                     "sample": sample, "p": round(float(np.clip(p, P_MIN, P_MAX)), 4), "rationale": str(e.get("check") or "")[:300],
                     "sources": [], "prompt_sha1": sha, "live": live})
    return rows


def save_narrative(month, t, slot, info, sample, obj):
    """thesis / catalyst / risk from the forecast answer (v6 has no separate review call); raw_data/forecasts/narratives_<M>.jsonl."""
    if not any(obj.get(k) for k in ("thesis", "catalyst", "risk")):
        return
    rec = {"month": month, "ticker": t, "slot": slot["id"], "model": info.get("model"), "sample": sample,
           "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
           **{k: str(obj.get(k) or "")[:600] for k in ("thesis", "catalyst", "risk")}}
    with _lock, _FileLock(FC / "narratives.lock"):
        with (FC / f"narratives_{month}.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def narratives(month, prefer=("claude-opus", "claude-sonnet", "gemini-neon")):
    """{ticker: {thesis, catalyst, risk, slot, model}}: the preferred slot's first sample (pooled Opus answer first)."""
    out = {}
    rows = _read_jsonl(FC / f"narratives_{month}.jsonl")
    rank = {s: i for i, s in enumerate(prefer)}
    for r in sorted(rows, key=lambda r: (rank.get(r["slot"], 99), r["sample"])):
        out.setdefault(r["ticker"], r)
    return out


def generate(month, asof=None, tickers=None, slot_ids=None, samples=None, max_parallel=None, cfg_path=None, dry_run=False):
    import llm_client as LC
    fcfg = LC.load_cfg()
    asof = asof or MI.last_price_date()
    tickers = tickers or forecast_set(month, cfg_path)
    doc = build_questions(month, asof, tickers)
    start = doc["start_date"]
    cutoff = live_cutoff(start)
    if datetime.now(timezone.utc) >= cutoff:
        log(f"[forecast] NOTE: generating after the live cutoff {cutoff.isoformat()} for {month}: rows are marked live=false (not scored)")
    slots = LC.load_slots(ids=slot_ids) if slot_ids else LC.load_slots()
    samples = int(samples or fcfg.get("samples_per_slot", 2))
    graph, status, events, news, rpreds = _ctx_data()
    qby = {}
    for q in doc["questions"]:
        if q["ticker"] in tickers:
            qby.setdefault(q["ticker"], []).append(q)
    done = _done_keys(month)
    today = datetime.now().strftime("%Y-%m-%d")
    prompts = {}
    for t in qby:
        try:
            prompts[t] = forecast_prompt(t, qby[t], dossier(t, asof, graph, status, events, news, rpreds), today)
        except Exception as e:
            log(f"[forecast] dossier {t} failed: {e!r}")
    jobs = {s["id"]: [(t, k) for k in range(samples) for t in prompts if (t, s["id"], k) not in done] for s in slots}
    log(f"[forecast] {month}: {len(prompts)} names, {sum(len(q) for q in qby.values())} questions, slots "
        f"{ {s: len(j) for s, j in jobs.items()} } calls pending, window {start}..{doc['end_date']}")
    if dry_run:
        t0 = next(iter(prompts), None)
        if t0:
            log(f"[forecast] dry run; prompt for {t0} ({len(prompts[t0])} chars):\n{prompts[t0][:3000]}")
        return {"pending": {s: len(j) for s, j in jobs.items()}}
    stats = {s["id"]: {"ok": 0, "fail": 0, "rows": 0, "capped": False} for s in slots}

    def one(slot, t, k):
        if stats[slot["id"]]["capped"]:
            return
        obj, info = LC.ask_json(prompts[t], slot, tag=f"fc_{month}_{t}_s{k}", require_keys=["forecasts"])
        if info.get("capped"):
            stats[slot["id"]]["capped"] = True
            log(f"[forecast] {slot['id']} reached its daily cap; stopping that slot")
            return
        if obj is None:
            stats[slot["id"]]["fail"] += 1
            return
        rows = _rows_from(obj, qby[t], slot, info, k, prompts[t], month, t, cutoff)
        append_rows(rows)
        save_narrative(month, t, slot, info, k, obj)
        stats[slot["id"]]["ok"] += 1
        stats[slot["id"]]["rows"] += len(rows)
        log(f"[forecast] {slot['id']} {t} s{k}: {len(rows)} rows ({info.get('model')}, {info.get('seconds')}s)")

    def run_slot(slot):
        mp = int(slot.get("max_parallel") or max_parallel or fcfg.get("max_parallel", 2))
        with ThreadPoolExecutor(max_workers=mp) as ex:
            futs = [ex.submit(one, slot, t, k) for t, k in jobs[slot["id"]]]
            for f in as_completed(futs):
                try:
                    f.result()
                except Exception as e:
                    stats[slot["id"]]["fail"] += 1
                    log(f"[forecast] {slot['id']} job failed: {e!r}")

    with ThreadPoolExecutor(max_workers=max(1, len(slots))) as ex:
        list(ex.map(run_slot, slots))
    log(f"[forecast] done {month}: {stats}")
    return stats


def forecast_set(month, cfg_path=None):
    """Top candidate_pool by composite0 + top ripple_pool by ripple_residual + top neglect_pool + current holdings."""
    import features as F
    from recommend import composite_scores, MIN_OBS
    from util import DEFAULT_CONFIG_PATH
    cfg = load_config(cfg_path or DEFAULT_CONFIG_PATH)
    df = F.compute_features(cluster_cut=cfg.get("cluster_cut", 0.5))
    comp0, vetoed = composite_scores(df, cfg, str(df["price_date"].iloc[0]))
    ok = [t for t in df.index if bool(df.loc[t, "has_price"]) and df.loc[t, "n_obs_252"] >= MIN_OBS and t not in vetoed]
    ranked = [t for t in comp0.sort_values(ascending=False).index if t in ok]
    out = ranked[: int(cfg.get("candidate_pool", 30))]
    rr = (load_json(RAW / "ripple" / "residual.json", {}) or {}).get("tickers", {})
    rip = sorted([t for t in rr if t in ok and (rr[t].get("residual") or 0) > 0], key=lambda t: -rr[t]["residual"])
    out += rip[: int(cfg.get("ripple_pool", 15))]
    ng = (load_json(RAW / "neglect.json", {}) or {}).get("ranked", [])
    out += [x["ticker"] for x in ng if x["ticker"] in ok][: int(cfg.get("neglect_pool", 10))]
    cur = load_json(ROOT / "monthly_recommendations" / "current.json", {}) or {}
    out += [p["ticker"] for p in cur.get("positions", [])]
    return list(dict.fromkeys(out))


# ------------------------------------------------------------------ resolve
def _close_on(s, d):
    x = s.loc[: pd.Timestamp(d)].dropna()
    return (float(x.iloc[-1]), str(x.index[-1].date())) if len(x) else (None, None)


def resolve(today=None):
    today = today or datetime.now().strftime("%Y-%m-%d")
    px = load_prices(None, include_benchmarks=True)
    last_px = px.index[-1].date()
    done = load_resolutions()
    new = []
    qfiles = sorted(FC.glob("questions_*.json"))
    for f in qfiles:
        for q in (load_json(f, {}) or {}).get("questions", []):
            if q["qid"] in done:
                continue
            cls = q["class"].replace("_reask", "")
            t = q["ticker"]
            rec = {"qid": q["qid"], "month": q["month"], "ticker": t, "class": q["class"], "resolved_at": datetime.now().isoformat(timespec="seconds")}
            try:
                if cls in ("ret_up", "beat_spy", "tail_up", "tail_dn"):
                    end_b = _last_bday(q["end_date"])
                    if last_px < end_b or today <= q["end_date"]:
                        continue
                    if t not in px.columns:
                        new.append(dict(rec, outcome=None, void="no_prices"))
                        continue
                    c0, d0 = _close_on(px[t], _last_bday(q["start_date"]))
                    c1, d1 = _close_on(px[t], q["end_date"])
                    if not c0 or not c1:
                        new.append(dict(rec, outcome=None, void="missing_close"))
                        continue
                    r = c1 / c0 - 1
                    val = {"ret": round(r, 5), "start_close_date": d0, "end_close_date": d1}
                    if cls == "ret_up":
                        y = r > 0
                    elif cls == "beat_spy":
                        s0, _ = _close_on(px["SPY"], _last_bday(q["start_date"]))
                        s1, _ = _close_on(px["SPY"], q["end_date"])
                        val["spy_ret"] = round(s1 / s0 - 1, 5)
                        y = r > val["spy_ret"]
                    elif cls == "tail_up":
                        y = r > float(q["threshold"])
                    else:
                        y = r < float(q["threshold"])
                    new.append(dict(rec, outcome=int(y), value=val))
                elif cls == "eps_beat":
                    if today < q["resolve_by"]:
                        continue
                    MI._EARN.pop(t, None)
                    rows = MI.earnings_table(t, max_age_days=0)
                    ed = q["earnings_date"]
                    hit = [r for r in rows if ed <= r["date"] <= str((pd.Timestamp(ed) + pd.Timedelta(days=10)).date())
                           or abs((pd.Timestamp(r["date"]) - pd.Timestamp(ed)).days) <= 5]
                    hit = [r for r in hit if r["rep"] is not None and r["est"] is not None]
                    if hit:
                        new.append(dict(rec, outcome=int(hit[0]["rep"] > hit[0]["est"]), value=hit[0]))
                    elif today > str((pd.Timestamp(q["resolve_by"]) + pd.Timedelta(days=14)).date()):
                        new.append(dict(rec, outcome=None, void="no_report_found"))
                elif cls == "pt_rev_up":
                    if today <= q["end_date"]:
                        continue
                    v = MI.pt_change(t, q["end_date"])
                    new.append(dict(rec, outcome=None, void="no_consensus") if v is None or v == 0
                               else dict(rec, outcome=int(v > 0), value={"pt_change": round(v, 5)}))
            except Exception as e:
                log(f"[forecast] resolve {q['qid']} failed: {e!r}")
    if new:
        FC.mkdir(parents=True, exist_ok=True)
        with RESOL.open("a", encoding="utf-8") as f:
            for r in new:
                f.write(json.dumps(r, default=str) + "\n")
    log(f"[forecast] resolved {len(new)} questions ({sum(1 for r in new if r.get('outcome') is not None)} with outcomes)")
    return new


# ------------------------------------------------------------------ score / pool / gap
def _brier(ps, ys):
    return float(np.mean([(p - y) ** 2 for p, y in zip(ps, ys)]))


def _logloss(ps, ys):
    return float(np.mean([-(y * math.log(max(p, 1e-4)) + (1 - y) * math.log(max(1 - p, 1e-4))) for p, y in zip(ps, ys)]))


def score(month):
    import tournament as T
    res = load_resolutions()
    rows = [r for r in load_ledger(month) if r.get("live", True) and r["class"] != "event_llm"
            and (res.get(r["qid"]) or {}).get("outcome") is not None]
    out = {"month": month, "generated_at": datetime.now().isoformat(timespec="seconds"), "by_version_class": {}, "by_version": {},
           "pooled": {}, "brier_vs_k": {}, "n_rows": len(rows)}
    groups = {}
    for r in rows:
        groups.setdefault((T.version_of(r), r["class"]), []).append(r)
    for (v, c), rs in sorted(groups.items()):
        byq = {}
        for r in rs:
            byq.setdefault(r["qid"], []).append(r)
        ps = [float(np.mean([x["p"] for x in xs])) for xs in byq.values()]
        ys = [res[q]["outcome"] for q in byq]
        qs = [xs[0]["market_q"] for xs in byq.values()]
        b, bq = _brier(ps, ys), _brier(qs, ys)
        out["by_version_class"].setdefault(v, {})[c] = {"n": len(ys), "brier": round(b, 5), "logloss": round(_logloss(ps, ys), 5),
                                                        "brier_q": round(bq, 5), "skill": round(1 - b / bq, 4) if bq > 0 else None}
    for v in {k[0] for k in groups}:
        rs = [r for (vv, _), xs in groups.items() if vv == v for r in xs]
        byq = {}
        for r in rs:
            byq.setdefault(r["qid"], []).append(r)
        ys = [res[q]["outcome"] for q in byq]
        ps = [float(np.mean([x["p"] for x in xs])) for xs in byq.values()]
        qs = [xs[0]["market_q"] for xs in byq.values()]
        b, bq = _brier(ps, ys), _brier(qs, ys)
        out["by_version"][v] = {"n": len(ys), "brier": round(b, 5), "brier_q": round(bq, 5), "skill": round(1 - b / bq, 4) if bq > 0 else None}
        # A7: Brier with k samples (k = 1 .. max)
        kmax = max(len(xs) for xs in byq.values())
        out["brier_vs_k"][v] = {str(k): round(_brier([float(np.mean([x["p"] for x in sorted(xs, key=lambda z: z["sample"])[:k]])) for xs in byq.values()], ys), 5)
                                for k in range(1, kmax + 1)}
    pl = pooled(month, write=False)
    live_q = {r["qid"] for r in rows}
    pq = [(x["class"], x["p_pool"], x["q"], res[qid]["outcome"]) for qid, x in pl.items() if qid in live_q]
    if pq:
        _, ps, qs, ys = zip(*pq)
        b, bq = _brier(ps, ys), _brier(qs, ys)
        d = np.array([(p - y) ** 2 - (q - y) ** 2 for _, p, q, y in pq])
        out["pooled"] = {"n": len(ys), "brier": round(b, 5), "brier_q": round(bq, 5), "skill": round(1 - b / bq, 4) if bq > 0 else None,
                         "brier_improvement": round(bq - b, 5),
                         "t_stat_vs_q": round(float(-d.mean() / (d.std(ddof=1) / math.sqrt(len(d)))), 2) if len(d) > 2 and d.std(ddof=1) > 0 else None,
                         "by_class": {}}
        for c in sorted({x[0] for x in pq}):
            sub = [x for x in pq if x[0] == c]
            _, ps_, qs_, ys_ = zip(*sub)
            out["pooled"]["by_class"][c] = {"n": len(sub), "brier": round(_brier(ps_, ys_), 5), "brier_q": round(_brier(qs_, ys_), 5),
                                            "mean_p_minus_q": round(float(np.mean(np.array(ps_) - np.array(qs_))), 4)}
    save_json(FC / f"scores_{month}.json", out)
    log(f"[forecast] scored {month}: {len(rows)} live rows; pooled {out.get('pooled')}")
    return out


def pooled_distilled(month):
    """'<M>-distilled': the cheap distilled forecaster (engine/boost/distill.py) standing in for the LLM ledger in a month
    that has no LLM forecasts. p from raw_data/forecasts/distilled_<M>.json, q from questions_<M>.json, agreement 1."""
    base = month[: -len("-distilled")]
    dd = (load_json(FC / f"distilled_{base}.json", {}) or {}).get("p") or {}
    qinfo = {q["qid"]: q for q in (load_json(qpath(base), {}) or {}).get("questions", [])}
    out = {}
    for qid, p in dd.items():
        q = qinfo.get(qid)
        if not q or q["class"] == "event_llm":
            continue
        out[qid] = {"ticker": q["ticker"], "class": q["class"], "p_pool": float(p), "q": q["market_q"], "q_src": q["market_q_src"],
                    "dispersion": 0.0, "agreement": 1.0, "n_rows": 1, "by_version": {"distilled": float(p)},
                    "sigma_h": q.get("sigma_h"), "sigma_rel": q.get("sigma_rel"), "earn_move": q.get("earn_move")}
    return out


def pooled(month, write=True, include_reask=False):
    if str(month).endswith("-distilled"):
        return pooled_distilled(month)
    import tournament as T
    w = T.current_weights()
    calib = load_json(T.CALIB, {}) or {}
    a = float(T.pooling_cfg().get("extremize_a", 1.0))
    qdoc = load_json(qpath(month), {}) or {}
    qinfo = {q["qid"]: q for q in qdoc.get("questions", [])}
    byq = {}
    for r in load_ledger(month):
        if r["class"] == "event_llm" or (r["class"].endswith("_reask") and not include_reask):
            continue
        byq.setdefault(r["qid"], []).append(r)
    out = {}
    for qid, rs in byq.items():
        vers = {}
        for r in rs:
            vers.setdefault(T.version_of(r), []).append(r["p"])
        ps = {v: T.calibrated(float(np.mean(x)), v, calib) for v, x in vers.items()}
        allp = [p for x in vers.values() for p in x]
        disp = float(np.std(allp)) if len(allp) > 1 else 0.0
        q = qinfo.get(qid, {})
        out[qid] = {"ticker": rs[0]["ticker"], "class": rs[0]["class"], "p_pool": round(T.pool(ps, w, a), 4), "q": rs[0]["market_q"],
                    "q_src": rs[0]["market_q_src"], "dispersion": round(disp, 4), "agreement": round(max(0.0, 1 - disp / 0.25), 4),
                    "n_rows": len(rs), "by_version": {v: round(p, 4) for v, p in ps.items()}, "sigma_h": q.get("sigma_h"),
                    "sigma_rel": q.get("sigma_rel"), "earn_move": q.get("earn_move")}
    if write:
        save_json(FC / f"pooled_{month}.json", {"month": month, "generated_at": datetime.now().isoformat(timespec="seconds"),
                                                "weights": w, "questions": out})
    return out


def payoff(cls, x):
    sig = x.get("sigma_h") or 0.1
    srel = x.get("sigma_rel") or sig
    if cls == "ret_up":
        return 0.8 * sig
    if cls == "beat_spy":
        return 0.8 * srel
    if cls == "tail_up":
        return sig
    if cls == "tail_dn":
        return -sig
    if cls == "eps_beat":
        return 0.5 * (x.get("earn_move") or 0.5 * sig)
    if cls == "pt_rev_up":
        return 0.01
    return 0.0


def gap_signal(month, cw=None):
    """{ticker: {gap_raw, sigma_h, n_q, by_class}}: sum_c cw[c] * (p_pool - q) * payoff_c * agreement."""
    cw = cw or DEFAULT_CW
    pl = pooled(month, write=True)
    out = {}
    for qid, x in pl.items():
        c = x["class"]
        w = float(cw.get(c, 0))
        g = w * (x["p_pool"] - x["q"]) * payoff(c, x) * x["agreement"]
        e = out.setdefault(x["ticker"], {"gap_raw": 0.0, "sigma_h": x.get("sigma_h"), "n_q": 0, "by_class": {}})
        e["gap_raw"] += g
        e["n_q"] += 1
        e["by_class"][c] = {"p_pool": x["p_pool"], "q": x["q"], "contrib": round(g, 5), "agreement": x["agreement"]}
    for e in out.values():
        e["gap_raw"] = round(e["gap_raw"], 6)
    return out


# ------------------------------------------------------------------ A9 blind mid-month re-ask
def reask(month=None, slot_ids=None):
    """Holdings' ret_up/beat_spy asked again (blind: original p not shown) on the first trading day after the 15th."""
    import llm_client as LC
    cur = load_json(ROOT / "monthly_recommendations" / "current.json", {}) or {}
    month = month or cur.get("month")
    qdoc = load_json(qpath(month), {}) or {}
    if not qdoc:
        log(f"[forecast] reask: no questions for {month}")
        return {}
    held = [p["ticker"] for p in cur.get("positions", [])]
    asof = MI.last_price_date()
    px = MI.prices()
    have = {q["qid"] for q in qdoc["questions"]}
    newq = []
    for q in qdoc["questions"]:
        if q["ticker"] in held and q["class"] in ("ret_up", "beat_spy") and f'{q["qid"]}_reask' not in have:
            r = dict(q, qid=f'{q["qid"]}_reask', **{"class": q["class"] + "_reask"}, reask_asof=asof, asof=asof)
            t = q["ticker"]
            c0, _ = _close_on(px[t], _last_bday(q["start_date"]))
            c_now = float(px[t].dropna().iloc[-1])
            so_far = c_now / c0 - 1 if c0 else 0.0
            sig_rem = MI.hist_vol(t, asof, q["end_date"]) or q.get("sigma_h")
            if q["class"] == "ret_up":
                r["x_offset"] = -so_far          # needs the rest of the window to exceed -so_far
                r["market_q"], r["market_q_src"] = round(MI.p_return_above(-so_far, sig_rem), 4), "normal0_remaining_hist_vol"
            else:
                s0, _ = _close_on(px["SPY"], _last_bday(q["start_date"]))
                rel = so_far - (float(px["SPY"].dropna().iloc[-1]) / s0 - 1)
                srel = MI.sigma_rel(t, asof, q["end_date"]) or sig_rem
                r["market_q"], r["market_q_src"] = round(MI.p_return_above(-rel, srel), 4), "normal0_remaining_rel_vol"
            r["return_so_far"] = round(so_far, 5)
            newq.append(r)
    if newq:
        qdoc["questions"].extend(newq)
        save_json(qpath(month), qdoc)
    rq = [q for q in qdoc["questions"] if q["class"].endswith("_reask") and q["ticker"] in held]
    done = {(r["ticker"], r["slot"]) for r in load_ledger(month) if r["class"].endswith("_reask")}
    slots = LC.load_slots(ids=slot_ids) if slot_ids else LC.load_slots()
    graph, status, events, news, rpreds = _ctx_data()
    today = datetime.now().strftime("%Y-%m-%d")
    cutoff = datetime.now(timezone.utc) + timedelta(hours=12)   # re-asks are live when logged before the next session
    for s in slots:
        for t in sorted({q["ticker"] for q in rq}):
            if (t, s["id"]) in done:
                continue
            qs = [q for q in rq if q["ticker"] == t]
            for q in qs:
                q["text"] = q["text"] + f" (window unchanged; the stock is {q.get('return_so_far', 0):+.1%} since the start so far)"
            prompt = forecast_prompt(t, qs, dossier(t, asof, graph, status, events, news, rpreds), today)
            obj, info = LC.ask_json(prompt, s, tag=f"reask_{month}_{t}", require_keys=["forecasts"])
            if obj:
                append_rows([r for r in _rows_from(obj, qs, s, info, 0, prompt, month, t, cutoff) if r["class"] != "event_llm"])
    return flips(month)


def flips(month):
    rows = load_ledger(month)
    pl_orig = pooled(month, write=False)
    re_ = {}
    for r in rows:
        if r["class"].endswith("_reask"):
            re_.setdefault(r["qid"], []).append(r)
    out = []
    for qid, rs in re_.items():
        base = qid[: -len("_reask")]
        if base not in pl_orig:
            continue
        p_re = float(np.mean([r["p"] for r in rs]))
        q_re = rs[0]["market_q"]
        p0 = pl_orig[base]["p_pool"]
        if abs(p_re - p0) >= 0.25 and p_re < q_re:
            out.append({"ticker": rs[0]["ticker"], "qid": qid, "p_orig": p0, "p_reask": round(p_re, 4), "q_reask": q_re,
                        "flag": "forecast_flip", "flagged_at": datetime.now().strftime("%Y-%m-%d")})
    prev = load_json(FC / f"flips_{month}.json", {}) or {}
    keep = {x["qid"]: x for x in prev.get("flips", [])}
    for x in out:
        keep.setdefault(x["qid"], x)
    save_json(FC / f"flips_{month}.json", {"month": month, "updated_at": datetime.now().isoformat(timespec="seconds"), "flips": list(keep.values())})
    return {"flips": list(keep.values())}


def reask_due(today=None):
    """First trading day after the 15th (once per month)."""
    d = today or date.today()
    if d.day <= 15 or d.weekday() >= 5:
        return False
    first = date(d.year, d.month, 16)
    while first.weekday() >= 5:
        first += timedelta(days=1)
    return d >= first


# ------------------------------------------------------------------ cli
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--generate", action="store_true")
    ap.add_argument("--questions", action="store_true")
    ap.add_argument("--resolve", action="store_true")
    ap.add_argument("--score", action="store_true")
    ap.add_argument("--gap", action="store_true")
    ap.add_argument("--pool", action="store_true")
    ap.add_argument("--reask", action="store_true")
    ap.add_argument("--verify", action="store_true")
    ap.add_argument("--month", default=None)
    ap.add_argument("--asof", default=None)
    ap.add_argument("--tickers", nargs="*")
    ap.add_argument("--slots", nargs="*")
    ap.add_argument("--samples", type=int, default=None)
    ap.add_argument("--max-parallel", type=int, default=None)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--config", default=None)
    a = ap.parse_args()
    rc = 0
    try:
        if a.questions:
            d = build_questions(a.month, a.asof or MI.last_price_date(), a.tickers or forecast_set(a.month, a.config))
            log(f"[forecast] {a.month}: {len(d['questions'])} questions for {len({q['ticker'] for q in d['questions']})} names")
        if a.generate:
            generate(a.month, a.asof, a.tickers, a.slots, a.samples, a.max_parallel, a.config, a.dry_run)
        if a.resolve:
            resolve()
        if a.score:
            score(a.month)
        if a.pool:
            pooled(a.month)
        if a.gap:
            g = gap_signal(a.month)
            for t, e in sorted(g.items(), key=lambda kv: -kv[1]["gap_raw"]):
                log(f"{t:6s} gap {e['gap_raw']:+.4f} n_q={e['n_q']}")
        if a.reask:
            r = reask(a.month, a.slots)
            log(f"[forecast] reask flips: {r.get('flips')}")
        if a.verify:
            bad = verify_chain()
            log(f"[forecast] ledger chain: {'OK' if not bad else f'BROKEN at rows {bad[:10]}'}")
    except SystemExit:
        raise
    except Exception as e:
        traceback.print_exc()
        log(f"[forecast] failed: {e!r}")
    sys.exit(rc)


if __name__ == "__main__":
    main()
