"""Hermes cron wrapper: Stocky BOOST worker (script-only, hourly at :40; managed by Claude Code).

Silent and free in NORMAL mode. In BOOST mode it runs the next due task from the boost queue below,
one task per tick, in DP's priority order (2026-12-09):
  1. pit_replay         point-in-time replay of v6 forecasts on past months (strictly no lookahead)
  2. distill            distil boost-mode Opus forecasts into a cheap model that normal mode uses
  3. red_team           red-team agents attacking each current pick
  4. filings_deep       full earnings-call transcripts + 10-K diffs across the graph
  5. new_question_types models propose and test new forecast question types
  then: link_refresh (collectors/discover_links.py, wide), expand_wave (cron_entry expand, bigger wave,
  not on Wednesdays when Claude's weekly expansion task runs). Research lanes, forecast samples and the
  shortlist are boosted inside their own jobs (stocky_mode.py settings), not here.
A task whose script does not exist yet is listed as "not built" and skipped. Every engine/collector
script it calls keeps its own quota guards; boost drops to normal on any usage-limit signal.
"""
import datetime as dt
import json
import os
import runpy
import subprocess
import sys
import time
from pathlib import Path

NET = Path(r"C:\Users\David\Desktop\stock-bot\stock-network")
# The project interpreter (pandas, numpy, sklearn, edgartools). Hermes runs this wrapper with its own venv python,
# which has none of them (2026-12-10: every task failed with "No module named numpy").
PY = r"C:\Users\David\AppData\Local\Programs\Python\Python312\python.exe"
RETRY_FAILED_S = 3600   # a failed task is retried after an hour, not after its full interval
MODE_LIB = r"D:\Hermes\profiles\stocky\scripts\stocky_mode.py"
STATE = Path(r"D:\Hermes\profiles\stocky\cache\mode\boost_queue.json")
LOCK = STATE.with_suffix(".lock")

# (id, script relative to NET (None = not built yet), args, min hours between runs, timeout s, extra rule)
QUEUE = [
    ("pit_replay", "engine/boost/pit_replay.py", [], 3, 3 * 3600, None),   # 40 Opus calls per run (shares DP Claude plan)
    ("distill", "engine/boost/distill.py", [], 24, 3 * 3600, None),
    ("red_team", "engine/boost/red_team.py", [], 24, 4 * 3600, None),
    ("filings_deep", "engine/boost/filings_deep.py", [], 12, 4 * 3600, None),
    ("new_question_types", "engine/boost/question_types.py", [], 48, 3 * 3600, None),
    ("link_refresh", "collectors/discover_links.py", ["--top", "80", "--cooldown", "30", "--workers", "6"], 20, 4 * 3600, None),
    ("expand_wave", "ops/cron_entry.py", ["expand"], 20, 6 * 3600, "not_wednesday"),
]


# which pool each task spends (governor gate): claude = DP's Claude plan, agy = Antigravity Gemini, local = no LLM quota
TASK_POOL = {"pit_replay": "claude", "red_team": "claude", "filings_deep": "claude", "new_question_types": "claude",
             "distill": "local", "link_refresh": "agy", "expand_wave": "agy"}


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")   # cp1252 consoles choke on the emoji header
    except Exception:
        pass
    # Claude, 2026-12-29: Hermes' scheduler sometimes holds a stale "already running" claim on the 5-min governor for 1-2 h.
    # If governor.json is over 15 min old, run the governor once here (same script the job runs) so lane caps stay current.
    try:
        gj = Path(r"D:\Hermes\profiles\stocky\cache\pools\governor.json")
        if not gj.exists() or time.time() - gj.stat().st_mtime > 900:
            subprocess.run([PY, r"D:\Hermes\scripts\stocky_governor.py"], capture_output=True, timeout=600,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except Exception:
        pass
    try:
        mode = runpy.run_path(MODE_LIB, run_name="stocky_mode_lib")
        ms = mode["settings"]()
    except Exception:
        return  # fail frugal: silent
    # Claude, 2026-12-10: in AUTO the governor decides which kinds of background task have a pool with room
    # (ms["boost_worker"]: claude_tasks = Opus/Sonnet on DP's Claude plan, agy_tasks = Gemini research); BOOST runs
    # whatever its pools allow too; NORMAL stays silent.
    bw = ms.get("boost_worker") or ({"claude_tasks": True, "agy_tasks": True} if ms.get("mode") == "boost" else {})
    if ms.get("mode") == "normal" or not any(bw.values()):
        return  # nothing has room (or normal mode): silent, no work
    STATE.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(LOCK, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        if time.time() - LOCK.stat().st_mtime < 7 * 3600:
            return  # previous boost task still running
        LOCK.unlink(missing_ok=True)
        fd = os.open(LOCK, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    try:
        st = json.loads(STATE.read_text(encoding="utf-8")) if STATE.exists() else {}
        now = time.time()
        not_built = []
        for tid, script, args, every_h, timeout, rule in QUEUE:
            if script is None or not (NET / script).exists():
                not_built.append(tid)
                continue
            if rule == "not_wednesday" and dt.date.today().weekday() == 2:
                continue
            kind = TASK_POOL.get(tid, "local")
            if kind == "claude" and not bw.get("claude_tasks") or kind == "agy" and not bw.get("agy_tasks"):
                continue   # its pool has no room right now (governor)
            prev = st.get(tid, {})
            wait = every_h * 3600 if prev.get("rc", 0) == 0 else RETRY_FAILED_S
            if now - prev.get("last", 0) < wait:
                continue
            env = dict(os.environ, STOCKNET_WAVE=str(ms.get("expand_wave") or 20), STOCKY_MODE=str(ms.get("mode")))
            t0 = time.time()
            try:
                r = subprocess.run([PY, str(NET / script), *args], cwd=str(NET), env=env,
                                   capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)
                rc, out = r.returncode, (r.stdout or "") + (r.stderr or "")
            except subprocess.TimeoutExpired:
                rc, out = 124, f"timed out after {timeout}s"
            st[tid] = {"last": now, "rc": rc, "secs": round(time.time() - t0)}
            STATE.write_text(json.dumps(st, indent=1), encoding="utf-8")
            sig = mode["auto_check"](force=True)
            tail = "\n".join(out.strip().splitlines()[-12:])
            print(f"## ⚡ Boost task {tid} — rc {rc} in {st[tid]['secs']}s\n{tail}"
                  + (f"\n\nBoost auto-dropped to NORMAL: {'; '.join(sig)}" if sig else ""))
            return
        if not_built and not st.get("_warned_not_built_" + dt.date.today().isoformat()):
            st["_warned_not_built_" + dt.date.today().isoformat()] = True
            STATE.write_text(json.dumps(st, indent=1), encoding="utf-8")
            print(f"⚡ Boost worker: nothing due. Not built yet: {', '.join(not_built)}.")
    finally:
        os.close(fd)
        LOCK.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
