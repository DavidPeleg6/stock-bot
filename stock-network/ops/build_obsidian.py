#!/usr/bin/env python
"""Generate / refresh the Obsidian vault notes for the stock-network project.

Run:  python -X utf8 ops/build_obsidian.py [--no-backup] [--vault PATH] [--dry-run]

Idempotent: content owned by this script lives between
    <!-- stocknet:begin NAME -->  ...  <!-- stocknet:end NAME -->
and is replaced on every run; anything outside the markers is preserved.
The YAML frontmatter uses the same markers as YAML comments
(# stocknet:begin frontmatter / # stocknet:end frontmatter).
See ops/obsidian_README.md.
"""
import argparse
import csv
import datetime as dt
import glob
import json
import os
import re
import shutil
import sys

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
DEFAULT_VAULT = r"C:/Users/David/Documents/Obsidian Vault"
TODAY = dt.date.today().isoformat()
BLOCKS = ["frontmatter", "header", "relationships", "classical", "signals", "footer"]
STRENGTH_RANK = {"critical": 0, "strong": 1, "significant": 1, "moderate": 2, "weak": 3}
SUPPLY_TYPES_EXCLUDED = {"competitor", "partner", "shared_customer"}
MIGRATED_TITLE = "## Earlier deep analysis (agy, 2026-12-04)"


# ----------------------------------------------------------------- io helpers
def jload(rel, default=None):
    p = os.path.join(ROOT, rel)
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def read(p):
    with open(p, encoding="utf-8", newline="") as f:
        return f.read().replace("\r\n", "\n")


INDEX_LABEL = "TECH Index"   # equal-weight index of the WHOLE tracked universe (was 100 names, now grows weekly)


def index_label(s):
    """Visible text says 'TECH Index'; [[TECH100]] link targets (note file name) and data keys stay."""
    return re.sub(r"(?<![\[\w|])TECH100(?![\]\w|])", INDEX_LABEL, s).replace(INDEX_LABEL + " index", INDEX_LABEL)


def write(p, s):
    s = index_label(s)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8", newline="\n") as f:
        f.write(s)


# ----------------------------------------------------------------- formatting
def num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and v == v


def money(v, d=1):
    if not num(v):
        return "n/a"
    a = abs(v)
    s = "-" if v < 0 else ""
    for lim, suf in ((1e12, "T"), (1e9, "B"), (1e6, "M"), (1e3, "K")):
        if a >= lim:
            return f"{s}${a / lim:.{d}f}{suf}"
    return f"{s}${a:,.2f}"


def price(v):
    return f"${v:,.2f}" if num(v) else "n/a"


def pct(v, key=None, frac=None):
    """Percent with 1 decimal. Fractions (|v|<=2) are scaled x100 unless the key says pct."""
    if not num(v):
        return "n/a"
    if frac is None:
        frac = not (key and "pct" in str(key).lower()) and abs(v) <= 2
    return f"{v * 100:.1f}%" if frac else f"{v:.1f}%"


def spct(v):  # already-percent number with sign
    return f"{v:+.1f}%" if num(v) else "n/a"


def f2(v, d=2):
    return f"{v:,.{d}f}" if num(v) else "n/a"


def esc_cell(s):
    return str(s).replace("|", "\\|").replace("\n", " ")


def clip(s, n=0):
    s = re.sub(r"\s+", " ", str(s or "")).strip()
    return s if not n or len(s) <= n else s[: n - 1] + "…"


def table(header, rows):
    out = ["| " + " | ".join(header) + " |", "|" + "|".join("---" for _ in header) + "|"]
    for r in rows:
        out.append("| " + " | ".join(esc_cell(c) for c in r) + " |")
    return "\n".join(out)


def link(t):
    return f"[[{t}]]"


def slug(s):
    return re.sub(r"[^a-z0-9]+", "-", (s or "").lower()).strip("-") or "unknown"


def yq(v):
    return json.dumps(v, ensure_ascii=False)


# -------------------------------------------------- defensive json navigation
def norm(k):
    return re.sub(r"[^a-z0-9]", "", str(k).lower())


def find(o, *names, maxdepth=6):
    """First value (BFS) whose normalised key matches one of names (priority = order of names)."""
    if o is None:
        return None
    for name in names:
        n = norm(name)
        level = [o]
        for _ in range(maxdepth):
            nxt = []
            for node in level:
                if isinstance(node, dict):
                    for k, v in node.items():
                        if norm(k) == n and v is not None:
                            return v
                    nxt.extend(v for v in node.values() if isinstance(v, (dict, list)))
                elif isinstance(node, list):
                    nxt.extend(v for v in node if isinstance(v, (dict, list)))
            level = nxt
            if not level:
                break
    return None


YEAR_RE = re.compile(r"(?:19|20)\d\d")


def year_of(k):
    m = YEAR_RE.search(str(k))
    return m.group(0) if m else None


def latest(v):
    """Reduce a possibly time-series value to its latest scalar."""
    if isinstance(v, dict):
        if "value" in v and not isinstance(v["value"], (dict, list)):
            return v["value"]
        yk = sorted((k for k in v if year_of(k)), key=lambda k: str(k))
        if yk and len(yk) >= len(v) / 2:
            for k in reversed(yk):
                if v[k] is not None:
                    return latest(v[k])
            return None
        return v
    if isinstance(v, list):
        for x in reversed(v):
            if x is not None:
                return latest(x)
        return None
    return v


def getn(o, *names):
    v = latest(find(o, *names))
    return v if not isinstance(v, (dict, list)) else None


def flat(d, out, prefix=""):
    for k, v in d.items():
        if isinstance(v, dict):
            if any(year_of(x) for x in v):
                continue
            flat(v, out, "")
        elif isinstance(v, (int, float, str)) and not isinstance(v, bool):
            out.setdefault(norm(k), v)


def by_year(*subtrees):
    res = {}

    def collect(o, name=None):
        if isinstance(o, dict):
            yk = [k for k in o if year_of(k) and len(str(k)) <= 12]
            if yk and len(yk) >= len(o) / 2:
                for k in yk:
                    row = res.setdefault(year_of(k), {})
                    v = o[k]
                    if isinstance(v, dict):
                        flat(v, row)
                    elif name and isinstance(v, (int, float)) and not isinstance(v, bool):
                        row.setdefault(norm(name), v)
            else:
                for k, v in o.items():
                    collect(v, k)
        elif isinstance(o, list):
            for it in o:
                if isinstance(it, dict):
                    y = None
                    for yk_ in ("year", "fiscal_year", "fy", "period", "date", "fiscalDateEnding"):
                        if yk_ in it and year_of(it[yk_]):
                            y = year_of(it[yk_])
                            break
                    if y:
                        flat(it, res.setdefault(y, {}))
                    else:
                        for k, v in it.items():
                            collect(v, k)

    for st in subtrees:
        if st is not None:
            collect(st)
    return res


def fund_years(F):
    """year -> {normkey: value}; supports aligned lists (fiscal_years + metric lists) and year-keyed dicts."""
    ann = find(F, "annual", "annual_statements", "statements", "financials")
    ratios = find(F, "ratios")
    res = by_year(ann, ratios)
    fy = F.get("fiscal_years") if isinstance(F, dict) else None
    if isinstance(fy, list) and fy:
        for part in (ann, ratios, F.get("annual_aux")):
            if isinstance(part, dict):
                for k, v in part.items():
                    if isinstance(v, list) and len(v) == len(fy):
                        for y, x in zip(fy, v):
                            if isinstance(x, (int, float)) and not isinstance(x, bool):
                                res.setdefault(str(y), {})[norm(k)] = x
    return res


def pick(row, *names):
    for n in names:
        v = row.get(norm(n))
        if num(v):
            return v
    return None


# --------------------------------------------------------------- narrative fmt
def render_value(v, indent=0):
    pad = "  " * indent
    if v is None:
        return ""
    if isinstance(v, str):
        return v.strip()
    if isinstance(v, (int, float, bool)):
        return str(v)
    if isinstance(v, list):
        lines = []
        for x in v:
            if isinstance(x, dict):
                t = x.get("risk") or x.get("title") or x.get("name") or x.get("text")
                rest = {k: vv for k, vv in x.items() if vv is not t and k not in ("risk", "title", "name", "text")}
                s = f"**{t}**" if t else ""
                extra = "; ".join(f"{k}: {render_value(vv)}" for k, vv in rest.items() if vv not in (None, ""))
                lines.append(f"{pad}- {s}{(': ' if s and extra else '')}{extra}")
            else:
                lines.append(f"{pad}- {render_value(x)}")
        return "\n".join(lines)
    if isinstance(v, dict):
        return "\n".join(
            f"{pad}- **{str(k).replace('_', ' ')}**: " + render_value(x, indent + 1).lstrip()
            for k, x in v.items() if x not in (None, "")
        )
    return str(v)


