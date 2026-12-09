"""Lint, dedupe and append a deep-dive section to a company note (replaces lane step 5/6 writes).

The agent writes its bullets (one '- [TAG] ... Source: ...' per line) to a file and runs:
  stocky_dd_append.py --ticker NVDA --bullets <file> [--label validation] [--owner JOB] [--check]

* Lint: every bullet needs a valid tag, 'Source:' with a URL and a date. Any hard lint error
  -> nothing is written, the errors are printed, exit 2 (fix the file and re-run).
* Dedupe: TF-IDF cosine >= 0.80 against the note's existing bullets -> that bullet is dropped
  and reported (the rest are written).
* Concurrency: refuses (exit 3) if another live lane holds this ticker's claim, or if a
  non-validation deep-dive section dated today already exists that this run did not claim.
* Writes append-only at EOF under the final '## Stocky notes' heading, releases the claim,
  logs to the deep-dive ledger. --check lints and dedupes without writing.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import stocky_dd_lib as L  # noqa: E402


def read_bullets(path: str) -> list[str]:
    raw = sys.stdin.read() if path == "-" else Path(path).read_text(encoding="utf-8")
    out = []
    for ln in raw.splitlines():
        ln = ln.rstrip()
        if ln.startswith("- "):
            out.append(ln)
        elif ln.strip() and out and not ln.lstrip().startswith(("#", "-")):
            out[-1] += " " + ln.strip()          # wrapped continuation line
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--ticker", required=True)
    ap.add_argument("--bullets", required=True, help="file with '- ' bullets, or - for stdin")
    ap.add_argument("--label", default="")
    ap.add_argument("--owner", default="lane")
    ap.add_argument("--min-bullets", type=int, default=1)
    ap.add_argument("--check", action="store_true")
    a = ap.parse_args(argv)
    t = a.ticker.upper()
    st = L.note_state(t)
    if st is None:
        print(f"REFUSED: no note for {t} (lanes never create notes).")
        return 3
    bullets = read_bullets(a.bullets)
    if len(bullets) < a.min_bullets:
        print(f"REFUSED: {len(bullets)} bullets found, need >= {a.min_bullets}. Each must start with '- '.")
        return 2
    lint = L.lint_section(bullets, min_bullets=0)
    if lint["hard"]:
        print(f"LINT FAILED ({len(lint['hard'])}/{len(bullets)} bullets) - nothing written. Fix and re-run:")
        for i, errs in lint["hard"].items():
            print(f"  bullet {i + 1}: {'; '.join(errs)} :: {bullets[i][:120]}")
        return 2
    old = [b for s in st["sections"] for b in s["bullets"]]
    dups = L.near_duplicates(bullets, old)
    keep = [b for i, b in enumerate(bullets) if i not in dups]
    for i, (score, match) in dups.items():
        print(f"DROPPED duplicate (tfidf {score}): {bullets[i][:110]}\n    ~ existing: {match[:110]}")
    soft = {i: e for i, e in lint["bad"].items() if i not in lint["hard"] and i not in dups}
    for i, errs in soft.items():
        print(f"WARN bullet {i + 1}: {'; '.join(errs)}")
    if not keep:
        print("NOTHING NEW: every bullet duplicates existing note text; nothing written.")
        if not a.check:
            L.release(t)
            L.ledger({"event": "noop", "ticker": t, "owner": a.owner, "dropped": len(dups)})
        return 0
    if a.check:
        print(f"CHECK OK: {len(keep)} bullets would be appended, {len(dups)} dropped.")
        return 0
    holder = L.claim_info(t)
    if holder and holder.get("owner") != a.owner:
        print(f"REFUSED: {t} is claimed by another live run ({holder.get('owner')}). Stop without writing.")
        return 3
    if not a.label and not holder and any(
            s["date"] == L.today() and s["deep"] and "validation" not in s["label"] for s in st["sections"]):
        print(f"REFUSED: {t} already has a deep-dive section dated today from another run. Stop without writing.")
        return 3
    p = L.append_section(t, keep, a.label)
    L.release(t)
    L.ledger({"event": "append", "ticker": t, "owner": a.owner, "label": a.label,
              "bullets": len(keep), "dropped": len(dups), "claimed_ts": (holder or {}).get("ts")})
    print(f"APPENDED {len(keep)} bullets to {p.as_posix()} ({len(dups)} duplicates dropped).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
