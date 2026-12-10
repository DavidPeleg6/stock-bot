"""Standalone importer: live current.json + vault claims into stocky.db (imp_ tables).

DB-DEPTH step 1 (claims parser + dedupe + supersedes) and step 2 (import live
current.json fully) from PORTFOLIO_PLAN.md §9. Standalone artifact: writes only
into `imp_*` tables so it can never collide with build_viewer.py's schema, and
never deletes or rewrites build_viewer's tables.

Design:
  * Lanes write notes only (append-only, dated sections under '## Stocky notes').
    This script is the batch import: it reads every note in the vault and upserts
    claims into imp_claims with a stable dedupe_key and a supersedes_claim_id
    link when a newer section restates the same fact.
  * dedupe_key = sha1(ticker|source_url|normalized-text-prefix160): same URL +
    same text = duplicate (skipped). Supersession requires BOTH word-set Jaccard
    >= 0.8 AND an identical first-6-token subject opener, so URL sharing or
    template wording alone never supersedes (Q4 guidance vs FY guidance in one
    release are different facts).
  * supersedes_claim_id points from a newer restatement to the prior claim it
    replaces; superseded_by is the reverse ('next') back-pointer, so
    `superseded_by IS NULL` identifies the current claim in a chain and the
    imp_claims_current view is a query-ready current-only set.
  * published_at = date parsed from the bullet's 'Source: <publisher>, YYYY-MM-DD'
    part; NULL when absent/invalid or later than the collection (section) date.
  * Live current.json is imported in full into imp_plan_* (positions, the 30
    candidates, the 13 conviction exclusions, per-position hypotheses, paper
    books, the long/short book, and run meta) so the DB alone can answer
    why-in / why-out (MU in, SNDK despite negative spillover, NVDA out).

Usage:
  python import_current.py [--db PATH] [--notes DIR] [--current PATH]
Defaults: viewer/stocky.db, vault/companies, stock-bot/monthly_recommendations/current.json.

Caveat: build_viewer.py deletes and recreates stocky.db on each rebuild, so any
imp_* rows written here are wiped by the next rebuild; build_viewer.py remains
canonical (it regenerates the same data deterministically). Run this importer
between rebuilds for DB depth / independent queries, or into a scratch copy.
"""

import argparse
import hashlib
import json
import os
import re
import sqlite3
import datetime

# Paths
BASE = r"C:/Users/David/Desktop/stock-bot/stock-network"
VAULT = r"C:/Users/David/Documents/Obsidian Vault/stock-network"
OUT = os.path.join(VAULT, "viewer")
CURRENT_JSON = os.path.join(BASE, "monthly_recommendations/current.json")
DB_PATH = os.path.join(OUT, "stocky.db")

DEFAULT_DB = DB_PATH
DEFAULT_NOTES = os.path.join(VAULT, "companies")
DEFAULT_CURRENT = CURRENT_JSON

SEC_RE = re.compile(r"^### New data collected — (\d{4}-\d{2}-\d{2})", re.M)
TIER_RE = re.compile(r"\[(CONFIRMED|REPORTED|UNCONFIRMED|RUMOR|UNRESOLVED)")
URL_RE = re.compile(r"https?://[^\s)]+")

def _tokens(x):
    return set(re.findall(r"[a-z0-9]+", (x or "").lower()))


def _subject(x):
    return tuple(re.findall(r"[a-z0-9]+", (x or "").lower())[:6])


def _published_at(segment, section_date=None):
    """Publication date from the bullet's Source part; NULL if absent/invalid."""
    idx = segment.find("Source:")
    if idx < 0:
        return None
    m = re.search(r"\b(\d{4})-(\d{2})-(\d{2})\b", segment[idx:])
    if not m:
        return None
    try:
        datetime.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None
    if section_date and m.group(0) > section_date:
        return None  # event/contested date in Source text, not a publication date
    return m.group(0)