# ------------------------------------------------------------------- data load
class Data:
    def __init__(self):
        self.universe = jload("raw_data/universe.json", {}).get("tickers", [])
        self.uset = set(self.universe)
        self.status = jload("status.json", {}).get("tickers", {})
        self.graph = jload("raw_data/graph.json", {})
        self.edges = self.graph.get("edges", [])
        self.ec = {x["ticker"]: x for x in self.graph.get("expansion_candidates", [])}
        self.sec = jload("raw_data/sec_signals.json", {}).get("tickers", {})
        ev = jload("raw_data/events.json", {})
        self.events = ev.get("tickers", {})
        self.upcoming = ev.get("upcoming_7d", [])
        self.news = jload("raw_data/news.json", {}).get("tickers", {})
        self.plan = jload("monthly_recommendations/current.json", {})
        self.index = jload("raw_data/tech100_index.json", {})
        self.adds = jload("raw_data/universe_additions.json", {})
        self.exp_cache = jload("raw_data/expansion_cache.json", {})
        self.exp_plan = jload("raw_data/expansion_plan.json", {})
        self.features = {}
        files = sorted(glob.glob(os.path.join(ROOT, "engine", "output", "features_*.csv")))
        self.features_file = files[-1] if files else None
        if self.features_file:
            with open(self.features_file, encoding="utf-8", newline="") as f:
                for r in csv.DictReader(f):
                    self.features[r["ticker"]] = r
        self.rank = {}
        comp = [(t, fnum(r.get("composite"))) for t, r in self.features.items()]
        comp = sorted([c for c in comp if c[1] is not None], key=lambda x: -x[1])
        for i, (t, _) in enumerate(comp, 1):
            self.rank[t] = (i, len(comp))
        self.positions = {p["ticker"]: p for p in self.plan.get("positions", [])}
        self.excluded = {x["ticker"]: x for x in self.plan.get("excluded_by_conviction", [])}
        self.cluster_of = {}
        for cid, members in (self.plan.get("clusters") or {}).items():
            for t in members:
                self.cluster_of[t] = cid
        for t, r in self.features.items():
            if t not in self.cluster_of and r.get("cluster"):
                self.cluster_of[t] = r["cluster"]
        self.rejected = {x["ticker"]: x.get("reason") for x in self.exp_plan.get("rejected", [])}
        # names that cannot be a Windows file name (e.g. "002317.SZ (A / B)" from a relationship record) get no note
        self.outside = sorted(t for t in ({t for t in self.ec if t not in self.uset} | {x for e in self.edges for x in (e["from"], e["to"]) if x not in self.uset})
                              if t and not re.search(r'[\\/:*?"<>|]', t))
        # per-ticker normalised edge lists
        self.rel = {}
        for e in self.edges:
            self.rel.setdefault(e["from"], []).append(e)
            self.rel.setdefault(e["to"], []).append(e)
        seen = {(e["from"], e["to"], e["type"]) for e in self.edges}
        for t, c in self.ec.items():
            for l in c.get("links", []):
                key = (l["edge_from"], l["edge_to"], l["type"])
                if key in seen:
                    continue
                seen.add(key)
                e = {
                    "from": l["edge_from"], "to": l["edge_to"], "type": l["type"],
                    "directed": l["type"] not in ("partner", "competitor", "shared_customer"),
                    "strength": l.get("strength"), "what": l.get("what"),
                    "hypothesis": l.get("hypothesis"), "confidence": l.get("confidence"),
                    "stats": None, "origin": "expansion",
                }
                self.rel.setdefault(e["from"], []).append(e)
                self.rel.setdefault(e["to"], []).append(e)

    def info(self, t):
        return self.status.get(t, {}) or {}

    def name(self, t):
        n = self.info(t).get("company")
        if n:
            return n
        ci = (self.exp_cache.get(t) or {}).get("info") or {}
        return ci.get("longName") or ci.get("shortName") or t


def fnum(x):
    try:
        v = float(x)
        return v if v == v else None
    except Exception:
        return None


# ---------------------------------------------------------------- block makers
def sort_edges(es, me):
    def k(e):
        st = (e.get("stats") or {})
        return (STRENGTH_RANK.get(e.get("strength"), 4), -(abs(st.get("corr_1y") or 0)))
    return sorted(es, key=k)


TYPE_NOUN = {
    "components": "components / chips", "customer": "products and services", "foundry": "foundry / wafer-fabrication services",
    "equipment": "manufacturing equipment", "cloud": "cloud and hosting services", "networking": "networking products",
    "packaging": "packaging and test services", "memory": "memory", "software": "software", "supplier": "supplies",
    "licensing": "licensed technology / IP", "other": "products or services (resale / distribution)", "power": "power products",
    "infrastructure": "infrastructure", "manufacturing": "manufacturing services",
}
LAYER_OF = {
    "foundry": "foundry / contract manufacturing", "equipment": "semiconductor equipment", "components": "components / chip supply",
    "networking": "networking", "memory": "memory", "packaging": "packaging and test (OSAT)", "software": "software / IP platform",
    "cloud": "cloud / hyperscale infrastructure", "power": "power and thermal supply", "licensing": "licensing / IP",
    "infrastructure": "infrastructure supply", "manufacturing": "contract manufacturing", "supplier": "component supply",
}
STRENGTH_ORDER = ["critical", "strong", "significant", "moderate", "weak"]
DIRECTED_PRIORITY = ("cust", "supp")


def rx_numbers(rx):
    rx = clip(rx, 0)
    if not rx or not re.search(r"\d", rx):
        return None
    return clip(rx, 260)


def best_strength(es):
    ss = [e.get("strength") for e in es if e.get("strength")]
    return min(ss, key=lambda s: STRENGTH_RANK.get(s, 4)) if ss else None


def pair_view(me, other, es, D):
    """Merge every edge between me and `other` into one record."""
    cust = [e for e in es if e.get("directed") and e["type"] not in SUPPLY_TYPES_EXCLUDED and e["from"] == me]
    supp = [e for e in es if e.get("directed") and e["type"] not in SUPPLY_TYPES_EXCLUDED and e["to"] == me]
    part = [e for e in es if e["type"] in ("partner", "shared_customer") or (not e.get("directed") and e["type"] != "competitor")]
    comp = [e for e in es if e["type"] == "competitor"]
    if cust or supp:
        if cust and supp:
            grp = "cust" if STRENGTH_RANK.get(best_strength(cust), 4) <= STRENGTH_RANK.get(best_strength(supp), 4) else "supp"
        else:
            grp = "cust" if cust else "supp"
    elif part:
        grp = "part"
    else:
        grp = "comp"
    return {"other": other, "grp": grp, "edges": es, "cust": cust, "supp": supp, "part": part, "comp": comp,
            "strength": best_strength(es)}


def pair_sentences(me, other, v):
    """Plain-words direction statements, one per directed edge type."""
    out = []
    seen = set()
    for e in v["cust"] + v["supp"]:
        seller, buyer = e["from"], e["to"]
        key = (seller, buyer, e["type"])
        if key in seen:
            continue
        seen.add(key)
        t = e["type"]
        if t == "supplier":
            out.append(f"{buyer} buys from {seller}")
        elif t == "customer":
            out.append(f"{buyer} is a customer of {seller}")
        else:
            out.append(f"{buyer} buys {TYPE_NOUN.get(t, t)} from {seller}")
    if v["part"]:
        out.append(f"{me} and {other} are partners / co-dependent")
    if v["comp"]:
        out.append(f"{me} and {other} compete")
    return out


def pair_stats(v):
    cands = [e for e in v["edges"] if (e.get("stats") or {}).get("corr_1y") is not None]
    if not cands:
        return None, None
    e = max(cands, key=lambda e: (e["stats"].get("n_1y") or 0))
    return e, e["stats"]


def lead_text(e, st):
    bl = st.get("best_lag") or {}
    if bl.get("lag") is None or not num(bl.get("r")):
        return None
    lead, lag_ = (e["from"], e["to"]) if bl.get("direction") == "seller_leads" else (e["to"], e["from"])
    return lead, lag_, bl["lag"], bl["r"], bool(bl.get("significant"))


