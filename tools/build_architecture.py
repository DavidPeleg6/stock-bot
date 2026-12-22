#!/usr/bin/env python3
"""Build docs/architecture.html from the live stock-network files (read-only on the live side).

    python tools/build_architecture.py [--live <stock-network folder>]

The page is one self-contained file: every chart is pre-rendered SVG, so it reads correctly even where
scripts are blocked (GitHub file preview, file viewers). A small script adds hover and click on top.
Data: raw_data/graph.json (network), monthly_recommendations/current.json + tracking (plan),
engine/output/backtest_long.json (backtest), hermes/cron exports + claude-code/scheduled-tasks (schedule).
"""
import argparse, html, json, math
from datetime import datetime
from pathlib import Path

KIT = Path(__file__).resolve().parent.parent
E = html.escape

GROUPS = [  # (key, label, colour, industries)
    ("chips", "Chips", "#7AA6F0", {"Semiconductors"}),
    ("equip", "Chip equipment and materials", "#A98BEF", {"Semiconductor Equipment & Materials"}),
    ("hw", "Hardware and components", "#4FC0B6", {"Electronic Components", "Computer Hardware", "Consumer Electronics",
                                                  "Electronics & Computer Distribution", "Scientific & Technical Instruments"}),
    ("sw", "Software, cloud and IT services", "#94CF7E", {"Software - Infrastructure", "Software - Application",
                                                          "Internet Content & Information", "Information Technology Services",
                                                          "Internet Retail", "Electronic Gaming & Multimedia", "Entertainment",
                                                          "Advertising Agencies"}),
    ("net", "Networks and telecom", "#EE8DB0", {"Communication Equipment", "Telecom Services"}),
    ("pwr", "Power, data centres and industrial", "#CDB27C", {"Electrical Equipment & Parts", "Specialty Industrial Machinery",
                                                              "Solar", "REIT - Specialty", "Building Products & Equipment",
                                                              "Auto Parts", "Auto Manufacturers"}),
]
OTHER = ("other", "Other", "#7F8EA3")


def group_of(industry):
    for k, label, col, inds in GROUPS:
        if industry in inds:
            return k, col
    return OTHER[0], OTHER[2]


def load(p, default=None):
    try:
        return json.loads(Path(p).read_text(encoding="utf-8"))
    except Exception:
        return default


