"""Pre-run script for deep-dive lanes: pick + claim a ticker in code, then take the model gate.

Order matters for cost: the pick is ~0.3 s of file reads, so when nothing is due the lane
skips without queueing for the model at all ({"wakeAgent": false}, zero tokens).
If the gate does not admit the run, the claim is released so another lane can take the name.
"""
from __future__ import annotations

import json
import os
import runpy
import sys
import time
from pathlib import Path

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))
import stocky_dd_lib as L  # noqa: E402
import stocky_dd_pick as P  # noqa: E402

APPEND = (HERE / "stocky_dd_append.py").as_posix()


def gate_admits(kind: str = "lane") -> bool:
    gate = runpy.run_path(str(HERE / "stocky_model_gate.py"), run_name="stocky_model_gate")
    try:
        return gate["run"](kind)
    except Exception as exc:  # same fail-open policy as the gate itself
        gate["log"](f"FAIL-OPEN {kind} (lane_pre): {type(exc).__name__}: {exc}")
        return True


def main() -> int:
    owner = f"lane-{os.getpid()}-{int(time.time())}"
    names = L.company_names()
    picked = None
    for st in P.candidates(L.MIN_AGE_DAYS):
        if L.claim(st["ticker"], owner):
            picked = st
            break
    if picked is None:
        print(json.dumps({"wakeAgent": False}))
        return 0
    t = picked["ticker"]
    if not gate_admits("lane"):
        L.release(t)
        print(json.dumps({"wakeAgent": False}))
        return 0
    L.ledger({"event": "claim", "ticker": t, "owner": owner})
    print(P.context_block(picked, names.get(t, "")))
    print(f"\nWRITE STEP: put your bullets (one per line, starting '- [TAG]') in "
          f"D:/Hermes/profiles/stocky/cache/scratch/dd_{t}.md, then run:\n"
          f"  python \"{APPEND}\" --ticker {t} --owner {owner} --bullets "
          f"\"D:/Hermes/profiles/stocky/cache/scratch/dd_{t}.md\"\n"
          f"It lints, drops near-duplicates of existing note text and appends at EOF. Exit 2 = fix the "
          f"listed bullets and re-run; exit 3 = stop without writing.")
    print("Model gate: admitted. You have the local model slot to yourself for this run.")
    print(json.dumps({"wakeAgent": True}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