def pair_bullet(me, v, D):
    other = v["other"]
    es = sort_edges(v["edges"], me)
    s = f"- {link(other)}"
    if other not in D.uset:
        s += " *(not in TECH100)*"
    types = sorted({e["type"] for e in es})
    tail = [f"types: {', '.join(types)}"]
    if v["strength"]:
        tail.append(f"strength: {v['strength']}")
    confs = [e.get("confidence") for e in es if e.get("confidence")]
    if confs:
        tail.append(f"confidence: {min(confs, key=lambda c: {'high': 0, 'medium': 1, 'low': 2}.get(c, 3))}")
    s += f" — {'; '.join(pair_sentences(me, other, v))} ({'; '.join(tail)})."
    rxs = []
    for e in es:
        r = rx_numbers(e.get("revenue_exposure"))
        if r and r not in rxs:
            rxs.append(r)
    whats = []
    for e in es:
        w = clip(e.get("what") or e.get("role"), 420)
        if w and not any(w[:60] == x[:60] for x in whats):
            whats.append(w)
    for w in whats:
        s += f"\n  - {w}"
    for r in rxs:
        s += f"\n  - Revenue exposure: {r}"
    hyps = []
    for e in es:
        h = clip(e.get("hypothesis"), 380)
        if h and not any(h[:60] == x[:60] for x in hyps):
            hyps.append(h)
    for h in hyps:
        s += f"\n  - Hypothesis: {h}"
    srcs = []
    for e in es:
        r = clip(e.get("source"), 160)
        if r and r not in srcs:
            srcs.append(r)
    if srcs:
        s += f"\n  - Source: {'; '.join(srcs)}"
    e0, st = pair_stats(v)
    if st:
        ev = f"1y corr {st['corr_1y']:+.2f}"
        if num(st.get("corr_3m")):
            ev += f", 3m {st['corr_3m']:+.2f}"
        if num(st.get("excess_corr_1y")):
            ev += f", excess-of-market {st['excess_corr_1y']:+.2f}"
        lt = lead_text(e0, st)
        if lt:
            ev += f"; {lt[0]} leads {lt[1]} by {lt[2]}d (r={lt[3]:+.2f}, {'significant' if lt[4] else 'not significant'})"
        s += f"\n  - Evidence: {ev}"
    return s


def group_pairs(me, D):
    byo = {}
    for e in D.rel.get(me, []):
        o = e["to"] if e["from"] == me else e["from"]
        if o == me:
            continue
        byo.setdefault(o, []).append(e)
    pairs = [pair_view(me, o, es, D) for o, es in byo.items()]
    g = {"cust": [], "supp": [], "comp": [], "part": []}
    for p in pairs:
        g[p["grp"]].append(p)
    for k in g:
        g[k].sort(key=lambda p: (STRENGTH_RANK.get(p["strength"], 4), -max([abs((e.get("stats") or {}).get("corr_1y") or 0) for e in p["edges"]] or [0]), p["other"]))
    return g, pairs


def sup_cust_sets(D):
    """Graph-wide supplier / customer sets per company (directed supply edges only)."""
    if getattr(D, "_sc", None) is not None:
        return D._sc
    sup, cus = {}, {}
    for t, es in D.rel.items():
        for e in es:
            if e.get("directed") and e["type"] not in SUPPLY_TYPES_EXCLUDED and e["from"] != e["to"]:
                sup.setdefault(e["to"], set()).add(e["from"])
                cus.setdefault(e["from"], set()).add(e["to"])
    D._sc = (sup, cus)
    return D._sc


def common_denominators(me, D):
    sup, cus = sup_cust_sets(D)
    ms, mc = sup.get(me, set()), cus.get(me, set())
    rows = []
    for y in set(sup) | set(cus):
        if y == me:
            continue
        ss = (ms & sup.get(y, set())) - {me, y}
        cc = (mc & cus.get(y, set())) - {me, y}
        if ss or cc:
            rows.append((len(ss) + len(cc), y, sorted(ss), sorted(cc)))
    rows.sort(key=lambda r: (-r[0], r[1]))
    return rows[:5]


def research_for(me):
    r = jload(f"raw_data/agy_research/relationships/{me}.json")
    return r if isinstance(r, dict) else {}


def risk_item(x):
    if isinstance(x, str):
        return clip(x, 600)
    if isinstance(x, dict):
        t = x.get("risk") or x.get("title") or x.get("name") or x.get("text") or x.get("description")
        rest = [f"{str(k).replace('_', ' ')}: {clip(v, 300)}" for k, v in x.items()
                if v not in (None, "") and v is not t and k not in ("risk", "title", "name", "text", "description")
                and not isinstance(v, (dict, list))]
        head = clip(t, 400) if t else ""
        return head + (" (" + "; ".join(rest) + ")" if rest and head else "; ".join(rest))
    return clip(x, 400)


def layer_text(me, D, pairs):
    sells = {}
    buys = {}
    for p in pairs:
        for e in p["cust"]:
            sells[e["type"]] = sells.get(e["type"], 0) + 1
        for e in p["supp"]:
            buys[e["type"]] = buys.get(e["type"], 0) + 1
    ns, nb = sum(sells.values()), sum(buys.values())
    info = D.info(me)
    ind = info.get("industry") or ((D.exp_cache.get(me) or {}).get("info") or {}).get("industry") or ""
    sell_layers = [(n, LAYER_OF[t]) for t, n in sells.items() if t in LAYER_OF]
    top = max(sell_layers)[1] if sell_layers else None
    if top == LAYER_OF["equipment"] and not re.search(r"semiconductor|equipment", ind, re.I):
        top = "systems / equipment supply"
    if sells.get("other", 0) >= max(2, ns * 0.4):
        top = "distribution / resale channel"
    if ns == 0 and nb == 0:
        return "its place in the chain is not yet mapped (no directed supply links recorded)", ns, nb
    if top and ns >= nb:
        s = f"a **{top}** layer: it mainly supplies other companies ({ns} directed customer links vs {nb} supplier links)"
    elif top:
        s = f"a mid-chain position: it supplies **{top}** ({ns} customer links) but depends on {nb} suppliers"
    elif nb > ns:
        s = f"a **downstream / customer** layer: it mostly buys from the chain ({nb} supplier links vs {ns} customer links)"
    else:
        s = f"a **mixed / platform** layer ({ns} customer links, {nb} supplier links)"
    if ind:
        s += f"; industry: {ind}"
    return s, ns, nb


def typed_groups(ps, me, side):
    """group pairs' directed edges of the given side (cust/supp) by edge type -> list of links"""
    by = {}
    for p in ps:
        ts = sorted({e["type"] for e in p[side]}, key=lambda t: (t in ("customer", "other", "supplier"), t))
        if ts:
            by.setdefault(ts[0], []).append(p["other"])
    return by


def relationships_block(me, D, outside=False):
    g, pairs = group_pairs(me, D)
    R = research_for(me)
    out = ["## Supply-chain deep dive", ""]
    if not pairs:
        out.append("No supply-chain links recorded in the graph for this company yet.")
    else:
        # 1. position in the chain
        lay, ns, nb = layer_text(me, D, pairs)
        n_crit = sum(1 for p in pairs if p["strength"] == "critical")
        out += ["### Position in the chain", "",
                f"{me} ({D.name(me)}) sits in {lay}. The graph records {len(pairs)} distinct counterparties "
                f"({len(g['cust'])} customers, {len(g['supp'])} suppliers, {len(g['part'])} partners, {len(g['comp'])} competitors), "
                f"{n_crit} of them marked critical."]
        up = typed_groups(g["supp"], me, "supp")
        if up:
            out += ["", "**Upstream dependencies (who it buys from)**", ""]
            for t, os_ in sorted(up.items(), key=lambda x: -len(x[1])):
                out.append(f"- *{t}* ({TYPE_NOUN.get(t, t)}): " + ", ".join(link(o) for o in os_))
        down = typed_groups(g["cust"], me, "cust")
        if down:
            out += ["", "**Downstream customers (who it sells to)**", ""]
            for t, os_ in sorted(down.items(), key=lambda x: -len(x[1])):
                out.append(f"- *{t}* ({TYPE_NOUN.get(t, t)}): " + ", ".join(link(o) for o in os_))
        crit = [p for p in pairs if p["strength"] == "critical" and p["grp"] in ("cust", "supp")]
        if crit:
            out += ["", "**Critical dependencies**", ""]
            for p in crit:
                out.append(f"- {link(p['other'])} — " + "; ".join(pair_sentences(me, p["other"], p)[:2]))
        rxl = []
        for p in pairs:
            keys = set()
            for e in p["edges"]:
                r = rx_numbers(e.get("revenue_exposure"))
                k = tuple(re.findall(r"\d+(?:\.\d+)?", r[:80])[:2]) if r else None
                if r and k not in keys:
                    keys.add(k)
                    rxl.append((p["other"], r))
        if rxl:
            out += ["", "**Disclosed revenue exposure**", ""]
            out += [f"- {link(o)}: {r}" for o, r in rxl[:12]]
    cc = R.get("customer_concentration_note")
    if cc:
        out += ["", "### Customer concentration", "", clip(cc, 1200)]
    kr = R.get("key_risks")
    if kr:
        if not isinstance(kr, list):
            kr = [kr]
        items = [risk_item(x) for x in kr if x]
        items = [i for i in items if i]
        if items:
            out += ["", "### Supply-chain risks", ""] + [f"- {i}" for i in items]
    titles = [("cust", "Customers (it sells to)"), ("supp", "Suppliers (it buys from)"),
              ("comp", "Competitors"), ("part", "Partners")]
    for key, title in titles:
        ps = g[key]
        if not ps:
            continue
        out += ["", f"### {title} ({len(ps)})", ""]
        out += [pair_bullet(me, p, D) for p in ps]
    # statistical table
    rows = []
    for p in sorted(pairs, key=lambda p: -abs(max([(e.get('stats') or {}).get('corr_1y') or 0 for e in p['edges']], key=abs, default=0))):
        e0, st = pair_stats(p)
        if not st:
            continue
        lt = lead_text(e0, st)
        rows.append([link(p["other"]), f"{st['corr_1y']:+.2f}", f"{st['corr_3m']:+.2f}" if num(st.get("corr_3m")) else "n/a",
                     f"{st['excess_corr_1y']:+.2f}" if num(st.get("excess_corr_1y")) else "n/a",
                     (f"{lt[0]} leads {lt[1]} by {lt[2]}d, r={lt[3]:+.2f}, {'significant' if lt[4] else 'n.s.'}" if lt else "n/a")])
    if rows:
        out += ["", "### Statistical evidence", "",
                table(["Counterparty", "1y corr", "3m corr", "Excess corr (1y)", "Lead-lag"], rows)]
    cd = common_denominators(me, D)
    if cd:
        out += ["", "### Common denominators (second-order links)", "",
                "Companies that share the most suppliers or customers with this one; they move on the same upstream or downstream shocks.", ""]
        for n, y, ss, cs in cd:
            bits = []
            if ss:
                bits.append("shared suppliers: " + ", ".join(link(x) for x in ss[:8]))
            if cs:
                bits.append("shared customers: " + ", ".join(link(x) for x in cs[:8]))
            out.append(f"- {link(y)} ({n}) — " + "; ".join(bits))
    return "\n".join(out)