def create_schema(cur):
    cur.execute("""CREATE TABLE IF NOT EXISTS imp_plan_meta (
        month TEXT, asof TEXT, created_at TEXT, capital REAL, cash REAL,
        invested REAL, simulated INTEGER, model_config_json TEXT, rationale TEXT,
        portfolio_summary_json TEXT, risk_flags_json TEXT, watchlist_json TEXT,
        imported_at TEXT)""")
    cur.execute("""CREATE TABLE IF NOT EXISTS imp_plan_positions (
        ticker TEXT PRIMARY KEY, weight REAL, actual_weight REAL, dollars REAL,
        shares REAL, entry_price REAL, entry_date TEXT, composite REAL,
        conviction REAL, cluster INTEGER, in_llm_call INTEGER,
        reviewed_by_llm INTEGER, data_gaps_json TEXT, thesis TEXT, catalyst TEXT,
        risk TEXT, trade_json TEXT, forecast_1m_json TEXT, position_json TEXT)""")
    cur.execute("""CREATE TABLE IF NOT EXISTS imp_plan_candidates (
        ticker TEXT PRIMARY KEY, rank INTEGER, composite0 REAL, composite REAL,
        conviction REAL, cluster INTEGER, in_llm_call INTEGER, excluded INTEGER,
        selected INTEGER, scores_json TEXT, candidate_json TEXT)""")
    cur.execute("""CREATE TABLE IF NOT EXISTS imp_plan_excluded (
        ticker TEXT PRIMARY KEY, conviction REAL, reason TEXT, excluded_json TEXT)""")
    cur.execute("""CREATE TABLE IF NOT EXISTS imp_plan_hypotheses (
        ticker TEXT, idx INTEGER, text TEXT, check_text TEXT, test_json TEXT,
        PRIMARY KEY (ticker, idx))""")
    cur.execute("""CREATE TABLE IF NOT EXISTS imp_claims (
        claim_id INTEGER PRIMARY KEY AUTOINCREMENT,
        ticker TEXT, section_date TEXT, published_at TEXT, tier TEXT,
        text TEXT, has_source INTEGER, source_url TEXT,
        dedupe_key TEXT UNIQUE, supersedes_claim_id INTEGER,
        superseded_by INTEGER, imported_at TEXT)""")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_imp_claims_ticker ON imp_claims(ticker)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_imp_claims_dedupe ON imp_claims(dedupe_key)")


def migrate_imp_schema(cur):
    """Add superseded_by (the 'next' back-pointer) to an existing imp_claims."""
    cols = [r[1] for r in cur.execute("PRAGMA table_info(imp_claims)")]
    if "superseded_by" not in cols:
        cur.execute("ALTER TABLE imp_claims ADD COLUMN superseded_by INTEGER")
    # Backfill from the parent pointer. Few links, so a Python loop avoids a
    # per-row correlated scan over the whole claims table.
    for child_id, parent_id in cur.execute(
            "SELECT claim_id, supersedes_claim_id FROM imp_claims "
            "WHERE supersedes_claim_id IS NOT NULL").fetchall():
        cur.execute(
            "UPDATE imp_claims SET superseded_by = ? "
            "WHERE claim_id = ? AND superseded_by IS NULL",
            (child_id, parent_id))
    cur.execute("CREATE INDEX IF NOT EXISTS idx_imp_claims_next ON imp_claims(superseded_by)")


def create_imp_views(cur):
    cur.execute("DROP VIEW IF EXISTS imp_claims_current")
    cur.execute("DROP VIEW IF EXISTS imp_claims_superseded")
    cur.execute("""CREATE VIEW imp_claims_current AS
        SELECT * FROM imp_claims WHERE superseded_by IS NULL""")
    cur.execute("""CREATE VIEW imp_claims_superseded AS
        SELECT * FROM imp_claims WHERE superseded_by IS NOT NULL""")


