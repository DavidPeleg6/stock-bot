"""Stocky model gate: one agent cron run at a time on the single-slot local Gemma server.

Attached as the pre-run `script` of every Stocky agent cron job (via stocky_gate_lane.py or
stocky_gate_priority.py). Hermes runs it before waking the agent; the last stdout line
{"wakeAgent": false} skips the agent for this tick (a silent run, the job fires again on its
next schedule).

Model routing (profile config.yaml, set 2026-12-08):
  primary  = gemma-4-12b-it-Q6_K on the local llama.cpp server (switched from Qwen4 at David's request, 2026-12-08) (llamacpp, 127.0.0.1:18434)
  fallback = upstage/solar-mini-4-5:free via nous (fallback_providers)
Hermes moves a run to solar-mini on its own when Gemma errors (server down, busy/too-large
rejection, timeout) and applies its built-in 429 / Retry-After cooldowns to the free tier.

This gate adds the queue Gemma needs (concurrency 1):
  * "Active" = executions of Stocky agent jobs in claimed/running state (cron/executions.db),
    younger than STALE_HOURS. A gate that is still waiting counts as a waiter, not a run.
  * A run is admitted only when no other admitted run is active and it is first in the queue.
    Queue order: priority jobs (supervisor, validator) first, then oldest waiter.
  * Lanes wait LANE_WAIT_S, priority jobs wait PRIORITY_WAIT_S; then they skip this tick.
Fails open (admits) if the gate itself breaks, and logs why, so a gate bug never stops the fleet.
"""
import datetime as dt
import json
import os
import sqlite3
import sys
import time
from pathlib import Path

STOCKY = Path(r"D:\Hermes\profiles\stocky")
GATE = STOCKY / "cache" / "model_gate"
WAITING = GATE / "waiting"
LOCK = GATE / "gate.lock"
LOG = GATE / "gate.log"
LAST_ADMIT = GATE / "last_admit"
RECENT_ADMIT_S = 90

MAX_ACTIVE = 1            # Gemma slot count: admitted agent runs at once
STALE_HOURS = 4           # ignore claimed/running rows older than this (crashed owners)
LANE_WAIT_S = 45
PRIORITY_WAIT_S = 15 * 60
POLL_S = 10


def log(msg):
    GATE.mkdir(parents=True, exist_ok=True)
    stamp = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(f"{stamp} pid={os.getpid()} {msg}\n")


class FileLock:
    def __enter__(self):
        GATE.mkdir(parents=True, exist_ok=True)
        deadline = time.time() + 30
        while True:
            try:
                self.fd = os.open(LOCK, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                return self
            except (FileExistsError, PermissionError):
                # Windows reports PermissionError while another gate is deleting the lock file.
                try:
                    if time.time() - LOCK.stat().st_mtime > 60:  # stale lock from a killed gate
                        LOCK.unlink()
                        continue
                except (FileNotFoundError, PermissionError):
                    pass
                if time.time() > deadline:
                    raise TimeoutError("gate lock busy for 30s")
                time.sleep(0.2)

    def __exit__(self, *exc):
        os.close(self.fd)
        try:
            LOCK.unlink()
        except FileNotFoundError:
            pass


PROVIDER_POOL = {"anthropic": "claude", "nous": "nous", "llamacpp": "gemma", "custom": "gemma"}


def cron_provider():
    import re
    txt = (STOCKY / "config.yaml").read_text(encoding="utf-8")
    m = re.search(r"(?m)^cron:\n((?:[ \t]+.*\n)+)", txt)
    k = re.search(r"(?m)^[ \t]+model_provider:[ \t]*(\S+)", m.group(1)) if m else None
    return k.group(1) if k else "anthropic"


def job_pools():
    """Every agent job id -> the pool its model runs on (pinned provider, else the profile's cron provider).
    Claude, 2026-12-10: lanes are pinned per pool (lanes 2-40 Claude Haiku, the rest Nous) and the governor caps
    each pool (cache/pools/governor.json lane_caps)."""
    jobs = json.loads((STOCKY / "cron" / "jobs.json").read_text(encoding="utf-8"))["jobs"]
    default = PROVIDER_POOL.get(cron_provider(), "claude")
    out = {}
    for j in jobs:
        if j.get("no_agent"):
            continue
        prov = (j.get("provider") or "").strip()
        out[j["id"]] = PROVIDER_POOL.get(prov, default) if prov else default
    return out


def agent_job_ids():
    return set(job_pools())


def active_by_pool():
    """{pool: running agent executions} (status 'running', younger than STALE_HOURS)."""
    pools = job_pools()
    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=STALE_HOURS)
    db = STOCKY / "cron" / "executions.db"
    con = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True, timeout=10)
    try:
        rows = con.execute("SELECT job_id, claimed_at FROM executions WHERE status = 'running'").fetchall()
    finally:
        con.close()
    out = {}
    for job_id, claimed in rows:
        if job_id not in pools:
            continue
        try:
            if dt.datetime.fromisoformat(claimed) < cutoff:
                continue
        except (TypeError, ValueError):
            pass
        out[pools[job_id]] = out.get(pools[job_id], 0) + 1
    return out