def plan_status(me, D):
    p = D.positions.get(me)
    if p:
        s = (f"**Plan status: HELD** — weight {p.get('actual_weight', p['weight']) * 100:.1f}% (${p['dollars']:,.0f}, {p['shares']} sh @ "
             f"{price(p['entry_price'])}), conviction {(p.get('conviction') or 0):+.2f}, composite {(p.get('composite') or 0):+.2f}.")
        if p.get("thesis"):
            s += f"\n\n> Thesis: {clip(p['thesis'])}"
        if p.get("catalyst"):
            s += f"\n>\n> Catalyst: {clip(p['catalyst'])}"
        if p.get("risk"):
            s += f"\n>\n> Risk: {clip(p['risk'])}"
        return s
    x = D.excluded.get(me)
    if x:
        return f"**Plan status: EXCLUDED by conviction** ({(x.get('conviction') or 0):+.2f}) — {x.get('reason', '')}."
    r = D.rank.get(me)
    if r:
        return f"**Plan status:** not held; composite rank {r[0]} of {r[1]} (composite {fnum(D.features[me]['composite']):+.2f})."
    return "**Plan status:** not scored."


def header_block(me, D):
    i = D.info(me)
    a = i.get("analyst") or {}
    parts = [i.get("sector") or "n/a", i.get("industry") or "n/a", f"price {price(i.get('price'))}",
             f"market cap {money(i.get('market_cap'))}"]
    if a:
        cons = (a.get("recommendation_key") or "").replace("_", " ")
        parts.append(f"analyst consensus {cons or 'n/a'} (n={a.get('n_analysts', 'n/a')}), "
                     f"target {price(a.get('target_mean'))}, upside {spct(a.get('upside_pct'))}")
    lines = [f"# {me} — {D.name(me)}", "", " · ".join(parts), "", plan_status(me, D)]
    return "\n".join(lines)


def frontmatter_text(me, D, classical):
    i = D.info(me)
    held = me in D.positions
    cv = find(classical, "classical_view") if classical else None
    cv = cv if isinstance(cv, str) else None
    tags = ["tech100", slug(i.get("sector"))]
    L = ["# stocknet:begin frontmatter",
         f"ticker: {yq(me)}", f"company: {yq(D.name(me))}",
         f"sector: {yq(i.get('sector'))}", f"industry: {yq(i.get('industry'))}",
         "in_tech100: true", f"cluster: {yq(D.cluster_of.get(me))}",
         f"held_in_plan: {'true' if held else 'false'}",
         f"classical_view: {yq(cv)}",
         "tags: [" + ", ".join(tags) + "]",
         f"updated: {yq(TODAY)}",
         "# stocknet:end frontmatter"]
    return "\n".join(L)


def load_fund(me):
    f = jload(f"raw_data/fundamentals/{me}.json")
    c = jload(f"raw_data/classical/{me}.json")
    return f, c


def narrative(c, *keys):
    if not c:
        return ""
    for k in keys:
        v = find(c, k, maxdepth=2)
        if v:
            return render_value(v)
    return ""


