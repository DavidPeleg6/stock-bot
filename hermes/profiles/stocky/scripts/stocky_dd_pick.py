"""Pick and claim the next deep-dive ticker deterministically (replaces lane steps 1, 2, 3, 6).

Rule (from the lane prompt): first ticker in universe.json order whose note has no tagged
deep-dive section; otherwise the ticker whose last tagged deep-dive is oldest, if it is at
least MIN_AGE_DAYS old. Tickers without a note are skipped. A ticker claimed by another
live lane is skipped, so concurrent lanes never dive the same name.

Usage:
  stocky_dd_pick.py [--owner JOB] [--min-age-days N] [--dry-run] [--json]
Prints a compact context block for the agent, or nothing-to-do. Exit 0 = claimed, 1 = none.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import sys

sys.path.insert(0, str(__import__("pathlib").Path(__file__).parent))
import stocky_dd_lib as L  # noqa: E402

RECENT_BULLETS = 20
BULLET_CHARS = 150


def candidates(min_age_days: int):
    cutoff = (dt.date.today() - dt.timedelta(days=min_age_days)).isoformat()
    never, stale = [], []
    for i, t in enumerate(L.load_universe()):
        st = L.note_state(t)
        if st is None:
            continue
        if st["last_deep"] is None:
            never.append((i, st))
        elif st["last_deep"] <= cutoff:
            stale.append((st["last_deep"], i, st))
    stale.sort(key=lambda x: (x[0], x[1]))
    return [s for _, s in never] + [s for _, _, s in stale]


def context_block(st: dict, company: str) -> str:
    deep = [s for s in st["sections"] if s["deep"]]
    recent = [b for s in deep for b in s["bullets"]][-RECENT_BULLETS:]
    lines = [
        "DEEP-DIVE TARGET (picked and claimed by stocky_dd_pick.py: do not scan the universe or other notes)",
        f"ticker: {st['ticker']}",
        f"company (status.json): {company or 'UNKNOWN - confirm identity before researching'}",
        f"note: {st['path'].as_posix()}",
        f"last tagged deep-dive: {st['last_deep'] or 'never'} ({st['n_deep']} tagged sections)",
        f"already recorded (latest {len(recent)} bullets, truncated; do not repeat these facts):",
    ]
    lines += ["  " + b[:BULLET_CHARS] + ("…" if len(b) > BULLET_CHARS else "") for b in recent] or ["  (none)"]
    return "\n".join(lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--owner", default="lane")
    ap.add_argument("--min-age-days", type=int, default=L.MIN_AGE_DAYS)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    names = L.company_names()
    for st in candidates(a.min_age_days):
        t = st["ticker"]
        if a.dry_run:
            if L.claim_info(t):
                continue
        elif not L.claim(t, a.owner):
            continue
        if not a.dry_run:
            L.ledger({"event": "claim", "ticker": t, "owner": a.owner})
        if a.json:
            print(json.dumps({"ticker": t, "company": names.get(t, ""), "note": st["path"].as_posix(),
                              "last_deep": st["last_deep"]}))
        else:
            print(context_block(st, names.get(t, "")))
        return 0
    print(f"NOTHING TO DO: every universe ticker with a note has a tagged deep-dive newer than "
          f"{a.min_age_days} days or is claimed by another lane.")
    return 1


if __name__ == "__main__":
    sys.exit(main())