def active_agent_runs():
    ids = agent_job_ids()
    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=STALE_HOURS)
    db = STOCKY / "cron" / "executions.db"
    con = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True, timeout=10)
    try:
        rows = con.execute(
            # 'claimed' rows are only queued in the scheduler pool (cron.max_parallel_jobs) and use no
            # model yet; counting them deadlocked the gate on 2026-12-09.
            "SELECT job_id, claimed_at FROM executions WHERE status = 'running'").fetchall()
    finally:
        con.close()
    n = 0
    for job_id, claimed in rows:
        if job_id not in ids:
            continue
        try:
            if dt.datetime.fromisoformat(claimed) < cutoff:
                continue
        except (TypeError, ValueError):
            pass
        n += 1
    return n


def pid_alive(pid):
    if pid == os.getpid():
        return True
    try:
        import ctypes
        k32 = ctypes.windll.kernel32
        h = k32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        code = ctypes.c_ulong()
        ok = k32.GetExitCodeProcess(h, ctypes.byref(code))
        k32.CloseHandle(h)
        return bool(ok) and code.value == 259  # STILL_ACTIVE
    except Exception:
        return True  # can't tell: keep it, the age limit still applies


def waiters():
    out = []
    for p in WAITING.glob("*.json"):
        try:
            w = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        # a waiter whose process is gone, or older than the longest wait + slack, is left over
        # from a killed gate
        if not pid_alive(w.get("pid", 0)) or time.time() - w.get("ts", 0) > PRIORITY_WAIT_S + 120:
            p.unlink(missing_ok=True)
            continue
        out.append(w)
    return out


def queue_key(w):
    return (0 if w["kind"] == "priority" else 1, w["ts"], w["pid"])


def priority_queued():
    """Names of non-lane jobs (supervisor, validator, script jobs such as the daily email or the
    monthly close) that are claimed and waiting in the scheduler queue. With cron.max_parallel_jobs=1
    the queue is FIFO, so lanes yield to these instead of taking the slot ahead of them."""
    jobs = json.loads((STOCKY / "cron" / "jobs.json").read_text(encoding="utf-8"))["jobs"]
    prio = {j["id"]: j.get("name") or j["id"] for j in jobs
            if "deep-dive enrichment" not in (j.get("name") or "")}
    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=STALE_HOURS)
    db = STOCKY / "cron" / "executions.db"
    con = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True, timeout=10)
    try:
        rows = con.execute("SELECT job_id, claimed_at FROM executions WHERE status IN ('claimed','running')").fetchall()
    finally:
        con.close()
    out = []
    for job_id, claimed in rows:
        if job_id in prio:
            try:
                if dt.datetime.fromisoformat(claimed) < cutoff:
                    continue
            except (TypeError, ValueError):
                pass
            out.append(prio[job_id])
    return out