def classical_block(me, D, F, C):
    out = ["## Classical analysis", ""]
    if not F and not C:
        out.append("Classical analysis pending (next weekly run).")
        return "\n".join(out)
    i = D.info(me)
    # verdict line
    if C:
        cv, conf = find(C, "classical_view", maxdepth=2), find(C, "confidence", maxdepth=2)
        out.append(f"**Classical view: {cv if isinstance(cv, str) else render_value(cv) or 'n/a'}**"
                   + (f" (confidence {conf if not num(conf) else f'{conf:.2f}' if conf <= 1 else conf})" if conf is not None else ""))
        s = narrative(C, "summary")
        if s:
            out += ["", s]
        bm = narrative(C, "business_model")
        if bm:
            out += ["", "### Business model", "", bm]
    else:
        out.append("*Narrative classical view pending; quantitative tables below.*")
    if not F:
        out += ["", "*Quantitative fundamentals pending (next weekly run).*"]

    ratios = find(F, "ratios") if F else None
    yrs = fund_years(F) if F else {}
    ttm = F.get("ttm") if F else None
    if isinstance(ttm, dict) and ttm.get("revenue"):
        tr = {}
        flat(ttm, tr)
        tm = ttm.get("margins") or (ratios or {}).get("ttm_margins") or {}
        for lab, a_, b_ in (("gross_margin", "gross", "gross_profit"), ("operating_margin", "operating", "operating_income"),
                            ("net_margin", "net", "net_income"), ("fcf_margin", "fcf", "free_cash_flow")):
            if isinstance(tm, dict) and num(tm.get(a_)):
                tr[lab] = tm[a_]
        yrs["TTM"] = tr
    ys = [y for y in sorted(k for k in yrs if k != "TTM")][-5:] + (["TTM"] if "TTM" in yrs else [])
    R = ratios if ratios is not None else F

    # Profitability
    prof_n = narrative(C, "profitability")
    if F or prof_n:
        out += ["", "### Profitability", ""]
    if F and ys:
        rows = []
        for y in ys:
            r = yrs[y]
            rev = pick(r, "revenue", "total_revenue", "sales", "revenues")
            gp = pick(r, "gross_profit")
            oi = pick(r, "operating_income", "ebit")
            ni = pick(r, "net_income")
            fcf = pick(r, "free_cash_flow", "fcf")

            def m(direct, a, b):
                v = pick(r, *direct)
                if v is None and a is not None and b:
                    v = a / b
                return pct(v, None, True) if num(v) and abs(v) <= 5 else (pct(v, None, False) if num(v) else "n/a")
            rows.append([y, money(rev), m(("gross_margin", "gross_margin_pct"), gp, rev), m(("operating_margin", "op_margin", "operating_margin_pct"), oi, rev),
                         m(("net_margin", "net_profit_margin", "net_margin_pct"), ni, rev), m(("fcf_margin", "free_cash_flow_margin"), fcf, rev)])
        out.append(table(["Year", "Revenue", "Gross margin", "Op margin", "Net margin", "FCF margin"], rows))
    if F:
        kv = []
        for lab, names in (("ROE", ("roe", "return_on_equity")), ("ROA", ("roa", "return_on_assets")),
                           ("ROIC", ("roic", "return_on_invested_capital"))):
            v = getn(R, *names)
            if num(v):
                kv.append(f"{lab} {pct(v)}")
        if kv:
            out += ["", "Returns: " + " · ".join(kv)]
        dp = find(R, "dupont")
        if isinstance(dp, dict):
            dd = latest(dp) if any(year_of(k) for k in dp) else dp
            if isinstance(dd, dict):
                bits = []
                for lab, names in (("net margin", ("net_margin", "net_profit_margin")), ("asset turnover", ("asset_turnover",)),
                                   ("equity multiplier", ("equity_multiplier", "leverage", "financial_leverage")), ("ROE", ("roe",))):
                    v = getn(dd, *names)
                    if num(v):
                        bits.append(f"{lab} {pct(v) if lab in ('net margin', 'ROE') else f2(v)}")
                if bits and not any(b.startswith("ROE") for b in bits) and num(getn(R, "roe")):
                    bits.append(f"ROE {pct(getn(R, 'roe'))}")
                if bits:
                    out += ["", "DuPont: " + " × ".join(bits[:3]) + (f" = {bits[3]}" if len(bits) > 3 else "")]
    if prof_n:
        out += ["", prof_n]

    # Growth
    gr = []
    if F:
        for lab, names in (("Revenue CAGR 3y", ("revenue_cagr_3y", "rev_cagr_3y", "revenue_cagr")),
                           ("EPS CAGR 3y", ("eps_cagr_3y", "eps_cagr", "net_income_cagr_3y"))):
            v = getn(R, *names)
            if num(v):
                gr.append(f"{lab} {pct(v)}")
        cg = find(R, "cagr")
        if isinstance(cg, dict) and not gr:
            for k, v in cg.items():
                if num(latest(v)):
                    gr.append(f"{str(k).replace('_', ' ')} {pct(latest(v), k)}")
    gro_n = narrative(C, "growth")
    if gr or gro_n:
        out += ["", "### Growth", ""]
        if gr:
            out.append(" · ".join(gr))
        if gro_n:
            out += ["", gro_n] if gr else [gro_n]

    # Balance sheet
    bs = []
    if F:
        v = getn(R, "net_debt")
        if not num(v) and isinstance(ttm, dict) and isinstance(ttm.get("balance"), dict):
            b_ = ttm["balance"]
            if num(b_.get("total_debt")) and num(b_.get("cash")):
                v = b_["total_debt"] - b_["cash"]
        if num(v):
            bs.append(("Net debt" if v >= 0 else "Net cash", money(abs(v))))
        for lab, names, fmt in (("Net debt / EBITDA", ("net_debt_ebitda", "net_debt_to_ebitda"), f2),
                                ("Current ratio", ("current_ratio",), f2),
                                ("Interest coverage", ("interest_coverage",), lambda x: f"{x:.1f}x")):
            v = getn(R, *names)
            if num(v):
                bs.append((lab, fmt(v)))
        az = find(F, "altman_z", "altman")
        azv = getn(az, "z", "z_score", "score", "value") if isinstance(az, dict) else latest(az)
        if num(azv):
            zone = az.get("zone") if isinstance(az, dict) else None
            note = find(F, "altman_note")
            bs.append(("Altman Z", f2(azv) + (f" ({zone})" if zone else "") + (f" — {note}" if isinstance(note, str) else "")))
    bs_n = narrative(C, "balance_sheet")
    if bs or bs_n:
        out += ["", "### Balance sheet", ""]
        if bs:
            out.append(table(["Metric", "Value"], bs))
        if bs_n:
            out += ["", bs_n]

    # Cash flow quality
    cf = []
    if F:
        for lab, names, fmt in (("FCF conversion (FCF / net income)", ("fcf_conversion", "fcf_to_net_income", "cash_conversion"), pct),
                                ("SBC % of revenue", ("sbc_pct_revenue", "sbc_to_revenue", "sbc_pct", "sbc_percent_revenue"), pct),
                                ("Capex % of revenue", ("capex_pct_revenue", "capex_to_revenue", "capex_pct", "capex_percent_revenue"), pct)):
            v = getn(R, *names)
            if num(v):
                cf.append((lab, fmt(v)))
    cf_n = narrative(C, "cash_flow_quality", "cash_flow")
    if cf or cf_n:
        out += ["", "### Cash flow quality", ""]
        if cf:
            out.append(table(["Metric", "Value"], cf))
        if cf_n:
            out += ["", cf_n]

    # Valuation
    val = find(F, "valuation") if F else None
    V = val if val is not None else F
    vrows = []
    if F:
        mult = find(V, "multiples") or V
        for lab, names, fmt in (("P/E (ttm)", ("pe_ttm", "pe", "trailing_pe", "pe_trailing"), f2),
                                ("P/E (forward)", ("pe_fwd", "forward_pe", "pe_forward"), f2),
                                ("EV/EBITDA", ("ev_ebitda", "ev_to_ebitda"), f2),
                                ("EV/Sales", ("ev_sales", "ev_to_sales", "ev_revenue"), f2),
                                ("FCF yield", ("fcf_yield",), pct),
                                ("PEG", ("peg", "peg_ratio"), f2)):
            v = getn(mult, *names)
            if num(v):
                vrows.append((lab, fmt(v)))
    dcf_lines = []
    if F:
        dcf = find(V, "dcf")
        if isinstance(dcf, dict):
            iv = getn(dcf, "intrinsic_value", "intrinsic_value_per_share", "fair_value", "value_per_share")
            up = getn(dcf, "upside", "upside_pct", "margin_of_safety")
            px = getn(V, "price") or i.get("price")
            if num(iv) and num(px) and px:
                up = iv / px - 1
            if num(iv):
                s = f"**DCF intrinsic value:** {price(iv)}"
                if num(up):
                    s += f" ({pct(up, None, True)} vs price {price(px)})"
                dcf_lines.append(s)
            if "fcf_base_after_sbc" in dcf:
                iv2, up2 = dcf.get("intrinsic_value_per_share_after_sbc"), dcf.get("upside_pct_after_sbc")
                if num(iv2):
                    dcf_lines.append(f"**DCF after stock-based pay:** {price(iv2)} ({pct(up2, None, True)} vs price) — "
                                     "same model on free cash flow minus SBC, the stricter reading.")
                else:
                    dcf_lines.append("**DCF after stock-based pay:** not meaningful (free cash flow minus SBC is not positive).")
            asm = find(dcf, "assumptions") or {k: v for k, v in dcf.items() if k in (
                "method", "wacc", "terminal_growth", "growth_5y", "beta_used", "fcf_base", "fcf_base_basis", "growth_blend")}
            if isinstance(asm, dict):
                bits = []
                for k, v in asm.items():
                    v = latest(v)
                    if num(v):
                        lab_ = str(k).replace('_', ' ')
                        bits.append(f"{lab_} {money(v) if abs(v) >= 1e6 else pct(v, None, True) if abs(v) <= 1 and 'beta' not in lab_ else f2(v)}")
                    elif isinstance(v, str):
                        bits.append(f"{str(k).replace('_', ' ')} {v}")
                if bits:
                    dcf_lines.append("DCF assumptions: " + ", ".join(bits) + ".")
        rg = find(V, "reverse_dcf_implied_growth", "reverse_dcf")
        rgv = getn(rg, "implied_growth", "implied_growth_rate", "growth", "value") if isinstance(rg, dict) else latest(rg)
        if num(rgv):
            rb = find(V, "reverse_dcf_basis")
            dcf_lines.append(f"**Reverse DCF:** the current price implies ~{pct(rgv, None, True)} annual FCF growth" + (f" ({rb})." if isinstance(rb, str) else "."))
    val_n = narrative(C, "valuation")
    if vrows or dcf_lines or val_n:
        out += ["", "### Valuation", ""]
        if vrows:
            out.append(table(["Multiple", "Value"], vrows))
        for l in dcf_lines:
            out += ["", l]
        if val_n:
            out += ["", val_n]

    # Quality scores
    if F:
        pf = find(F, "piotroski", "piotroski_f")
        if pf is not None:
            sc = getn(pf, "score", "f_score", "value") if isinstance(pf, dict) else latest(pf)
            if num(sc):
                out += ["", "### Quality scores", "", f"**Piotroski F-score: {int(sc)}/9**"]
                comp = pf.get("components") if isinstance(pf, dict) else None
                if isinstance(comp, dict):
                    out.append(", ".join(f"{'✓' if (v is True or (num(v) and v >= 1)) else '✗'} {str(k).replace('_', ' ')}" for k, v in comp.items()))
                elif isinstance(comp, list):
                    out.append(", ".join(str(x) for x in comp))
        peers = find(F, "peers", "peer_percentiles", "peer")
        if isinstance(peers, dict):
            pp = peers.get("universe_percentiles") or find(peers, "percentiles", maxdepth=2) or {}
            med = peers.get("group_medians_ex_self") or {}
            rows = []
            if isinstance(pp, dict):
                for k, v in pp.items():
                    v = latest(v)
                    if not num(v):
                        continue
                    m = med.get(k)
                    if num(m):
                        m = f"{m:.2f}" if k in ("ev_ebitda", "piotroski_f", "pe_fwd", "ev_sales") else f"{m * 100:.1f}%"
                    rows.append([str(k).replace("_", " "), f"{v:.0f}", m if m is not None else "—"])
            if rows:
                grp = str(peers.get("group", "")).replace("industry:", "").replace("sector:", "")
                out += ["", "### Peer percentiles within TECH100", "",
                        f"Rank among the 100 (higher = larger value; for EV/EBITDA higher = more expensive). "
                        f"Peer median: {grp} ({peers.get('group_n', '?')} companies, excluding this one).", "",
                        table(["Metric", "Percentile in TECH100", "Peer median"], rows)]

    for lab, keys in (("Moat", ("moat",)),):
        t = narrative(C, *keys)
        if t:
            out += ["", f"### {lab}", "", t]
    risks = find(C, "risks", maxdepth=2) if C else None
    if risks:
        out += ["", "### Risks", "", render_value(risks)]
    bull, bear = narrative(C, "bull_case"), narrative(C, "bear_case")
    if bull or bear:
        out += ["", "### Bull / Bear", ""]
        if bull:
            out += ["**Bull case:** " + bull, ""]
        if bear:
            out += ["**Bear case:** " + bear]
    ver = narrative(C, "verdict")
    if ver:
        out += ["", "### Verdict", "", ver]
    mt = getn(R, "margin_trend") if F else None
    if mt:
        out += ["", f"Margin trend: {mt}."]
    dg = find(F, "data_gaps") if F else None
    fl = find(F, "flags") if F else None
    if fl:
        out += ["", "### Flags", "", render_value(fl)]
    if dg:
        out += ["", f"Data gaps: {render_value(dg) if not isinstance(dg, list) else ', '.join(map(str, dg))}"]
    return "\n".join(out).rstrip()