# ---------------------------------------------------------------- network
def network_svg(graph, holdings):
    import networkx as nx
    nodes = graph["nodes"]
    G = nx.Graph()
    G.add_nodes_from(nodes)
    pairs = {}
    rank = {"weak": 1, "moderate": 2, "strong": 3, "significant": 3, "critical": 4}
    for e in graph["edges"]:
        a, b = e.get("from"), e.get("to")
        if a in nodes and b in nodes and a != b:
            k = tuple(sorted((a, b)))
            pairs[k] = max(pairs.get(k, 0), rank.get(e.get("strength"), 2))
    G.add_edges_from(pairs)
    core = max(nx.connected_components(G), key=len)
    pos = nx.kamada_kawai_layout(G.subgraph(core))
    pos = nx.spring_layout(G, pos={**pos, **{n: (0.0, 0.0) for n in G if n not in pos}},
                           k=2.4 / math.sqrt(len(G)), iterations=120, seed=11)
    # spread the dense hub: pull radius toward the rim (r -> r^0.6 around the median centre)
    mx = sorted(p[0] for p in pos.values())[len(pos) // 2]; my = sorted(p[1] for p in pos.values())[len(pos) // 2]
    rmax = max(math.hypot(x - mx, y - my) for x, y in pos.values()) or 1
    def spread(x, y):
        dx, dy = x - mx, y - my
        r = math.hypot(dx, dy)
        if r == 0:
            return x, y
        f = (r / rmax) ** 0.6 * rmax / r
        return mx + dx * f, my + dy * f
    pos = {n: spread(*p) for n, p in pos.items()}
    W, H = 1600, 900
    X0, X1, Y0, Y1 = 640, 1560, 50, 860          # network sits right of the title
    xs = sorted(p[0] for p in pos.values()); ys = sorted(p[1] for p in pos.values())
    q = lambda a, f: a[int(f * (len(a) - 1))]
    minx, maxx, miny, maxy = q(xs, .02), q(xs, .98), q(ys, .02), q(ys, .98)
    cl = lambda v: max(-0.04, min(1.04, v))
    P = {n: (X0 + cl((x - minx) / (maxx - minx)) * (X1 - X0), Y0 + cl((y - miny) / (maxy - miny)) * (Y1 - Y0))
         for n, (x, y) in pos.items()}
    deg = dict(G.degree())
    out = []
    for (a, b), s in sorted(pairs.items(), key=lambda kv: kv[1]):
        (x1, y1), (x2, y2) = P[a], P[b]
        hot = a in holdings and b in holdings
        cls = "e hot" if hot else ("e near" if (a in holdings or b in holdings) else "e")
        out.append(f'<line class="{cls} s{s}" x1="{x1:.1f}" y1="{y1:.1f}" x2="{x2:.1f}" y2="{y2:.1f}" data-a="{a}" data-b="{b}"/>')
    labels = []
    for n in sorted(nodes, key=lambda t: (t in holdings, deg.get(t, 0))):
        info = nodes[n]
        g, col = group_of(info.get("industry"))
        mc = info.get("market_cap") or 1e9
        r = max(3.2, min(15, 1.6 * math.log10(max(mc, 1e8)) - 11.5 + 0.18 * math.sqrt(deg.get(n, 0))))
        x, y = P[n]
        title = f"{n}: {info.get('company', n)} ({info.get('industry') or 'industry n/a'}), {deg.get(n, 0)} linked companies"
        h = holdings.get(n)
        if h:
            title += f", in this month's plan at {h['weight'] * 100:.1f}%"
            out.append(f'<circle class="halo" cx="{x:.1f}" cy="{y:.1f}" r="{r + 7:.1f}"/>')
            labels.append(f'<text class="hl" x="{x + r + 9:.1f}" y="{y + 4:.1f}">{E(n)}</text>')
        elif deg.get(n, 0) >= 38:
            labels.append(f'<text class="bl" x="{x + r + 5:.1f}" y="{y + 4:.1f}">{E(n)}</text>')
        out.append(f'<circle class="n g-{g}{" held" if h else ""}" cx="{x:.1f}" cy="{y:.1f}" r="{r:.1f}" fill="{col}" '
                   f'data-t="{E(n)}" data-name="{E(info.get("company", n))}" data-ind="{E(info.get("industry") or "")}" '
                   f'data-deg="{deg.get(n, 0)}"' + (f' data-w="{h["weight"]:.4f}"' if h else "") + '>'
                   f'<title>{E(title)}</title></circle>')
    svg = (f'<svg id="net" viewBox="0 0 {W} {H}" preserveAspectRatio="xMidYMid meet" role="img" '
           f'aria-label="Supply-chain network of {len(nodes)} tracked companies; this month\'s holdings are ringed">'
           + "".join(out) + "".join(labels) + "</svg>")
    return svg, len(nodes), len(pairs), len(graph["edges"])


# ---------------------------------------------------------------- plan bars
def plan_svg(cur):
    pos = sorted(cur.get("positions", []), key=lambda p: -p.get("weight", 0))
    if not pos:
        return '<p class="empty">No plan file yet. The monthly run on the 1st writes monthly_recommendations/current.json.</p>'
    W, rowh, left = 760, 38, 92
    maxw = max(p["weight"] for p in pos)
    rows = []
    for i, p in enumerate(pos):
        y = 26 + i * rowh
        bw = (W - left - 190) * p["weight"] / maxw
        conv = p.get("conviction")
        rows.append(
            f'<g class="pr" data-t="{E(p["ticker"])}"><title>{E(p["ticker"])}: {p["weight"]*100:.1f}% '
            f'(${p.get("dollars", 0):,.0f}, {p.get("shares")} shares at ${p.get("entry_price", 0):,.2f}), '
            f'composite {p.get("composite", 0):.2f}, agy conviction {conv}</title>'
            f'<text class="tk" x="0" y="{y + 15}">{E(p["ticker"])}</text>'
            f'<rect class="bar" x="{left}" y="{y}" width="{bw:.1f}" height="20" rx="3"/>'
            f'<text class="v" x="{left + bw + 8:.1f}" y="{y + 15}">{p["weight"]*100:.1f}%  Â·  ${p.get("dollars", 0):,.0f}</text>'
            f'<text class="cv" x="{W - 4}" y="{y + 15}" text-anchor="end">{"" if conv is None else f"{conv:+.2f}"}</text></g>')
    h = 26 + len(pos) * rowh
    head = (f'<text class="ax" x="0" y="12">Ticker</text><text class="ax" x="{left}" y="12">Weight and dollars</text>'
            f'<text class="ax" x="{W - 4}" y="12" text-anchor="end">agy conviction</text>')
    return f'<svg viewBox="0 0 {W} {h}" class="plan" role="img" aria-label="Plan weights">{head}{"".join(rows)}</svg>'


SIG_LABEL = {"momentum_12_1": "12-1 month momentum", "analyst_upside": "Analyst upside", "llm_conviction": "agy conviction",
             "quality": "Quality", "customer_spillover": "Customer spillover"}


def why_html(cur, graph):
    """Full reasoning for each position: agy thesis, catalyst, risk, signal build-up, weight, links to other picks, checks."""
    pos = sorted(cur.get("positions", []), key=lambda p: -p.get("weight", 0))
    if not pos:
        return ""
    sw = (cur.get("model_config_snapshot") or {}).get("signal_weights") or {}
    cand = sorted(cur.get("candidates_considered", []), key=lambda c: -(c.get("composite") or 0))
    rank = {c["ticker"]: i + 1 for i, c in enumerate(cand)}
    views = {v["ticker"]: v for v in (cur.get("sizing") or {}).get("views") or [] if v.get("src") == "composite"}
    post = (cur.get("sizing") or {}).get("posterior_annual") or {}
    maxw = (cur.get("model_config_snapshot") or {}).get("max_weight")
    nodes = graph.get("nodes", {}) if isinstance(graph.get("nodes"), dict) else {}
    held = {p["ticker"] for p in pos}
    out = []
    for p in pos:
        t = p["ticker"]
        sc = p.get("scores") or {}
        rows = "".join(
            f'<tr><td>{E(SIG_LABEL.get(k, k))}</td><td class="r">{sc.get(k, 0):+.2f}</td><td class="r">{w:.2f}</td><td class="r">{w * sc.get(k, 0):+.2f}</td></tr>'
            for k, w in sorted(sw.items(), key=lambda kv: -abs(kv[1] * sc.get(kv[0], 0))) if k in sc)
        if sc.get("insider_bonus"):
            rows += f'<tr><td>Insider buying bonus</td><td></td><td></td><td class="r">{sc["insider_bonus"]:+.2f}</td></tr>'
        rows += f'<tr class="tot"><td>Composite score</td><td></td><td></td><td class="r">{p.get("composite", 0):+.2f}</td></tr>'
        v = views.get(t)
        wtxt = (f'Black-Litterman max-Sharpe sizing. The composite score became a view of {v["q"]*100:.0f}% a year with confidence {v["conf"]:.2f} '
                f'(higher agy conviction means more confidence); after blending with the covariance of all {len(pos)} picks the model expects '
                f'{post.get(t, 0)*100:.0f}% a year, giving a target weight of {p["weight"]*100:.1f}% (cap {maxw*100:.0f}%). '
                f'Whole shares make it {p.get("shares")} shares, ${p.get("dollars", 0):,.0f}, {p.get("actual_weight", 0)*100:.1f}% of capital.') if v else ""
        links = []
        for e_ in graph.get("edges", []):
            a, b = e_.get("from"), e_.get("to")
            if t not in (a, b):
                continue
            o = b if a == t else a
            if o in held:
                links.append((0, f'<li><b>{E(a)} &rarr; {E(b)}</b> <span class="muted">{E(e_.get("type") or "")}, {E(e_.get("strength") or "")}</span>: {E((e_.get("what") or e_.get("role") or "")[:260])}</li>'))
        links = "".join(x for _, x in links[:8]) or '<li class="muted">No researched link to another pick.</li>'
        hy = "".join(f'<li>{E(h.get("text") or "")} <span class="muted">Check: {E(h.get("check") or "")}</span></li>' for h in p.get("hypotheses") or [])
        ed = sc.get("earnings_date")
        name = (nodes.get(t) or {}).get("company") or ""
        out.append(
            f'<details class="why" id="why-{E(t)}"><summary><b>{E(t)}</b> {E(name)} <span class="muted">{p["weight"]*100:.1f}% &middot; '
            f'agy conviction {p.get("conviction")} &middot; rank {rank.get(t, "?")} of {len(cand)} by score</span></summary>'
            f'<div class="whyb"><h4>Why agy backs it</h4><p>{E(p.get("thesis") or "")}</p>'
            f'<p><b>Catalyst:</b> {E(p.get("catalyst") or "n/a")}</p><p><b>Main risk:</b> {E(p.get("risk") or "n/a")}</p>'
            + (f'<p><b>Earnings:</b> {E(ed)} falls inside the month, so expect a bigger move either way.</p>' if ed else "")
            + f'<h4>How the score was built</h4><p class="muted">Each signal is a z-score against the whole universe (0 = average, +3 = top); weight &times; score = contribution.</p>'
            f'<table class="sig"><tr><th>Signal</th><th class="r">z-score</th><th class="r">weight</th><th class="r">contribution</th></tr>{rows}</table>'
            + (f'<h4>Why this weight</h4><p>{E(wtxt)}</p>' if wtxt else "")
            + f'<h4>Supply-chain links to other picks</h4><ul>{links}</ul>'
            + (f'<h4>How the call gets checked at month end</h4><ul>{hy}</ul>' if hy else "")
            + '</div></details>')
    return '<div class="whys"><h3>Why each stock is in the plan</h3>' + "".join(out) + '</div>'


# ---------------------------------------------------------------- backtest
def backtest_svg(bt):
    if not bt:
        return "", ""
    mr, dates = bt["monthly_returns"], bt["monthly_dates"]
    series = [("mom|bl_maxsharpe", "Momentum picks, Black-Litterman sized", "#E2A65A"),
              ("EW_universe", "Every tracked company, equal weight", "#7AA6F0"),
              ("SPY", "S&P 500 (SPY)", "#8EA4BE")]
    curves = {}
    for k, *_ in series:
        v, c = 1.0, [1.0]
        for r in mr[k]:
            v *= 1 + r
            c.append(v)
        curves[k] = c
    n = len(dates) + 1
    W, H, L, R, T, B = 900, 380, 54, 70, 20, 36
    lo = min(min(c) for c in curves.values()); hi = max(max(c) for c in curves.values())
    ly = lambda v: T + (H - T - B) * (1 - (math.log(v) - math.log(lo)) / (math.log(hi) - math.log(lo)))
    lx = lambda i: L + (W - L - R) * i / (n - 1)
    oos = bt["windows"]["out_of_sample"][0]
    oi = next((i for i, d in enumerate(dates) if d >= oos), n - 1)
    parts = [f'<rect class="oos" x="{lx(oi):.1f}" y="{T}" width="{lx(n - 1) - lx(oi):.1f}" height="{H - T - B}"/>',
             f'<text class="ax" x="{lx(oi) + 6:.1f}" y="{T + 14}">Out of sample</text>',
             f'<text class="ax" x="{L + 6}" y="{T + 14}">In sample</text>']
    for v in (1, 2, 4, 8):
        if lo <= v <= hi:
            parts.append(f'<line class="grid" x1="{L}" x2="{W - R}" y1="{ly(v):.1f}" y2="{ly(v):.1f}"/>'
                         f'<text class="ax" x="{L - 8}" y="{ly(v) + 4:.1f}" text-anchor="end">${30 * v:,.0f}k</text>')
    for i, d in enumerate(dates):
        if d[5:7] == "01" and (i == 0 or dates[i - 1][:4] != d[:4]):
            parts.append(f'<text class="ax" x="{lx(i):.1f}" y="{H - 12}" text-anchor="middle">{d[:4]}</text>')
    for k, label, col in series:
        c = curves[k]
        pts = " ".join(f"{lx(i):.1f},{ly(v):.1f}" for i, v in enumerate(c))
        parts.append(f'<polyline class="curve" points="{pts}" stroke="{col}"><title>{E(label)}: $30k became ${30 * c[-1]:,.0f}k</title></polyline>')
        parts.append(f'<circle cx="{lx(n - 1):.1f}" cy="{ly(c[-1]):.1f}" r="4" fill="{col}"/>'
                     f'<text class="lend" x="{lx(n - 1) + 10:.1f}" y="{ly(c[-1]) + 4:.1f}" fill="{col}">${30 * c[-1]:,.0f}k</text>')
    svg = f'<svg viewBox="0 0 {W} {H}" class="bt" role="img" aria-label="Backtest growth of $30,000">{"".join(parts)}</svg>'
    legend = "".join(f'<li><span class="sw" style="background:{c}"></span>{E(l)}</li>' for _, l, c in series)
    return svg, legend


def bt_table(bt):
    rows = []
    for k, label in (("mom|bl_maxsharpe", "Momentum picks"), ("mom+spill|bl_maxsharpe", "Momentum + customer spillover"),
                     ("EW_universe", "Equal-weight universe"), ("SOXX", "SOXX"), ("SPY", "SPY")):
        s = bt["out_of_sample"].get(k)
        if s:
            rows.append(f"<tr><td>{E(label)}</td><td>{s['cagr_pct']:.1f}%</td><td>{s['sharpe']:.2f}</td>"
                        f"<td>{s['max_dd_pct']:.1f}%</td></tr>")
    return "".join(rows)


# ---------------------------------------------------------------- schedule
def schedule_svg(jobs):
    """jobs: list of (label, runner, days[0=Mon], hour, minute, paused)."""
    W, H, L, T = 980, 300, 56, 30
    rowh = (H - T - 20) / 7
    hx = lambda h: L + (W - L - 30) * h / 24
    days = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
    p = []
    for h in range(0, 25, 3):
        p.append(f'<line class="grid" x1="{hx(h):.1f}" x2="{hx(h):.1f}" y1="{T - 6}" y2="{H - 20}"/>'
                 f'<text class="ax" x="{hx(h):.1f}" y="{T - 12}" text-anchor="middle">{h:02d}:00</text>')
    for i, d in enumerate(days):
        y = T + i * rowh
        p.append(f'<text class="ax" x="0" y="{y + rowh / 2 + 4:.1f}">{d}</text>'
                 f'<rect class="band" x="{L}" y="{y + rowh / 2 - 3:.1f}" width="{W - L - 30}" height="6" rx="3">'
                 f'<title>Stocky deep-dive lanes, staggered through every hour</title></rect>')
    col = {"hermes": "#4FC0B6", "claude": "#E2A65A", "agy": "#7AA6F0"}
    for label, runner, ds, hh, mm, paused in jobs:
        for d in ds:
            y = T + d * rowh + rowh / 2
            x = hx(hh + mm / 60)
            cls = "job paused" if paused else "job"
            p.append(f'<g class="{cls}"><title>{E(label)} ({days[d]} {hh:02d}:{mm:02d}{", paused" if paused else ""})</title>'
                     f'<circle cx="{x:.1f}" cy="{y:.1f}" r="9" fill="{col[runner]}"/></g>')
    return f'<svg viewBox="0 0 {W} {H}" class="sched" role="img" aria-label="Weekly schedule">{"".join(p)}</svg>'


def parse_jobs():
    jobs, monthly = [], []
    def dmap(field):
        """cron day-of-week (0/7 = Sun, 1 = Mon) -> row index with Mon = 0."""
        if field == "*":
            return list(range(7))
        days = []
        for part in field.split(","):
            a, _, b = part.partition("-")
            for v in range(int(a), int(b or a) + 1):
                days.append((v - 1) % 7)
        return days
    srcs = [("hermes", KIT / "hermes/cron/jobs.default-profile.json"), ("hermes", KIT / "hermes/cron/jobs.stocky-profile.json")]
    for runner, path in srcs:
        for j in (load(path, {}) or {}).get("jobs", []):
            expr = (j.get("schedule") or {}).get("expr")
            if not expr or "merged into" in j["name"]:
                continue
            mi, hr, dom, mon, dow = expr.split()
            name = j["name"].replace("Stocky ", "")
            if dom != "*":
                monthly.append((name, dom, mon, hr, mi, not j.get("enabled", True)))
                continue
            hours = range(24) if hr == "*" else [int(x) for x in hr.split(",") if x.isdigit()]
            minutes = [int(x) for x in mi.split(",") if x.isdigit()] or [0]
            for h in hours:
                jobs.append((name, runner, dmap(dow), int(h), minutes[0], not j.get("enabled", True)))
    sched = load(KIT / "claude-code/scheduled-tasks/schedules.json", {}) or {}
    for t in sched.get("tasks", []):
        mi, hr, dom, mon, dow = t["cronExpression"].split()
        jobs.append((t["title"].replace("Stock network: ", "Claude: "), "claude", dmap(dow), int(hr), int(mi), False))
    return jobs, monthly


# ---------------------------------------------------------------- tools
TOOLS = [
    ("Data", [
        ("yfinance", "Yahoo Finance client", "Every price, intraday quote, statement, analyst consensus, earnings date and news item, without a paid feed.", "refresh_prices, signals, fundamentals, sec_events, news", "Apache-2.0", "1.8.0", "https://github.com/ranaroussi/yfinance"),
        ("edgartools", "SEC EDGAR parser", "Form 4 insider cluster buys, 10-K customers above 10% of revenue (which confirm supply-chain links), 8-K flags, and the filing passages researchers cite.", "sec_events, filing_excerpts", "MIT", "6.5.0", "https://github.com/dgunning/edgartools"),
    ]),
    ("Analytics", [
        ("pandas and numpy", "Tables and arrays", "Returns, features, z-scores and the equal-weight TECH index.", "every collector and the engine", "BSD-3-Clause", "2.2.3 / 2.5.5", "https://pandas.pydata.org"),
        ("SciPy", "Scientific computing", "Hierarchical clustering of the correlation matrix, so the picks cannot all come from one crowded cluster.", "engine/recommend", "BSD-3-Clause", "1.18.1", "https://scipy.org"),
        ("PyPortfolioOpt", "Portfolio optimisation", "Black-Litterman with Idzorek confidences, Ledoit-Wolf covariance, cluster caps and whole-share allocation.", "engine/sizing", "MIT", "1.6.0", "https://github.com/robertmartin8/PyPortfolioOpt"),
        ("TF-IDF (stocky_dd_lib)", "Term-weighted text similarity, pure Python", "Spots near-duplicate note bullets and filters news headlines already recorded, so Stocky's model never re-writes or re-reads known facts.", "Stocky pre-run scripts: dd_append, dd_pick, dd_validate_pre", "Own code", "", "https://en.wikipedia.org/wiki/Tf%E2%80%93idf"),
        ("NetworkX", "Graph algorithms", "Holds the company graph so neighbours, paths and clusters can be queried; also lays out the network on this page.", "build_graph, engine", "BSD-3-Clause", "3.4.2", "https://networkx.org"),
        ("Cohen and Frazzini (2008)", "Economic Links and Predictable Returns", "Customers' returns predict their suppliers' returns: the basis of the customer-spillover feature. Weak in our backtest, so its weight sits near the floor.", "engine/features", "Academic paper", "", "https://doi.org/10.1111/j.1540-6261.2008.01379.x"),
        ("Classical fundamentals", "DuPont, Piotroski F-score, Altman Z, DCF and reverse DCF", "Quality scores and a check on what each price already assumes.", "collectors/fundamentals", "Textbook methods", "", "https://en.wikipedia.org/wiki/Piotroski_F-score"),
    ]),
    ("Reasoning", [
        ("agy", "Google Antigravity CLI running Gemini with web search", "Researches each company's links, discovers new ones weekly, reviews the top candidates with falsifiable hypotheses, explains each month's results and writes the classical narratives.", "agy_relationships, discover_links, maintain_links, recommend, learn", "Proprietary", "", "https://antigravity.google"),
        ("Claude Code", "Anthropic's coding agent", "Owns and orchestrates the pipeline; Sonnet subagents verify Stocky's notes daily and research new companies weekly.", "development, scheduled tasks", "Proprietary", "", "https://claude.com/product/claude-code"),
    ]),
    ("Operations", [
        ("Hermes Agent", "Nous Research agent runtime with cron", "Runs the script-only jobs, delivers their reports, and hosts Stocky.", "scheduling and delivery", "MIT", "0.23.5", "https://github.com/NousResearch/hermes-agent"),
        ("Obsidian", "Markdown knowledge base", "One browsable note per company: supply-chain deep dive, classical analysis, signals and dated sourced notes.", "ops/build_obsidian.py", "Free for personal use", "", "https://obsidian.md"),
    ]),
]
SKIPPED = [
    ("Riskfolio-Lib", "Heavier than needed for a 12-position book.", "https://github.com/dcajasn/Riskfolio-Lib"),
    ("skfolio", "Cardinality constraints need a MIP solver; Windows install risk.", "https://github.com/skfolio/skfolio"),
    ("vectorbt", "Commons Clause licence and heavy.", "https://github.com/polakowo/vectorbt"),
    ("backtesting.py", "Single-asset and AGPL.", "https://github.com/kernc/backtesting.py"),
    ("bt", "pandas was enough.", "https://github.com/pmorissette/bt"),
    ("FRED / fredapi", "A macro regime filter; a candidate for later.", "https://fred.stlouisfed.org"),
]


def tools_html():
    out = []
    for grp, items in TOOLS:
        rows = "".join(
            f'<li><div class="tn"><a href="{u}" target="_blank" rel="noopener">{E(n)}</a><span>{E(k)}</span></div>'
            f'<p>{E(d)}</p><dl><dt>Used in</dt><dd>{E(w)}</dd><dt>Licence</dt><dd>{E(l)}</dd>'
            + (f'<dt>Version</dt><dd>{E(v)}</dd>' if v else "") + "</dl></li>"
            for n, k, d, w, l, v, u in items)
        out.append(f'<section class="tg"><h3>{E(grp)}</h3><ul class="tools">{rows}</ul></section>')
    skipped = "".join(f'<tr><td><a href="{u}" target="_blank" rel="noopener">{E(n)}</a></td><td>{E(w)}</td></tr>' for n, w, u in SKIPPED)
    out.append(f'<section class="tg"><h3>Considered and left out</h3><table class="skip"><tbody>{skipped}</tbody></table></section>')
    return "".join(out)


# ---------------------------------------------------------------- page
STAGES = [
    ("Collect", "collectors/", "Prices for every tracked company, analyst targets, SEC filings and insider trades, earnings dates and news. Daily at 07:00, intraday checks at 17:30 and 21:30.", "status.json, price_data.json, sec_signals.json"),
    ("Connect", "raw_data/graph.json", "Each company's suppliers, customers, competitors and partners, researched from filings, merged into one graph with lead-lag statistics per link.", "graph.json, edge_stats.json"),
    ("Pick", "engine/recommend.py", "Scores momentum, analyst upside, quality and customer spillover; agy reviews the top 15; the twelve highest scorers with agy conviction of at least 0.2 are chosen, with no correlation penalty or cluster cap (since 2026-12-06), and sized with Black-Litterman.", "current.json, YYYY-MM.md"),
    ("Track", "engine/track.py", "Marks the plan to market every trading day against SPY, QQQ, SOXX and the equal-weight TECH index.", "YYYY-MM.tracking.json"),
    ("Learn", "engine/learn.py", "At month end measures which signals predicted returns, asks agy why picks won or lost, and nudges the weights by at most 0.05.", "model_config.json, monthly_learner/"),
    ("Remember", "engine/archive.py", "Keeps the ledger and equity curve, and feeds the learner's views into next month's pick.", "ledger.json"),
]


def loop_svg():
    W, H = 1000, 330
    cx = [110 + i * 156 for i in range(6)]
    p = ['<path id="loopPath" class="loop" d="M 110 120 H 890 A 90 90 0 0 1 890 300 H 110 A 90 90 0 0 1 110 120 Z"/>']
    p.append('<circle r="6" class="pulse"><animateMotion dur="14s" repeatCount="indefinite" rotate="auto">'
             '<mpath href="#loopPath"/></animateMotion></circle>')
    for i, (name, path, *_rest) in enumerate(STAGES):
        x = cx[i]
        p.append(f'<g class="stage" data-i="{i}" tabindex="0"><title>{E(name)}: {E(path)}</title>'
                 f'<circle cx="{x}" cy="120" r="34"/><text class="sn" x="{x}" y="126" text-anchor="middle">{i + 1}</text>'
                 f'<text class="sl" x="{x}" y="186" text-anchor="middle">{E(name)}</text>'
                 f'<text class="sp" x="{x}" y="206" text-anchor="middle">{E(path)}</text></g>')
    p.append('<text class="sp" x="500" y="292" text-anchor="middle">model_config.json carries what was learned into next month</text>')
    for src, x, to in (("yfinance", 60, 110), ("SEC EDGAR", 175, 110), ("agy research", 300, 266), ("agy review", 440, 422)):
        p.append(f'<text class="src" x="{x}" y="30" text-anchor="middle">{src}</text>'
                 f'<line class="feed" x1="{x}" y1="40" x2="{to}" y2="84"/>')
    return f'<svg viewBox="0 0 {W} {H}" class="loopsvg" role="img" aria-label="The monthly loop">{"".join(p)}</svg>'


CSS = r"""
:root{--wafer:#0D1B2A;--die:#132639;--die2:#183049;--trace:#25405F;--ink:#E7EEF6;--fog:#93A8C1;--copper:#E2A65A;--teal:#4FC0B6;--rose:#E5737F;
 --f:"Bahnschrift","DIN Alternate","Barlow","Segoe UI Variable Text","Segoe UI",system-ui,sans-serif}
*{box-sizing:border-box}html{scroll-behavior:smooth}
body{margin:0;background:var(--wafer);color:var(--ink);font:16px/1.55 var(--f);font-variant-numeric:tabular-nums}
a{color:var(--copper);text-underline-offset:3px}a:focus-visible,label:focus-visible,[tabindex]:focus-visible{outline:2px solid var(--copper);outline-offset:3px}
.hero{position:relative;min-height:92vh;display:grid;grid-template-rows:1fr auto;overflow:hidden;
 background:radial-gradient(120% 80% at 70% 30%,#16304A 0%,var(--wafer) 65%)}
.hero svg#net{position:absolute;inset:0;width:100%;height:100%}
#net .e{stroke:#6D8CB2;stroke-opacity:.10;stroke-width:1}
#net .e.s4{stroke-opacity:.18}#net .e.near{stroke:var(--copper);stroke-opacity:.22}
#net .e.hot{stroke:var(--copper);stroke-opacity:.75;stroke-width:1.6;stroke-dasharray:4 7;animation:flow 2.4s linear infinite}
#net .n{stroke:var(--wafer);stroke-width:1.2;cursor:pointer;transition:opacity .2s}
#net .halo{fill:none;stroke:var(--copper);stroke-width:2;opacity:.9}
#net .hl{fill:var(--copper);font:600 15px var(--f)}#net .bl{fill:var(--fog);font:12px var(--f);opacity:.8}
#net.focus .e{stroke-opacity:.03}#net.focus .n,#net.focus .halo,#net.focus text{opacity:.18}
#net.focus .on{opacity:1!important;stroke-opacity:.9!important}#net.focus line.on{stroke:var(--ink)}
@keyframes flow{to{stroke-dashoffset:-22}}
.title{position:relative;z-index:2;align-self:end;padding:0 5vw 5vh;max-width:760px;pointer-events:none}
.title h1{font:700 clamp(56px,9vw,132px)/.86 var(--f);font-stretch:75%;font-variation-settings:"wdth" 75;letter-spacing:-.01em;margin:0 0 18px;
 text-shadow:0 2px 30px var(--wafer)}
.title p{font-size:clamp(17px,1.6vw,21px);max-width:34em;margin:0;color:#C9D6E6;text-shadow:0 1px 12px var(--wafer)}
.title .facts{margin-top:14px;font-size:14px;color:var(--fog)}
.card{position:absolute;z-index:3;left:5vw;top:7vh;width:300px;background:rgba(19,38,57,.92);border:1px solid var(--trace);
 border-radius:10px;padding:14px 16px;backdrop-filter:blur(6px);font-size:14px}
.card b{font-size:18px;display:block}.card .muted{color:var(--fog)}
.legend{list-style:none;margin:10px 0 0;padding:0;display:grid;gap:4px}.legend li{display:flex;align-items:center;gap:8px;color:#C9D6E6}
.dot{width:10px;height:10px;border-radius:50%;display:inline-block;flex:none}.ring{width:12px;height:12px;border:2px solid var(--copper);border-radius:50%;display:inline-block}
nav.tabs{position:sticky;top:0;z-index:5;background:rgba(13,27,42,.94);backdrop-filter:blur(8px);border-bottom:1px solid var(--trace);
 display:flex;gap:4px;padding:0 5vw;overflow-x:auto}
nav.tabs label{padding:16px 14px 14px;cursor:pointer;color:var(--fog);white-space:nowrap;border-bottom:2px solid transparent;font-size:15px}
nav.tabs label:hover{color:var(--ink)}
input.tab{position:absolute;opacity:0;pointer-events:none}
.panel{display:none;padding:56px 5vw 90px;max-width:1240px}
#t1:checked~nav label[for=t1],#t2:checked~nav label[for=t2],#t3:checked~nav label[for=t3],#t4:checked~nav label[for=t4],#t5:checked~nav label[for=t5],#t6:checked~nav label[for=t6]{color:var(--ink);border-color:var(--copper)}
#t1:checked~main #p1,#t2:checked~main #p2,#t3:checked~main #p3,#t4:checked~main #p4,#t5:checked~main #p5,#t6:checked~main #p6{display:block}
h2{font:700 40px/1.05 var(--f);font-stretch:80%;font-variation-settings:"wdth" 80;margin:0 0 10px}
h3{font:600 20px/1.2 var(--f);margin:0 0 12px}
.lede{color:#C9D6E6;max-width:44em;margin:0 0 36px;font-size:18px}
.loopsvg{width:100%;max-width:1000px;display:block}
.loop{fill:none;stroke:var(--trace);stroke-width:2}.pulse{fill:var(--copper)}
.stage circle{fill:var(--die2);stroke:var(--trace);stroke-width:2;transition:fill .2s,stroke .2s}
.stage{cursor:pointer}.stage:hover circle,.stage.sel circle{fill:#21405F;stroke:var(--copper)}
.sn{fill:var(--ink);font:700 22px var(--f)}.sl{fill:var(--ink);font:600 17px var(--f)}.sp{fill:var(--fog);font:12.5px var(--f)}
.src{fill:var(--fog);font:13px var(--f)}.feed{stroke:var(--trace);stroke-dasharray:3 4}
.stages{list-style:none;padding:0;margin:28px 0 0;display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:28px 36px}
.stages li{border-top:2px solid var(--trace);padding-top:12px;transition:border-color .2s}.stages li.sel{border-color:var(--copper)}
.stages h4{margin:0 0 4px;font:600 18px var(--f)}.stages p{margin:0 0 6px;color:#C9D6E6;font-size:15px}.stages code{color:var(--fog);font:13px var(--f)}
.actors{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:0;margin-top:56px;border:1px solid var(--trace);border-radius:12px;overflow:hidden}
.actors div{padding:18px 20px;border-right:1px solid var(--trace)}.actors div:last-child{border:none}
.actors h4{margin:0 0 6px;font:600 17px var(--f)}.actors p{margin:0;color:#C9D6E6;font-size:14.5px}
.two{display:grid;grid-template-columns:minmax(0,1.35fr) minmax(0,1fr);gap:48px;align-items:start}
.plan,.bt,.sched{width:100%;display:block}
.plan .tk{fill:var(--ink);font:600 15px var(--f)}.plan .bar{fill:var(--copper)}.plan .v{fill:#C9D6E6;font:13.5px var(--f)}
.plan .cv{fill:var(--fog);font:13.5px var(--f)}.ax{fill:var(--fog);font:12.5px var(--f)}.plan .pr:hover .bar{fill:#F2C38A}
.stat{display:grid;grid-template-columns:auto 1fr;gap:6px 18px;margin:0 0 22px}.stat dt{color:var(--fog)}.stat dd{margin:0}
.whys{margin-top:36px}.whys h3{font-size:22px;margin-bottom:10px}.why{border-top:1px solid var(--trace);padding:12px 0}.why summary{cursor:pointer;font-size:16px}.whyb{max-width:62em;padding:6px 0 4px 2px;color:#C9D6E6}.whyb h4{margin:16px 0 4px;color:var(--ink);font-size:15px}.whyb p{margin:4px 0}.whyb ul{margin:4px 0;padding-left:20px}.whyb li{margin:3px 0}.sig{border-collapse:collapse;margin-top:6px;font-size:14px}.sig td,.sig th{padding:3px 12px 3px 0;text-align:left}.whys .muted{color:var(--fog)}.sig .r{text-align:right}.sig .tot td{border-top:1px solid var(--trace);font-weight:600}
.quote{border-left:2px solid var(--copper);padding:2px 0 2px 16px;color:#C9D6E6;font-size:15px;max-width:40em}
.bt .grid,.sched .grid{stroke:var(--trace);stroke-width:1}.bt .oos{fill:#183049}.curve{fill:none;stroke-width:2.4;stroke-linejoin:round}
.lend{font:600 13px var(--f)}
.keys{list-style:none;padding:0;margin:14px 0;display:flex;flex-wrap:wrap;gap:8px 22px;font-size:14px;color:#C9D6E6}.keys li{display:flex;gap:8px;align-items:center}
.sw{width:18px;height:3px;border-radius:2px;display:inline-block}
table{border-collapse:collapse;width:100%;font-size:15px}td,th{padding:9px 10px;border-bottom:1px solid var(--trace);text-align:left}
th{color:var(--fog);font-weight:400}.num td:not(:first-child),.num th:not(:first-child){text-align:right}
.caveats{color:var(--fog);font-size:14.5px;max-width:46em;padding-left:18px}
.sched .band{fill:#4FC0B6;opacity:.16}.job circle{stroke:var(--wafer);stroke-width:2}.job.paused circle{fill-opacity:.25;stroke:var(--fog);stroke-dasharray:2 2}
.monthly{list-style:none;padding:0;margin:26px 0 0;display:grid;grid-template-columns:repeat(auto-fill,minmax(260px,1fr));gap:12px 30px}
.monthly li{border-top:1px solid var(--trace);padding-top:10px}.monthly b{display:block}.monthly span{color:var(--fog);font-size:14px}
.tg{margin:0 0 44px}.tools{list-style:none;padding:0;margin:0;display:grid;grid-template-columns:repeat(auto-fill,minmax(330px,1fr));gap:26px 36px}
.tools li{border-top:1px solid var(--trace);padding-top:12px}.tn{display:flex;flex-direction:column}.tn a{font:600 18px var(--f);text-decoration:none}
.tn span{color:var(--fog);font-size:14px}.tools p{margin:8px 0;color:#C9D6E6;font-size:15px}
.tools dl{display:grid;grid-template-columns:auto 1fr;gap:2px 12px;margin:0;font-size:13.5px}.tools dt{color:var(--fog)}.tools dd{margin:0}
.rules{list-style:none;padding:0;margin:0;max-width:52em;counter-reset:r}.rules li{padding:16px 0;border-top:1px solid var(--trace)}
.rules b{display:block;font-size:17px;margin-bottom:2px}.rules span{color:#C9D6E6}
footer{padding:28px 5vw 50px;color:var(--fog);font-size:13.5px;border-top:1px solid var(--trace)}
.empty{color:var(--fog)}
@media (max-width:900px){.stages{grid-template-columns:1fr 1fr}.actors{grid-template-columns:1fr 1fr}.actors div:nth-child(2){border-right:none}
 .actors div:nth-child(-n+2){border-bottom:1px solid var(--trace)}.two{grid-template-columns:1fr}.card{display:none}}
@media (max-width:600px){.hero{min-height:auto;grid-template-rows:auto auto}.hero svg#net{position:relative;height:auto;aspect-ratio:990/840}
 .title{padding:8px 6vw 28px}.stages,.actors{grid-template-columns:1fr}.actors div{border-right:none;border-bottom:1px solid var(--trace)}h2{font-size:32px}}
@media (prefers-reduced-motion:reduce){#net .e.hot{animation:none}.pulse{display:none}}
"""

JS = r"""
(()=>{const net=document.getElementById('net');if(!net)return;
const fit=()=>net.setAttribute('viewBox',innerWidth<=600?'600 30 990 840':'0 0 1600 900');fit();addEventListener('resize',fit);
const card=document.getElementById('card'),base=card?card.innerHTML:'';
const lines=[...net.querySelectorAll('line')],nodes=[...net.querySelectorAll('circle.n')];
function focus(t){net.classList.add('focus');const nb=new Set([t]);
 lines.forEach(l=>{const on=l.dataset.a===t||l.dataset.b===t;l.classList.toggle('on',on);if(on){nb.add(l.dataset.a);nb.add(l.dataset.b)}});
 nodes.forEach(n=>n.classList.toggle('on',nb.has(n.dataset.t)));
 const n=nodes.find(n=>n.dataset.t===t);if(card&&n){const w=n.dataset.w?`<div style="color:var(--copper);margin-top:6px">In this month's plan at ${(n.dataset.w*100).toFixed(1)}%</div>`:'<div class="muted" style="margin-top:6px">Not held this month</div>';
 card.innerHTML=`<b>${t}</b><div>${n.dataset.name}</div><div class="muted">${n.dataset.ind||''}</div><div class="muted">${n.dataset.deg} linked companies</div>${w}`}}
function clear(){net.classList.remove('focus');lines.forEach(l=>l.classList.remove('on'));nodes.forEach(n=>n.classList.remove('on'));if(card)card.innerHTML=base}
nodes.forEach(n=>{n.addEventListener('mouseenter',()=>focus(n.dataset.t));n.addEventListener('click',()=>focus(n.dataset.t))});
net.addEventListener('mouseleave',clear);
document.querySelectorAll('.plan .pr').forEach(g=>{g.style.cursor='pointer';g.addEventListener('click',()=>{const d=document.getElementById('why-'+g.dataset.t);if(d){d.open=true;d.scrollIntoView({behavior:'smooth',block:'start'})}focus(g.dataset.t)})});
const st=[...document.querySelectorAll('.stage')],li=[...document.querySelectorAll('.stages li')];
const sel=i=>{st.forEach((s,j)=>s.classList.toggle('sel',i==j));li.forEach((s,j)=>s.classList.toggle('sel',i==j))};
st.forEach(s=>{s.addEventListener('click',()=>sel(+s.dataset.i));s.addEventListener('keydown',e=>{if(e.key==='Enter'||e.key===' ')sel(+s.dataset.i)})});
})();
"""


V6_CSS = r"""
.v6{padding:64px 5vw 40px;max-width:1240px;border-bottom:1px solid var(--trace)}
.v6 .kick{color:var(--copper);font:600 14px var(--f);letter-spacing:.08em;text-transform:uppercase;margin:0 0 8px}
.route{list-style:none;padding:0;margin:30px 0 8px;display:grid;grid-template-columns:repeat(8,minmax(0,1fr));gap:0;counter-reset:st}
.route li{position:relative;padding:34px 10px 0 0;font-size:14px;color:#C9D6E6}
.route li::before{counter-increment:st;content:counter(st);position:absolute;top:0;left:0;width:24px;height:24px;border-radius:50%;
 background:var(--die2);border:2px solid var(--copper);color:var(--ink);font:700 12px/20px var(--f);text-align:center}
.route li::after{content:"";position:absolute;top:12px;left:28px;right:4px;height:2px;background:var(--trace)}
.route li:last-child::after{display:none}.route b{display:block;color:var(--ink);font-size:15.5px;margin-bottom:3px}
.v6cols{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:36px;margin-top:36px}
.v6cols h3{font-size:18px}.v6cols ul{margin:0;padding-left:18px;color:#C9D6E6;font-size:15px}.v6cols li{margin:5px 0}
.v6 .stat{margin-top:26px;font-size:14px;color:var(--fog)}
@media (max-width:900px){.route{grid-template-columns:1fr 1fr;gap:20px}.route li::after{display:none}.v6cols{grid-template-columns:1fr}}
"""


def v6_html(live):
    """Stocky v6 section (generated, so a rebuild keeps it): route, engine changes, schedule, baselines and kill rules."""
    cfg = load(live / "engine" / "model_config.json", {}) or {}
    w = cfg.get("signal_weights") or {}
    fc = load(live / "engine" / "forecasters.json", {}) or {}
    tn = load(live / "raw_data" / "forecasts" / "tournament.json", {}) or {}
    led = live / "raw_data" / "forecasts" / "ledger.jsonl"
    n_rows = sum(1 for _ in led.open(encoding="utf-8")) if led.exists() else 0
    slots = ", ".join(f'{s["id"]} ({s["model"]}, cap {s.get("daily_cap")}/day)' for s in fc.get("slots", []) if s.get("enabled"))
    tw = ", ".join(f"{v.split('@')[0]} {x:.0%}" for v, x in sorted((tn.get("weights") or {}).items(), key=lambda kv: -kv[1])) or "equal (all on probation)"
    pct = lambda k: f"{w.get(k, 0):.2f}"
    route = [("Graph and events", "Daily: price alerts, 8-K items 5.02/1.01/1.02 and earnings on the supply-chain graph."),
             ("Ripple engine", "Opus predicts how each event travels 1-2 hops; only the not-yet-priced residual is kept."),
             ("Neglect map", "Under-covered names (few analysts, no options, no SEC data, complex segments; ADV over $5M)."),
             ("Model tournament", "Opus, Sonnet and Gemini are config slots, weighted by trailing Brier skill against the market."),
             ("Forecast ledger", "About 55 names x 4-6 resolvable 1-month questions, each next to a market-implied q, append-only."),
             ("Gap signal", "Sum of (pooled p - q) x payoff x agreement, residualized against momentum and analyst signals."),
             ("Monthly book", "12 positions once a month; only names with a live forecast are funded; holdings stay while in the top 20."),
             ("Resolve and score", "Prices, earnings and analyst targets resolve every question; scores move the tournament weights.")]
    rl = "".join(f"<li><b>{E(a)}</b>{E(b)}</li>" for a, b in route)
    return f"""<section class="v6" id="v6"><p class="kick">Architecture v6, live since 2026-12-09</p>
<h2>Stocky v6: the model forecasts, the market keeps score</h2>
<p class="lede">Instead of one AI score per stock, the models answer small questions that settle within the month (will it beat SPY, will it move
more than the options imply, will it beat its earnings estimate) and each answer is compared with what the market already prices in. Only the
difference counts, and every answer is scored when the month ends, so a better model earns more say automatically.</p>
<ol class="route">{rl}</ol>
<div class="v6cols">
<div><h3>Engine changes</h3><ul>
<li>llm_conviction 0.30 to {pct("llm_conviction")}; forecast_gap {pct("forecast_gap")}; ripple_residual {pct("ripple_residual")}; momentum {pct("momentum_12_1")}, target_revision {pct("target_revision")}, quality {pct("quality")}</li>
<li>Wider candidate set: top 30 composite + top 15 ripple + top 10 neglect + current holdings</li>
<li>No forecast means no funding; no forecasts for a month means a pure-quant fallback (no AI call)</li>
<li>The separate Gemini review call is removed: thesis, catalyst and risk come from the forecast answers</li>
<li>The v5 engine is retired; its pure-code shadow (engine_no_ai) stays as a benchmark</li>
<li>Forecasters: {E(slots)}</li></ul></div>
<div><h3>New schedule</h3><ul>
<li>Daily 07:00 (Tue-Sat): ripple detect + predict, residual and scoring, forecast resolution, options snapshot (80 names)</li>
<li>Weekdays 18:00: forecast job, silent except on the last weekday of the month, when it writes next month's ledger</li>
<li>First trading day after the 15th: blind re-ask of holdings; a flip is flagged in the daily report</li>
<li>1st of the month: resolve, score, tournament update, then the plan (catch-up forecasts if they were missed)</li></ul></div>
<div><h3>Baselines and kill rules</h3><ul>
<li>Paper books (code only, no model calls): momentum_top12, engine_no_ai, ew_universe, gap_only, v6_blind_exit, plus stops, sleeves and 130/30; 15 bps per side on traded weight</li>
<li>3 months: pooled Brier not better than q by 0.005 (t over 1) cuts forecast_gap to 0.05</li>
<li>6 months: gap IC at or below 0, or gap_only trailing momentum_top12 by over 3 points, retires it</li>
<li>Ripple: hop-2 sign accuracy at or below 55% after 100 resolved sets its weight to 0</li></ul></div>
</div>
<p class="stat">Ledger rows so far: {n_rows:,}. Tournament weights: {E(tw)}. Files: raw_data/forecasts/, raw_data/ripple/, raw_data/neglect.json; code engine/forecast_ledger.py, market_implied.py, tournament.py, ripple.py, neglect.py, llm_client.py.</p>
</section>"""


def mode_html():
    """Capacity router section (Claude, 2026-12-10): pools, governor, router, overrides. Generated from the live
    stocky_pools status, the governor decision and stocky_mode.py."""
    import runpy, os
    try:
        m = runpy.run_path(r"D:\Hermes\profiles\stocky\scripts\stocky_mode.py", run_name="stocky_mode_lib")
        flag = m["_read_flag"]()
        st = json.load(open(r"D:\Hermes\profiles\stocky\cache\pools\status.json", encoding="utf-8"))
        gov = json.load(open(r"D:\Hermes\profiles\stocky\cache\pools\governor.json", encoding="utf-8"))
        R = runpy.run_path(r"D:\Hermes\profiles\stocky\scripts\stocky_router.py", run_name="stocky_router_lib")
    except Exception:
        return ""
    how = {"claude": ("DP's Claude Code plan: claude -p, and Hermes' anthropic provider (Haiku lanes). 15% of the week is kept for DP.",
                      "hermes usage --provider anthropic (Anthropic's OAuth usage endpoint)"),
           "agy_gemini": ("Antigravity, Gemini bucket: Gemini 4 Hydrogen / Neon with web search.", "agy usage"),
           "agy_claude": ("Antigravity, Claude + GPT bucket: Claude Sonnet / Opus 5.5 inside agy, with web search. About 1% of its week per research call.", "agy usage"),
           "nous": ("Nous Portal, Hermes Plus: included usage only, never paid credits. Free or 50%-off models only (Hy4 80% off first, solar as failover).",
                    "Portal /api/oauth/account usage gauges; /v1/models for live discounts"),
           "gemma": ("Local Gemma 4 12B on llama.cpp: one slot, free, slow, no web search.", "llama.cpp /health and /slots, nvidia-smi")}
    color = {"plenty": "#4FC0B6", "ok": "#9BD37A", "conserve": "#E8B04A", "busy": "#E8B04A", "out": "#E26D5C", "down": "#E26D5C"}
    rows = []
    for k, pl in st.get("pools", {}).items():
        what, src = how.get(k, (pl.get("label", k), pl.get("source", "")))
        ws = "<br>".join(f"{E(w['name'])}: {w['used']:.0%} used, pace {w['target']:.0%}" + (f", resets {E(str(w['resets_at'])[5:16].replace('T', ' '))}" if w.get('resets_at') else "")
                         for w in pl.get("windows", [])) or E(pl.get("why", ""))
        s = pl.get("state", "?")
        rows.append(f"<tr><td><b>{E(k)}</b></td><td>{E(what)}</td><td><code>{E(src)}</code></td>"
                    f"<td><b style='color:{color.get(s, '#C9D6E6')}'>{E(s.upper())}</b></td><td>{ws}</td></tr>")
    deals = ", ".join(f"{E(d['id'])} ({'free' if d['free'] else '-' + format(d['discount'], '.0%')})"
                      for d in st.get("pools", {}).get("nous", {}).get("deals", [])[:6])
    cls = "".join(f"<li><b>{E(c)}</b>{' &gt; '.join(E(b) for b, _ in v)}</li>" for c, v in R["CLASSES"].items())
    caps = gov.get("lane_caps", {})
    queue = [("PIT replay", "Opus re-forecasts past months with no tools and a point-in-time dossier. Only months after the model's training cutoff. Runs when Claude has room."),
             ("Distillation", "A gradient-boosted model learns to reproduce Opus's forecasts from cheap features. It passed on 2026-12-22 (998 replayed questions: Brier 0.195 vs the market q 0.200) and now stands in for any month with no AI forecasts, which used to fall back to plain quant. Off switch: \"distilled_fallback\": false in engine/model_config.json."),
             ("Red team", "Opus with web search argues each pick lags SPY this month; scored at month end, never changes the plan."),
             ("Filings, deep", "10-K sentence diffs and earnings-call transcripts summarised by Sonnet."),
             ("New question types", "Sonnet proposes new forecast question types; code tests them on past months."),
             ("Link refresh", "Wide supply-chain link discovery (agy)."),
             ("Expansion wave", "A 40-name graph-driven wave toward 1,000 companies, not on Wednesdays (agy).")]
    ql = "".join(f"<li><b>{i}. {E(a)}</b>{E(b)}</li>" for i, (a, b) in enumerate(queue, 1))
    return f"""<style>.bq{{list-style:none;padding:0;margin:8px 0}}.bq li{{padding:8px 0;border-bottom:1px solid var(--trace);color:#C9D6E6;font-size:14px}}.bq b{{display:block;color:var(--ink);margin-bottom:2px}}.pt td{{vertical-align:top;font-size:13px}}</style>
<section class="v6" id="mode"><p class="kick">Capacity router, added 2026-12-10. Mode now: {E(flag['mode'].upper())}. Governor {E(str(gov.get('decided_at', ''))[11:16])}: {E(gov.get('summary', ''))}</p>
<h2>Four quotas, one governor: Stocky never sleeps</h2>
<p class="lede">Stocky can spend four separate quotas: DP's Claude Code plan, the two Antigravity buckets (Gemini, and Claude/GPT),
the Nous Portal Plus plan, and the local Gemma model. Every 5 minutes a governor reads each one's live usage and paces it:
a window should be used in step with the time elapsed, so nothing is left over at reset and nothing runs dry early.
From that it sets how many deep-dives run at once on each pool (up to 12), which model the supervisor uses, and how often
names are re-researched, so spare capacity always has work. Single model calls go through a router that tries the best
model whose pool has room and fails over by itself when one hits a limit. DP does not switch anything; <code>auto</code> is the default.</p>
<table class="num pt"><thead><tr><th>Pool</th><th>What it is</th><th>How it is read</th><th>Now</th><th>Windows</th></tr></thead><tbody>{''.join(rows)}</tbody></table>
<p class="stat">Nous deals right now: {deals or 'none'}. Lanes at once now: Claude {caps.get('claude', '?')}, Nous {caps.get('nous', '?')} (total {gov.get('total', '?')}); re-dive every {gov.get('settings', {}).get('dd_min_age_days', '?')} days.</p>
<div class="two"><div><h3>How a run finds its model</h3><ol class="bq">
<li><b>1. Lanes are split by pool</b>Lanes 2-40 run on Claude Haiku, the other 60 on the best Nous deal (Hy4). The model gate admits a lane only while its pool is under the governor's cap.</li>
<li><b>2. Caps follow the pace</b>Claude: plenty 4, ok 2, over its weekly pace 0. Nous: plenty 12, ok 8, over pace 2. A limit error marks the pool out at once.</li>
<li><b>3. Work never runs out</b>When the 7-day rule leaves too few names for the open slots, the re-dive interval drops to 5, 3, 2, then 1 day.</li>
<li><b>4. Research leads use the router</b>Every dive gets Gemini leads (agy) and a second set from the router, in this order by room:</li></ol>
<ul class="bq">{cls}</ul>
<p class="lede">The engine's Claude forecasters move into agy (same Claude model) while DP's Claude plan is over its weekly pace; point-in-time replays never move (agy always has tools).</p></div>
<div><h3>Three words, as overrides</h3><ol class="bq">
<li><b>auto</b>The default. The governor decides everything above.</li>
<li><b>boost</b>12 at once now; Claude lanes up to 6 unless Claude is over pace (1) or out (0). Ends on auto/normal, at its --until time, or if Stocky's own runs keep failing.</li>
<li><b>normal</b>The old frugal setup: one run at a time, 7-day rule.</li></ol>
<p class="lede">Typed to Stocky (<code>/auto</code> <code>/boost</code> <code>/normal</code> <code>/mode</code> <code>/pools</code>) or in the Claude project chat.
Background tasks run when their pool has room, one per hour:</p><ol class="bq">{ql}</ol></div></div>
<p class="stat">Files: D:/Hermes/profiles/stocky/scripts/stocky_pools.py, stocky_router.py, stocky_mode.py, stocky_model_gate.py; D:/Hermes/scripts/stocky_governor.py (main-profile job, every 5 min, runs the watchdog every 30 min). State: D:/Hermes/profiles/stocky/cache/pools/.</p>
</section>
"""


def build(live):
    graph = load(live / "raw_data/graph.json")
    cur = load(live / "monthly_recommendations/current.json", {}) or {}
    trk = load(live / f"monthly_recommendations/{cur.get('month')}.tracking.json", {}) or {}
    bt = load(live / "engine/output/backtest_long.json")
    uni = load(live / "raw_data/universe.json", {}) or {}
    holdings = {p["ticker"]: p for p in cur.get("positions", [])}
    net, n_nodes, n_pairs, n_edges = network_svg(graph, holdings)
    gl = "".join(f'<li><span class="dot" style="background:{c}"></span>{E(l)}</li>' for _, l, c, _i in GROUPS)
    gl += '<li><span class="ring"></span>Held this month</li>'
    card = (f'<b>Hover a company</b><div class="muted">Dot size follows market cap. Lines are researched links: suppliers, '
            f'customers, competitors, partners.</div><ul class="legend">{gl}</ul>')
    n_uni = len(uni.get("tickers", []))

    stages = "".join(f'<li data-i="{i}"><h4>{i + 1}. {E(n)}</h4><p>{E(d)}</p><code>{E(o)}</code></li>'
                     for i, (n, _p, d, o) in enumerate(STAGES))
    val, pnl = trk.get("value"), trk.get("pnl_pct")
    rat = (cur.get("rationale") or "").split(". ")
    rat = ". ".join(rat[:2]).strip().rstrip(".") + "." if rat and rat[0] else ""
    plan_side = (f'<dl class="stat"><dt>Month</dt><dd>{E(str(cur.get("month", "n/a")))}</dd>'
                 f'<dt>Prices as of</dt><dd>{E(str(cur.get("asof", "n/a")))}</dd>'
                 f'<dt>Capital</dt><dd>${cur.get("capital", 0):,.0f} simulated, ${cur.get("cash", 0):,.2f} left as cash</dd>'
                 + (f'<dt>Value</dt><dd>${val:,.0f} ({pnl:+.2f}%) as of {E(str(trk.get("as_of")))}</dd>' if val is not None else "")
                 + '</dl>' + (f'<p class="quote">{E(rat)}</p><p class="ax" style="margin-top:8px">From the agy review in current.json</p>' if rat else ""))
    bsvg, blegend = backtest_svg(bt)
    caveats = ("<ul class='caveats'><li>Price signals only: analyst, quality and agy signals have no history, so they are not tested.</li>"
               "<li>Survivorship bias: the universe is today's winners, which flatters every long-only line, the equal-weight one most.</li>"
               "<li>The backtest holds 7 names; the live plan holds 12. Costs: 10 bps per unit of turnover.</li></ul>")
    jobs, monthly = parse_jobs()
    days = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
    def dlabel(ds):
        ds = sorted(set(ds))
        if len(ds) == 7:
            return "every day"
        if len(ds) > 2 and ds == list(range(ds[0], ds[-1] + 1)):
            return f"{days[ds[0]]} to {days[ds[-1]]}"
        return ", ".join(days[d] for d in ds)
    seen = {}
    for n, r, ds, hh, mm, pz in jobs:
        seen.setdefault((n, r, tuple(ds), pz), []).append(f"{hh:02d}:{mm:02d}")
    wlist = "".join(f'<li><b><span class="dot" style="background:{"#E2A65A" if r == "claude" else "#4FC0B6"};margin-right:8px"></span>{E(n)}</b>'
                    f'<span>{dlabel(ds)} at {" and ".join(ts)}{", paused" if pz else ""}</span></li>'
                    for (n, r, ds, pz), ts in sorted(seen.items(), key=lambda kv: kv[1][0]))
    mlist = "".join(f'<li><b>{E(n)}</b><span>{"day " + d if m == "*" else f"{d}/{m} (one-off)"} at {int(h):02d}:{int(mi):02d}'
                    f'{", paused" if p else ""}</span></li>' for n, d, m, h, mi, p in monthly)
    rules = [
        ("One allocator", "Only engine/recommend.py writes a plan. Stocky never writes plans, ratings or the universe."),
        ("Append-only notes", "Generated blocks are rebuilt each run. Stocky adds dated sections with a source on every line; Claude checks them the next morning and archives the originals."),
        ("Numbers come from files", "Every quoted number cites status.json, fundamentals, classical or the plan, with its as-of date."),
        ("Quota guard", "agy research stops below 30% of the weekly Gemini quota so the monthly review always has room."),
        ("A daily auditor", "ops/validate_data.py writes ops/logs/validation_report.md; problems are reported, not patched by hand."),
        ("Weekly vault backup", "A zip with per-file hashes; a run that deletes or halves notes is flagged."),
        ("Code before the model", "Stocky's crons run a plain-code pre-step first (stocky_lane_pre, stocky_dd_validate_pre, stocky_supervisor_pre). It picks the work, rejects bullets without a tag, source or URL, drops repeats by TF-IDF, and skips the model entirely when nothing is due."),
        ("Boost drops itself", "Boost mode (more parallel runs, samples and research) switches back to normal on the first usage-limit signal; only David or Claude Code turns it on."),
        ("Stop means stop", "A stop request from David or Claude applies to every session until David lifts it."),
    ]
    rules_html = "".join(f"<li><b>{E(a)}</b><span>{E(b)}</span></li>" for a, b in rules)
    now = datetime.now().strftime("%Y-%m-%d %H:%M")
    tabs = ["How it works", "This month's plan", "Backtest", "Schedule", "Tools and repos", "Rules"]

    page = f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Stock bot: system architecture</title><meta name="color-scheme" content="dark"><style>{CSS}{V6_CSS}</style></head>
<body>
<header class="hero" id="top">
{net}
<div class="card" id="card" aria-live="polite">{card}</div>
<div class="title"><h1>Stock bot</h1>
<p>{n_uni} tech companies tied together by {n_edges:,} researched supply-chain links. On the first of each month the twelve most likely to rise get a simulated $30,000, and the result teaches next month's pick.</p>
<p class="facts">Ringed: this month's holdings. Hover any company to trace its links.</p></div>
</header>
{v6_html(live)}
{mode_html()}
{"".join(f'<input type="radio" name="tab" class="tab" id="t{i + 1}"{" checked" if i == 0 else ""}>' for i in range(6))}
<nav class="tabs" aria-label="Sections">{"".join(f'<label for="t{i + 1}" tabindex="0">{E(t)}</label>' for i, t in enumerate(tabs))}</nav>
<main>
<section class="panel" id="p1"><h2>A loop that runs every month</h2>
<p class="lede">Data comes in every day, a plan goes out on the 1st, and what the month teaches goes back into the model. Click a stage to read it.</p>
{loop_svg()}<ol class="stages">{stages}</ol>
<div class="actors">
<div><h4 style="color:var(--copper)">Claude Code</h4><p>Owns the code and every decision. Checks Stocky's notes at 06:00 daily; adds supply-chain companies every Wednesday.</p></div>
<div><h4 style="color:#7AA6F0">agy (Gemini)</h4><p>Link research, the monthly post-mortem, and one of the three forecaster slots in the v6 tournament (with Claude Opus and Sonnet).</p></div>
<div><h4 style="color:var(--teal)">Hermes, Stocky</h4><p>Runs the scheduled jobs and delivers their reports. Its deep-dive lanes add sourced facts to company notes, one run at a time on Claude Haiku 5.5, falling back to local Gemma 4 12B and then free solar-mini. Every dive starts from agy (Gemini 4 Hydrogen) research leads, with claude -p as agy's fallback. Plain code does the routine part: picking and claiming the ticker, gathering the data already collected, checking every bullet and dropping repeats. The model only researches and writes. Never decides.</p></div>
<div><h4 style="color:#B79BE8">Obsidian</h4><p>One note per company with its links, classical analysis and signals, rebuilt after every daily run.</p></div>
</div></section>

<section class="panel" id="p2"><h2>This month's plan</h2>
<p class="lede">The twelve highest-scoring stocks (v6: only names with a live forecast), with no limit on how many come from the same group of look-alike stocks. Click a row for the full reasoning behind that stock.</p>
<div class="two"><div>{plan_svg(cur)}</div><div>{plan_side}</div></div>
{why_html(cur, graph)}</section>

<section class="panel" id="p3"><h2>What $30,000 would have become</h2>
<p class="lede">A five-year walk-forward test of the momentum signal that carries the most weight in the live model, rebalanced monthly and sized the same way.</p>
{bsvg}<ul class="keys">{blegend}</ul>
<div class="two" style="margin-top:28px"><div><h3>Out of sample, {E(" to ".join(bt["windows"]["out_of_sample"])) if bt else ""}</h3>
<table class="num"><thead><tr><th>Strategy</th><th>Yearly growth</th><th>Sharpe</th><th>Worst drop</th></tr></thead><tbody>{bt_table(bt) if bt else ""}</tbody></table></div>
<div><h3>Read with care</h3>{caveats}</div></div></section>

<section class="panel" id="p4"><h2>When things run</h2>
<p class="lede">Local time on the PC. The faint band behind every day is Stocky's deep-dive lanes, staggered across each hour; a lane wakes the model only when a ticker's last deep-dive is over 7 days old.</p>
{schedule_svg(jobs)}
<ul class="keys"><li><span class="dot" style="background:#4FC0B6"></span>Hermes job</li><li><span class="dot" style="background:#E2A65A"></span>Claude scheduled task</li><li><span class="dot" style="border:1px dashed var(--fog)"></span>Paused</li></ul>
<h3 style="margin-top:34px">Every week</h3><ul class="monthly">{wlist}</ul>
<h3 style="margin-top:34px">Every month</h3><ul class="monthly">{mlist}</ul></section>

<section class="panel" id="p5"><h2>Tools and repos</h2>
<p class="lede">Every library, data source and outside tool the pipeline runs on, what each adds, and what was weighed and left out.</p>
{tools_html()}</section>

<section class="panel" id="p6"><h2>House rules</h2>
<p class="lede">What keeps three agents from stepping on each other. The full text is AGENTS.md and Stocky's SOUL.md.</p>
<ol class="rules">{rules_html}</ol></section>
</main>
<footer>Built {now} from the live files: graph of {n_nodes} companies and {n_pairs:,} linked pairs ({n_edges:,} directed links), plan {E(str(cur.get("month")))} as of {E(str(cur.get("asof")))}. Simulation only: nothing here places trades or is investment advice. Rebuild with <code>python tools/build_architecture.py</code>.</footer>
<script>{JS}</script>
</body></html>"""
    out = KIT / "docs" / "architecture.html"
    out.write_text(page, encoding="utf-8")
    print(f"wrote {out} ({len(page) / 1024:.0f} KB)")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--live", default=r"C:\Users\David\Desktop\stock-bot\stock-network")
    build(Path(ap.parse_args().live))
