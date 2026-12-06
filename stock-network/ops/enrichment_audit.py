#!/usr/bin/env python3
"""Daily correction of stocky's "New data collected" enrichment sections in the Obsidian vault.

  python ops/enrichment_audit.py worklist [--out FILE]
      Every enrichment section not yet verified (by content hash, raw_data/enrichment_ledger.json), with the
      company's identity and our reference numbers, so a verifier can check each fact. JSON to stdout or FILE.
  python ops/enrichment_audit.py apply FILE [--dry-run]
      FILE = {"corrections": [{"ticker", "hash", "corrected_markdown", "removed": [...], "link_proposals": [...]}]}
      For each: archive the original section (vault _archive/enrichment_originals/), replace it in the note with the
      corrected markdown (only if the original text is still there, untouched), mark the corrected text verified,
      and queue relationship proposals in raw_data/enrichment_link_queue.json for the pipeline.
  python ops/enrichment_audit.py status
Only stocky's dated sections under "## Stocky notes" are ever changed; generated blocks and other text are untouched.
"""
import argparse, hashlib, json, re, sys
from datetime import date, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RAW = ROOT / "raw_data"
VAULT = Path(r"C:\Users\David\Documents\Obsidian Vault\stock-network")
NOTES = VAULT / "companies"
ARCH = VAULT / "_archive" / "enrichment_originals"
LEDGER = RAW / "enrichment_ledger.json"
QUEUE = RAW / "enrichment_link_queue.json"
HEAD_RE = re.compile(r"^(#{2,4})\s+New data collected\b.*$", re.I | re.M)
ANY_HEAD = re.compile(r"^(#{1,6})\s", re.M)


def load(p, default):
    try:
        return json.loads(Path(p).read_text(encoding="utf-8"))
    except Exception:
        return default


def save(p, obj):
    Path(p).write_text(json.dumps(obj, indent=2, ensure_ascii=False), encoding="utf-8")


def h(text):
    return hashlib.sha1(text.strip().encode("utf-8")).hexdigest()[:16]


def sections(text):
    """Enrichment sections: heading of level L through the next heading of level <= L (or a stocknet marker / EOF)."""
    out = []
    for m in HEAD_RE.finditer(text):
        lvl = len(m.group(1))
        end = len(text)
        for n in ANY_HEAD.finditer(text, m.end()):
            if len(n.group(1)) <= lvl:
                end = n.start()
                break
        mk = text.find("<!-- stocknet:", m.end())
        if 0 <= mk < end:
            end = mk
        out.append((m.start(), end, text[m.start():end].rstrip()))
    return out


def reference(t):
    st = (load(ROOT / "status.json", {}).get("tickers") or {}).get(t, {})
    fu = load(RAW / "fundamentals" / f"{t}.json", {})
    v = fu.get("valuation") or {}
    return {"company": st.get("company") or (fu.get("profile") or {}).get("name"),
            "sector": st.get("sector"), "industry": st.get("industry"),
            "price": st.get("price"), "market_cap": st.get("market_cap"),
            "analyst_target_mean": (st.get("analyst") or {}).get("target_mean"),
            "fundamentals_as_of": fu.get("as_of"), "pe_ttm": v.get("pe_ttm"), "ev_ebitda": v.get("ev_ebitda"),
            "ttm_revenue_fin_ccy": (fu.get("ttm") or {}).get("revenue"), "financial_currency": fu.get("financial_currency")}