def signals_block(me, D):
    i = D.info(me)
    s = i.get("signals") or {}
    f = D.features.get(me) or {}
    out = ["## Signals", ""]
    rows = [["1m / 3m / 6m / 12m return", " / ".join(spct(s.get(k)) for k in ("ret_1m", "ret_3m", "ret_6m", "ret_12m"))],
            ["RSI(14)", f2(s.get("rsi14"), 1)],
            ["Distance to 52w high / low", f"{spct(s.get('dist_52w_high_pct'))} / {spct(s.get('dist_52w_low_pct'))}"],
            ["20d annualised vol", pct(s.get("vol_20d_ann_pct"), "pct", False)],
            ["Beta", f2(i.get("beta"))]]
    out.append(table(["Signal", "Value"], rows))
    if f:
        cz = []
        for k in ("analyst_upside", "momentum_12_1", "customer_spillover", "quality", "llm_conviction", "target_revision", "insider_bonus"):
            v = fnum(f.get(k))
            if v is not None:
                cz.append([k.replace("_", " "), f"{v:+.2f}"])
        comp = fnum(f.get("composite"))
        out += ["", f"**Composite z-score: {comp:+.2f}**" + (f" (rank {D.rank[me][0]}/{D.rank[me][1]})" if me in D.rank else ""), ""]
        out.append(table(["Factor", "z-score"], cz))
        if f.get("data_gaps"):
            out += ["", f"Data gaps: {f['data_gaps']}"]
    sec = D.sec.get(me)
    out += ["", "### Insiders and filings (SEC)", ""]
    if sec:
        ins = sec.get("insider") or {}
        if ins:
            out.append(f"- Insider (last {ins.get('window_days', 90)}d): {ins.get('buy_count', 0)} buys ({money(ins.get('buy_value'))}), "
                       f"{ins.get('sell_count', 0)} sells ({money(ins.get('sell_value'))}), net {money(ins.get('net_value'))}"
                       + ("; **cluster buy**" if ins.get("cluster_buy") else "") + ".")
        for r in (sec.get("recent_8k") or [])[:5]:
            out.append(f"- 8-K {r.get('date')}: items {', '.join(r.get('items', []))}" + (f" — flags: {', '.join(r['flags'])}" if r.get("flags") else ""))
        if sec.get("flags"):
            out.append(f"- Flags: {', '.join(sec['flags'])}")
        cc = [c for c in (sec.get("customer_concentration") or []) if c.get("snippet")][:2]
        for c in cc:
            out.append(f"- Customer concentration ({c.get('percent')}%): {clip(c['snippet'], 220)}")
        if not ins and not sec.get("recent_8k") and not cc:
            out.append("- Nothing notable.")
    else:
        out.append("- No SEC data (non-US filer or pending).")
    ev = D.events.get(me) or {}
    out += ["", "### Earnings and events", ""]
    if ev.get("next_earnings"):
        out.append(f"- Next earnings: **{ev['next_earnings']}** (in {ev.get('days_to_earnings', '?')} days)")
    if ev.get("last_earnings"):
        out.append(f"- Last earnings: {ev['last_earnings']}, EPS surprise {spct(ev.get('eps_surprise_pct'))}")
    if ev.get("ex_dividend"):
        out.append(f"- Ex-dividend: {ev['ex_dividend']}")
    if not ev:
        out.append("- No event data.")
    nw = (D.news.get(me) or [])[:3]
    out += ["", "### Latest headlines", ""]
    if nw:
        for n in nw:
            t = clip(n.get("title")).replace("[", "(").replace("]", ")")
            out.append(f"- [{t}]({n.get('link')}) — {n.get('publisher', '')}, {str(n.get('published', ''))[:10]}")
    else:
        out.append("- None in the last 7 days.")
    return "\n".join(out)


FOOTER = f"*Generated by ops/build_obsidian.py from stock-network data, {TODAY}. Simulated portfolio, not investment advice.*"


# ----------------------------------------------------- linked (outside) notes
def outside_header(me, D):
    name = D.name(me)
    info = (D.exp_cache.get(me) or {}).get("info") or {}
    parts = [f"Not in TECH100; expansion candidate."]
    if info.get("sector"):
        parts.append(f"{info.get('sector')} · {info.get('industry', '')}")
    if info.get("marketCap"):
        parts.append(f"market cap {money(info['marketCap'])}")
    if info.get("currentPrice"):
        parts.append(f"price {price(info['currentPrice'])}")
    lines = [f"# {me} — {name}", "", " · ".join(parts)]
    why = D.rejected.get(me)
    if why:
        lines += ["", f"Not added to the universe: {why}."]
    f = D.features.get(me)
    if f and fnum(f.get("composite")) is not None:
        lines += ["", f"Composite score {fnum(f['composite']):+.2f}."]
    else:
        lines += ["", "No composite score (not in the scored universe)."]
    ec = D.ec.get(me, {})
    ln = ec.get("linked_universe_tickers") or []
    if ln:
        lines += ["", f"Linked to {len(ln)} TECH100 companies: " + ", ".join(link(t) for t in ln) + "."]
    return "\n".join(lines)


def outside_frontmatter(me, D):
    info = (D.exp_cache.get(me) or {}).get("info") or {}
    return "\n".join([
        "# stocknet:begin frontmatter", f"ticker: {yq(me)}", f"company: {yq(D.name(me))}",
        f"sector: {yq(info.get('sector'))}", f"industry: {yq(info.get('industry'))}",
        "in_tech100: false", "expansion_candidate: true",
        "tags: [expansion-candidate]", f"updated: {yq(TODAY)}", "# stocknet:end frontmatter"])


# --------------------------------------------------------------- note assembly
def wrap(name, body):
    return f"<!-- stocknet:begin {name} -->\n{body}\n<!-- stocknet:end {name} -->"


def block_re(name):
    if name == "frontmatter":
        return re.compile(r"# stocknet:begin frontmatter\n.*?# stocknet:end frontmatter", re.S)
    return re.compile(rf"<!-- stocknet:begin {name} -->\n.*?<!-- stocknet:end {name} -->", re.S)


def extract_deep(text):
    m = re.search(r"^## Deep Analysis\s*\n", text, re.M)
    if not m:
        return None
    rest = text[m.end():]
    end = re.search(r"^## Related Companies|^## Network Metadata", rest, re.M)
    body = rest[: end.start()] if end else rest
    body = re.sub(r"\n---\s*\n\*Generated by Stock Network Bot\*\s*$", "", body.rstrip()) .strip()
    return body or None


def tail_sections(text):
    """Preserved free text for a fresh-from-migration note."""
    return ""


KEEP = set()
FILLER_RE = re.compile(r"\b(TBD|to be determined|lorem ipsum|placeholder)\b|:\s*(N/A|n/a|unknown|none|-)\s*$", re.I)


def unlink_stale(text):
    """Turn [[X]] into plain X when no note X exists (archived company notes)."""
    if not KEEP:
        return text
    pat = r"\[\[([^\]|#\n]+)(?:[|#][^\]\n]*)?\]\]"
    return re.sub(pat, lambda m: m.group(0) if m.group(1).strip() in KEEP else m.group(1).strip(), text)


def split_unmanaged(old):
    """For a note without stocknet markers: (stocky_notes_body, archived_other_content).
    Fabricated filler lines (TBD / placeholders) are dropped; other content is demoted and kept."""
    if not old:
        return "", ""
    t = old.replace("\r\n", "\n")
    t = re.sub(r"\A---\n.*?\n---\n", "", t, count=1, flags=re.S)
    stocky = ""
    m = re.search(r"^## Stocky notes[ \t]*\n", t, re.M)
    if m:
        rest = t[m.end():]
        nxt = re.search(r"^## (?!#)", rest, re.M)
        stocky = (rest[: nxt.start()] if nxt else rest).strip()
        t = t[: m.start()] + (rest[nxt.start():] if nxt else "")
    lines = []
    for ln in t.split("\n"):
        if re.match(r"^# [^#]", ln) and not lines:
            continue  # old title
        if FILLER_RE.search(ln):
            continue
        h = re.match(r"^(#+) (.*)", ln)
        if h:
            ln = "#" * min(6, len(h.group(1)) + 3) + " " + h.group(2)
        lines.append(ln)
    body = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
    body = re.sub(r"\n?---\s*\n\*Generated by Stock Network Bot\*\s*$", "", body).strip()
    body = unlink_stale(body)
    prose = re.sub(r"^#+ .*$", "", body, flags=re.M)
    if len(re.sub(r"\s+", "", prose)) < 60:
        body = ""
    return stocky, body


