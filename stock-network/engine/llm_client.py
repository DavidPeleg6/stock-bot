"""Stocky v6: one entry point for every forecaster slot (engine/forecasters.json).

ask_json(prompt, slot, tag) dispatches on slot["kind"]:
  "agy"        -> agy_client._run_once with the slot's Gemini model (Stocky's agy lock is honoured for call spacing)
  "claude_cli" -> `claude -p --model <alias> --allowedTools WebSearch,WebFetch --output-format json`, prompt on STDIN
                  (claude.cmd is a batch shim: never pass the prompt as an argument). The resolved model id is read from
                  the JSON's modelUsage, so a new model behind an alias is detected (tournament registers it, A5).
Raw I/O goes to engine/logs/llm_<slot>_<tag>_<stamp>.txt; per-slot daily usage to engine/logs/llm_usage_<date>.json.
"""
import json, os, shutil, subprocess, sys, tempfile, threading, time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import agy_client  # noqa: E402

ENGINE = Path(__file__).resolve().parent
LOGS = ENGINE / "logs"
SLOTS_PATH = ENGINE / "forecasters.json"
STOCKY_AGY_DIR = Path(r"D:\Hermes\profiles\stocky\cache\agy")   # stocky_agy.py: agy.lock + last_call (min gap 10 s)
AGY_MIN_GAP_S = 10
_tlock = threading.Lock()
LIMIT_RX = __import__("re").compile(r"hit your .{0,20}limit|usage limit|rate.?limit|quota|resource.?exhausted|429|out of (usage|credits)", __import__("re").I)
COOLDOWN_S = 30 * 60
_agy_model_lock = threading.Lock()


def _find_claude():
    env = os.environ.get("CLAUDE_BIN")
    if env:
        return env
    for cand in (shutil.which("claude.cmd"), shutil.which("claude"),
                 str(Path.home() / "AppData" / "Roaming" / "npm" / "claude.cmd")):
        if cand and Path(cand).exists():
            return cand
    return "claude"


CLAUDE_BIN = _find_claude()


STOCKY_MODE = Path(r"D:\Hermes\profiles\stocky\scripts\stocky_mode.py")


def mode_settings():
    """Stocky compute mode (boost/normal, DP 2026-12-09). Any error means normal (no overrides)."""
    try:
        import runpy
        return runpy.run_path(str(STOCKY_MODE), run_name="stocky_mode_lib")["settings"]()
    except Exception:
        return {"mode": "normal"}


def load_cfg(path=None):
    p = Path(path) if path else SLOTS_PATH
    cfg = json.loads(p.read_text(encoding="utf-8"))
    if path is None:   # boost: more samples, more parallelism, higher per-slot daily caps (file itself unchanged)
        ms = mode_settings()
        if ms.get("forecast_samples_per_slot"):
            cfg["samples_per_slot"] = int(ms["forecast_samples_per_slot"])
        if ms.get("forecast_max_parallel"):
            cfg["max_parallel"] = int(ms["forecast_max_parallel"])
        mult = int(ms.get("forecast_cap_mult") or 1)
        if mult > 1:
            for s in cfg.get("slots", []):
                if s.get("daily_cap"):
                    s["daily_cap"] = int(s["daily_cap"]) * mult
        cfg["_mode"] = ms.get("mode", "normal")
    return cfg


def load_slots(path=None, enabled_only=True, ids=None):
    cfg = load_cfg(path)
    out = []
    for s in cfg.get("slots", []):
        if enabled_only and not s.get("enabled", True):
            continue
        if s.get("status") == "benched" and not ids:
            continue
        if ids and s["id"] not in ids:
            continue
        out.append(s)
    return out


# ------------------------------------------------------------------ usage caps
class _FileLock:
    def __init__(self, path, stale_s=600, wait_s=120):
        self.path, self.stale_s, self.wait_s, self.fd = Path(path), stale_s, wait_s, None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.time() + self.wait_s
        while True:
            try:
                self.fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                return self
            except FileExistsError:
                try:
                    if time.time() - self.path.stat().st_mtime > self.stale_s:
                        self.path.unlink()
                        continue
                except FileNotFoundError:
                    continue
                if time.time() > deadline:
                    raise TimeoutError(f"lock busy: {self.path}")
                time.sleep(0.2)

    def __exit__(self, *a):
        try:
            os.close(self.fd)
        finally:
            self.path.unlink(missing_ok=True)


