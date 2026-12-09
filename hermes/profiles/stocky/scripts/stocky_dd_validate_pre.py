"""Deterministic first pass of the deep-dive validator (pre-run script for the validator cron).

Replaces "FIND SUSPECTS" and the structural part of "VALIDATE":
  * Looks at deep-dive sections appended in the last WINDOW_H hours: from the deep-dive ledger
    (exact claim->append duration) and, for runs that did not use the appender, from notes
    modified in the window (their sections dated today).
  * Lints each section (bullet count, tags, Source+URL+date) and TF-IDF-checks it for duplication
    of older sections.
  * Fast (<5 min) but structurally clean -> appends the 'dive adequate' validation bullet itself.
  * THIN (lint failures, <6 bullets, >=30% duplicate) -> handed to the agent with the exact
    defects, at most 3 per run, oldest first.
  * Nothing THIN -> prints {"wakeAgent": false}: no LLM call at all.
Already-validated sections are remembered in cache/deepdive/validated.json.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import stocky_dd_lib as L  # noqa: E402

WINDOW_H = 3
FAST_MIN = 5
MAX_PER_RUN = 3
DUP_RATIO = 0.30
SEEN = L.CACHE / "validated.json"


def sec_key(t: str, sec: dict) -> str:
    h = hashlib.sha1("\n".join(sec["bullets"]).encode("utf-8")).hexdigest()[:12]
    return f"{t}:{sec['date']}:{h}"


def load_seen() -> dict:
    try:
        return json.loads(SEEN.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_seen(seen: dict) -> None:
    cutoff = (dt.date.today() - dt.timedelta(days=14)).isoformat()
    seen = {k: v for k, v in seen.items() if v >= cutoff}
    L.CACHE.mkdir(parents=True, exist_ok=True)
    SEEN.write_text(json.dumps(seen, indent=0), encoding="utf-8")


def recent_sections(window_s: float):
    """Yield (ticker, section, older_bullets, duration_min or None) for today's sections touched recently."""
    since = time.time() - window_s
    durations = {}
    for e in L.read_ledger(since):
        if e.get("event") == "append" and e.get("claimed_ts"):
            end = dt.datetime.fromisoformat(e["ts"]).timestamp()
            durations.setdefault(e["ticker"], []).append(round((end - e["claimed_ts"]) / 60, 1))
    tickers = set(durations)
    for p in L.NOTES.glob("*.md"):
        try:
            if p.stat().st_mtime >= since:
                tickers.add(p.stem)
        except OSError:
            pass
    for t in sorted(tickers):
        st = L.note_state(t)
        if not st:
            continue
        secs = st["sections"]
        for i, s in enumerate(secs):
            if s["date"] != L.today() or "validation" in s["label"] or "verified" in s["label"]:
                continue
            older = [b for o in secs[:i] for b in o["bullets"]]
            d = durations.get(t, [])
            yield t, s, older, (d.pop(0) if d else None), st["path"].stat().st_mtime


def assess(bullets, older):
    lint = L.lint_section(bullets)
    dups = L.near_duplicates(bullets, older)
    defects = []
    if lint["thin"]:
        defects.append(f"only {lint['n']} bullets (<6)")
    for i, errs in lint["hard"].items():
        defects.append(f"bullet {i + 1}: {'; '.join(errs)}")
    if bullets and len(dups) / len(bullets) >= DUP_RATIO:
        defects.append(f"{len(dups)}/{len(bullets)} bullets near-duplicate older sections (tf-idf>={L.DUP_THRESHOLD})")
    return defects


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="report only; write nothing")
    ap.add_argument("--window-h", type=float, default=WINDOW_H)
    a = ap.parse_args(argv)
    seen = load_seen()
    thin, adequate, checked = [], [], 0
    for t, s, older, dur, mtime in recent_sections(a.window_h * 3600):
        k = sec_key(t, s)
        if k in seen:
            continue
        checked += 1
        defects = assess(s["bullets"], older)
        if defects:
            thin.append((mtime, t, s, dur, defects, k))
        else:
            if dur is not None and dur < FAST_MIN:
                adequate.append((t, dur))
                if not a.dry_run:
                    L.append_section(t, [f"- Validation pass: dive adequate (duration {dur} min, sources OK). "
                                         f"Source: Stocky deep-dive ledger {L.LEDGER.as_posix()} {L.today()}."],
                                     "validation")
            if not a.dry_run:
                seen[k] = L.today()
    thin.sort(key=lambda x: (x[0], x[1]))
    try:
        import runpy as _rp
        _max = int(_rp.run_path(str(Path(__file__).parent / "stocky_mode.py"),
                                run_name="stocky_mode_lib")["setting"]("validator_max_per_run"))
    except Exception:
        _max = MAX_PER_RUN
    todo = thin[:_max]
    if not a.dry_run:
        for *_, k in todo:
            seen[k] = L.today()
        save_seen(seen)
    for t, dur in adequate:
        print(f"{t}: {dur} min - OK (validated by script)")
    if not todo:
        print(f"Validator: clear. ({checked} new sections checked deterministically, {len(adequate)} fast-but-clean.)")
        print(json.dumps({"wakeAgent": False}))
        return 0
    print("THIN DEEP-DIVE SECTIONS (found by stocky_dd_validate_pre.py; validate ONLY these, do not re-scan):")
    for _, t, s, dur, defects, _k in todo:
        print(f"\n## {t} - section dated {s['date']}{' ' + s['label'] if s['label'] else ''}"
              f" - duration {dur if dur is not None else 'unknown'} min")
        print("defects: " + " | ".join(defects))
        print("section bullets:")
        for b in s["bullets"]:
            print("  " + b[:400])
    print(json.dumps({"wakeAgent": True}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