# stocky's append-only enrichment sections ("### New data collected — YYYY-MM-DD", any heading level 2-4), up to the
# next heading or stocknet marker
ENRICH_RE = re.compile(r"^#{2,4} New data collected\b.*?(?=^#{1,4} |<!-- stocknet:|\Z)", re.M | re.S | re.I)


def apply_blocks(existing, blocks):
    """blocks: ordered dict name -> text (without markers for frontmatter handled separately)."""
    if existing is None or "stocknet:begin" not in existing:
        parts = ["---", blocks["frontmatter"], "---", ""]
        for n in BLOCKS[1:]:
            if n in blocks:
                parts += [wrap(n, blocks[n]), ""]
        text = "\n".join(parts)
        stocky, archived = split_unmanaged(existing)
        extra = ["## Stocky notes", ""]
        if stocky:
            extra += [stocky, ""]
        if archived:
            extra += [f"### Archived stocky content ({TODAY})", "", archived, ""]
        if not stocky and not archived:
            extra += [""]
        return text + "\n" + "\n".join(extra)
    text = existing
    am = re.search(r"^### Archived stocky content", text, re.M)
    if am:
        text = text[: am.start()] + unlink_stale(text[am.start():])
    # frontmatter
    if block_re("frontmatter").search(text):
        text = block_re("frontmatter").sub(lambda m: blocks["frontmatter"], text, count=1)
    else:
        text = "---\n" + blocks["frontmatter"] + "\n---\n" + re.sub(r"\A---\n.*?\n---\n", "", text, count=1, flags=re.S)
    rescued = []
    for idx, n in enumerate(BLOCKS[1:], 1):
        if n not in blocks:
            continue
        w = wrap(n, blocks[n])
        rx = block_re(n)
        m0 = rx.search(text)
        if m0:
            # stocky's dated enrichment sections must never be lost: if one was written inside a managed
            # block, move it out (to the end of the note) before the block is regenerated
            rescued += [x.group(0).strip() for x in ENRICH_RE.finditer(m0.group(0))]
            text = rx.sub(lambda m: w, text, count=1)
        else:  # insert before the next existing managed block, else at end
            pos = None
            for later in BLOCKS[idx + 1:]:
                m = re.search(rf"<!-- stocknet:begin {later} -->", text)
                if m:
                    pos = m.start()
                    break
            if pos is None:
                text = text.rstrip("\n") + "\n\n" + w + "\n"
            else:
                text = text[:pos] + w + "\n\n" + text[pos:]
    if rescued:
        if not re.search(r"^## Stocky notes", text, re.M):
            text = text.rstrip("\n") + "\n\n## Stocky notes\n"
        text = text.rstrip("\n") + "\n\n" + "\n\n".join(rescued) + "\n"
    return text


class Stats:
    created = updated = unchanged = 0
    archived = []
    linked_new = linked_upd = 0


def write_note(path, new, st, dry):
    new = index_label(new)
    old = read(path) if os.path.exists(path) else None
    if old == new:
        st.unchanged += 1
        return "unchanged"
    if not dry:
        write(path, new)
    if old is None:
        st.created += 1
        return "created"
    st.updated += 1
    return "updated"


# ------------------------------------------------------------ vault operations
def backup(vault, ts):
    dest = os.path.join(vault, f"_backup_stocknet_{ts}")
    os.makedirs(dest, exist_ok=True)
    src = os.path.join(vault, "stock-network")
    if os.path.isdir(src):
        shutil.copytree(src, os.path.join(dest, "stock-network"),
                        ignore=shutil.ignore_patterns("_archive"), dirs_exist_ok=True)
    root = os.path.join(dest, "root")
    for n in ("ADBE.md", "CDW.md", "SMTC.md", "Network Correlations.md"):
        p = os.path.join(vault, n)
        if os.path.exists(p):
            os.makedirs(root, exist_ok=True)
            shutil.copy2(p, os.path.join(root, n))
    return dest


def update_app_json(vault, dry):
    p = os.path.join(vault, ".obsidian", "app.json")
    cfg = {}
    if os.path.exists(p):
        try:
            cfg = json.loads(read(p) or "{}")
        except Exception:
            cfg = {}
    flt = list(cfg.get("userIgnoreFilters") or [])
    changed = False
    for f in ("_backup_stocknet", "stock-network/_archive"):
        if f not in flt:
            flt.append(f)
            changed = True
    cfg["userIgnoreFilters"] = flt
    if changed and not dry:
        write(p, json.dumps(cfg, indent=2, ensure_ascii=False) + "\n")
    return changed


def safe_move(src, dst_dir):
    os.makedirs(dst_dir, exist_ok=True)
    dst = os.path.join(dst_dir, os.path.basename(src))
    if os.path.exists(dst):
        b, e = os.path.splitext(dst)
        dst = f"{b}.{dt.datetime.now().strftime('%H%M%S')}{e}"
    shutil.move(src, dst)


def archive(vault, D, st, dry):
    keep = D.uset | set(D.ec) | {x for e in D.edges for x in (e["from"], e["to"])}
    cdir = os.path.join(vault, "stock-network", "companies")
    for p in sorted(glob.glob(os.path.join(cdir, "*.md"))):
        t = os.path.splitext(os.path.basename(p))[0]
        if t not in keep:
            st.archived.append(t)
            if not dry:
                safe_move(p, os.path.join(vault, "stock-network", "_archive", "companies"))
    for n in ("ADBE.md", "CDW.md", "SMTC.md", "Network Correlations.md"):
        p = os.path.join(vault, n)
        if os.path.isfile(p) and os.path.getsize(p) == 0:
            st.archived.append("root/" + n)
            if not dry:
                safe_move(p, os.path.join(vault, "stock-network", "_archive", "root"))


# --------------------------------------------------------------- index / plan
def tech100_note(D):
    ix = D.index
    r = ix.get("returns_pct") or {}
    L = ["---", "# stocknet:begin frontmatter", 'title: "TECH100"', "tags: [tech100, index]", f"updated: {yq(TODAY)}",
         "# stocknet:end frontmatter", "---", "",
         "# TECH100 index", "",
         ix.get("description", "Equal-weight index of the tracked universe."), "",
         f"- Level: **{ix.get('last_level', 'n/a')}** (base {ix.get('base', 100)} on {ix.get('base_date', 'n/a')}, as of {ix.get('last_date', 'n/a')})",
         "- Returns: " + " · ".join(f"{k} {spct(v)}" for k, v in r.items()),
         f"- Constituents: {ix.get('n_constituents_latest', len(D.universe))} of {ix.get('n_universe', len(D.universe))}",
         f"- Current plan: [[Current plan]]", "", "## Constituents by sector", ""]
    bysec = {}
    for t in D.universe:
        bysec.setdefault(D.info(t).get("sector") or "Other", []).append(t)
    for sec in sorted(bysec, key=lambda s: -len(bysec[s])):
        L.append(f"### {sec} ({len(bysec[sec])})")
        L.append("")
        L.append(" · ".join(f"{link(t)}" for t in sorted(bysec[sec])))
        L.append("")
    L += ["## Expansion waves", ""]
    for w in D.adds.get("waves", []):
        L.append(f"- {w.get('date')} — {w.get('source')}: " + ", ".join(link(t) for t in w.get("tickers", [])))
    L += ["", f"## Expansion candidates outside TECH100 ({len(D.outside)})", "",
          " · ".join(link(t) for t in D.outside), "", FOOTER, ""]
    return "\n".join(L)