def _usage_path(day=None):
    return LOGS / f"llm_usage_{day or datetime.now():%Y-%m-%d}.json"


def usage(slot_id, day=None):
    p = _usage_path(day)
    try:
        return int((json.loads(p.read_text(encoding="utf-8")) or {}).get(slot_id, {}).get("calls", 0))
    except Exception:
        return 0


def _cooldown_path(slot_id):
    return LOGS / f"llm_cooldown_{slot_id}"


def in_cooldown(slot):
    p = _cooldown_path(slot["id"])
    return p.exists() and time.time() - p.stat().st_mtime < COOLDOWN_S


def _bump(slot_id, ok, seconds, limit_hit=False):
    p = _usage_path()
    with _tlock, _FileLock(LOGS / "llm_usage.lock"):
        try:
            d = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
        except Exception:
            d = {}
        e = d.setdefault(slot_id, {"calls": 0, "ok": 0, "seconds": 0})
        if limit_hit:     # provider/subscription limit: logged, not counted against the slot's daily cap
            e["limit_hits"] = e.get("limit_hits", 0) + 1
            p.write_text(json.dumps(d, indent=1), encoding="utf-8")
            return
        e["calls"] += 1
        e["ok"] += int(bool(ok))
        e["seconds"] = round(e["seconds"] + seconds)
        p.write_text(json.dumps(d, indent=1), encoding="utf-8")


def under_cap(slot):
    return usage(slot["id"]) < int(slot.get("daily_cap", 10 ** 9))


# ------------------------------------------------------------------ backends
def _kill_tree(pid):
    try:
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)], capture_output=True, timeout=30)
    except Exception:
        pass


def _resolved_model(j, alias):
    mu = j.get("modelUsage") or {}
    if not mu:
        return None
    named = [k for k in mu if alias and alias.lower() in k.lower()]
    if named:
        return sorted(named)[0]
    return max(mu, key=lambda k: (mu[k] or {}).get("outputTokens", 0))


def _run_claude(prompt, slot, tag, attempt, timeout):
    LOGS.mkdir(parents=True, exist_ok=True)
    cwd = Path(tempfile.gettempdir()) / "stocknet_llm"
    cwd.mkdir(exist_ok=True)
    if slot.get("no_tools"):   # point-in-time replay (engine/boost/pit_replay.py): no web, no files, nothing after asof
        cmd = [CLAUDE_BIN, "-p", "--model", slot["model"], "--disallowedTools",
               "WebSearch,WebFetch,Bash,Read,Glob,Grep,Edit,Write,NotebookEdit,Task,TodoWrite", "--output-format", "json"]
    else:
        cmd = [CLAUDE_BIN, "-p", "--model", slot["model"], "--allowedTools", "WebSearch,WebFetch", "--output-format", "json"]
    t0 = time.time()
    model_id, text, rc = None, "", None
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    try:
        p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=str(cwd), env=env,
                             text=True, encoding="utf-8", errors="replace")
        try:
            out, err = p.communicate(prompt, timeout=timeout)
            rc = p.returncode
        except subprocess.TimeoutExpired:
            _kill_tree(p.pid)
            out, err = p.communicate()
            out, rc = "[timeout]\n" + (out or ""), -1
    except Exception as e:
        out, err, rc = "", repr(e), -2
    try:
        j = json.loads(out)
        text = j.get("result") or ""
        model_id = _resolved_model(j, slot.get("model"))
        if j.get("is_error"):
            rc = rc or 1
    except Exception:
        text = out or ""
    raw = LOGS / f"llm_{slot['id']}_{tag}_{datetime.now():%Y%m%d_%H%M%S}_{os.getpid()}_{threading.get_ident() % 10000}_try{attempt}.txt"
    raw.write_text(f"# rc={rc} seconds={time.time() - t0:.0f} prompt_chars={len(prompt)} model={model_id}\n# PROMPT:\n{prompt}\n\n# OUTPUT:\n{out}\n"
                   + (f"\n[stderr]\n{err}" if err else ""), encoding="utf-8")
    return text, rc, raw, model_id


STOCKY_AGY_SCRIPT = Path(r"D:\Hermes\profiles\stocky\scripts\stocky_agy.py")
NOUS_EXCLUDE = "agy_claude,agy_gemini,claude,gemma"