def import_plan(cur, current_path, now):
    if not os.path.exists(current_path):
        print(f"  plan: {current_path} not found, skipping")
        return 0
    with open(current_path, encoding="utf-8") as f:
        data = json.load(f)

    for t in ("imp_plan_meta", "imp_plan_positions", "imp_plan_candidates",
              "imp_plan_excluded", "imp_plan_hypotheses"):
        cur.execute(f"DELETE FROM {t}")  # our own tables only: full refresh is safe

    meta = (
        data.get("month"), data.get("asof"), data.get("created_at"),
        data.get("capital"), data.get("cash"), data.get("invested"),
        1 if data.get("simulated") else 0,
        json.dumps(data.get("model_config_snapshot"), default=str, ensure_ascii=False),
        data.get("rationale"),
        json.dumps(data.get("portfolio_summary"), default=str, ensure_ascii=False),
        json.dumps(data.get("risk_flags"), default=str, ensure_ascii=False),
        json.dumps(data.get("watchlist"), default=str, ensure_ascii=False),
        now,
    )
    cur.execute("INSERT INTO imp_plan_meta VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", meta)

    n = 0
    for p in data.get("positions", []) or []:
        t = p.get("ticker")
        if not t:
            continue
        cur.execute("""INSERT OR REPLACE INTO imp_plan_positions
            (ticker, weight, actual_weight, dollars, shares, entry_price, entry_date,
             composite, conviction, cluster, in_llm_call, reviewed_by_llm,
             data_gaps_json, thesis, catalyst, risk, trade_json, forecast_1m_json,
             position_json)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", (
            t, p.get("weight"), p.get("actual_weight"), p.get("dollars"), p.get("shares"),
            p.get("entry_price"), p.get("entry_date"), p.get("composite"),
            p.get("conviction"), p.get("cluster"), 1 if p.get("in_llm_call") else 0,
            1 if p.get("reviewed_by_llm") else 0,
            json.dumps(p.get("data_gaps"), default=str, ensure_ascii=False),
            p.get("thesis"), p.get("catalyst"), p.get("risk"),
            json.dumps(p.get("trade"), default=str, ensure_ascii=False),
            json.dumps(p.get("forecast_1m"), default=str, ensure_ascii=False),
            json.dumps(p, default=str, ensure_ascii=False),
        ))
        n += 1
        # per-position falsifiable hypotheses (kept verbatim; viewer/DB query them)
        for i, h in enumerate(p.get("hypotheses") or []):
            if isinstance(h, dict):
                cur.execute("INSERT OR REPLACE INTO imp_plan_hypotheses VALUES (?,?,?,?,?)", (
                    t, i, h.get("text"), h.get("check_text"),
                    json.dumps(h, default=str, ensure_ascii=False)))
            elif isinstance(h, str):
                cur.execute("INSERT OR REPLACE INTO imp_plan_hypotheses VALUES (?,?,?,?,?)",
                            (t, i, h, None, h))

    for i, c in enumerate(data.get("candidates_considered") or []):
        t = c.get("ticker")
        if not t:
            continue
        cur.execute("""INSERT OR REPLACE INTO imp_plan_candidates
            (ticker, rank, composite0, composite, conviction, cluster, in_llm_call,
             excluded, selected, scores_json, candidate_json)
            VALUES (?,?,?,?,?,?,?,?,?,?,?)""", (
            t, i + 1, c.get("composite0"), c.get("composite"), c.get("conviction"),
            c.get("cluster"), 1 if c.get("in_llm_call") else 0,
            1 if c.get("excluded") else 0, 1 if c.get("selected") else 0,
            json.dumps(c.get("scores"), default=str, ensure_ascii=False),
            json.dumps(c, default=str, ensure_ascii=False),
        ))

    for e in data.get("excluded_by_conviction") or []:
        t = e.get("ticker")
        if not t:
            continue
        cur.execute("INSERT OR REPLACE INTO imp_plan_excluded "
                    "(ticker, conviction, reason, excluded_json) VALUES (?,?,?,?)",
                    (t, e.get("conviction"), e.get("reason"),
                     json.dumps(e, default=str, ensure_ascii=False)))

    # paper books + the long/short book, as JSON blobs (verbatim, no reinterpretation)
    cur.execute("""CREATE TABLE IF NOT EXISTS imp_plan_books (
        name TEXT PRIMARY KEY, asof TEXT, payload_json TEXT, imported_at TEXT)""")
    pb = data.get("paper_books")
    if pb:
        cur.execute("INSERT OR REPLACE INTO imp_plan_books VALUES (?,?,?,?)",
                    ("paper_books", pb.get("asof"),
                     json.dumps(pb, default=str, ensure_ascii=False), now))
    ls = data.get("long_short")
    if ls:
        cur.execute("INSERT OR REPLACE INTO imp_plan_books VALUES (?,?,?,?)",
                    ("long_short_130_30", ls.get("asof"),
                     json.dumps(ls, default=str, ensure_ascii=False), now))
    return n


def import_claims(cur, notes_dir, now):
    if not os.path.isdir(notes_dir):
        print(f"  claims: {notes_dir} not found, skipping")
        return 0, 0, 0

    # history keyed by (ticker, url) so supersession follows the same source
    hist = {}
    for cid, tk, url, tx in cur.execute(
            "SELECT claim_id, ticker, source_url, text FROM imp_claims "
            "WHERE source_url != '' ORDER BY claim_id"):
        hist.setdefault((tk, url), []).append((cid, _tokens(tx), _subject(tx)))
    for k in hist:
        hist[k] = hist[k][-20:]

    inserted = skipped = superseding = 0
    for name in sorted(os.listdir(notes_dir)):
        if not name.endswith(".md"):
            continue
        t = name[:-3]
        path = os.path.join(notes_dir, name)
        try:
            txt = open(path, encoding="utf-8", errors="replace").read()
        except OSError:
            continue
        parts = SEC_RE.split(txt)
        # [pre, date1, body1, date2, body2, ...] -> process in date order
        sections = sorted((parts[i], parts[i + 1]) for i in range(1, len(parts) - 1, 2))
        for date, body in sections:
            for line in body.splitlines():
                s = line.strip()
                if not s.startswith("-"):
                    continue
                m = TIER_RE.search(s)
                tier = m.group(1) if m else "UNTAGGED"
                has_src = 1 if "Source:" in s else 0
                um = URL_RE.search(s)
                url = um.group(0) if um else ""
                norm_text = re.sub(r"\s+", " ", s[:160].lower())
                dkey = hashlib.sha1(f"{t}|{url}|{norm_text}".encode("utf-8")).hexdigest()
                sup = None
                if url:
                    tk = _tokens(s)
                    subj = _subject(s)
                    for pid, ptoks, psubj in reversed(hist.get((t, url), [])):
                        if psubj != subj:
                            continue
                        union = tk | ptoks
                        if union and len(tk & ptoks) / len(union) >= 0.8:
                            sup = pid
                            break
                cur.execute(
                    "INSERT OR IGNORE INTO imp_claims "
                    "(ticker, section_date, published_at, tier, text, has_source, "
                    " source_url, dedupe_key, supersedes_claim_id, superseded_by, imported_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (t, date, _published_at(s, date), tier, s[:600], has_src, url,
                     dkey, sup, None, now))
                if cur.rowcount:
                    inserted += 1
                    new_id = cur.lastrowid
                    if sup:
                        # 'next' back-pointer on the replaced claim: the head of
                        # the chain (current claim) is the one with superseded_by IS NULL.
                        cur.execute(
                            "UPDATE imp_claims SET superseded_by = ? "
                            "WHERE claim_id = ? AND superseded_by IS NULL",
                            (new_id, sup))
                        superseding += 1
                    if url:
                        h = hist.setdefault((t, url), [])
                        h.append((cur.lastrowid, _tokens(s), _subject(s)))
                        del h[:-20]
                else:
                    skipped += 1
    return inserted, skipped, superseding


def main():
    ap = argparse.ArgumentParser(description="Standalone importer: live plan + vault claims into imp_* tables.")
    ap.add_argument("--db", default=DEFAULT_DB)
    ap.add_argument("--notes", default=DEFAULT_NOTES)
    ap.add_argument("--current", default=DEFAULT_CURRENT)
    args = ap.parse_args()

    if not os.path.exists(args.db):
        print(f"Error: {args.db} not found (run build_viewer.py first to create it).")
        return
    now = datetime.datetime.now().isoformat(timespec="seconds")
    con = sqlite3.connect(args.db)
    cur = con.cursor()
    create_schema(cur)
    migrate_imp_schema(cur)

    n_pos = import_plan(cur, args.current, now)
    ins, skip, sup = import_claims(cur, args.notes, now)
    create_imp_views(cur)
    con.commit()

    total_claims = cur.execute("SELECT COUNT(*) FROM imp_claims").fetchone()[0]
    sup_links = cur.execute("SELECT COUNT(*) FROM imp_claims WHERE supersedes_claim_id IS NOT NULL").fetchone()[0]
    next_links = cur.execute("SELECT COUNT(*) FROM imp_claims WHERE superseded_by IS NOT NULL").fetchone()[0]
    current = cur.execute("SELECT COUNT(*) FROM imp_claims WHERE superseded_by IS NULL").fetchone()[0]
    by_tier = dict(cur.execute("SELECT tier, COUNT(*) FROM imp_claims GROUP BY tier").fetchall())
    meta = cur.execute("SELECT month, asof FROM imp_plan_meta LIMIT 1").fetchone()
    con.close()

    print(f"plan: {n_pos} positions imported (month={meta[0] if meta else None}, asof={meta[1] if meta else None})")
    print(f"claims: inserted={ins} duplicates skipped={skip} superseding_links={sup} | "
          f"imp_claims total={total_claims} supersedes_links={sup_links} "
          f"next_links={next_links} current={current} | by tier={by_tier}")


if __name__ == "__main__":
    main()
