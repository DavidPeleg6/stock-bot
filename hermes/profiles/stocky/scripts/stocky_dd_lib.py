"""Shared deterministic helpers for Stocky deep-dive crons (no LLM).

Replaces work the deep-dive lanes, the validator and the supervisor used to do by
writing throwaway scanner scripts and reading whole notes into context:
  * universe / note scanning and next-ticker selection (with an atomic per-ticker claim)
  * parsing '### New data collected' sections and linting bullets (tags, Source, URL)
  * TF-IDF near-duplicate detection of new bullets against a note's older bullets
  * append-only writes under the final '## Stocky notes' heading
Pure standard library so any Python that Hermes uses for pre-run scripts can import it.
"""
from __future__ import annotations

import datetime as dt
import json
import math
import os
import re
import time
from collections import Counter
from pathlib import Path
import sys

for _s in (sys.stdout, sys.stderr):  # Hermes decodes script stdout as UTF-8
    try:
        _s.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

NET = Path(r"C:\Users\David\Desktop\stock-bot\stock-network")
VAULT = Path(r"C:\Users\David\Documents\Obsidian Vault\stock-network")
NOTES = VAULT / "companies"
VIEWER = VAULT / "viewer"
STOCKY = Path(r"D:\Hermes\profiles\stocky")
CACHE = STOCKY / "cache" / "deepdive"
CLAIMS = CACHE / "claims"
LEDGER = CACHE / "ledger.jsonl"

CLAIM_TTL_S = 3 * 3600          # a lane that has not appended within 3h has died
MIN_AGE_DAYS = 7                # lane prompt: no deep-dive within the last 7 days

SECTION_RE = re.compile(r"^### New data collected\s*[—–-]+\s*(\d{4}-\d{2}-\d{2})(.*)$", re.M)
H2_RE = re.compile(r"^## (.+?)\s*$", re.M)
TAGS = ("CONFIRMED · T1", "REPORTED · T2", "UNCONFIRMED · T3", "RUMOR · T4", "UNRESOLVED")
TAG_RE = re.compile(r"^- \[(" + "|".join(re.escape(t) for t in TAGS) + r")( · T\d)?\]\s+\S")
DEEP_TAG_RE = re.compile(r"\[(CONFIRMED|REPORTED|UNRESOLVED)")
URL_RE = re.compile(r"https?://\S+")
FORWARD_RE = re.compile(r"\b(will|expects?|expected|plans?|planned|guidance|guides?|forecast|"
                        r"targets?|scheduled|due|upcoming|next)\b", re.I)


def today() -> str:
    return dt.date.today().isoformat()


def load_universe() -> list[str]:
    data = json.loads((NET / "raw_data" / "universe.json").read_text(encoding="utf-8"))
    out = []
    for t in data["tickers"]:
        out.append(t if isinstance(t, str) else t.get("ticker"))
    return [t for t in out if t]


def company_names() -> dict[str, str]:
    try:
        s = json.loads((NET / "status.json").read_text(encoding="utf-8"))
        return {k: (v or {}).get("company") or "" for k, v in s.get("tickers", {}).items()}
    except (OSError, ValueError):
        return {}


def note_path(ticker: str) -> Path:
    return NOTES / f"{ticker}.md"


# ---------- note parsing ----------

def sections(text: str) -> list[dict]:
    """All '### New data collected' sections: date, label, bullets, char span."""
    heads = list(SECTION_RE.finditer(text))
    out = []
    for i, m in enumerate(heads):
        end = heads[i + 1].start() if i + 1 < len(heads) else len(text)
        nxt = re.search(r"^#{1,3} ", text[m.end():end], re.M)
        body_end = m.end() + nxt.start() if nxt else end
        body = text[m.end():body_end]
        bullets = [ln.rstrip() for ln in body.splitlines() if ln.startswith("- ")]
        out.append({"date": m.group(1), "label": m.group(2).strip(), "bullets": bullets,
                    "start": m.start(), "end": body_end,
                    "deep": any(DEEP_TAG_RE.search(b) for b in bullets)})
    return out


def note_state(ticker: str) -> dict | None:
    p = note_path(ticker)
    if not p.exists():
        return None
    text = p.read_text(encoding="utf-8")
    secs = sections(text)
    deep = [s for s in secs if s["deep"]]
    return {"ticker": ticker, "path": p, "text": text, "sections": secs,
            "last_deep": max((s["date"] for s in deep), default=None),
            "n_deep": len(deep)}


# ---------- linting ----------

def lint_bullet(b: str) -> list[str]:
    errs = []
    if not TAG_RE.match(b):
        errs.append("missing/invalid tag (need [CONFIRMED · T1]/[REPORTED · T2]/[UNCONFIRMED · T3]/"
                    "[RUMOR · T4]/[UNRESOLVED] right after '- ')")
    if "Source:" not in b:
        errs.append("no 'Source:'")
    else:
        src = b.rsplit("Source:", 1)[1]
        if not URL_RE.search(src):
            errs.append("Source has no URL")
        if not re.search(r"\d{4}-\d{2}-\d{2}|\b(19|20)\d{2}\b", src):
            errs.append("Source has no date")
    if FORWARD_RE.search(b.split("Source:")[0]) and "Falsifiable" not in b and "[UNRESOLVED]" not in b:
        errs.append("forward-looking claim without a 'Falsifiable:' line")
    return errs


