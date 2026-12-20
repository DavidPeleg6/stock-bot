#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Build reports/index.html: one self-contained page from the project's JSON outputs.

Pure function of the data files: run `python ops/build_report.py` any time (monthly after the
1st-of-month plan). Reads, never writes, anything except reports/index.html.
"""
import html
import json
import math
import os
import re
import sys
from datetime import date, datetime

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:  # pragma: no cover
    pass

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
P = lambda *a: os.path.join(ROOT, *a)
e = lambda s: html.escape("" if s is None else str(s), quote=True)

MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August",
          "September", "October", "November", "December"]
STRENGTH = {"critical": 4, "strong": 3, "moderate": 2, "weak": 1}
TYPE_GROUP = {
    "supplier": "supplier", "components": "supplier", "equipment": "supplier", "foundry": "supplier",
    "memory": "supplier", "packaging": "supplier", "manufacturing": "supplier", "power": "supplier",
    "infrastructure": "supplier",
    "customer": "customer", "shared_customer": "customer",
    "competitor": "competitor",
    "partner": "partner", "licensing": "partner", "cloud": "partner", "networking": "partner",
    "software": "partner",
}


# ----------------------------------------------------------------------------- loading
def load(rel, default=None):
    path = P(*rel.split("/"))
    if not os.path.exists(path):
        return default
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception as ex:  # corrupt file: report and carry on
        print(f"warn: cannot read {rel}: {ex}", file=sys.stderr)
        return default


def clean(s):
    """Fix replacement chars left by upstream encoding loss; keep plain text."""
    if not isinstance(s, str):
        return s
    return s.replace("�", " - ").replace("—", " - ").replace("–", "-")


def clean_deep(o):
    if isinstance(o, str):
        return clean(o)
    if isinstance(o, list):
        return [clean_deep(x) for x in o]
    if isinstance(o, dict):
        return {k: clean_deep(v) for k, v in o.items()}
    return o


def fnum(v):
    try:
        v = float(v)
        return v if math.isfinite(v) else None
    except (TypeError, ValueError):
        return None


def money(v, dec=0):
    v = fnum(v)
    return "n/a" if v is None else f"${v:,.{dec}f}"


def pct(v, dec=1, sign=True):
    v = fnum(v)
    if v is None:
        return "n/a"
    return f"{v:+.{dec}f}%" if sign else f"{v:.{dec}f}%"


def fmt_date(s, fmt="%b %d, %Y"):
    try:
        return datetime.strptime(s[:10], "%Y-%m-%d").strftime(fmt).replace(" 0", " ")
    except Exception:
        return str(s)


# ----------------------------------------------------------------------------- index series
def parse_index_file(obj):
    """Tolerant reader for raw_data/tech100_index.json -> {date: level}."""
    def from_pairs(items):
        out = {}
        for it in items:
            if isinstance(it, (list, tuple)) and len(it) >= 2 and fnum(it[1]) is not None:
                out[str(it[0])[:10]] = float(it[1])
            elif isinstance(it, dict):
                d = it.get("date") or it.get("d")
                v = next((fnum(it[k]) for k in ("level", "value", "index", "close", "v") if k in it
                          and fnum(it[k]) is not None), None)
                if d and v is not None:
                    out[str(d)[:10]] = v
        return out

    def from_map(m):
        out = {}
        for k, v in m.items():
            if re.match(r"^\d{4}-\d{2}-\d{2}", str(k)) and fnum(v) is not None:
                out[str(k)[:10]] = float(v)
        return out

    if isinstance(obj, list):
        return from_pairs(obj)
    if not isinstance(obj, dict):
        return {}
    m = from_map(obj)
    if len(m) > 50:
        return m
    if isinstance(obj.get("dates"), list):
        for k in ("levels", "level", "values", "index", "close"):
            if isinstance(obj.get(k), list) and len(obj[k]) == len(obj["dates"]):
                return from_pairs(list(zip(obj["dates"], obj[k])))
    for k in ("series", "index", "levels", "level", "values", "data", "tech100", "TECH100"):
        v = obj.get(k)
        if isinstance(v, dict):
            m = from_map(v)
            if len(m) > 50:
                return m
        elif isinstance(v, list):
            m = from_pairs(v)
            if len(m) > 50:
                return m
    return {}


def compute_equal_weight(prices, tickers):
    """Daily-rebalanced equal-weight index of `tickers` (date -> level, base 100)."""
    series = {t: prices[t] for t in tickers if t in prices}
    dates = sorted({d for s in series.values() for d in s})
    level, out, prev = 100.0, {}, None
    for d in dates:
        if prev is not None:
            rets = []
            for s in series.values():
                a, b = fnum(s.get(prev)), fnum(s.get(d))
                if a and b:
                    rets.append(b / a - 1)
            if rets:
                level *= 1 + sum(rets) / len(rets)
        out[d] = level
        prev = d
    return out


def rebase(series, dates, base_date):
    b = series.get(base_date)
    return [round(series[d] / b * 100, 2) if d in series and b else None for d in dates]


# ----------------------------------------------------------------------------- build data
def build():
    plan = load("monthly_recommendations/current.json")
    if not plan:
        sys.exit("monthly_recommendations/current.json missing")
    plan = clean_deep(plan)
    tracking = load("monthly_recommendations/current.tracking.json") or \
        load(f"monthly_recommendations/{plan.get('month','')}.tracking.json")
    ledger = load("monthly_recommendations/ledger.json")
    pdata = load("raw_data/price_data.json", {}) or {}
    prices = pdata.get("tickers", {})
    universe = load("raw_data/universe.json", {}) or {}
    additions = load("raw_data/universe_additions.json", {}) or {}
    graph = load("raw_data/graph.json", {}) or {}
    bt = load("engine/output/backtest_long.json")
    cfg = clean_deep(load("engine/model_config.json", {}) or {})
    sec = (load("raw_data/sec_signals.json", {}) or {}).get("tickers", {})
    events = load("raw_data/events.json", {}) or {}
    learner_idx = load("monthly_learner/index.json", {}) or {}
    gaps = []

    month = plan.get("month", "")
    try:
        y, mo = int(month[:4]), int(month[5:7])
    except Exception:
        y, mo = date.today().year, date.today().month
    month_name = MONTHS[mo - 1]
    asof = plan.get("asof") or pdata.get("date") or str(date.today())

    positions = sorted(plan.get("positions", []), key=lambda p: -(fnum(p.get("weight")) or 0))
    nodes = graph.get("nodes", {})
    for p in positions:
        p["company"] = (nodes.get(p["ticker"]) or {}).get("company", "")
        p.pop("cluster_members", None)
    picks = [p["ticker"] for p in positions]

    # ---- tracking only if it belongs to this plan
    trk = None
    if tracking and {x.get("ticker") for x in tracking.get("positions", [])} == set(picks):
        trk = tracking
    elif tracking:
        gaps.append("tracking file is for a different set of names than the active plan; ignored")

    # ---- index series
    bench = ["SPY", "QQQ", "SOXX"]
    uni = [t for t in universe.get("tickers", []) if t not in bench]
    idx_file = load("raw_data/tech100_index.json")
    tech = parse_index_file(idx_file) if idx_file is not None else {}
    idx_source = "raw_data/tech100_index.json"
    if len(tech) < 50:
        tech = compute_equal_weight(prices, uni)
        idx_source = "computed from raw_data/price_data.json (equal-weight, daily rebalanced)"
    all_dates = sorted(tech)
    base = None
    if all_dates:
        end = datetime.strptime(all_dates[-1], "%Y-%m-%d")
        start = end.replace(year=end.year - 2)
        win = [d for d in all_dates if d >= start.strftime("%Y-%m-%d")]
        common = [d for d in win if all(d in prices.get(b, {}) for b in bench)]
        dates = common
        base = dates[0] if dates else None
    else:
        dates = []
    chart = {"dates": dates, "series": {}}
    if base:
        chart["series"]["TECH100"] = rebase(tech, dates, base)
        for b in bench:
            chart["series"][b] = rebase(prices[b], dates, base)

    def ret_over(series, n_days):
        if len(dates) <= n_days or not base:
            return None
        a, b = series.get(dates[-1 - n_days]), series.get(dates[-1])
        return (b / a - 1) * 100 if a and b else None

    one_year = {}
    if dates:
        d1 = max(0, len(dates) - 253)
        for name, s in (("TECH100", tech), ("SPY", prices.get("SPY", {})), ("QQQ", prices.get("QQQ", {})),
                        ("SOXX", prices.get("SOXX", {}))):
            a, b = s.get(dates[d1]), s.get(dates[-1])
            one_year[name] = (b / a - 1) * 100 if a and b else None
    tech_day = ret_over(tech, 1)
    tech_week = ret_over(tech, 5)

    # ---- diversification
    div = plan.get("diversification", {}) or {}
    n_clusters = len({p.get("cluster") for p in positions})
    mean_corr = fnum(div.get("mean_pairwise_corr"))

    # ---- network
    edges_all = [x for x in graph.get("edges", []) if x.get("status") != "ended"]
    pickset = set(picks)

    def edge_score(x):
        st = x.get("stats") or {}
        bl = st.get("best_lag") or {}
        sig = 1 if bl.get("significant") else 0
        return (STRENGTH.get(x.get("strength"), 0) * 10 + sig * 3 + abs(fnum(bl.get("r")) or 0) * 5)

    best_pair = {}
    for x in edges_all:
        a, b = x["from"], x["to"]
        if a in pickset or b in pickset:
            k = tuple(sorted((a, b)))
            if k not in best_pair or edge_score(x) > edge_score(best_pair[k]):
                best_pair[k] = x
    neigh = {}  # neighbour -> (pick, score)
    per_pick = {p: [] for p in picks}
    for (a, b), x in best_pair.items():
        if a in pickset and b in pickset:
            continue
        pk, nb = (a, b) if a in pickset else (b, a)
        per_pick[pk].append((edge_score(x), nb))
    MAXN = 6
    for pk in picks:
        for sc, nb in sorted(per_pick[pk], key=lambda t: -t[0])[:MAXN]:
            if nb not in neigh or sc > neigh[nb][1]:
                neigh[nb] = (pk, sc)
    shown = pickset | set(neigh)
    net_edges = []
    for (a, b), x in best_pair.items():
        if a in shown and b in shown:
            net_edges.append({
                "a": a, "b": b, "from": x["from"], "to": x["to"],
                "t": TYPE_GROUP.get(x.get("type"), "other"), "raw": x.get("type"),
                "s": x.get("strength"),
            })
    net_nodes = []
    for t in picks:
        net_nodes.append({"id": t, "pick": True, "co": (nodes.get(t) or {}).get("company", "")})
    for nb, (pk, _) in neigh.items():
        net_nodes.append({"id": nb, "pick": False, "near": pk, "co": (nodes.get(nb) or {}).get("company", "")})

    # strongest edges text (pick-touching, distinct pairs)
    top_edges = sorted(best_pair.values(), key=lambda x: -edge_score(x))
    strongest, seen_pairs = [], set()
    for x in top_edges:
        k = tuple(sorted((x["from"], x["to"])))
        if k in seen_pairs:
            continue
        seen_pairs.add(k)
        strongest.append(x)
        if len(strongest) >= 5:
            break

    # ---- backtest
    bt_info = None
    if bt:
        oos = bt.get("out_of_sample", {})
        bt_info = {"windows": bt.get("windows", {}), "oos": oos}

    caveats = []
    md_path = P("engine", "output", "backtest_long.md")
    if os.path.exists(md_path):
        with open(md_path, encoding="utf-8") as f:
            txt = f.read()
        if "## Caveats" in txt:
            for ln in txt.split("## Caveats", 1)[1].splitlines():
                ln = ln.strip()
                if ln.startswith("- "):
                    caveats.append(ln[2:].strip())
    if not caveats:
        caveats = ["Survivorship/selection bias: universe = today's large companies.",
                   "Graph edges are today's snapshot (look-ahead on edge existence).",
                   "No analyst/LLM/quality signals historically; price-only signals tested."]

    # ---- watch
    insider = []
    for t, v in sec.items():
        ins = v.get("insider") or {}
        if ins.get("cluster_buy"):
            insider.append({"t": t, "buyers": ins.get("distinct_buyers"), "n": ins.get("buy_count"),
                            "value": ins.get("buy_value"), "days": ins.get("window_days")})
    earn = []
    for t, v in (events.get("tickers") or {}).items():
        d = v.get("days_to_earnings")
        if isinstance(d, (int, float)) and 0 <= d <= 14:
            earn.append({"t": t, "date": v.get("next_earnings"), "days": d, "held": t in pickset})
    earn.sort(key=lambda r: (r["days"], r["t"]))
    divergences = [{"t": r["ticker"], "text": r.get("divergence_text")} for r in plan.get("rating_matrix", [])
                   if r.get("divergence")]

    # ---- universe waves
    adds = additions.get("tickers", [])
    base_n = len(universe.get("tickers", [])) - len(adds)
    core_n = len(universe.get("core", []))
    steps = [("Core", core_n)]
    running = base_n
    steps.append(("Seed supply chain", running))
    removed = set()
    wn = 0
    for w in additions.get("waves", []):
        rem = list(w.get("removed", []))
        net = len(w.get("tickers", [])) - len(rem)
        running += net
        if net > 1:
            wn += 1
            steps.append((f"Wave {wn}", running))
    waves = [{"label": l, "n": n} for l, n in steps]
    wave_notes = [w.get("source") for w in additions.get("waves", []) if w.get("removed")]

    # ---- weights note
    snap = (plan.get("model_config_snapshot") or {}).get("signal_weights", {})
    cur = cfg.get("signal_weights", {})
    weights_changed = bool(snap and cur and any(abs((snap.get(k) or 0) - (cur.get(k) or 0)) > 1e-9
                                                for k in set(snap) | set(cur)))

    return {
        "books": load(f"monthly_recommendations/{month}.books.json"),
        "plan": plan, "positions": positions, "picks": picks, "trk": trk, "ledger": ledger,
        "month_name": month_name, "year": y, "asof": asof, "chart": chart, "idx_source": idx_source,
        "one_year": one_year, "tech_day": tech_day, "tech_week": tech_week,
        "n_clusters": n_clusters, "mean_corr": mean_corr,
        "net_nodes": net_nodes, "net_edges": net_edges, "strongest": strongest,
        "bt": bt_info, "caveats": caveats, "cfg": cfg, "snap_w": snap, "weights_changed": weights_changed,
        "insider": insider, "earn": earn, "divergences": divergences,
        "waves": waves, "wave_notes": wave_notes, "n_universe": len(universe.get("tickers", [])),
        "learner_reports": len((learner_idx or {}).get("reports", [])),
        "gaps": gaps, "base_date": base, "edges_all": edges_all,
    }


# ----------------------------------------------------------------------------- html pieces
def summary_sentence(rationale):
    sents = re.split(r"(?<=[.!?])\s+(?=[A-Z])", (rationale or "").strip())
    sents = [s for s in sents if s]
    if not sents:
        return ""
    pick = next((s for s in sents if re.match(r"(Consequently|Therefore|Thus|As a result)", s)), sents[0])
    pick = re.sub(r"^(Consequently|Therefore|Thus|As a result),\s*", "", pick)
    pick = pick[:1].upper() + pick[1:]
    if len(pick) > 260:
        cut = pick[:260].rsplit(" ", 1)[0].rstrip(",;: ")
        pick = cut + "..."
    return pick


def conviction_label(c):
    c = fnum(c) or 0
    return "High" if c >= 0.5 else "Medium" if c >= 0.2 else "Low"


def chip(c):
    c = fnum(c)
    return f'<span class="chip">{conviction_label(c)} {c:.2f}</span>' if c is not None else ""


def render_alloc(D):
    pos = D["positions"]
    mx = max([fnum(p.get("weight")) or 0 for p in pos] + [0.01])
    rows = []
    for p in pos:
        w = fnum(p.get("weight")) or 0
        rows.append(
            f'<li class="arow"><span class="t">{e(p["ticker"])}</span>'
            f'<span class="bar"><i style="width:{w / mx * 100:.1f}%"></i></span>'
            f'<span class="w num">{w * 100:.1f}%</span>'
            f'<span class="meta"><span class="num">{money(p.get("dollars"))}</span>'
            f'<span class="num">{e(p.get("shares"))} sh</span>{chip(p.get("conviction"))}'
            f'<span class="cl">cluster {e(p.get("cluster"))}</span></span></li>')
    return "".join(rows)


def render_cards(D):
    out = []
    for p in D["positions"]:
        hyps = "".join(
            f'<li><span>{e(h.get("text"))}</span><span class="chk">Check: {e(h.get("check"))}</span></li>'
            for h in p.get("hypotheses", []))
        out.append(f'''<article class="card">
<header><div><h3>{e(p["ticker"])}</h3><p class="co">{e(p.get("company"))}</p></div>{chip(p.get("conviction"))}</header>
<dl class="stats"><div><dt>Weight</dt><dd class="num">{(fnum(p.get("weight")) or 0) * 100:.1f}%</dd></div>
<div><dt>Dollars</dt><dd class="num">{money(p.get("dollars"))}</dd></div>
<div><dt>Shares</dt><dd class="num">{e(p.get("shares"))}</dd></div>
<div><dt>Entry</dt><dd class="num">{money(p.get("entry_price"), 2)}</dd></div></dl>{render_levels(p)}
<p class="thesis">{e(p.get("thesis"))}</p>
<dl class="kv"><dt>Catalyst</dt><dd>{e(p.get("catalyst"))}</dd><dt>Risk</dt><dd>{e(p.get("risk"))}</dd>
<dt>Cluster</dt><dd>cluster {e(p.get("cluster"))}</dd></dl>
<ul class="hyp">{hyps}</ul>{reasoning(D, p)}</article>''')
    return "".join(out)


def render_levels(p):
    tr, fc = p.get("trade") or {}, p.get("forecast_1m") or {}
    if not tr:
        return ""
    return (f'<dl class="stats lv"><div><dt>Buy limit</dt><dd class="num">{money(tr.get("entry_limit"), 2)}</dd></div>'
            f'<div><dt>Stop-loss</dt><dd class="num neg">{money(tr.get("stop_loss"), 2)} <small>({pct(tr.get("stop_loss_pct"))})</small></dd></div>'
            f'<div><dt>1-month forecast</dt><dd class="num">{pct(fc.get("exp_return_pct"))} <small>({pct(fc.get("p10_pct"), 0)} to {pct(fc.get("p90_pct"), 0)})</small></dd></div>'
            f'<div><dt>Review at</dt><dd class="num">{money(tr.get("review_level"), 2)}</dd></div></dl>'
            f'<p class="lvnote">Limit good for {e(tr.get("entry_valid_trading_days"))} trading days; if unfilled keep the cash. '
            f'Stop-loss loses at most {money(tr.get("max_loss_if_stopped_dollars"))} on this position. No automatic take-profit.</p>')


BOOK_LABEL = {"main_with_stops": "Main plan with stop-losses", "momentum_top12": "Momentum-only top 12 (shadow)",
              "sleeves_30_70": "30/70 conservative / aggressive sleeves", "long_short_130_30": "Long/short 130/30",
              "ew_universe": "Equal-weight universe (benchmark)", "engine_no_ai": "Engine without AI review (shadow)"}


def render_books(D):
    plan, bk = D["plan"], D.get("books") or {}
    ls = plan.get("long_short") or {}
    if not plan.get("paper_books"):
        return ""
    rows = []
    if bk.get("main_book_pct") is not None:
        rows.append(f'<tr><th>Main plan (the real book, no stops)</th><td class="num">{pct(bk.get("main_book_pct"), 2)}</td><td></td><td>12 longs, max-return (model v4)</td></tr>')
    for k, v in (bk.get("books") or {}).items():
        extra = ""
        if k == "sleeves_30_70" and v.get("sleeve_dd"):
            sd = v["sleeve_dd"]
            extra = f' &middot; DD test {"pass" if sd.get("dd_test_pass") else ("fail" if sd.get("dd_test_pass") is False else "n/a")}'
        if v.get("n_stopped"):
            extra += f' &middot; {v["n_stopped"]} stopped out'
        rows.append(f'<tr><th>{e(BOOK_LABEL.get(k, k))}</th><td class="num">{pct(v.get("return_pct"), 2)}</td>'
                    f'<td class="num">{pct(v.get("max_drawdown_pct"), 1)}</td><td>{e(v.get("n_positions"))} positions{extra}</td></tr>')
    srows = "".join(
        f'<tr><th>{e(x["ticker"])}</th><td class="num">{money(abs(x.get("dollars") or 0))}</td><td class="num">{e(abs(x.get("shares") or 0))}</td>'
        f'<td class="num">{money(x["trade"].get("entry_limit"), 2)}</td><td class="num neg">{money(x["trade"].get("stop_loss"), 2)}</td>'
        f'<td>{e(x.get("why"))}</td></tr>' for x in ls.get("shorts", []))
    return f'''<section id="books" aria-labelledby="h-books">
<h2 id="h-books">Paper books: alternatives tracked side by side</h2>
<p class="sub">Simulated only. The main plan stays the decision; these run in parallel from the same entry date so we can pick the best approach after about three months. As of {e(bk.get("as_of") or plan.get("asof"))}.</p>
<div class="scroll"><table><thead><tr><th>Book</th><th class="num">Return</th><th class="num">Max drawdown</th><th>Notes</th></tr></thead><tbody>{"".join(rows)}</tbody></table></div>
<h3>Long/short 130/30: the short side</h3>
<p class="sub">{e(ls.get("construction"))}</p>
<div class="scroll"><table><thead><tr><th>Short</th><th class="num">Dollars</th><th class="num">Shares</th><th class="num">Sell-short limit</th><th class="num">Cover stop</th><th>Why</th></tr></thead><tbody>{srows}</tbody></table></div>
<p class="sub">{e(ls.get("evidence"))}</p>
</section>'''


SIG_LABEL = {"momentum_12_1": "12-1 month momentum", "analyst_upside": "Analyst upside", "llm_conviction": "agy conviction",
             "quality": "Quality", "customer_spillover": "Customer spillover", "target_revision": "Analyst target revisions"}


def reasoning(D, p):
    """Expandable full reasoning: how the score was built, why this weight, links to the other picks."""
    plan, t = D["plan"], p["ticker"]
    sc = p.get("scores") or {}
    sw = (plan.get("model_config_snapshot") or {}).get("signal_weights") or {}
    cand = sorted(plan.get("candidates_considered", []), key=lambda c: -(fnum(c.get("composite")) or 0))
    rank = next((i + 1 for i, c in enumerate(cand) if c["ticker"] == t), None)
    rows = "".join(
        f'<tr><td>{e(SIG_LABEL.get(k, k))}</td><td class="num">{(fnum(sc.get(k)) or 0):+.2f}</td><td class="num">{w:.2f}</td>'
        f'<td class="num">{w * (fnum(sc.get(k)) or 0):+.2f}</td></tr>'
        for k, w in sorted(sw.items(), key=lambda kv: -abs(kv[1] * (fnum(sc.get(kv[0])) or 0))) if k in sc)
    if fnum(sc.get("insider_bonus")):
        rows += f'<tr><td>Insider buying bonus</td><td></td><td></td><td class="num">{fnum(sc["insider_bonus"]):+.2f}</td></tr>'
    rows += f'<tr><th>Composite</th><td></td><td></td><th class="num">{(fnum(p.get("composite")) or 0):+.2f}</th></tr>'
    sz = plan.get("sizing") or {}
    v = next((x for x in sz.get("views") or [] if x.get("ticker") == t and x.get("src") == "composite"), None)
    post = (sz.get("posterior_annual") or {}).get(t)
    maxw = (plan.get("model_config_snapshot") or {}).get("max_weight") or 0
    wtxt = (f'Black-Litterman max-Sharpe sizing turned the composite into a view of {v["q"] * 100:.0f}% a year at confidence {v["conf"]:.2f} '
            f'(more agy conviction, more confidence). Blended with how all {len(D["positions"])} picks move together, the model expects '
            f'{(post or 0) * 100:.0f}% a year, so the target weight is {(fnum(p.get("weight")) or 0) * 100:.1f}% (cap {maxw * 100:.0f}%); '
            f'whole shares make it {p.get("shares")} shares.') if v else ""
    held = set(D["picks"])
    links = []
    for x in D.get("edges_all", []):
        a, b = x.get("from"), x.get("to")
        if t in (a, b) and (b if a == t else a) in held:
            links.append(f'<li><strong>{e(a)} to {e(b)}</strong> <span class="tag">{e(x.get("type"))}, {e(x.get("strength"))}</span> '
                         f'{e((x.get("what") or x.get("role") or "")[:240])}</li>')
    ed = sc.get("earnings_date")
    return (f'<details class="why"><summary>Full reasoning</summary>'
            f'<p class="chk">Rank {rank} of {len(cand)} candidates by composite score; agy conviction {p.get("conviction")}.'
            + (f' Reports earnings {e(ed)}, inside the month.' if ed else "") + '</p>'
            f'<h4>How the score was built</h4><p class="chk">Each signal is a z-score against the whole universe (0 is average, +3 is the top). Weight times score is its contribution.</p>'
            f'<table class="sig"><thead><tr><th>Signal</th><th class="num">z</th><th class="num">weight</th><th class="num">adds</th></tr></thead><tbody>{rows}</tbody></table>'
            + (f'<h4>Why this weight</h4><p>{e(wtxt)}</p>' if wtxt else "")
            + f'<h4>Links to other picks</h4><ul class="lk">{"".join(links[:8]) or "<li>No researched link to another pick.</li>"}</ul>'
            '</details>')


def render_strongest(D):
    out = []
    for x in D["strongest"]:
        st = x.get("stats") or {}
        bl = st.get("best_lag") or {}
        if bl:
            who = {"seller_leads": f'{x["from"]} leads', "buyer_leads": f'{x["to"]} leads'}.get(
                bl.get("direction") or "", "")
            stat = (f'Lead-lag: {who + " by " if who else ""}{bl.get("lag")}d, r={fnum(bl.get("r")):+.2f}'
                    f'{" (significant)" if bl.get("significant") else " (not significant)"}.')
        else:
            stat = "Lead-lag: no statistic."
        out.append(
            f'<li><strong>{e(x["from"])} to {e(x["to"])}</strong> '
            f'<span class="tag">{e(x.get("type"))}, {e(x.get("strength"))}</span>'
            f'<p>{e(x.get("what") or x.get("role"))}</p>'
            f'<p class="hy">Hypothesis: {e(x.get("hypothesis"))}</p><p class="chk">{e(stat)}</p></li>')
    return "".join(out)


def render_netlist(D):
    by = {}
    for n in D["net_nodes"]:
        if not n["pick"]:
            by.setdefault(n["near"], []).append(n["id"])
    etype = {}
    for x in D["net_edges"]:
        etype[(x["a"], x["b"])] = x
        etype[(x["b"], x["a"])] = x
    out = []
    for p in D["picks"]:
        ps = [q for q in D["picks"] if q != p and (p, q) in etype]
        items = [f'{e(q)} <span class="tag">{e(etype[(p, q)]["t"])}</span>' for q in ps]
        items += [f'{e(n)} <span class="tag">{e(etype[(p, n)]["t"])}</span>' for n in by.get(p, [])
                  if (p, n) in etype]
        out.append(f'<li><strong>{e(p)}</strong><span>{", ".join(items)}</span></li>')
    return "".join(out)


def bt_labels(k):
    sig, _, size = k.partition("|")
    names = {"mom": "Momentum only", "spill": "Customer spillover only",
             "mom+spill": "Momentum + spillover", "mom+lowvol": "Momentum + low volatility"}
    return names.get(sig, sig)


def render_backtest(D):
    bt = D["bt"]
    if not bt:
        return "", ""
    oos = bt["oos"]
    ew = oos.get("EW_universe", {})
    rows_def = [("mom|bl_maxsharpe", None), ("mom+lowvol|bl_maxsharpe", None),
                ("spill|bl_maxsharpe", None), ("mom+spill|bl_maxsharpe", "first picked in-sample"),
                ("EW_universe", "TECH100 equal-weight"), ("SPY", "SPY"), ("QQQ", "QQQ"), ("SOXX", "SOXX")]
    rows_def = [r for r in rows_def if r[0] in oos]
    mx = max([fnum(oos[k].get("sharpe")) or 0 for k, _ in rows_def] + [0.01])
    rows = []
    for k, note in rows_def:
        v = oos[k]
        name = note if k in ("EW_universe", "SPY", "QQQ", "SOXX") else bt_labels(k) + (
            f' ({note})' if note else "")
        cls = ' class="hl"' if k == "EW_universe" else ""
        sh = fnum(v.get("sharpe")) or 0
        rows.append(
            f'<tr{cls}><th scope="row">{e(name)}</th><td class="num">{e(v.get("cagr_pct"))}</td>'
            f'<td class="num">{e(v.get("ann_vol_pct"))}</td><td class="num">{sh:.2f}</td>'
            f'<td class="num">{e(v.get("max_dd_pct"))}</td>'
            f'<td class="sbar"><span class="bar"><i style="width:{max(sh, 0) / mx * 100:.1f}%"></i></span></td></tr>')
    table = ('<div class="scroll"><table><thead><tr><th>Out-of-sample variant</th><th class="num">CAGR %</th>'
             '<th class="num">Vol %</th><th class="num">Sharpe</th><th class="num">Max DD %</th>'
             '<th>Sharpe</th></tr></thead><tbody>' + "".join(rows) + '</tbody></table></div>')
    # headline
    variants = [k for k in oos if "|" in k]
    best = max(variants, key=lambda k: fnum(oos[k].get("sharpe")) or -9)
    margin = (fnum(oos[best].get("sharpe")) or 0) - (fnum(ew.get("sharpe")) or 0)
    mom = oos.get("mom|bl_maxsharpe", {})
    ms = oos.get("mom+spill|bl_maxsharpe", {})
    sp = oos.get("spill|bl_maxsharpe", {})
    w = D["bt"]["windows"].get("out_of_sample", ["", ""])
    head = ("Momentum carried the signal, spillover hurt, and nothing beat simply holding the universe."
            if margin < 0.15 else
            "Momentum carried the signal and spillover hurt, but one variant did beat the equal-weight universe.")
    body = (f'Out of sample ({fmt_date(w[0], "%b %Y")} to {fmt_date(w[1], "%b %Y")}), momentum alone scored a '
            f'Sharpe of {fnum(mom.get("sharpe")):.2f}. Adding customer spillover cut that to '
            f'{fnum(ms.get("sharpe")):.2f}, and spillover on its own managed {fnum(sp.get("sharpe")):.2f}. '
            f'The best variant ({e(bt_labels(best))}) beat the equal-weight TECH100 universe '
            f'({fnum(ew.get("sharpe")):.2f}) by {margin:+.2f} Sharpe, with a max drawdown of '
            f'{fnum(oos[best].get("max_dd_pct")):.0f}% against {fnum(ew.get("max_dd_pct")):.0f}%. '
            f'That is not a meaningful margin on a two-year window.') if mom and ms and sp and ew else ""
    return head, body + table


# ----------------------------------------------------------------------------- tools tab
def pkg_version(*names):
    from importlib import metadata
    for n in names:
        try:
            return metadata.version(n)
        except Exception:
            continue
    return "n/a"


TOOL_LAYERS = [
    ("Data", "Prices, filings, events and news for every tracked company (166, growing toward 1,000)."),
    ("Graph", "Supply-chain links, their evidence and lead-lag statistics."),
    ("Signals", "Momentum, analyst upside, quality, customer spillover."),
    ("Reasoning", "LLM review with web search; falsifiable hypotheses."),
    ("Sizing", "Top-12 picks, Black-Litterman weights, whole shares."),
    ("Learning", "Monthly attribution and bounded weight changes."),
]

# (name, package for version lookup or None, what, brings, used, license, url)
TOOL_GROUPS = [
    ("Data", [
        ("yfinance", ("yfinance",), "Python client for Yahoo Finance market data.",
         "Supplies every price, intraday quote, statement, analyst consensus, earnings date and news item without a paid feed.",
         "collectors/refresh_prices, signals, fundamentals, sec_events --events, news", "Apache-2.0",
         "https://github.com/ranaroussi/yfinance"),
        ("SEC EDGAR via edgartools", ("edgartools",), "Python library that parses SEC EDGAR filings.",
         "Form 4 insider cluster buys, 10-K disclosures of customers above 10% of revenue (which validate supply-chain edges), 8-K officer or material-agreement flags, and the customer/supplier/competition passages of each new company's 10-K or 20-F that researchers cite when mapping its links.",
         "collectors/sec_events, collectors/filing_excerpts", "MIT", "https://github.com/dgunning/edgartools"),
    ]),
    ("Analytics", [
        ("pandas and numpy", ("pandas", "numpy"), "Tabular and numerical computing for Python.",
         "Carry returns, features, z-scores and the equal-weight TECH100 index; everything in the pipeline passes through them.",
         "All collectors and the engine", "BSD-3-Clause", "https://pandas.pydata.org"),
        ("SciPy", ("scipy",), "Scientific computing library.",
         "Hierarchical clustering of the correlation matrix, which labels groups of look-alike stocks in the plan.",
         "engine/recommend (scipy.cluster)", "BSD-3-Clause", "https://scipy.org"),
        ("PyPortfolioOpt", ("PyPortfolioOpt", "pyportfolioopt"), "Portfolio optimisation library.",
         "Black-Litterman with Idzorek confidences, Ledoit-Wolf covariance, an efficient frontier with cluster caps, and discrete share allocation.",
         "engine/sizing", "MIT", "https://github.com/robertmartin8/PyPortfolioOpt"),
        ("NetworkX", ("networkx",), "Graph data structures and algorithms.",
         "Holds the company graph so neighbours, paths and clusters can be queried.",
         "collectors/build_graph, engine", "BSD-3-Clause", "https://networkx.org"),
        ("Cohen and Frazzini (2008), Economic Links and Predictable Returns", None,
         "Journal of Finance paper showing returns of customers predict returns of their suppliers.",
         "The basis of the customer-spillover feature; our backtest found it weak here, so its weight sits at the floor.",
         "engine/features", "Academic paper", "https://doi.org/10.1111/j.1540-6261.2008.01379.x"),
        ("Classical fundamentals", None, "DuPont, Piotroski F-score, Altman Z, a 2-stage DCF and a reverse DCF.",
         "Quality scores and a cross-check on what each price already assumes.",
         "collectors/fundamentals", "Textbook methods, no package", "https://en.wikipedia.org/wiki/Piotroski_F-score"),
    ]),
    ("Reasoning", [
        ("agy (Google Antigravity CLI)", None, "Command-line agent with web search: Gemini 4 Neon (Medium) reviews the stock picks and runs the learner; Gemini 4 Hydrogen (Medium) researches supply-chain links.",
         "Researches each ticker's relationships, discovers links weekly, maintains them monthly, reviews candidates with falsifiable hypotheses, runs the learner's root-cause analysis and writes the classical-analysis narratives.",
         "collectors/agy_relationships, discover_links, maintain_links; engine/recommend, learn", "Proprietary",
         "https://antigravity.google"),
        ("Claude Code", None, "Anthropic's coding agent.",
         "Orchestrates the work; Sonnet subagents built the collectors, engine, report and Obsidian generator.",
         "Development and orchestration", "Proprietary", "https://claude.com/product/claude-code"),
    ]),
    ("Operations", [
        ("Hermes Agent (Nous Research)", None, "Agent runtime with a cron scheduler.",
         "Runs the five script-only jobs on schedule and delivers the reports.",
         "Scheduling and delivery", "See repository", "https://github.com/NousResearch/hermes-agent"),
        ("The stocky profile agent", None, "A Hermes profile for chat.",
         "Answers questions about the plan and writes Obsidian commentary.",
         "Chat and Obsidian notes", "Local configuration", "https://github.com/NousResearch/hermes-agent"),
        ("Obsidian", None, "Markdown knowledge-base app.",
         "Shows every tracked company and its linked companies as a browsable knowledge graph, each with a supply-chain deep dive and a classical analysis.",
         "ops/build_obsidian.py", "Proprietary, free for personal use", "https://obsidian.md"),
    ]),
]

TOOLS_NOT_USED = [
    ("Riskfolio-Lib", "Heavier than needed for seven positions.", "https://github.com/dcajasn/Riskfolio-Lib"),
    ("skfolio", "Cardinality constraints need a MIP solver; Windows install risk.", "https://github.com/skfolio/skfolio"),
    ("vectorbt", "Commons Clause license and heavy.", "https://github.com/polakowo/vectorbt"),
    ("backtesting.py", "Single-asset and AGPL.", "https://github.com/kernc/backtesting.py"),
    ("bt", "pandas was enough.", "https://github.com/pmorissette/bt"),
    ("FRED / fredapi", "A macro regime filter; a candidate for later.", "https://fred.stlouisfed.org"),
]


def render_tools():
    layers = "".join(f'<div class="st"><b>{e(a)}</b>{e(b)}</div>' for a, b in TOOL_LAYERS)
    out = ['<section id="tools-top" aria-labelledby="h-tools"><h2 id="h-tools">Tools and repos</h2>'
           '<p class="sub">What the system is built from, what each piece adds, and what was considered and left out.</p>'
           '<h3>What each layer adds</h3><div class="route" role="list">' + layers.replace('class="st"', 'class="st" role="listitem"') + '</div></section>']
    for gname, items in TOOL_GROUPS:
        cards = []
        for name, pk, what, brings, used, lic, url in items:
            ver = ""
            if pk:
                ver = " ".join(f"{n.lower() if n.lower() in ('pandas','numpy') else n} {pkg_version(n)}"
                               for n in ([pk[0]] if len(pk) == 1 else pk))
                if pk[0].lower() == "pyportfolioopt":
                    ver = "PyPortfolioOpt " + pkg_version(*pk)
                ver = f'<dt>Installed</dt><dd class="num" style="text-align:left">{e(ver)}</dd>'
            cards.append(
                f'<article class="card tl"><header><div><h3>{e(name)}</h3><p class="co">{e(what)}</p></div></header>'
                f'<p class="thesis">{e(brings)}</p><dl class="kv"><dt>Used in</dt><dd>{e(used)}</dd>'
                f'<dt>License</dt><dd>{e(lic)}</dd>{ver}<dt>Link</dt><dd><a href="{e(url)}" rel="noopener">{e(url.split("//", 1)[1])}</a></dd></dl></article>')
        out.append(f'<section class="tgroup" aria-label="{e(gname)}"><h2>{e(gname)}</h2><div class="cards">{"".join(cards)}</div></section>')
    rows = "".join(f'<tr class="tl"><th scope="row">{e(n)}</th><td>{e(why)}</td><td><a href="{e(u)}" rel="noopener">{e(u.split("//", 1)[1])}</a></td></tr>'
                   for n, why, u in TOOLS_NOT_USED)
    out.append('<section class="tgroup tl" aria-label="Considered and not used"><h2>Considered and not used</h2>'
               '<div class="scroll"><table><thead><tr><th>Tool</th><th>Why not</th><th>Link</th></tr></thead><tbody>'
               + rows + '</tbody></table></div></section>')
    return "".join(out)


def render_all(D):
    plan = D["plan"]
    pos = D["positions"]
    n_pos = len(pos)
    cap = fnum(plan.get("capital")) or 0
    cash = fnum(plan.get("cash")) or 0
    title_h1 = (f'{D["month_name"]} {D["year"]}: {money(cap)} across {n_pos} names in {D["n_clusters"]} '
                f'cluster{"s" if D["n_clusters"] != 1 else ""}, measured against our own TECH100 index')
    summary = summary_sentence(plan.get("rationale"))
    oy = D["one_year"]
    tech1, spy1 = oy.get("TECH100"), oy.get("SPY")
    fig = [("Capital (simulated)", money(cap), f"{n_pos} positions" + (f"; carried in from the original {money(fnum(plan.get('start_capital')))} start" if plan.get("carried_in") else "")),
           ("Cash left", money(cash, 0), f"{cash / cap * 100:.1f}% of capital" if cap else ""),
           ("Mean pairwise correlation", f"{D['mean_corr']:.2f}" if D["mean_corr"] is not None else "n/a",
            "among the picks, lower is more diversified"),
           ("TECH100, 1 year", pct(tech1, 0), f"SPY {pct(spy1, 0)}")]
    figs = "".join(f'<div class="fig"><dt>{e(a)}</dt><dd class="num">{e(b)}</dd><p>{e(c)}</p></div>'
                   for a, b, c in fig)
    head, bt_body = render_backtest(D)
    cfg = D["cfg"]
    chlog = (cfg.get("changelog") or [None])[-1]
    chlog_html = ""
    if chlog:
        chlog_html = (f'<div class="note"><h3>Latest model change, {e(fmt_date(chlog.get("date", "")))}</h3>'
                      f'<p><strong>{e(chlog.get("change"))}</strong></p><p>{e(chlog.get("why"))}</p>'
                      f'<p class="chk">Logged by {e(chlog.get("by"))}.</p></div>')
    if D["weights_changed"]:
        s, c = D["snap_w"], cfg.get("signal_weights", {})
        chlog_html += ('<p class="chk">This month\'s plan was generated with the earlier weights '
                       f'(momentum {s.get("momentum_12_1")}, spillover {s.get("customer_spillover")}); the model '
                       f'now carries momentum {c.get("momentum_12_1")} and spillover {c.get("customer_spillover")}, '
                       'which apply from the next run.</p>')

    # watch
    flags = "".join(
        f'<li><strong>{e(f.get("ticker") or f.get("type", "").replace("_", " "))}</strong> '
        f'<span>{e(f.get("detail"))}</span></li>' for f in plan.get("risk_flags", [])) or "<li>None flagged.</li>"
    dated = [w for w in plan.get("watchlist", []) if w.get("when") != "month"]
    monthly = [w for w in plan.get("watchlist", []) if w.get("when") == "month"]
    wl = "".join(f'<tr><td>{e(fmt_date(w["when"], "%b %d"))}</td><td>{e(w["what"])}</td></tr>' for w in dated)
    earn = "".join(f'<tr><td>{e(fmt_date(r["date"], "%b %d"))}</td><td>{e(r["t"])}'
                   f'{" (held)" if r["held"] else ""}</td><td class="num">{r["days"]}d</td></tr>'
                   for r in D["earn"])
    divs = "".join(f'<li><strong>{e(r["t"])}</strong> <span>{e(r["text"])}</span></li>'
                   for r in D["divergences"]) or "<li>No analyst-versus-LLM divergences this month.</li>"
    excl = "".join(f'<li><strong>{e(x["ticker"])}</strong> <span>{e(x.get("reason"))}</span></li>'
                   for x in plan.get("excluded_by_conviction", [])) or "<li>None.</li>"
    ins = "".join(f'<li><strong>{e(r["t"])}</strong> <span>{e(r["buyers"])} distinct insiders bought '
                  f'({e(r["n"])} open-market purchases, {money(r["value"])}) in the last {e(r["days"])} days.</span></li>'
                  for r in D["insider"]) or "<li>No insider cluster buys in the universe (3 or more distinct buyers in 90 days).</li>"
    tops = plan.get("top_buys", [])
    avoid = plan.get("avoid", [])
    tb = "".join(f'<li><strong>{e(x["ticker"])}</strong> <span class="num">{fnum(x["composite"]):+.2f}</span></li>'
                 for x in tops)
    av = "".join(f'<li><strong>{e(x["ticker"])}</strong> <span class="num">{fnum(x["composite"]):+.2f}</span></li>'
                 for x in avoid)

    # universe growth
    wv = D["waves"]
    wmx = max(w["n"] for w in wv) or 1
    growth = "".join(f'<li><span class="wl">{e(w["label"])}</span><span class="bar"><i style="width:{w["n"] / wmx * 100:.1f}%"></i></span>'
                     f'<span class="num">{w["n"]}</span></li>' for w in wv)
    chain = " to ".join(str(w["n"]) for w in wv if w["label"] != "Core")
    wnote = ""
    if D["wave_notes"]:
        wnote = " ".join(e(n) + "." for n in D["wave_notes"])

    gaps = "".join(f"<li>{e(g)}</li>" for g in D["gaps"])

    trk = D["trk"]
    trk_html = ""
    if trk:
        trk_html = (f'<p class="chk">Mark to market, {e(fmt_date(trk.get("as_of", "")))}: '
                    f'{pct(trk.get("pnl_pct"), 2)} vs SPY {pct((trk.get("benchmarks_pct") or {}).get("SPY"), 2)}.</p>')

    data_json = {
        "chart": D["chart"], "nodes": D["net_nodes"], "edges": D["net_edges"],
        "ann": {"day": D["tech_day"], "week": D["tech_week"],
                "last": D["chart"]["dates"][-1] if D["chart"]["dates"] else None},
    }
    blob = (json.dumps(data_json, ensure_ascii=True, separators=(",", ":"))
            .replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026"))

    generated = date.today().isoformat()
    page = TEMPLATE
    repl = {
        "%%TITLE%%": e(f"Stock Network {D['month_name']} Plan"),
        "%%H1%%": e(title_h1),
        "%%SUMMARY%%": e(summary),
        "%%FIGS%%": figs,
        "%%ALLOC%%": render_alloc(D),
        "%%CARDS%%": render_cards(D),
        "%%BOOKS%%": render_books(D),
        "%%NPOS%%": e(n_pos),
        "%%NPOSWORD%%": e({5: "five", 6: "six", 7: "seven", 4: "four", 3: "three", 8: "eight"}.get(n_pos, n_pos)),
        "%%NETLIST%%": render_netlist(D),
        "%%STRONGEST%%": render_strongest(D),
        "%%BTHEAD%%": e(head),
        "%%BTBODY%%": bt_body,
        "%%CAVEATS%%": "".join(f"<li>{e(c)}</li>" for c in D["caveats"]),
        "%%CHANGELOG%%": chlog_html,
        "%%FLAGS%%": flags,
        "%%WATCHLIST%%": wl,
        "%%MONTHLYWATCH%%": e(f"{len(monthly)} month-long hypothesis checks are listed on the position cards."
                              if monthly else ""),
        "%%EARN%%": earn or '<tr><td colspan="3">No earnings in the next 14 days.</td></tr>',
        "%%DIVS%%": divs, "%%EXCL%%": excl, "%%INSIDER%%": ins, "%%TOPBUYS%%": tb, "%%AVOID%%": av,
        "%%GROWTH%%": growth, "%%CHAIN%%": e(f"7 to {chain}" if chain else ""),
        "%%WNOTE%%": wnote,
        "%%LEARNER%%": e("The first learner report is written at the first monthly close."
                         if not D["learner_reports"] else f"{D['learner_reports']} learner reports archived."),
        "%%TRK%%": trk_html,
        "%%GAPS%%": f'<ul class="plain">{gaps}</ul>' if gaps else "",
        "%%IDXNOTE%%": e(f"TECH100 is an equal-weight index of today's {D['n_universe']} universe names "
                         f"(rebased to 100 on {fmt_date(D['base_date'] or '', '%b %d, %Y')}; {D['idx_source']})."),
        "%%ASOF%%": e(fmt_date(D["asof"])), "%%GENERATED%%": e(generated),
        "%%MONTH%%": e(D["month_name"]),
        "%%TOOLS%%": render_tools(),
        "%%DATA%%": blob,
    }
    for k, v in repl.items():
        page = page.replace(k, v)
    return page


# ----------------------------------------------------------------------------- template
TEMPLATE = r'''<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>%%TITLE%%</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600&family=Space+Grotesk:wght@500&display=swap" rel="stylesheet">
<style>
/* VOICE: a financial newspaper's graphics desk; plain claims, numbers first, no hype.
   IDEA: one portfolio, measured against our own index; the pink line is the thing we own and measure.
   PICTURE: TECH100 as a thick pink line over thin muted SPY, QQQ, SOXX, labelled at the line ends.
   COLOUR: ice #dff1f7 ground, ink #06222e, one hot pink #ff2e7e; night flips ground and ink.
   TYPE: Space Grotesk 500 for headings and figures, Inter for text; four sizes: title, section, body 16, small 13.
   LAYOUT: one column on phones; chart beside the allocation from 960px; cards two across from 700px. */
:root{
  color-scheme:light dark;
  --ground:light-dark(#dff1f7,#06222e);
  --ink:light-dark(#06222e,#dff1f7);
  --muted:light-dark(#3d5b69,#9bbfce);
  --card:light-dark(#eef8fb,#0b2f3f);
  --rule:light-dark(#b4d3de,#1b4558);
  --pink:#ff2e7e;
  --pinktxt:light-dark(#c1005a,#ff6fa3);
  --faint:light-dark(#7e9aa7,#5f8393);
  --t-supplier:light-dark(#0b7f8f,#3fc4d6);
  --t-customer:light-dark(#b86a00,#f2a93b);
  --t-competitor:light-dark(#8a4b3a,#d7907c);
  --t-partner:light-dark(#2e6fb7,#79aee9);
  --t-other:light-dark(#6c8794,#7e9fae);
  --t1:clamp(32px,5.4vw,52px);--t2:24px;--t3:16px;--t4:13px;
  --sans:'Inter',system-ui,-apple-system,'Segoe UI',Roboto,sans-serif;
  --head:'Space Grotesk','Inter',system-ui,-apple-system,'Segoe UI',sans-serif;
}
:root[data-theme="dark"]{color-scheme:dark}
:root[data-theme="light"]{color-scheme:light}
*{box-sizing:border-box}
html{-webkit-text-size-adjust:100%}
body{margin:0;background:var(--ground);color:var(--ink);font:400 var(--t3)/1.55 var(--sans);overflow-wrap:anywhere}
main{max-width:1120px;margin:0 auto;padding:28px 20px 48px}
section{margin:0 0 56px;min-width:0}
h1,h2,h3{font-family:var(--head);font-weight:500;margin:0;line-height:1.12;letter-spacing:-.01em}
h1{font-size:var(--t1);max-width:22ch}
h2{font-size:var(--t2);margin-bottom:8px}
h3{font-size:var(--t3)}
p{margin:0 0 10px}
.num{font-variant-numeric:tabular-nums;text-align:right}
.lede{font-size:var(--t3);max-width:68ch;color:var(--ink);margin:14px 0 0}
.sub{color:var(--muted);max-width:68ch;margin:0 0 18px}
.chk,.small{font-size:var(--t4);color:var(--muted)}
.figs{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,150px),1fr));gap:12px 24px;margin:24px 0 28px;padding:0}
.fig{min-width:0;border-top:1px solid var(--rule);padding-top:8px}
.fig dt{font-size:var(--t4);color:var(--muted)}
.fig dd{margin:2px 0 0;font:500 var(--t2)/1.2 var(--head);text-align:left}
.fig p{font-size:var(--t4);color:var(--muted);margin:2px 0 0}
.hero{display:grid;grid-template-columns:minmax(0,1fr);gap:28px}
@media(min-width:960px){.hero{grid-template-columns:minmax(0,1.9fr) minmax(0,1fr)}}
.panel{min-width:0}
#chart{width:100%;min-width:0}
#chart svg{display:block;width:100%;height:auto;overflow:visible}
svg text{font-family:var(--sans);font-size:13px;fill:var(--muted)}
.halo{paint-order:stroke;stroke:var(--ground);stroke-width:4px;stroke-linejoin:round}
.grid-l{stroke:var(--rule);stroke-width:1}
.alloc{list-style:none;margin:0;padding:0}
.arow{display:grid;grid-template-columns:56px minmax(0,1fr) 56px;gap:2px 10px;align-items:center;padding:10px 0;border-top:1px solid var(--rule)}
.arow .t{font:500 var(--t3) var(--head)}
.arow .w{font-weight:600}
.arow .meta{grid-column:1/-1;display:flex;flex-wrap:wrap;gap:4px 14px;font-size:var(--t4);color:var(--muted);align-items:center}
.arow .meta .num{text-align:left}
.bar{display:block;height:12px;background:color-mix(in srgb,var(--ink) 10%,transparent);border-radius:2px;min-width:0}
.bar i{display:block;height:100%;background:var(--pink);border-radius:2px}
.chip{display:inline-block;border:1px solid var(--rule);border-radius:999px;padding:0 9px;font-size:var(--t4);line-height:22px;color:var(--ink);white-space:nowrap;background:var(--card)}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,320px),1fr));gap:16px;margin-top:18px}
.why{margin-top:12px;border-top:1px solid var(--rule);padding-top:10px}.why summary{cursor:pointer;font-weight:600}.why h4{margin:12px 0 4px;font-size:14px}.why p{margin:4px 0}.sig{border-collapse:collapse;width:100%;font-size:13.5px}.sig td,.sig th{padding:3px 6px 3px 0;text-align:left}.sig .num{text-align:right}.why .lk{padding-left:18px;margin:4px 0}.why .lk li{margin:4px 0;font-size:13.5px}
.card{min-width:0;background:var(--card);border:1px solid var(--rule);border-radius:8px;padding:16px}
.card header{display:flex;justify-content:space-between;gap:10px;align-items:flex-start}
.card header>div{min-width:0}
.card h3{font-size:var(--t2)}
.co{color:var(--muted);font-size:var(--t4);margin:2px 0 0}
.stats{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:8px;margin:12px 0;padding:10px 0;border-top:1px solid var(--rule);border-bottom:1px solid var(--rule)}
.stats div{min-width:0}
.stats dt{font-size:var(--t4);color:var(--muted)}
.stats dd{margin:0;font-weight:600;text-align:left}
.stats.lv{margin-top:0;border-top:0}.stats dd small{font-weight:400;color:var(--muted)}.neg{color:var(--neg,#b42318)}
.lvnote{font-size:var(--t4);color:var(--muted);margin:0 0 8px}
.thesis{margin:0 0 10px}
.kv{display:grid;grid-template-columns:auto minmax(0,1fr);gap:4px 12px;margin:0 0 10px;font-size:var(--t4)}
.kv dt{color:var(--muted)}.kv dd{margin:0}
.hyp{list-style:none;margin:0;padding:0;font-size:var(--t4)}
.hyp li{padding:6px 0;border-top:1px solid var(--rule);display:flex;flex-direction:column;gap:2px}
.chk{color:var(--muted)}
.netwrap{margin-top:16px}
#net{width:100%;min-width:0}
#net svg{display:block;width:100%;height:auto}
.legend{display:flex;flex-wrap:wrap;gap:6px 18px;margin:10px 0;padding:0;list-style:none;font-size:var(--t4);color:var(--muted)}
.legend i{display:inline-block;width:22px;height:0;border-top:3px solid;vertical-align:middle;margin-right:6px}
.legend .dot{width:12px;height:12px;border-radius:50%;border:0;background:var(--pink)}
.legend .dot.s{width:8px;height:8px;background:var(--muted)}
.e-supplier{stroke:var(--t-supplier);color:var(--t-supplier)}
.e-customer{stroke:var(--t-customer);color:var(--t-customer)}
.e-competitor{stroke:var(--t-competitor);color:var(--t-competitor)}
.e-partner{stroke:var(--t-partner);color:var(--t-partner)}
.e-other{stroke:var(--t-other);color:var(--t-other)}
.legend i.e-supplier,.legend i.e-customer,.legend i.e-competitor,.legend i.e-partner,.legend i.e-other{border-top-color:currentColor}
.legend i.e-competitor{border-top-style:dashed}
.netlist{display:none;list-style:none;margin:12px 0;padding:0}
.netlist li{display:grid;grid-template-columns:56px minmax(0,1fr);gap:10px;padding:8px 0;border-top:1px solid var(--rule)}
.tag{display:inline-block;font-size:var(--t4);color:var(--muted);border:1px solid var(--rule);border-radius:4px;padding:0 6px;line-height:20px}
@media(max-width:519px){#net{display:none}.netlist{display:block}}
.edges{list-style:none;margin:20px 0 0;padding:0;display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,320px),1fr));gap:16px}
.edges li{min-width:0}
.edges p{margin:4px 0 0}
.edges .hy{font-size:var(--t4)}
.scroll{overflow-x:auto;max-width:100%;margin:14px 0}
table{border-collapse:collapse;width:100%;min-width:480px}
th,td{padding:8px 10px;border-bottom:1px solid var(--rule);text-align:left;vertical-align:top}
thead th{font-weight:600;font-size:var(--t4);color:var(--muted);border-bottom:1px solid var(--ink)}
th.num,td.num{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap;overflow-wrap:normal}
tbody th{font-weight:400}
tr.hl th,tr.hl td{font-weight:600;color:var(--pinktxt)}
.sbar{width:22%;min-width:90px}
.two{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,320px),1fr));gap:24px 32px;margin-top:16px}
.two>div{min-width:0}
.two h3{margin-bottom:6px}
ul.plain,ul.pairs{margin:0;padding:0;list-style:none}
ul.pairs li{padding:6px 0;border-top:1px solid var(--rule)}
ul.pairs li strong{margin-right:6px}
ul.cav{margin:8px 0 0;padding-left:20px;max-width:72ch}
.note{border:1px solid var(--rule);background:var(--card);border-radius:8px;padding:14px 16px;margin:16px 0}
.note h3{margin-bottom:4px}
.route{list-style:none;margin:20px 0 0;padding:0;display:grid;grid-template-columns:repeat(6,minmax(0,1fr));gap:10px}
.route .st{min-width:0;position:relative;padding:10px 12px;border:1px solid var(--rule);border-radius:8px;background:var(--card);font-size:var(--t4)}
.route b{display:block;font:500 var(--t3) var(--head);margin-bottom:4px}
.route .st:not(:last-child)::after{content:"\2192";position:absolute;right:-10px;top:50%;transform:translate(50%,-50%);font-size:var(--t3);color:var(--muted);background:var(--ground);padding:0 1px;line-height:1}
.loop{grid-column:3/6;height:16px;border:2px solid var(--pink);border-top:0;border-radius:0 0 8px 8px;position:relative;margin-top:-2px}
.loop::before{content:"";position:absolute;left:-6px;top:-8px;border:5px solid transparent;border-bottom:8px solid var(--pink);border-top:0}
.looptxt{grid-column:2/7;text-align:center;font-size:var(--t4);color:var(--pinktxt);margin:0}
@media(max-width:899px){.route{grid-template-columns:repeat(2,minmax(0,1fr))}
 .route .st:not(:last-child)::after{content:"";display:none}.loop{display:none}.looptxt{grid-column:1/-1;text-align:left}}
@media(max-width:599px){.route{grid-template-columns:minmax(0,1fr)}}
.growth{list-style:none;margin:10px 0 0;padding:0}
.growth li{display:grid;grid-template-columns:110px minmax(0,1fr) 40px;gap:10px;align-items:center;padding:4px 0}
.tabs{display:flex;flex-wrap:wrap;gap:6px 8px;margin:20px 0 28px;padding:0 0 10px;border-bottom:1px solid var(--rule)}
.tabs a{display:inline-block;padding:6px 14px;border:1px solid var(--rule);border-radius:999px;color:var(--ink);text-decoration:none;font:500 var(--t3)/1.4 var(--head);background:var(--card)}
.tabs a[aria-selected="true"]{background:var(--ink);color:var(--ground);border-color:var(--ink)}
.tabs a:focus-visible,.tl a:focus-visible{outline:2px solid var(--pink);outline-offset:2px}
.view[hidden]{display:none}
.tgroup{margin:34px 0 0}
.tgroup>p{margin:0 0 4px}
.tl a{color:var(--pinktxt);text-underline-offset:3px}
.card .kv{grid-template-columns:minmax(0,max-content) minmax(0,1fr)}
.footer{border-top:1px solid var(--rule);padding-top:16px;color:var(--muted);font-size:var(--t4);max-width:80ch}
details{margin-top:14px}
summary{cursor:pointer;color:var(--muted)}
details p{max-width:72ch;margin-top:8px}
@media(max-width:599px){main{padding:20px 14px 40px}.stats{grid-template-columns:repeat(2,minmax(0,1fr))}.growth li{grid-template-columns:90px minmax(0,1fr) 36px}}
</style>
</head>
<body>
<main>
<h1 id="h-first">%%H1%%</h1>
<nav class="tabs" aria-label="Views"><a href="#plan" id="tab-plan" role="tab">%%MONTH%% plan</a><a href="#tools" id="tab-tools" role="tab">Tools &amp; repos</a></nav>
<div id="view-plan" class="view" role="tabpanel" aria-labelledby="tab-plan">
<section id="first" aria-label="Summary">
<p class="lede" style="margin-top:0">%%SUMMARY%%</p>
<details><summary>Full plan rationale</summary><p id="rat"></p></details>
<dl class="figs">%%FIGS%%</dl>
<div class="hero">
<div class="panel"><h2>TECH100 against SPY, QQQ and SOXX</h2>
<p class="sub">Two years, rebased to 100.</p>
<div id="chart" role="img" aria-label="Line chart of the TECH100 index against SPY, QQQ and SOXX, rebased to 100"></div>
<p class="chk">%%IDXNOTE%%</p></div>
<div class="panel"><h2>Allocation</h2><p class="sub">Weight, dollars, whole shares and conviction.</p>
<ul class="alloc">%%ALLOC%%</ul>%%TRK%%</div>
</div>
</section>

<section id="positions" aria-labelledby="h-pos">
<h2 id="h-pos">The %%NPOSWORD%% positions</h2>
<p class="sub">What we own, why, what could go wrong, and how each call gets checked.</p>
<div class="cards">%%CARDS%%</div>
</section>
%%BOOKS%%

<section id="linked" aria-labelledby="h-link">
<h2 id="h-link">Why these are linked</h2>
<p class="sub">Picks sit on the inner ring; their strongest graph neighbours sit outside. Lines show the strongest recorded link between each pair.</p>
<ul class="legend" aria-label="Legend"><li><i class="dot"></i>Pick</li><li><i class="dot s"></i>Neighbour</li>
<li><i class="e-supplier"></i>Supplier</li><li><i class="e-customer"></i>Customer</li><li><i class="e-competitor"></i>Competitor</li><li><i class="e-partner"></i>Partner</li></ul>
<div class="netwrap"><div id="net" role="img" aria-label="Network of the picks and their neighbours"></div>
<ul class="netlist">%%NETLIST%%</ul></div>
<h3 style="margin-top:24px">Strongest links of the picks</h3>
<ul class="edges">%%STRONGEST%%</ul>
</section>

<section id="backtest" aria-labelledby="h-bt">
<h2 id="h-bt">What the backtest says</h2>
<p class="lede" style="margin-top:0"><strong>%%BTHEAD%%</strong></p>
<div id="btbody" style="margin-top:10px">%%BTBODY%%</div>
<div class="two"><div><h3>Caveats</h3><ul class="cav">%%CAVEATS%%</ul></div><div>%%CHANGELOG%%</div></div>
</section>

<section id="watch" aria-labelledby="h-watch">
<h2 id="h-watch">Watch this month</h2>
<div class="two">
<div><h3>Risk flags</h3><ul class="pairs">%%FLAGS%%</ul>
<h3 style="margin-top:18px">Dated events from the plan</h3>
<div class="scroll"><table><tbody>%%WATCHLIST%%</tbody></table></div><p class="chk">%%MONTHLYWATCH%%</p></div>
<div><h3>Earnings in the next 14 days</h3><div class="scroll"><table><tbody>%%EARN%%</tbody></table></div>
<h3 style="margin-top:18px">Analyst versus LLM</h3><ul class="pairs">%%DIVS%%</ul></div>
<div><h3>Excluded on conviction</h3><ul class="pairs">%%EXCL%%</ul></div>
<div><h3>Insider cluster buys</h3><ul class="pairs">%%INSIDER%%</ul>
<h3 style="margin-top:18px">Highest and lowest composite scores</h3>
<ul class="pairs">%%TOPBUYS%%</ul><ul class="pairs">%%AVOID%%</ul></div>
</div>
%%GAPS%%
</section>

<section id="system" aria-labelledby="h-sys">
<h2 id="h-sys">How the system works</h2>
<p class="sub">Six stages run on a schedule; what each month learns feeds the next recommendation.</p>
<div class="route">
<div class="st"><b>Collect</b>Prices, filings, events and news for every name.</div>
<div class="st"><b>Graph</b>Supply-chain links researched, merged and scored.</div>
<div class="st"><b>Recommend</b>Score, pick the 12 strongest names agy backs, size, whole shares.</div>
<div class="st"><b>Track</b>Mark the plan to market against SPY, QQQ, SOXX.</div>
<div class="st"><b>Learn</b>Attribution and signal tests; bounded weight changes.</div>
<div class="st"><b>Archive</b>Ledger and equity curve from the original $30,000; each plan starts from the carried book value.</div>
<div class="loop"></div><p class="looptxt">Learn feeds back into Recommend</p>
</div>
<p class="chk" style="margin-top:10px">%%LEARNER%%</p>
<div class="two">
<div><h3>Schedule (Asia/Jerusalem)</h3><div class="scroll"><table><thead><tr><th>Job</th><th>When</th></tr></thead><tbody>
<tr><td>Daily data, alerts and tracking</td><td>07:00, Tuesday to Saturday</td></tr>
<tr><td>Intraday alert</td><td>17:30 and 21:30, Monday to Friday</td></tr>
<tr><td>Weekly signals and link discovery</td><td>Monday 08:00</td></tr>
<tr><td>Monthly link maintenance and new-ticker research</td><td>25th, 09:00</td></tr>
<tr><td>Monthly close, learn, recommend</td><td>1st, 08:00</td></tr></tbody></table></div></div>
<div><h3>Universe growth: %%CHAIN%%</h3><p class="small">Names tracked after each supply-chain wave.</p>
<ul class="growth">%%GROWTH%%</ul><p class="chk">%%WNOTE%%</p></div>
</div>
</section>

</div>
<div id="view-tools" class="view" role="tabpanel" aria-labelledby="tab-tools" hidden>
%%TOOLS%%
</div>
<p class="footer">Simulated portfolio, not investment advice. Data as of %%ASOF%%. Generated %%GENERATED%% by ops/build_report.py.</p>
</main>
<script type="application/json" id="data">%%DATA%%</script>
<script>
{
const D=JSON.parse(document.getElementById('data').textContent);
const NS='http://www.w3.org/2000/svg';
const css=n=>getComputedStyle(document.documentElement).getPropertyValue(n).trim();
const el=(tag,attrs,text)=>{const n=document.createElementNS(NS,tag);for(const k in attrs)n.setAttribute(k,attrs[k]);if(text!=null)n.textContent=text;return n;};
const fmtD=s=>{const d=new Date(s+'T00:00:00Z');return d.toLocaleDateString('en-US',{month:'short',day:'numeric',timeZone:'UTC'});};

/* ---------- index chart ---------- */
const chartBox=document.getElementById('chart');
function drawChart(){
  const C=D.chart;if(!C||!C.dates.length){chartBox.textContent='Index data unavailable.';return;}
  const W=Math.max(280,Math.floor(chartBox.getBoundingClientRect().width));
  const H=W<520?300:Math.round(Math.min(420,W*0.5));
  const mr=W<520?62:88,ml=40,mt=16,mb=28,pw=W-ml-mr,ph=H-mt-mb;
  const names=['SPY','QQQ','SOXX','TECH100'];
  let lo=Infinity,hi=-Infinity;
  names.forEach(n=>(C.series[n]||[]).forEach(v=>{if(v!=null){lo=Math.min(lo,v);hi=Math.max(hi,v);}}));
  lo=Math.floor(lo/20)*20;hi=Math.ceil(hi/20)*20;if(lo>=hi)hi=lo+20;
  const N=C.dates.length;
  const X=i=>ml+i/(N-1)*pw,Y=v=>mt+(1-(v-lo)/(hi-lo))*ph;
  const svg=el('svg',{viewBox:`0 0 ${W} ${H}`,width:W,height:H});
  const step=(hi-lo)>200?50:20;
  for(let v=lo;v<=hi;v+=step){
    svg.appendChild(el('line',{x1:ml,x2:ml+pw,y1:Y(v),y2:Y(v),class:'grid-l'}));
    svg.appendChild(el('text',{x:ml-6,y:Y(v)+4,'text-anchor':'end'},String(v)));
  }
  let lastKey='';
  C.dates.forEach((d,i)=>{const k=d.slice(0,7);if(k!==lastKey&&['01','07'].includes(d.slice(5,7))&&i>8&&i<N-12){
    svg.appendChild(el('text',{x:X(i),y:H-8,'text-anchor':'middle'},new Date(d+'T00:00:00Z').toLocaleDateString('en-US',{month:'short',year:'2-digit',timeZone:'UTC'})));}
    lastKey=k;});
  const ends=[];
  names.forEach(n=>{
    const s=C.series[n];if(!s)return;
    let dpath='';s.forEach((v,i)=>{if(v!=null)dpath+=(dpath?'L':'M')+X(i).toFixed(1)+' '+Y(v).toFixed(1);});
    const hot=n==='TECH100';
    svg.appendChild(el('path',{d:dpath,fill:'none',stroke:hot?'#ff2e7e':css('--faint'),'stroke-width':hot?3.5:1.5,'stroke-linejoin':'round','stroke-linecap':'round',opacity:hot?1:0.85}));
    const lv=s[s.length-1];ends.push({n,y:Y(lv),lv});
  });
  ends.sort((a,b)=>a.y-b.y);
  for(let i=1;i<ends.length;i++)if(ends[i].y-ends[i-1].y<15)ends[i].y=ends[i-1].y+15;
  ends.forEach(o=>{
    const hot=o.n==='TECH100';
    const t=el('text',{x:ml+pw+6,y:o.y+4,class:'halo','font-weight':hot?'600':'400'},o.n+(W<520?'':' '+Math.round(o.lv)));
    t.style.fill=hot?css('--pinktxt'):css('--muted');svg.appendChild(t);
  });
  const lx=X(N-1);
  svg.appendChild(el('circle',{cx:lx,cy:Y(C.series.TECH100[N-1]),r:4.5,fill:'#ff2e7e'}));
  const A=D.ann;
  if(A&&((A.week!=null&&A.week<0)||(A.day!=null&&A.day<-1))){
    const txt=(A.day!=null&&A.day<0?`${fmtD(A.last)}: TECH100 ${A.day.toFixed(1)}% on the day`:`Last 5 sessions: TECH100 ${A.week.toFixed(1)}%`)+(A.week!=null&&A.week<0&&A.day!=null&&A.day<0?`, ${A.week.toFixed(1)}% on the week`:'');
    const ty=mt+16,words=W<520?[`${fmtD(A.last)} selloff`,`${A.day!=null?A.day.toFixed(1):A.week.toFixed(1)}% on the day`]:[txt];
    svg.appendChild(el('line',{x1:lx,x2:lx,y1:mt,y2:Y(C.series.TECH100[N-1])-6,stroke:css('--ink'),'stroke-width':1,'stroke-dasharray':'3 3'}));
    words.forEach((w,i)=>{const t=el('text',{x:lx-6,y:ty+i*16,'text-anchor':'end',class:'halo'},w);t.style.fill=css('--ink');svg.appendChild(t);});
  }
  chartBox.replaceChildren(svg);
}

/* ---------- network ---------- */
const netBox=document.getElementById('net');
function drawNet(){
  const W=Math.floor(netBox.getBoundingClientRect().width);if(W<300)return;
  const H=Math.round(Math.min(W*0.92,680));
  const cx=W/2,cy=H/2,R=Math.min(W,H)/2-46,r1=R*0.42,r2=R*0.92;
  const picks=D.nodes.filter(n=>n.pick),nbs=D.nodes.filter(n=>!n.pick);
  const pos={},K=picks.length;
  const ang=i=>-Math.PI/2+i/K*2*Math.PI;
  picks.forEach((p,i)=>{pos[p.id]={x:cx+r1*Math.cos(ang(i)),y:cy+r1*Math.sin(ang(i)),a:ang(i),pick:true};});
  picks.forEach((p,i)=>{
    const mine=nbs.filter(n=>n.near===p.id),m=mine.length,span=(2*Math.PI/K)*0.78;
    mine.forEach((n,j)=>{
      const a=ang(i)+(m>1?(j/(m-1)-0.5)*span:0),r=r2+(j%2?18:0);
      pos[n.id]={x:cx+r*Math.cos(a),y:cy+r*Math.sin(a),a,pick:false};
    });
  });
  const svg=el('svg',{viewBox:`0 0 ${W} ${H}`,width:W,height:H});
  D.edges.forEach(e=>{const a=pos[e.a],b=pos[e.b];if(!a||!b)return;
    const bothPick=a.pick&&b.pick;
    const l=el('line',{x1:a.x,y1:a.y,x2:b.x,y2:b.y,class:'e-'+e.t,'stroke-width':bothPick?2.2:1.2,opacity:bothPick?0.9:0.4,fill:'none'});
    if(e.t==='competitor')l.setAttribute('stroke-dasharray','5 4');svg.appendChild(l);});
  nbs.forEach(n=>{const p=pos[n.id];if(!p)return;
    svg.appendChild(el('circle',{cx:p.x,cy:p.y,r:5,fill:css('--muted')}));
    const right=Math.cos(p.a)>=0,vert=Math.abs(Math.cos(p.a))<0.3;
    const t=el('text',{x:p.x+(vert?0:(right?9:-9)),y:p.y+(vert?(Math.sin(p.a)<0?-10:18):4),'text-anchor':vert?'middle':(right?'start':'end'),class:'halo'},n.id);
    t.style.fill=css('--ink');svg.appendChild(t);});
  picks.forEach(n=>{const p=pos[n.id];
    svg.appendChild(el('circle',{cx:p.x,cy:p.y,r:22,fill:'#ff2e7e'}));
    const t=el('text',{x:p.x,y:p.y+4,'text-anchor':'middle','font-weight':'600'},n.id);t.style.fill='#06222e';svg.appendChild(t);});
  netBox.replaceChildren(svg);
}

/* ---------- tabs ---------- */
const views={plan:document.getElementById('view-plan'),tools:document.getElementById('view-tools')};
const tabs={plan:document.getElementById('tab-plan'),tools:document.getElementById('tab-tools')};
function route(){
  const k=location.hash==='#tools'?'tools':'plan';
  for(const n in views){views[n].hidden=n!==k;tabs[n].setAttribute('aria-selected',String(n===k));
    if(n===k)tabs[n].setAttribute('aria-current','page');else tabs[n].removeAttribute('aria-current');}
  if(k==='plan')draw();
}
const draw=()=>{drawChart();drawNet();};
const ro=new ResizeObserver(draw);
ro.observe(chartBox);ro.observe(netBox);
addEventListener('hashchange',route);
if(!location.hash){try{history.replaceState(null,'','#plan');}catch(x){}}
route();
}
</script>
</body>
</html>
'''


def main():
    D = build()
    page = render_all(D)
    # rationale goes in as text through html.escape (kept out of the template tokens above)
    page = page.replace('<p id="rat"></p>', f'<p id="rat">{e(D["plan"].get("rationale"))}</p>')
    # visible text says "TECH Index" (equal-weight index of every tracked company); JS/data keys keep TECH100
    import re as _re
    page = _re.sub(r'(?<![.\w"])TECH100(?!["\w\[])', "TECH Index", page).replace("TECH Index index", "TECH Index")
    os.makedirs(P("reports"), exist_ok=True)
    out = P("reports", "index.html")
    with open(out, "w", encoding="utf-8", newline="\n") as f:
        f.write(page)
    print(f"wrote {out} ({len(page.encode('utf-8')) / 1024:.0f} KB); index source: {D['idx_source']}")
    try:  # keep the Tools & repos tab in system_flow.html in step with this page
        import inject_flow_tools
        inject_flow_tools.main()
    except Exception as ex:  # never fail the report over the flow page
        print(f"system_flow tools tab not refreshed: {ex}")


if __name__ == "__main__":
    main()