def _run_nous(prompt, slot, tag, attempt, timeout):
    """Hermes-only path: Hy4/solar on Nous through the router, no web, no claude/agy (via stocky_agy.py)."""
    LOGS.mkdir(parents=True, exist_ok=True)
    fd, pf = tempfile.mkstemp(suffix=".txt", prefix="stocknet_nous_")
    os.close(fd)
    Path(pf).write_text(prompt, encoding="utf-8")
    cmd = [sys.executable, str(STOCKY_AGY_SCRIPT), "--label", f"llm_{slot['id']}_{tag}",
           "--class", "reasoning", "--exclude", NOUS_EXCLUDE,
           "--prompt-file", pf, "--timeout", str(int(timeout))]
    t0 = time.time()
    out, err, rc = "", "", None
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=int(timeout) + 120)
        out, err, rc = p.stdout, p.stderr, p.returncode
    except subprocess.TimeoutExpired as e:
        def _txt(x):
            return x if isinstance(x, str) else (x or b"").decode("utf-8", "replace")
        out, err, rc = _txt(e.stdout), _txt(e.stderr), -1
    finally:
        try:
            os.unlink(pf)
        except OSError:
            pass
    seconds = time.time() - t0
    raw = LOGS / f"llm_{slot['id']}_{tag}_{datetime.now():%Y%m%d_%H%M%S}_{os.getpid()}_{threading.get_ident() % 10000}_try{attempt}.txt"
    raw.write_text(f"# rc={rc} seconds={seconds:.0f} prompt_chars={len(prompt)} backend=nous(router)\n# PROMPT:\n{prompt}\n\n# OUTPUT:\n{out}\n"
                   + (f"\n[stderr]\n{err}" if err else ""), encoding="utf-8")
    return out, rc, raw, "nous"


def _agy_spacing():
    """Honour Stocky's agy lock only for spacing (take it briefly, never hold it during our call: that would stall its lanes)."""
    lock, last = STOCKY_AGY_DIR / "agy.lock", STOCKY_AGY_DIR / "last_call"
    if not STOCKY_AGY_DIR.exists():
        return
    try:
        with _FileLock(lock, stale_s=20 * 60, wait_s=15 * 60):
            try:
                gap = time.time() - last.stat().st_mtime
                if gap < AGY_MIN_GAP_S:
                    time.sleep(AGY_MIN_GAP_S - gap)
            except FileNotFoundError:
                pass
            last.write_text(f"stocknet-engine {datetime.now().isoformat(timespec='seconds')}", encoding="utf-8")
    except Exception:
        pass


def _run_agy(prompt, slot, tag, attempt, timeout):
    _agy_spacing()
    with _agy_model_lock:     # agy_client reads module globals; one engine agy call at a time
        old = (agy_client.MODEL, agy_client.PROC_TIMEOUT, agy_client.PRINT_TIMEOUT)
        agy_client.MODEL = slot["model"]
        agy_client.PROC_TIMEOUT = int(timeout)
        agy_client.PRINT_TIMEOUT = max(60, int(timeout) - 100)
        try:
            out, rc, raw = agy_client._run_once(prompt, f"{slot['id']}_{tag}", attempt)
        finally:
            agy_client.MODEL, agy_client.PROC_TIMEOUT, agy_client.PRINT_TIMEOUT = old
    return out, rc, raw, slot["model"]


# ------------------------------------------------------------------ Stocky pools (Claude, 2026-12-10, DP: route work by quota)
STOCKY_POOLS = Path(r"D:\Hermes\profiles\stocky\scripts\stocky_pools.py")
# claude -p alias -> the same model inside agy (Antigravity's separate Claude bucket, also has web search)
AGY_EQUIV = {"opus": "claude-opus-5-5-high", "sonnet": "claude-sonnet-5-5-medium", "haiku": "claude-sonnet-5-5-low"}
_pool_cache = {"t": 0, "lib": None}


def _pools_lib():
    if time.time() - _pool_cache["t"] > 60:
        try:
            import runpy
            _pool_cache["lib"] = runpy.run_path(str(STOCKY_POOLS), run_name="stocky_pools_lib")
        except Exception:
            _pool_cache["lib"] = None
        _pool_cache["t"] = time.time()
    return _pool_cache["lib"]


def pool_state(pool):
    lib = _pools_lib()
    try:
        return lib["state_of"](pool, max_age_s=6 * 3600) if lib else "unknown"
    except Exception:
        return "unknown"