def _mode():
    """Boost/normal knobs from stocky_mode.py (fails frugal: normal values)."""
    try:
        import runpy as _rp
        m = _rp.run_path(str(STOCKY / "scripts" / "stocky_mode.py"), run_name="stocky_mode_lib")
        return m["settings"]()
    except Exception as exc:
        log(f"mode read failed, using normal: {type(exc).__name__}: {exc}")
        return {"mode": "normal", "gate_max_active": MAX_ACTIVE, "lane_wait_s": LANE_WAIT_S,
                "lanes_yield_to_priority": True}


def run(kind):
    ms = _mode()
    max_active = int(ms.get("gate_max_active", MAX_ACTIVE))
    # Per-pool cap (governor). A lane's pool comes from its pre-run wrapper (STOCKY_POOL); other jobs use the cron model.
    pool = os.environ.get("STOCKY_POOL") or PROVIDER_POOL.get(cron_provider(), "claude")
    pool_cap = (ms.get("pool_lane_caps") or {}).get(pool)
    if kind == "lane" and pool_cap is not None and int(pool_cap) <= 0:
        log(f"SKIP lane pool={pool}: governor cap 0 ({ms.get('mode')})")
        return False
    if kind == "lane" and ms.get("lanes_yield_to_priority", True):
        try:
            waiting = priority_queued()
        except Exception as exc:
            waiting = []
            log(f"priority check failed: {type(exc).__name__}: {exc}")
        if waiting:
            log(f"YIELD lane: priority job(s) queued: {', '.join(waiting)[:200]}")
            return False
    wait_s = PRIORITY_WAIT_S if kind == "priority" else int(ms.get("lane_wait_s", LANE_WAIT_S))
    me = {"pid": os.getpid(), "kind": kind, "ts": time.time(), "pool": pool}
    mine = WAITING / f"{me['pid']}.json"
    WAITING.mkdir(parents=True, exist_ok=True)
    mine.write_text(json.dumps(me), encoding="utf-8")
    deadline = time.time() + wait_s
    try:
        while True:
            with FileLock():
                ws = waiters()
                active = active_agent_runs()          # includes this run and every waiter
                # A waiter with no execution row (a manual `hermes cron run`) can push this below 0.
                admitted_others = max(0, active - len(ws))
                # Guard the gap between an admit and its run showing up as admitted: no second
                # admit within RECENT_ADMIT_S of the last one.
                try:
                    if time.time() - LAST_ADMIT.stat().st_mtime < RECENT_ADMIT_S:
                        admitted_others = max(admitted_others, max_active) if max_active == 1 else admitted_others
                except FileNotFoundError:
                    pass
                first = min(ws, key=queue_key)["pid"] == me["pid"] if ws else True
                pool_ok = True
                if kind == "lane" and pool_cap is not None:
                    # running rows include every waiter (this one too); admitted = running - waiters, per pool
                    in_pool = active_by_pool().get(pool, 0) - sum(1 for w in ws if w.get("pool") == pool)
                    pool_ok = max(0, in_pool) < int(pool_cap)
                if admitted_others < max_active and pool_ok and (first or max_active > 1):
                    LAST_ADMIT.write_text(str(me["pid"]), encoding="utf-8")
                    mine.unlink(missing_ok=True)
                    log(f"ADMIT {kind} pool={pool} cap={pool_cap} mode={ms.get('mode')} active={active} waiters={len(ws)} "
                        f"admitted_others={admitted_others}")
                    return True
            if time.time() >= deadline:
                log(f"SKIP {kind} after {wait_s}s: active={active} waiters={len(ws)} "
                    f"admitted_others={admitted_others}")
                return False
            time.sleep(POLL_S)
    finally:
        mine.unlink(missing_ok=True)


def main(kind):
    try:
        ok = run(kind)
    except Exception as exc:  # never let a gate bug stop the fleet
        log(f"FAIL-OPEN {kind}: {type(exc).__name__}: {exc}")
        ok = True
    if ok:
        print("Model gate: admitted (pool " + (os.environ.get("STOCKY_POOL") or "cron model") + "). Hermes falls back to "
              "solar-mini, Hy4, then local Gemma by itself if this model errors. Research follow-ups: stocky_agy.py "
              "(the router picks the pool with room).")
        print(json.dumps({"wakeAgent": True}))
    else:
        print(json.dumps({"wakeAgent": False}))


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "lane")