def lint_section(bullets: list[str], min_bullets: int = 6) -> dict:
    per = {i: lint_bullet(b) for i, b in enumerate(bullets)}
    bad = {i: e for i, e in per.items() if e}
    hard = {i: e for i, e in bad.items() if any(not x.startswith("forward-looking") for x in e)}
    return {"n": len(bullets), "bad": bad, "hard": hard, "thin": len(bullets) < min_bullets}


# ---------- TF-IDF near-duplicates ----------

_STOP = set("""the a an and or of to in on for by with from at as is are was were be been it its this that
these those than then into over under per vs via not no but also has have had will would can could may
said says say new data collected source materiality falsifiable confirmed reported unconfirmed rumor
unresolved our raw_data universe json""".split())


def _tokens(s: str) -> list[str]:
    s = s.split("Source:")[0]
    s = re.sub(r"^- \[[^\]]*\]", "", s)
    return [w for w in re.findall(r"[a-z0-9][a-z0-9.$%-]*[a-z0-9%]|[a-z0-9]", s.lower())
            if w not in _STOP and len(w) > 1]


class Tfidf:
    def __init__(self, docs: list[str]):
        self.df = Counter()
        toks = [_tokens(d) for d in docs]
        for t in toks:
            self.df.update(set(t))
        self.n = max(len(docs), 1)
        self.vecs = [self.vec_tokens(t) for t in toks]

    def vec_tokens(self, toks: list[str]) -> dict:
        tf = Counter(toks)
        v = {w: (1 + math.log(c)) * math.log((1 + self.n) / (1 + self.df.get(w, 0)) + 1) for w, c in tf.items()}
        norm = math.sqrt(sum(x * x for x in v.values())) or 1.0
        return {w: x / norm for w, x in v.items()}

    def vec(self, doc: str) -> dict:
        return self.vec_tokens(_tokens(doc))

    def best(self, doc: str) -> tuple[float, int]:
        q = self.vec(doc)
        best, idx = 0.0, -1
        for i, v in enumerate(self.vecs):
            s = sum(x * v.get(w, 0.0) for w, x in q.items())
            if s > best:
                best, idx = s, i
        return best, idx


DUP_THRESHOLD = 0.80


def near_duplicates(new: list[str], old: list[str], threshold: float = DUP_THRESHOLD) -> dict[int, tuple[float, str]]:
    if not old:
        return {}
    model = Tfidf(old + new)
    model.vecs = model.vecs[:len(old)]
    out = {}
    for i, b in enumerate(new):
        s, j = model.best(b)
        if s >= threshold:
            out[i] = (round(s, 3), old[j])
    return out


# ---------- claims (one lane per ticker) ----------

def _claim_file(t: str) -> Path:
    return CLAIMS / f"{t}.json"


def claim(ticker: str, owner: str) -> bool:
    CLAIMS.mkdir(parents=True, exist_ok=True)
    f = _claim_file(ticker)
    for _ in range(2):
        try:
            fd = os.open(f, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            try:
                info = json.loads(f.read_text(encoding="utf-8"))
                if time.time() - info.get("ts", 0) > CLAIM_TTL_S:
                    f.unlink(missing_ok=True)
                    continue
            except (OSError, ValueError):
                f.unlink(missing_ok=True)
                continue
            return False
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({"ticker": ticker, "owner": owner, "pid": os.getpid(), "ts": time.time()}, fh)
        return True
    return False


def claim_info(ticker: str) -> dict | None:
    try:
        info = json.loads(_claim_file(ticker).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if time.time() - info.get("ts", 0) > CLAIM_TTL_S:
        return None
    return info


def release(ticker: str) -> None:
    _claim_file(ticker).unlink(missing_ok=True)


def ledger(event: dict) -> None:
    CACHE.mkdir(parents=True, exist_ok=True)
    event = {"ts": dt.datetime.now().isoformat(timespec="seconds"), **event}
    with open(LEDGER, "a", encoding="utf-8") as f:
        f.write(json.dumps(event, ensure_ascii=False) + "\n")


def read_ledger(since_s: float) -> list[dict]:
    out = []
    try:
        with open(LEDGER, encoding="utf-8") as f:
            for ln in f:
                try:
                    e = json.loads(ln)
                except ValueError:
                    continue
                if dt.datetime.fromisoformat(e["ts"]).timestamp() >= since_s:
                    out.append(e)
    except OSError:
        pass
    return out


# ---------- append ----------

def append_section(ticker: str, bullets: list[str], label: str = "") -> Path:
    p = note_path(ticker)
    text = p.read_text(encoding="utf-8")
    h2 = H2_RE.findall(text)
    prefix = "" if text.endswith("\n") else "\n"
    if not h2 or h2[-1].strip() != "Stocky notes":
        prefix += "\n## Stocky notes\n"
    head = f"### New data collected — {today()}" + (f" ({label})" if label else "")
    block = prefix + "\n" + head + "\n" + "\n".join(bullets) + "\n"
    with open(p, "a", encoding="utf-8", newline="\n") as f:
        f.write(block)
    return p