def plan_note(D):
    p = D.plan
    L = ["---", "# stocknet:begin frontmatter", 'title: "Current plan"', "tags: [plan, simulated]",
         f"month: {yq(p.get('month'))}", f"updated: {yq(TODAY)}", "# stocknet:end frontmatter", "---", "",
         f"# Current plan — {p.get('month', 'n/a')} (SIMULATED)", "",
         f"Capital ${p.get('capital', 0):,.0f}, invested ${p.get('invested', 0):,.0f}, cash ${p.get('cash', 0):,.2f}; as of {p.get('asof')}.",
         f"Full report (project file): `monthly_recommendations/{p.get('month')}.md`; vault copy: [[{p.get('month')}]]. Index: [[TECH100]].", ""]
    if p.get("rationale"):
        L += ["## Rationale", "", clip(p["rationale"]), ""]
    L += ["## Positions", ""]
    rows = []
    for x in sorted(p.get("positions", []), key=lambda x: -x.get("weight", 0)):
        t = x["ticker"]
        rows.append([link(t), f"{x.get('actual_weight', x['weight']) * 100:.1f}%", f"${x.get('dollars', 0):,.0f}", x.get("shares"),
                     price(x.get("entry_price")), f"{(x.get('conviction') or 0):+.2f}", f"{(x.get('composite') or 0):+.2f}",
                     D.cluster_of.get(t, ""), clip(x.get("thesis"), 260)])
    L.append(table(["Ticker", "Weight", "$", "Shares", "Entry", "Conviction", "Composite", "Cluster", "Thesis"], rows))
    ex = p.get("excluded_by_conviction") or []
    if ex:
        L += ["", "## Excluded by conviction", ""]
        L += [f"- {link(x['ticker'])} ({(x.get('conviction') or 0):+.2f}): {x.get('reason', '')}" for x in ex]
    dv = p.get("diversification") or {}
    if dv:
        L += ["", "## Clusters and diversification", "",
              f"Mean pairwise correlation {dv.get('mean_pairwise_corr', 0):.2f}; {dv.get('n_clusters_held')} clusters held; "
              f"cluster cap {pct(dv.get('cluster_cap_used'))} ({'OK' if dv.get('cluster_cap_ok') else 'breached'}).", ""]
        held = {}
        for x in p.get("positions", []):
            held.setdefault(str(x.get("cluster")), []).append(x["ticker"])
        for cid, w in (dv.get("cluster_weights") or {}).items():
            L.append(f"- Cluster {cid}: {w * 100:.1f}% — held: " + (", ".join(link(t) for t in held.get(str(cid), [])) or "none"))
    rf = p.get("risk_flags") or []
    if rf:
        L += ["", "## Risk flags", ""]
        for x in rf:
            L.append(f"- **{x.get('type')}**" + (f" ({link(x['ticker'])})" if x.get("ticker") else "") + f": {x.get('detail', '')}")
    wl = p.get("watchlist") or []
    if wl:
        L += ["", "## Watchlist", ""]
        for x in wl:
            what = re.sub(r"\b([A-Z]{1,5}(?:\.[A-Z])?)\b(?=[: ])", lambda m: link(m.group(1)) if m.group(1) in D.uset else m.group(1), x.get("what", ""), count=1)
            L.append(f"- {x.get('when')}: {what}")
    for key, title in (("top_buys", "Top buys"), ("avoid", "Avoid")):
        xs = p.get(key) or []
        if xs:
            L += ["", f"## {title}", ""]
            L += [f"- {link(x['ticker'])} ({(x.get('composite') or 0):+.2f}): {clip(x.get('reason'), 300)}" for x in xs]
    L += ["", FOOTER, ""]
    return "\n".join(L)


def linkify_plan_md(text, D):
    def sub(m):
        t = m.group(2)
        return f"{m.group(1)}{link(t)}{m.group(3)}" if t in D.uset else m.group(0)
    return re.sub(r"^(\| )([A-Z][A-Z0-9.]{0,6})( \|)", sub, text, flags=re.M)


def monthly_notes(vault, D, st, dry):
    mdir = os.path.join(vault, "stock-network", "monthly_recommendations")
    months = []
    for p in sorted(glob.glob(os.path.join(ROOT, "monthly_recommendations", "20??-??.md"))):
        m = os.path.splitext(os.path.basename(p))[0]
        months.append(m)
        body = linkify_plan_md(read(p), D)
        header = (f"---\n# stocknet:begin frontmatter\ntags: [plan, simulated]\nmonth: {yq(m)}\n# stocknet:end frontmatter\n---\n\n"
                  f"> Copy of project file `monthly_recommendations/{m}.md`. See [[Current plan]] and [[TECH100]].\n\n")
        write_note(os.path.join(mdir, f"{m}.md"), header + body, st, dry)
    rp = os.path.join(mdir, "README.md")
    if os.path.exists(rp):
        t = read(rp)
        lst = "\n".join(f"- [[{m}]]" for m in reversed(months)) or "- (none yet)"
        blk = f"<!-- stocknet:begin index -->\n{lst}\n<!-- stocknet:end index -->"
        t = re.sub(r"<!-- Monthly report files will appear here.*?-->\n<!-- - \[\[2026-12\]\] -->", lambda m: blk, t, flags=re.S)
        if "stocknet:begin index" in t:
            t = re.sub(r"<!-- stocknet:begin index -->.*?<!-- stocknet:end index -->", lambda m: blk, t, flags=re.S)
        else:
            t = t.rstrip("\n") + "\n\n" + blk + "\n"
        if "[[Current plan]]" not in t:
            t = t.rstrip("\n") + "\n\nActive plan: [[Current plan]]\n"
        write_note(rp, t, st, dry)
    dp = os.path.join(vault, "stock-network", "dashboards", "network_dashboard.md")
    if os.path.exists(dp):
        t = read(dp)
        t2 = t.replace("[[monthly_recommendations/README]]", "[[stock-network/monthly_recommendations/README|Monthly recommendations]]")
        if t2 != t:
            write_note(dp, t2, st, dry)


# ----------------------------------------------------------------- link audit
LINK_RE = re.compile(r"\[\[([^\]\n]+?)\]\]")


def audit(vault):
    names, paths = set(), set()
    files = []
    for dp, dn, fn in os.walk(vault):
        rel = os.path.relpath(dp, vault).replace("\\", "/")
        if rel.startswith("_backup") or rel.startswith(".obsidian") or rel.startswith("stock-network/_archive"):
            dn[:] = []
            continue
        for f in fn:
            full = os.path.join(dp, f)
            r = os.path.relpath(full, vault).replace("\\", "/")
            paths.add(r)
            names.add(os.path.splitext(f)[0] if f.endswith(".md") else f)
            if f.endswith(".md"):
                files.append((r, full))
    miss = {}
    for r, full in files:
        for m in LINK_RE.findall(read(full)):
            tgt = m.split("|")[0].split("#")[0].strip()
            if not tgt:
                continue
            ok = tgt in names or tgt.split("/")[-1] in names and "/" not in tgt
            if not ok and "/" in tgt:
                cand = tgt if tgt.endswith(".md") else tgt + ".md"
                ok = any(p == cand or p.endswith("/" + cand) for p in paths)
            if not ok:
                miss.setdefault(tgt, []).append(r)
    return miss


# ------------------------------------------------------------------------ main
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--vault", default=DEFAULT_VAULT)
    ap.add_argument("--no-backup", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    vault = os.path.abspath(a.vault)
    D = Data()
    st = Stats()
    ts = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    if not D.universe:
        sys.exit("universe.json empty/missing; aborting")
    if not a.no_backup and not a.dry_run:
        print("backup ->", backup(vault, ts))
    print("app.json updated:", update_app_json(vault, a.dry_run))
    archive(vault, D, st, a.dry_run)

    KEEP.update(set(D.universe) | set(D.outside) | {"Current plan", "TECH100"})
    cdir = os.path.join(vault, "stock-network", "companies")
    pending = 0
    for t in D.universe:
        F, C = load_fund(t)
        if not F and not C:
            pending += 1
        blocks = {
            "frontmatter": frontmatter_text(t, D, C),
            "header": header_block(t, D),
            "relationships": relationships_block(t, D),
            "classical": classical_block(t, D, F, C),
            "signals": signals_block(t, D),
            "footer": FOOTER,
        }
        p = os.path.join(cdir, f"{t}.md")
        old = read(p) if os.path.exists(p) else None
        write_note(p, apply_blocks(old, blocks), st, a.dry_run)
    for t in D.outside:
        blocks = {"frontmatter": outside_frontmatter(t, D), "header": outside_header(t, D),
                  "relationships": relationships_block(t, D, outside=True), "footer": FOOTER}
        p = os.path.join(cdir, f"{t}.md")
        old = read(p) if os.path.exists(p) else None
        r = write_note(p, apply_blocks(old, blocks), st, a.dry_run)
        if r == "created":
            st.linked_new += 1
        elif r == "updated":
            st.linked_upd += 1
    base = os.path.join(vault, "stock-network")
    write_note(os.path.join(base, "TECH100.md"), tech100_note(D), st, a.dry_run)
    write_note(os.path.join(base, "Current plan.md"), plan_note(D), st, a.dry_run)
    monthly_notes(vault, D, st, a.dry_run)

    miss = audit(vault)
    print("\n=== summary ===")
    print(f"universe notes: {len(D.universe)}; linked-company notes: {len(D.outside)} (new {st.linked_new}, updated {st.linked_upd})")
    print(f"created {st.created}, updated {st.updated}, unchanged {st.unchanged}")
    print(f"archived {len(st.archived)}: {', '.join(st.archived[:12])}{' ...' if len(st.archived) > 12 else ''}")
    print(f"classical analysis pending for {pending} of {len(D.universe)} tickers")
    print(f"unresolved links remaining: {sum(len(v) for v in miss.values())} ({len(miss)} targets)")
    for k, v in list(miss.items())[:20]:
        print("  ", k, "<-", sorted(set(v))[:3])


if __name__ == "__main__":
    main()