def worklist(a):
    ledger = load(LEDGER, {"verified": {}})
    uni = set(load(RAW / "universe.json", {}).get("tickers", []))
    items = []
    for p in sorted(NOTES.glob("*.md")):
        t = p.stem
        text = p.read_text(encoding="utf-8", errors="replace")
        sn = text.find("\n## Stocky notes")
        for s, e, sec in sections(text):
            hh = h(sec)
            if hh in ledger["verified"]:
                continue
            flags = []
            if not re.search(r"\d{4}-\d{2}-\d{2}", sec.splitlines()[0]):
                flags.append("heading has no YYYY-MM-DD date")
            bullets = [l for l in sec.splitlines()[1:] if l.strip().startswith(("-", "*", "|"))]
            unsourced = [l for l in bullets if "source" not in l.lower() and not l.strip().startswith("|")]
            if unsourced:
                flags.append(f"{len(unsourced)} bullet(s) without a Source")
            if re.search(r"^#{3,6}\s", sec[sec.find("\n") + 1:], re.M):
                flags.append("sub-headings inside the section")
            if "|" in sec:
                flags.append("table inside the section")
            if sn < 0 or s < sn:
                flags.append("not under '## Stocky notes'")
            if t not in uni:
                flags.append("ticker not in the universe")
            already = [x[2] for x in sections(text) if h(x[2]) in ledger["verified"]]
            items.append({"ticker": t, "hash": hh, "note": str(p), "flags": flags, "reference": reference(t),
                          "section_markdown": sec,
                          # facts already verified in this note: drop repeats, mark updates ("updates <date>")
                          "already_verified_in_note": already})
    out = {"generated": datetime.now().isoformat(timespec="seconds"), "n": len(items), "items": items}
    txt = json.dumps(out, indent=2, ensure_ascii=False)
    if a.out:
        Path(a.out).write_text(txt, encoding="utf-8")
        print(f"worklist: {len(items)} unverified sections in {len({i['ticker'] for i in items})} notes -> {a.out}")
    else:
        sys.stdout.reconfigure(encoding="utf-8")
        print(txt)


def apply(a):
    corr = load(a.file, {}).get("corrections", [])
    ledger = load(LEDGER, {"verified": {}})
    queue = load(QUEUE, {"proposals": []})
    today = date.today().isoformat()
    ARCH.mkdir(parents=True, exist_ok=True)
    done, skipped = [], []
    for c in corr:
        t, hh, new = c["ticker"].upper(), c["hash"], c.get("corrected_markdown", "").strip()
        p = NOTES / f"{t}.md"
        if not p.exists():
            skipped.append(f"{t}: note missing")
            continue
        text = p.read_text(encoding="utf-8", errors="replace")
        hit = [(s, e, sec) for s, e, sec in sections(text) if h(sec) == hh]
        if not hit:
            skipped.append(f"{t}: section {hh} changed or gone since the worklist (left for next run)")
            continue
        s, e, sec = hit[0]
        if new and not HEAD_RE.match(new):
            skipped.append(f"{t}: corrected text must start with a '### New data collected — DATE' heading")
            continue
        if not a.dry_run:
            (ARCH / f"{t}_{today}_{hh}.md").write_text(
            f"# {t} — original stocky section, replaced by the daily correction job on {today}\n\n"
            f"Removed facts: {json.dumps(c.get('removed', []), ensure_ascii=False)}\n\n{sec}\n", encoding="utf-8")
        # plain prose lines inside stocky's section (not bullets/headings/tables) may be David's own notes:
        # never drop them; keep them verbatim right after the corrected section
        prose = [ln for ln in sec.splitlines()[1:] if ln.strip() and not re.match(r"\s*([-*+|#>]|\d+\.)", ln)]
        keep = ("\n".join(prose) + "\n\n") if prose else ""
        new_text = text[:s] + (new + "\n\n" if new else "") + keep + text[e:].lstrip("\n")
        if not a.dry_run:
            p.write_text(new_text, encoding="utf-8")
            if new:
                ledger["verified"][h(new)] = {"ticker": t, "verified": today, "replaced": hh}
            ledger.setdefault("replaced", {})[hh] = {"ticker": t, "date": today, "removed": c.get("removed", [])}
            for lp in c.get("link_proposals", []) or []:
                queue["proposals"].append({**lp, "from_ticker": t, "queued": today})
        done.append(t)
    if not a.dry_run:
        save(LEDGER, ledger)
        save(QUEUE, queue)
    print(f"applied {len(done)}: {' '.join(done)}" + (" (dry run)" if a.dry_run else ""))
    for s_ in skipped:
        print("skipped " + s_)


DATE_RE = re.compile(r"(\d{4}-\d{2}-\d{2})")