def _claude_via_agy(slot):
    """A claude_cli slot runs inside agy (same Claude model) when DP's Claude subscription is over its weekly pace
    or out, and agy's Claude bucket has room. Point-in-time (no_tools) slots never move: agy always has tools."""
    if slot.get("kind") != "claude_cli" or slot.get("no_tools"):
        return None
    alias = str(slot.get("model", "")).lower()
    target = next((v for k, v in AGY_EQUIV.items() if k in alias), None)
    if not target or pool_state("claude") not in ("conserve", "out"):
        return None
    return target if pool_state("agy_claude") in ("plenty", "ok") else None


def _report_limit(slot, text):
    lib = _pools_lib()
    pool = "claude" if slot.get("kind") == "claude_cli" else (
        "agy_claude" if str(slot.get("model", "")).startswith("claude") else (
            "nous" if slot.get("kind") == "nous" else "agy_gemini"))
    try:
        if lib:
            lib["report_limit"](pool, f"engine slot {slot['id']}: {(text or '')[:200]}")
    except Exception:
        pass


def ask_json(prompt, slot, tag, require_keys=None, retries=1, timeout=None):
    """-> (obj | None, info). info: slot, model (resolved id), attempts, raw_files, ok, seconds, capped."""
    info = {"slot": slot["id"], "model": None, "attempts": 0, "raw_files": [], "ok": False, "seconds": 0, "capped": False}
    timeout = timeout or slot.get("timeout_s", 900)
    for attempt in range(retries + 1):
        if not under_cap(slot) or in_cooldown(slot):
            info["capped"] = True
            info["cooldown"] = in_cooldown(slot)
            return None, info
        info["attempts"] += 1
        t0 = time.time()
        via = _claude_via_agy(slot)
        # DP 2026-12-16: Stocky may use at most 20% of each Claude 5-hour window. When DP's Claude plan is out for Stocky
        # and the call cannot move to agy, the slot waits (capped) instead of spending Claude.
        if not via and slot.get("kind") == "claude_cli" and pool_state("claude") == "out":
            info["capped"] = True
            info["cooldown"] = True
            info["reason"] = "claude pool out (Stocky cap: 20% of the 5-hour window)"
            return None, info
        if via:
            info["via"] = f"agy:{via}"
            text, rc, raw, mid = _run_agy(prompt, {**slot, "model": via}, tag, attempt, timeout)
        elif slot["kind"] == "claude_cli":
            text, rc, raw, mid = _run_claude(prompt, slot, tag, attempt, timeout)
        elif slot["kind"] == "agy":
            text, rc, raw, mid = _run_agy(prompt, slot, tag, attempt, timeout)
        elif slot["kind"] == "nous":
            text, rc, raw, mid = _run_nous(prompt, slot, tag, attempt, timeout)
        else:
            raise ValueError(f"unknown slot kind {slot['kind']}")
        dt = time.time() - t0
        info["seconds"] += round(dt)
        info["raw_files"].append(str(raw))
        info["model"] = mid or info["model"]
        obj = agy_client.extract_json(text, require_keys)
        limit_hit = obj is None and bool(LIMIT_RX.search((text or "")[:600]))
        _bump(slot["id"], obj is not None, dt, limit_hit)
        if limit_hit:   # stop hammering: the slot pauses for COOLDOWN_S (other slots keep going); generate resumes later
            _report_limit({**slot, "model": via or slot.get("model"), "kind": "agy" if via else slot["kind"]}, text)
            _cooldown_path(slot["id"]).write_text(f"{datetime.now().isoformat(timespec='seconds')} {(text or '')[:200]}", encoding="utf-8")
            print(f"[llm:{slot['id']}:{tag}] usage limit hit; slot paused {COOLDOWN_S // 60} min: {(text or '')[:120]}", flush=True)
            info["capped"] = True
            info["cooldown"] = True
            return None, info
        if obj is not None:
            info["ok"] = True
            return obj, info
        print(f"[llm:{slot['id']}:{tag}] attempt {attempt} no parseable JSON (rc={rc}); see {raw}", flush=True)
    return None, info


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--slot", default="claude-sonnet")
    a = ap.parse_args()
    s = load_slots(ids=[a.slot], enabled_only=False)[0]
    print(ask_json('Return only this JSON: {"ok": true, "n": 2}', s, "selftest", require_keys=["ok"]))
