"""Deterministic first pass of Stocky's 20-min supervisor (pre-run script).

Does the routine queue items in code, which is what most supervisor wakes amount to:
  1) fleet health from jobs.json (lane status counts, 429s, streaks)
  2) viewer freshness: rebuilds build_viewer.py itself when index.html is >30 min old or the
     universe count changed
  0) Claude-sync: lists REQUEST/DECISION/NEW items addressed to Stocky with no reply yet
  4) retirement screen: universe tickers with no/stale OHLCV or no fundamentals (candidates only)
  5) expansion gate: days since last Stocky wave (universe freeze per PORTFOLIO_PLAN §6)
Then it appends the SUPERVISOR_LOG lines itself. The agent is woken only when there is judgment
work: an open Claude-sync item, a retirement candidate, queue-5 expansion (>=14 d since the last
Stocky wave, not Wednesday), or DB-depth work (every 3h; disabled by David's 2026-12-24 stop via
STOP_DEPTH). Otherwise {"wakeAgent": false}.
  --dry-run  report only; no rebuild, no log write.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import stocky_dd_lib as L  # noqa: E402

PY = r"C:\Users\David\AppData\Local\Programs\Python\Python312\python.exe"
SYNC = L.VIEWER / "CLAUDE_SYNC.md"
LOG = L.VIEWER / "SUPERVISOR_LOG.md"
INDEX = L.VIEWER / "index.html"
STATE = L.CACHE / "supervisor_state.json"
VIEWER_MAX_AGE_MIN = 30
STALE_OHLCV_DAYS = 10
DEPTH_EVERY_H = 3      # wake interval for queue item 3 (DB depth); unused while STOP_DEPTH is true
STOP_DEPTH = True      # David 2026-12-24: "no new DB-depth item ... Stop DB-depth work"
ACTION_TYPES = ("REQUEST", "DECISION", "NEW", "QUESTION")


def fleet():
    jobs = json.loads((L.STOCKY / "cron" / "jobs.json").read_text(encoding="utf-8"))["jobs"]
    lanes = [j for j in jobs if "deep-dive enrichment" in (j.get("name") or "") and j.get("enabled")]
    ok = sum(1 for j in lanes if j.get("last_status") == "ok")
    err = [j for j in lanes if j.get("last_status") not in (None, "ok")]
    rl = sum(1 for j in lanes if re.search(r"429|rate.?limit", str(j.get("last_error") or ""), re.I))
    streak2 = sum(1 for j in err if (j.get("failure_streak") or 0) >= 2)
    paused = sum(1 for j in jobs if not j.get("enabled"))
    val = next((j for j in jobs if j.get("name") == "Stocky deep-dive validator"), {})
    return {"lanes": len(lanes), "ok": ok, "error": len(err), "rate_limited": rl, "streak2": streak2,
            "paused_jobs": paused, "validator": val.get("last_status"),
            "mostly_erroring": len(lanes) > 0 and streak2 > len(lanes) / 2}


def open_sync_items():
    text = SYNC.read_text(encoding="utf-8")
    head, _, replies = text.partition("## Stocky replies")
    items = {}
    for m in re.finditer(r"\*\*(C-\d{8}-\d+) \(([A-Z]+)", head):
        items[m.group(1)] = m.group(2)
    answered = set(re.findall(r"(C-\d{8}-\d+)", replies))
    return [(i, k) for i, k in items.items() if k in ACTION_TYPES and i not in answered]


def viewer_state(n_universe: int):
    try:
        st = json.loads(STATE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        st = {}
    age = (time.time() - INDEX.stat().st_mtime) / 60 if INDEX.exists() else 1e9
    changed = st.get("universe_count") not in (None, n_universe)
    return age, changed, st


def rebuild_viewer():
    t0 = time.time()
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    r = subprocess.run([PY, str(L.VIEWER / "build_viewer.py")], cwd=str(L.VIEWER), env=env,
                       capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=900)
    tail = " ".join((r.stdout or "").strip().splitlines()[-3:])[:400]
    return r.returncode, round(time.time() - t0), tail


def retirement_candidates(universe):
    out = []
    cutoff = (dt.date.today() - dt.timedelta(days=STALE_OHLCV_DAYS)).isoformat()
    for t in universe:
        why = []
        f = L.NET / "raw_data" / "ohlcv" / f"{t}.csv"
        if not f.exists():
            why.append("no OHLCV file")
        else:
            with open(f, "rb") as fh:
                fh.seek(0, 2)
                fh.seek(max(0, fh.tell() - 300))
                last = fh.read().decode("utf-8", "replace").strip().splitlines()[-1]
            d = last.split(",")[0]
            if d < cutoff:
                why.append(f"last OHLCV bar {d}")
        if not (L.NET / "raw_data" / "fundamentals" / f"{t}.json").exists():
            why.append("no fundamentals file")
        if why:
            out.append((t, why))
    return out


def days_since_wave():
    a = json.loads((L.NET / "raw_data" / "universe_additions.json").read_text(encoding="utf-8"))
    dates = [w.get("date") for w in a.get("waves", []) if w.get("tickers") and "Stocky" in str(w.get("source"))]
    last = max(dates) if dates else None
    return last, (dt.date.today() - dt.date.fromisoformat(last)).days if last else None


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)
    now = dt.datetime.now().strftime("%Y-%m-%d %H:%M")
    universe = L.load_universe()
    f = fleet()
    lines = [f"- {now} Jerusalem supervisor (script): lanes {f['ok']} ok / {f['error']} error of {f['lanes']}; "
             f"{f['rate_limited']} rate-limited; {f['streak2']} with streak>=2; validator {f['validator']}; "
             f"{f['paused_jobs']} paused jobs."]
    try:  # compute mode (boost/normal); in boost this also runs the usage-limit check that drops to normal
        import runpy as _rp
        _m = _rp.run_path(str(Path(__file__).parent / "stocky_mode.py"), run_name="stocky_mode_lib")
        _sig = [] if a.dry_run else _m["auto_check"](force=True)
        _flag = _m["_read_flag"]()
        lines.append(f"- Mode: {_flag['mode'].upper()}"
                     + (f" since {_flag.get('since')} (by {_flag.get('set_by')})" if _flag.get("since") else "")
                     + (f"; AUTO-DROPPED to normal now: {'; '.join(_sig)}. Tell David in your log." if _sig else ""))
    except Exception as _exc:
        lines.append(f"- Mode check failed: {type(_exc).__name__}: {_exc}")
    if f["mostly_erroring"]:
        lines.append("- no-op: most lanes erroring (streak>=2); no optional work this wake.")
        print("\n".join(lines))
        if not a.dry_run:
            with open(LOG, "a", encoding="utf-8") as fh:
                fh.write("\n".join(lines) + "\n")
        print(json.dumps({"wakeAgent": False}))
        return 0
    age, changed, st = viewer_state(len(universe))
    if age > VIEWER_MAX_AGE_MIN or changed:
        if a.dry_run:
            lines.append(f"- Viewer {age:.0f} min old (universe changed: {changed}) -> would rebuild (dry run).")
        else:
            rc, secs, tail = rebuild_viewer()
            lines.append(f"- Viewer {age:.0f} min old (universe changed: {changed}) -> build_viewer.py rc={rc} "
                         f"in {secs}s: {tail}")
    else:
        lines.append(f"- Viewer {age:.0f} min old, universe {len(universe)} unchanged -> no rebuild.")
    if not a.dry_run:
        st["universe_count"] = len(universe)
        L.CACHE.mkdir(parents=True, exist_ok=True)
        STATE.write_text(json.dumps(st), encoding="utf-8")
    sync = open_sync_items()
    retire = retirement_candidates(universe)
    last_wave, days = days_since_wave()
    lines.append(f"- Claude-sync open items: {', '.join(f'{i} ({k})' for i, k in sync) or 'none'}; "
                 f"retirement candidates: {len(retire)}; last Stocky wave {last_wave} ({days} d ago, "
                 f"expansion {'eligible' if days is not None and days >= 14 else 'skipped'}).")
    wednesday = dt.datetime.now().weekday() == 2   # Claude's weekly expansion - don't stack a Stocky wave
    expansion_due = days is not None and days >= 14 and not wednesday
    depth_due = (not STOP_DEPTH) and time.time() - st.get("last_agent_wake", 0) > DEPTH_EVERY_H * 3600
    wake = bool(sync or retire or depth_due or expansion_due)
    if wake and not a.dry_run:
        st["last_agent_wake"] = time.time()
        STATE.write_text(json.dumps(st), encoding="utf-8")
    if not wake:
        lines.append("- Next queue item: fleet + viewer freshness only (script handled this wake, no agent).")
    print("\n".join(lines))
    if not a.dry_run and not wake:
        with open(LOG, "a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
    if wake:
        print("\nSUPERVISOR PRE-CHECK DONE: items 1 (fleet) and 2 (viewer) are already handled above; "
              "do not redo them. Copy the lines above into your SUPERVISOR_LOG entry.")
        for i, k in sync:
            print(f"OPEN CLAUDE-SYNC ITEM: {i} ({k}) - read only that item in CLAUDE_SYNC.md")
        for t, why in retire[:15]:
            print(f"RETIREMENT CANDIDATE: {t}: {', '.join(why)}")
        if not sync and not retire:
            if expansion_due:
                print(f"No sync items or retirement candidates: expansion due ({days} d since the last Stocky wave) - draft the next wave (queue 5) after a clean validator pass.")
            elif wednesday:
                print("No sync items or retirement candidates: Wednesday is Claude's weekly expansion - queue 5 declined today; queue 3 (DB depth) is stopped by David's 2026-12-24 instruction.")
            else:
                print("No sync items or retirement candidates: queue 3 (DB depth) is stopped by David's 2026-12-24 instruction; no optional work this wake.")
    print(json.dumps({"wakeAgent": wake}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