def organize(a):
    """Reorder (never rewrite) each note's '## Stocky notes' area: David's own lines and other free text first, then
    the dated enrichment sections newest first, each labelled verified / awaiting verification. Also writes the vault
    page 'Enrichment log.md'."""
    ledger = load(LEDGER, {"verified": {}})
    uni = set(load(RAW / "universe.json", {}).get("tickers", []))
    rows, changed = [], 0
    for p in sorted(NOTES.glob("*.md")):
        t = p.stem
        text = p.read_text(encoding="utf-8", errors="replace")
        m = re.search(r"^## Stocky notes[ \t]*$", text, re.M)
        if not m:
            continue
        head, area = text[: m.end()], text[m.end():]
        secs = sections(area)
        if not secs:
            continue
        rest, last = [], 0
        for s, e, _ in secs:
            rest.append(area[last:s])
            last = e
        rest.append(area[last:])
        free = re.sub(r"\n{3,}", "\n\n", "".join(rest)).strip()
        items = []
        for _, _, sec in secs:
            first, body = (sec.split("\n", 1) + [""])[:2]
            ver = h(sec) in ledger["verified"]
            first = re.sub(r"\s*\((verified by Claude [^)]*|awaiting verification)\)\s*$", "", first.strip())
            m2 = re.search(r"verified by Claude (\d{4}-\d{2}-\d{2})", sec.split("\n", 1)[0])
            label = f" (verified by Claude {m2.group(1)})" if (ver and m2) else (" (verified by Claude)" if ver else " (awaiting verification)")
            d = DATE_RE.search(first)
            items.append((d.group(1) if d else "0000-00-00", ver, first + label, body.strip("\n"), sec))
        items.sort(key=lambda x: x[0], reverse=True)
        blocks = [f"{first}\n{body}".rstrip() for _, _, first, body, _ in items]
        new_area = "\n\n" + ((free + "\n\n") if free else "") + "\n\n".join(blocks) + "\n"
        new_text = head + new_area
        rows.append({"ticker": t, "tracked": t in uni, "sections": len(items),
                     "verified": sum(1 for x in items if x[1]), "pending": sum(1 for x in items if not x[1]),
                     "latest": items[0][0], "bullets": sum(x[3].count("\n- ") + x[3].startswith("- ") for x in items)})
        if new_text != text and not a.dry_run:
            # relabelling changes the verified text's hash: carry the ledger entry over to the relabelled version
            for _, ver, first, body, sec in items:
                if ver:
                    nh = h(f"{first}\n{body}")
                    if nh not in ledger["verified"]:
                        ledger["verified"][nh] = dict(ledger["verified"][h(sec)], relabelled=True)
            p.write_text(new_text, encoding="utf-8")
            changed += 1
    if not a.dry_run:
        save(LEDGER, ledger)
        lines = ["# Enrichment log", "",
                 f"Data the stocky agent collected and Claude's daily correction job verified. Updated {datetime.now():%Y-%m-%d %H:%M}.",
                 "Each company note keeps these under **Stocky notes**, newest first. Originals of corrected sections: `_archive/enrichment_originals/`.", "",
                 f"- Notes with collected data: {len(rows)} ({sum(r['tracked'] for r in rows)} tracked companies)",
                 f"- Sections: {sum(r['sections'] for r in rows)} ({sum(r['verified'] for r in rows)} verified, {sum(r['pending'] for r in rows)} awaiting verification)", "",
                 "| Company | Sections | Verified | Awaiting | Latest collection | Facts |", "|---|---|---|---|---|---|"]
        for r in sorted(rows, key=lambda r: (r["latest"], r["ticker"]), reverse=True):
            lines.append(f"| [[{r['ticker']}]]{'' if r['tracked'] else ' (not tracked)'} | {r['sections']} | {r['verified']} | "
                         f"{r['pending']} | {r['latest']} | {r['bullets']} |")
        (VAULT / "Enrichment log.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"organize: {len(rows)} notes with enrichment, {changed} reordered/relabelled" + (" (dry run)" if a.dry_run else ""))


def status(_a):
    ledger = load(LEDGER, {"verified": {}})
    q = load(QUEUE, {"proposals": []})
    print(f"verified sections: {len(ledger['verified'])}; replaced originals: {len(ledger.get('replaced', {}))}; "
          f"queued link proposals: {len(q['proposals'])}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    sp = ap.add_subparsers(dest="cmd", required=True)
    w = sp.add_parser("worklist"); w.add_argument("--out")
    ap_ = sp.add_parser("apply"); ap_.add_argument("file"); ap_.add_argument("--dry-run", action="store_true")
    sp.add_parser("status")
    o = sp.add_parser("organize"); o.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    {"worklist": worklist, "apply": apply, "status": status, "organize": organize}[a.cmd](a)
