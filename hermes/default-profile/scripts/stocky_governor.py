"""Stocky governor: every 5 minutes, read every pool's live usage and set how hard Stocky works and where.

Hermes main-profile script job "Stocky governor" (every 5 min, no agent; replaces the 30-min watchdog job, whose checks
run from here every 30 min). Silent unless the watchdog has something to say. Claude, 2026-12-10, DP: "an agent that
never sleeps and doesn't need me to turn it on and off and choose models dynamically to maximize utilization".

    python D:/Hermes/scripts/stocky_governor.py            # probe pools, decide, apply (what the job runs)
    python D:/Hermes/scripts/stocky_governor.py --dry      # probe + decide, print, change nothing
    python D:/Hermes/scripts/stocky_governor.py --show     # print the last decision

What it decides (written to D:/Hermes/profiles/stocky/cache/pools/governor.json; stocky_mode.settings() hands these
values to every reader while the mode is AUTO, and the lane caps also apply in BOOST / NORMAL):
  lane_caps     deep-dive lanes running at once per pool. Lanes 2-40 run on Claude Haiku (DP's Claude plan),
                the other lanes on the best Nous deal (Hy4 80% off; Plus included usage). The model gate admits a
                lane only while its pool is under its cap and the total is under gate_max_active.
                  claude: plenty 4, ok 2, over weekly pace 0, out 0   (boost: 6 / 6 / 1 / 0; 12 Haiku runs hit 429)
                  nous:   plenty 12, ok 8, over pace 2, out 0          (boost: 12 unless out)
  total         auto: min(12, sum of caps); boost: 12; normal: 1 (old frugal setup)
  router_slots  concurrent single-shot calls per pool for stocky_router.py (research leads, engine fallbacks)
  dd_min_age_days  work supply: the longest re-dive interval (7, 5, 3, 2, 1 days) that still leaves at least
                2 x total names due, so open capacity is never idle ("never sleeps"); normal mode keeps 7
  boost_worker  which heavy background tasks may run now (by the pool they spend)
  cron model    supervisor / validator / unpinned jobs: Haiku while Claude is under pace, else the Nous deal model
Hermes config.yaml cron.max_parallel_jobs = total + 2 (script jobs never wait behind lanes).
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import runpy
import sys
import time
from pathlib import Path

STOCKY = Path(r"D:\Hermes\profiles\stocky")
SCRIPTS = STOCKY / "scripts"
STATE = STOCKY / "cache" / "pools"
GOV = STATE / "governor.json"
GOV_LOG = STATE / "governor_log.jsonl"
CONFIG = STOCKY / "config.yaml"
WATCHDOG = Path(r"D:\Hermes\scripts\stocky_watchdog.py")
WATCHDOG_EVERY_S = 30 * 60
MAX_TOTAL = 12
HAIKU = ("claude-haiku-5-5", "anthropic")

CLAUDE_CAP = {"auto": {"plenty": 4, "ok": 2}, "boost": {"plenty": 6, "ok": 6, "conserve": 1}}
NOUS_CAP = {"auto": {"plenty": 12, "ok": 8, "conserve": 2, "unknown": 4},
            "boost": {"plenty": 12, "ok": 12, "conserve": 6, "unknown": 8}}
ROUTER_SLOTS = {"plenty": 4, "ok": 2, "conserve": 1, "busy": 1, "unknown": 1}


def lib(name):
    return runpy.run_path(str(SCRIPTS / name), run_name=name.replace(".py", "_lib"))


def due_counts(ages=(7, 5, 3, 2, 1)):
    sys.path.insert(0, str(SCRIPTS))
    import stocky_dd_pick as P
    return {a: len(list(P.candidates(a))) for a in ages}


def decide(st, mode):
    pools = st.get("pools", {})
    s = {k: v.get("state", "unknown") for k, v in pools.items()}
    for k in list(s):   # a fresh limit error overrides the probe
        try:
            s[k] = POOLS["state_of"](k, max_age_s=6 * 3600)
        except Exception:
            pass
    m = "boost" if mode == "boost" else "auto"
    caps = {"claude": CLAUDE_CAP[m].get(s.get("claude"), 0), "nous": NOUS_CAP[m].get(s.get("nous"), 0)}
    reasons = [f"{k}: {v}" for k, v in s.items()]
    if mode == "normal":
        total = 1
        best = "claude" if caps["claude"] else "nous"
        caps = {"claude": 1 if best == "claude" else 0, "nous": 1 if best == "nous" else 0}
    elif mode == "boost":
        total = MAX_TOTAL
    else:
        total = max(1, min(MAX_TOTAL, caps["claude"] + caps["nous"]))
    caps = {k: min(v, total) for k, v in caps.items()}

    # work supply
    try:
        due = due_counts()
    except Exception as e:
        due, reasons = {}, reasons + [f"due count failed: {e!r}"[:120]]
    if mode == "normal":
        age = 7
    else:
        need = 2 * total
        age = next((a for a in (7, 5, 3, 2) if due.get(a, 0) >= need), 1)
        if mode == "boost":
            age = min(age, 2)

    research_room = any(s.get(p) == "plenty" for p in ("agy_claude", "agy_gemini", "claude"))
    heavy_claude = s.get("claude") == "plenty" or (mode == "boost" and s.get("claude") in ("ok", "plenty"))
    agy_any = any(s.get(p) in ("plenty", "ok") for p in ("agy_claude", "agy_gemini"))
    settings = {
        "max_parallel_jobs": total + 2,
        "gate_max_active": total,
        "lane_wait_s": 45 if total <= 1 else 180,
        "lanes_yield_to_priority": total <= 2,
        "dd_min_age_days": age,
        "lane_agy_followups": 6 if research_room and total > 1 else 2,
        "validator_max_per_run": 3 if total <= 1 else min(10, 3 + total // 2),
        "agy_daily_cap": 2000 if research_room and total > 1 else 400,
        "agy_min_gap_s": 3 if total > 1 else 10,
        "agy_lock_wait_s": 90 if total > 1 else 15 * 60,
        "agy_busy_to_claude": False,
        "claude_p_daily_cap": 150,
        # engine forecaster boost: only with room on a pool the forecasters can use (Claude, or agy's Claude bucket)
        "forecast_samples_per_slot": 5 if (mode != "normal" and (heavy_claude or s.get("agy_claude") == "plenty")) else None,
        "forecast_max_parallel": 4 if (mode != "normal" and (heavy_claude or s.get("agy_claude") == "plenty")) else None,
        "forecast_cap_mult": 5 if (mode != "normal" and (heavy_claude or s.get("agy_claude") == "plenty")) else 1,
        "expand_wave": 40 if (mode != "normal" and agy_any and total >= 6) else 0,
        "pool_lane_caps": caps,
        "boost_worker": {"claude_tasks": mode != "normal" and heavy_claude,
                         "agy_tasks": mode != "normal" and agy_any},
    }
    router_slots = {p: ROUTER_SLOTS.get(v, 0) if v not in ("out", "down") else 0 for p, v in s.items()}
    router_slots["gemma"] = 1 if s.get("gemma") not in ("down",) else 0
    # cron model for unpinned agent jobs (supervisor, validator, the consolidated lane)
    if s.get("claude") in ("plenty", "ok"):
        cron_model = HAIKU
    elif s.get("nous") not in ("out", "down"):
        R = lib("stocky_router.py")
        cron_model = (R["nous_model"]("best") or "upstage/solar-mini-4-5:free", "nous")
    else:
        cron_model = HAIKU   # Hermes' fallback chain (solar-mini, Hy4, Gemma) takes over on errors
    summary = (f"{mode.upper()}: {total} at once (Claude lanes {caps['claude']}, Nous lanes {caps['nous']}), "
               f"re-dive every {age} d ({due.get(age, '?')} due), cron model {cron_model[0]}")
    return {"mode": mode, "decided_at": dt.datetime.now().isoformat(timespec="seconds"), "epoch": time.time(),
            "pool_states": s, "lane_caps": caps, "total": total, "router_slots": router_slots,
            "due": due, "cron_model": list(cron_model), "settings": settings, "summary": summary, "reasons": reasons}


# ------------------------------------------------------------------ apply to Hermes config
def _cron_block_get(txt, key):
    m = re.search(r"(?m)^cron:\n((?:[ \t]+.*\n)+)", txt)
    if not m:
        return None
    k = re.search(rf"(?m)^[ \t]+{key}:[ \t]*(\S+)", m.group(1))
    return k.group(1) if k else None


def _cron_block_set(txt, key, value):
    return re.sub(rf"(?m)^(cron:\n(?:[ \t]+.*\n)*?[ \t]+{key}:[ \t]*)\S+", lambda m: m.group(1) + str(value), txt, count=1)


def apply_config(d):
    txt = CONFIG.read_text(encoding="utf-8")
    new = _cron_block_set(txt, "max_parallel_jobs", d["settings"]["max_parallel_jobs"])
    model, prov = d["cron_model"]
    # hysteresis: switch the cron model only when the same choice was made on the previous run too
    prev = {}
    try:
        prev = json.loads(GOV.read_text(encoding="utf-8"))
    except Exception:
        pass
    if list(prev.get("cron_model") or []) == [model, prov]:
        new = _cron_block_set(new, "model", model)
        new = _cron_block_set(new, "model_provider", prov)
    changed = []
    if new != txt:
        for k in ("max_parallel_jobs", "model", "model_provider"):
            a, b = _cron_block_get(txt, k), _cron_block_get(new, k)
            if a != b:
                changed.append(f"cron.{k} {a} -> {b}")
        tmp = CONFIG.with_suffix(".yaml.gov_tmp")
        tmp.write_text(new, encoding="utf-8")
        os.replace(tmp, CONFIG)
    return changed


def decide_and_apply(probe=True, dry=False):
    global POOLS
    POOLS = lib("stocky_pools.py")
    st = POOLS["probe_all"]() if probe else (POOLS["load"]() or POOLS["probe_all"]())
    mode_lib = lib("stocky_mode.py")
    mode = mode_lib["current"](check=True)
    d = decide(st, mode)
    if dry:
        return d, []
    changed = apply_config(d)
    d["applied"] = changed
    STATE.mkdir(parents=True, exist_ok=True)
    tmp = GOV.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, indent=1), encoding="utf-8")
    os.replace(tmp, GOV)
    with open(GOV_LOG, "a", encoding="utf-8") as f:
        f.write(json.dumps({"ts": d["decided_at"], "summary": d["summary"], "states": d["pool_states"],
                            "changed": changed}) + "\n")
    return d, changed


POOLS = None


def main(argv):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    if "--show" in argv:
        print(GOV.read_text(encoding="utf-8") if GOV.exists() else "no decision yet")
        return 0
    dry = "--dry" in argv
    try:
        d, changed = decide_and_apply(probe=True, dry=dry)
    except Exception as e:
        print(f"## Stocky governor failed: {type(e).__name__}: {e}")
        return 1
    if dry or "--verbose" in argv:
        print(json.dumps(d, indent=1))
    # watchdog checks every 30 min (silent unless something is wrong)
    stamp = STATE / "watchdog_last"
    if not dry and (not stamp.exists() or time.time() - stamp.stat().st_mtime >= WATCHDOG_EVERY_S):
        stamp.write_text(str(time.time()), encoding="utf-8")
        try:
            runpy.run_path(str(WATCHDOG), run_name="__main__")
        except SystemExit:
            pass
        except Exception as e:
            print(f"## Stocky watchdog failed: {type(e).__name__}: {e}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
