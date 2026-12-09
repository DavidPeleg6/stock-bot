import json, os, re, sqlite3, hashlib

BASE = r"C:/Users/David/Desktop/stock-bot/stock-network"
VAULT = r"C:/Users/David/Documents/Obsidian Vault/stock-network"
DB = os.path.join(VAULT, "viewer", "stocky.db")

uni = json.load(open(BASE + "/raw_data/universe.json", encoding="utf-8"))
tickers = uni["tickers"]
notes_dir = os.path.join(VAULT, "companies")

con = sqlite3.connect(DB)
cur = con.cursor()
cur.execute("""CREATE TABLE IF NOT EXISTS claims (
    claim_id INTEGER PRIMARY KEY AUTOINCREMENT,
    ticker TEXT, section_date TEXT, published_at TEXT, tier TEXT,
    text TEXT, has_source INTEGER, source_url TEXT,
    dedupe_key TEXT UNIQUE, supersedes_claim_id INTEGER, imported_at TEXT)""")
# Migration for DBs created before supersedes existed.
cols = [r[1] for r in cur.execute("PRAGMA table_info(claims)")]
if "supersedes_claim_id" not in cols:
    cur.execute("ALTER TABLE claims ADD COLUMN supersedes_claim_id INTEGER")
# Migration for C-20261208-9 published_at (parse Source: date in build_viewer.py).
if "published_at" not in cols:
    cur.execute("ALTER TABLE claims ADD COLUMN published_at TEXT")
cur.execute("CREATE INDEX IF NOT EXISTS idx_claims_ticker ON claims(ticker)")
# Seed supersedes history from existing rows (same ticker+URL, last 20 each).
# Supersession requires BOTH word-set Jaccard >= 0.8 AND identical
# first-6-token subject opener (revised re-statement of the same fact);
# sharing a source URL or template wording alone is not supersession.
def _toks(x):
    return set(re.findall(r"[a-z0-9]+", (x or "").lower()))
def _subj(x):
    return tuple(re.findall(r"[a-z0-9]+", (x or "").lower())[:6])
hist_by_ticker_url = {}
for cid, tk, url, tx in cur.execute("SELECT claim_id, ticker, source_url, text FROM claims WHERE source_url != '' ORDER BY claim_id"):
    hist_by_ticker_url.setdefault((tk, url), []).append((cid, _toks(tx), _subj(tx)))
for _k in hist_by_ticker_url:
    hist_by_ticker_url[_k] = hist_by_ticker_url[_k][-20:]
superseding = 0

sec_re = re.compile(r"^### New data collected — (\d{4}-\d{2}-\d{2})", re.M)
tier_re = re.compile(r"\[(CONFIRMED|REPORTED|UNCONFIRMED|RUMOR|UNRESOLVED)")
url_re = re.compile(r"https?://[^\s)]+")
import datetime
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
ts = datetime.datetime.now().isoformat(timespec="seconds")

inserted = skipped = 0
for t in tickers:
    path = os.path.join(notes_dir, f"{t}.md")
    if not os.path.exists(path):
        continue
    txt = open(path, encoding="utf-8", errors="replace").read()
    parts = sec_re.split(txt)
    # split -> [pre, date1, body1, date2, body2, ...]
    # Process in date order (matches build_viewer.py) so supersedes chains
    # follow chronology even when sections are out of order in the file.
    for date, body in sorted([(parts[i], parts[i + 1]) for i in range(1, len(parts) - 1, 2)]):
        for line in body.splitlines():
            s = line.strip()
            if not s.startswith("-"):
                continue
            m = tier_re.search(s)
            tier = m.group(1) if m else "UNTAGGED"
            has_src = 1 if "Source:" in s else 0
            um = url_re.search(s)
            url = um.group(0) if um else ""
            # Same key formula as build_viewer.py: ticker|url|normalized text.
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
                        (t, date, _published_at(s, date), tier, s[:600], has_src, url, dkey, sup, ts))
            if cur.rowcount:
                inserted += 1
                if sup: superseding += 1
                if url:
                    h = hist_by_ticker_url.setdefault((t, url), [])
                    h.append((cur.lastrowid, _toks(s), _subj(s)))
                    del h[:-20]
            else:
                skipped += 1
con.commit()
total = cur.execute("SELECT COUNT(*) FROM claims").fetchone()[0]
by_tier = dict(cur.execute("SELECT tier, COUNT(*) FROM claims GROUP BY tier").fetchall())
sup_total = cur.execute("SELECT COUNT(*) FROM claims WHERE supersedes_claim_id IS NOT NULL").fetchone()[0]
con.close()
print("claims inserted:", inserted, "| duplicates skipped:", skipped, "| superseding (this run):", superseding, "| supersedes links total:", sup_total, "| total:", total, "| by tier:", by_tier)
