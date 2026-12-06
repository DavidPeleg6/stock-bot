#!/usr/bin/env python3
"""Pull relationship evidence straight from a company's latest annual filing (10-K, or 20-F for foreign filers).

Prints the paragraphs of the filing that mention customers, suppliers, competitors, distributors, foundries,
concentration percentages or tracked counterparties, so researchers cite the filing itself instead of
web-search snippets. Cached in raw_data/sec_cache/excerpts/<T>.txt (30 days).

Usage: python collectors/filing_excerpts.py TICKER [--max-chars 30000] [--names "Nvidia,Apple"]
"""
import argparse, os, re, sys, time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CACHE = ROOT / "raw_data" / "sec_cache" / "excerpts"
IDENTITY = os.environ.get("SEC_IDENTITY") or "StockNetwork Research Bot research-bot@example.com"
KEYWORDS = re.compile(
    r"(customer|supplier|vendor|competit|distributor|foundr|contract manufactur|sole source|single source|"
    r"% of (?:our |total |net )?(?:revenue|sales)|percent of (?:our |total |net )?(?:revenue|sales)|"
    r"accounted for|largest|partner|OEM|hyperscal|reseller|wafer|licens)", re.I)


def excerpts(ticker, max_chars, names):
    from edgar import Company, set_identity
    set_identity(IDENTITY)
    co = Company(ticker)
    filing = None
    for form in ("10-K", "20-F", "40-F"):
        fl = co.get_filings(form=form)
        if fl is not None and len(fl):
            filing = fl.latest(1)
            break
    if filing is None:
        return f"# {ticker}: no 10-K/20-F/40-F on EDGAR (non-SEC filer); use the company's annual report.\n"
    text = filing.text() or ""
    paras = [p.strip() for p in re.split(r"\n\s*\n", text) if len(p.strip()) > 80]
    name_re = re.compile("|".join(re.escape(n) for n in names), re.I) if names else None
    boiler = re.compile(r"forward-looking|safe harbor|trademarks and trade names|Private Securities Litigation", re.I)
    pctre = re.compile(r"\d{1,2}(?:\.\d)?\s?%|percent")
    scored = []
    for i, p in enumerate(paras):
        if boiler.search(p):
            continue
        hits = len(KEYWORDS.findall(p))
        named = len(name_re.findall(p)) if name_re else 0
        if not hits and not named:
            continue
        caps = len(re.findall(r"[A-Z][a-zA-Z&]+(?: [A-Z][a-zA-Z&]+)*(?:,? Inc\.?| Corporation| Ltd\.?| Co\.)", p))
        score = hits + 3 * named + 2 * bool(pctre.search(p)) * bool(re.search(r"customer|revenue|sales", p, re.I)) + caps
        scored.append((score, i, re.sub(r"\s+", " ", p)[:1500]))
    keep, total = [], 0
    for score, i, p in sorted(scored, key=lambda x: -x[0]):
        if total + len(p) > max_chars:
            continue
        keep.append((i, p))
        total += len(p)
    keep = [p for i, p in sorted(keep)]   # back to document order
    head = f"# {ticker} {filing.form} filed {filing.filing_date} accession {filing.accession_no} — {co.name}\n"
    return head + "\n\n".join(keep) + "\n"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("ticker")
    ap.add_argument("--max-chars", type=int, default=30000)
    ap.add_argument("--names", default="", help="comma-separated company names to also match")
    a = ap.parse_args()
    t = a.ticker.upper()
    CACHE.mkdir(parents=True, exist_ok=True)
    f = CACHE / f"{t}.txt"
    if f.exists() and time.time() - f.stat().st_mtime < 30 * 86400 and not a.names:
        out = f.read_text(encoding="utf-8")
    else:
        try:
            out = excerpts(t, a.max_chars, [n.strip() for n in a.names.split(",") if n.strip()])
        except Exception as e:
            out = f"# {t}: could not read filing ({type(e).__name__}: {str(e)[:200]})\n"
        if not a.names:
            f.write_text(out, encoding="utf-8")
    sys.stdout.reconfigure(encoding="utf-8")
    print(out[: a.max_chars + 500])


if __name__ == "__main__":
    main()
