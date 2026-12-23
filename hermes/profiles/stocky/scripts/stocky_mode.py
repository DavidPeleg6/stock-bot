"""Stocky compute mode: one flag file that every Stocky job and the stock-network engine read.

AUTO is the default since 2026-12-10 (DP: "an agent that never sleeps and doesn't need me to turn it on and off").
In auto the governor (D:/Hermes/scripts/stocky_governor.py, every 5 min) reads every pool's live usage
(stocky_pools.py) and writes the settings below into cache/pools/governor.json; settings() returns those.
The words stay as overrides:  boost = spend up to 12 in parallel now (pool limits still respected),
normal = the old frugal one-at-a-time setup, auto = back to automatic.

    python D:/Hermes/profiles/stocky/scripts/stocky_mode.py auto       # automatic (default)

    python D:/Hermes/profiles/stocky/scripts/stocky_mode.py boost      # spend tokens freely
    python D:/Hermes/profiles/stocky/scripts/stocky_mode.py boost --until 2026-12-11T00:00   # boost, then normal (PC local time)
    python D:/Hermes/profiles/stocky/scripts/stocky_mode.py normal     # back to the frugal setup
    python D:/Hermes/profiles/stocky/scripts/stocky_mode.py status     # print mode + effective settings
    python D:/Hermes/profiles/stocky/scripts/stocky_mode.py check      # run the usage-limit check now

Flag file: D:/Hermes/profiles/stocky/mode.json  {"mode": "normal"|"boost", "since", "set_by", "reason"}
History:   D:/Hermes/profiles/stocky/cache/mode/mode_log.jsonl

David (2026-12-09): two modes switched by one word, typed to Stocky in the Hermes app or in the
Claude project chat. Boost drops back to normal by itself as soon as a usage limit is hit
(auto_check(), run by every reader at most once a minute and by the 20-min supervisor).

Readers use setting(key). Any error reading the flag means NORMAL settings (fail frugal).
Settings that only matter while a run starts (lanes, gate, agy) take effect on the next run;
cron.max_parallel_jobs is rewritten in the profile config.yaml (Hermes re-reads it every tick).
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import sys
import time
from pathlib import Path

STOCKY = Path(r"D:\Hermes\profiles\stocky")
FLAG = STOCKY / "mode.json"
STATE = STOCKY / "cache" / "mode"
LOG = STATE / "mode_log.jsonl"
CHECK_STAMP = STATE / "last_check"
CONFIG = STOCKY / "config.yaml"
CHECK_EVERY_S = 60
LOOKBACK_S = 30 * 60          # a limit signal counts if it is this recent (and newer than the boost start)

WORDS = {"boost": "boost", "normal": "normal", "auto": "auto", "automatic": "auto"}
GOVERNOR = STATE.parent / "pools" / "governor.json"
GOV_FRESH_S = 20 * 60          # older governor output is ignored (normal values are used)

# Every knob a job reads. NORMAL = the frugal setup as it stood on 2026-12-09 (unchanged behaviour).
MODES = {
    "normal": {
        "max_parallel_jobs": 1,        # Hermes scheduler pool (profile config.yaml cron.max_parallel_jobs)
        "gate_max_active": 1,          # agent runs admitted at once by stocky_model_gate.py
        "lane_wait_s": 45,             # how long a lane waits for the gate before skipping its tick
        "lanes_yield_to_priority": True,
        "dd_min_age_days": 7,          # deep-dive rule: skip a ticker dived in the last N days
        "lane_agy_followups": 2,       # extra agy calls a lane may make after the pre-fetched leads
        "validator_max_per_run": 3,
        "agy_daily_cap": 400,
        "agy_min_gap_s": 10,
        "agy_lock_wait_s": 15 * 60,    # wait for the serialized agy slot; then give up (normal) ...
        "agy_busy_to_claude": False,   # ... or (boost) send the prompt to claude -p instead of waiting
        "claude_p_daily_cap": 150,     # Stocky's claude -p fallback cap
        "forecast_samples_per_slot": None,   # None = engine/forecasters.json value (2)
        "forecast_max_parallel": None,
        "forecast_cap_mult": 1,        # multiplier on each forecaster slot's daily_cap
        "expand_wave": 0,              # 0 = no extra Hermes expansion waves (Claude's weekly task still runs)
    },
    "boost": {
        "max_parallel_jobs": 12,       # DP 2026-12-10: 12 is fine with hosted fallbacks (Haiku -> solar-mini -> HY4 -> Gemma)
        "gate_max_active": 12,
        "lane_wait_s": 180,
        "lanes_yield_to_priority": False,
        "dd_min_age_days": 2,
        "lane_agy_followups": 6,
        "validator_max_per_run": 10,
        "agy_daily_cap": 2000,
        "agy_min_gap_s": 3,
        "agy_lock_wait_s": 90,
        "agy_busy_to_claude": True,
        "claude_p_daily_cap": 1500,
        "forecast_samples_per_slot": 5,
        "forecast_max_parallel": 4,
        "forecast_cap_mult": 5,
        "expand_wave": 40,             # daily wave (not Wednesdays: Claude's weekly expansion task runs then)
    },
}
MODES["auto"] = dict(MODES["normal"])   # placeholder: the governor's computed values replace these

LIMIT_RX = re.compile(r"hit your .{0,20}limit|usage limit|rate.?limit|quota|resource.?exhausted|\b429\b|"
                      r"out of (usage|credits)|too many requests|credit balance|overloaded", re.I)


# ------------------------------------------------------------------ read
def _read_flag() -> dict:
    try:
        d = json.loads(FLAG.read_text(encoding="utf-8"))
        if d.get("mode") in MODES:
            return d
    except FileNotFoundError:
        return {"mode": "auto"}
    except Exception:
        pass
    return {"mode": "normal"}


def governor() -> dict:
    """The governor's last decision, or {} if missing / stale."""
    try:
        g = json.loads(GOVERNOR.read_text(encoding="utf-8"))
        if time.time() - float(g.get("epoch", 0)) < GOV_FRESH_S:
            return g
    except Exception:
        pass
    return {}


def current(check: bool = True) -> str:
    """The effective mode. In boost, runs the usage-limit check (throttled) first."""
    if check:
        try:
            auto_check()
        except Exception as exc:
            _log({"event": "check_error", "error": f"{type(exc).__name__}: {exc}"})
    return _read_flag()["mode"]


def settings(check: bool = True) -> dict:
    """Effective knobs. The governor's values win when fresh and made for the current mode; otherwise the static
    table (auto without a governor = normal values: fail frugal)."""
    m = current(check)
    out = {"mode": m, **MODES[m]}
    g = governor()
    if g.get("mode") == m and isinstance(g.get("settings"), dict):
        out.update(g["settings"])
        out["mode"] = m
    return out


def setting(key: str, check: bool = True):
    return settings(check)[key]


# ------------------------------------------------------------------ write
def _log(rec: dict):
    STATE.mkdir(parents=True, exist_ok=True)
    rec = {"ts": dt.datetime.now().isoformat(timespec="seconds"), **rec}
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec) + "\n")


def _set_parallel(n: int) -> bool:
    """Rewrite cron.max_parallel_jobs in the profile config.yaml (one line, atomically)."""
    txt = CONFIG.read_text(encoding="utf-8")
    new, k = re.subn(r"(?m)^(\s+max_parallel_jobs:\s*)\d+\s*$", lambda m: f"{m.group(1)}{n}", txt, count=1)
    if k != 1:
        return False
    if new != txt:
        tmp = CONFIG.with_suffix(".yaml.mode_tmp")
        tmp.write_text(new, encoding="utf-8")
        os.replace(tmp, CONFIG)
    return True


def _parse_until(until):
    """'2026-12-11', '2026-12-11T00:00', '2026-12-11 00:00' (PC local time, Israel) -> ISO string, or None."""
    if not until:
        return None
    u = str(until).strip().replace(" ", "T")
    d = dt.datetime.fromisoformat(u if "T" in u else u + "T00:00")
    return d.isoformat(timespec="minutes")


def set_mode(mode: str, set_by: str = "manual", reason: str = "", until=None) -> dict:
    mode = WORDS.get(mode.strip().lower(), mode.strip().lower())
    if mode not in MODES:
        raise SystemExit(f"unknown mode {mode!r}; use one of: {', '.join(MODES)}")
    prev = _read_flag()
    rec = {"mode": mode, "since": dt.datetime.now().isoformat(timespec="seconds"),
           "since_epoch": time.time(), "set_by": set_by, "reason": reason}
    if mode == "boost" and until:
        rec["until"] = _parse_until(until)   # auto_check switches to normal at this local time
    if prev.get("mode") == mode and mode == "boost":
        rec["since"], rec["since_epoch"] = prev.get("since", rec["since"]), prev.get("since_epoch", rec["since_epoch"])
    STATE.mkdir(parents=True, exist_ok=True)
    tmp = FLAG.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(rec, indent=1), encoding="utf-8")
    os.replace(tmp, FLAG)
    ok = _set_parallel(MODES[mode]["max_parallel_jobs"]) if mode != "auto" else True
    try:   # re-decide now from the last pool probe (no network), so the switch takes effect this minute
        import runpy
        runpy.run_path(r"D:\Hermes\scripts\stocky_governor.py", run_name="stocky_governor_lib")["decide_and_apply"](probe=False)
    except Exception as exc:
        _log({"event": "governor_apply_error", "error": f"{type(exc).__name__}: {exc}"})
    _log({"event": "set", "from": prev.get("mode"), "to": mode, "set_by": set_by, "reason": reason, "until": rec.get("until"),
          "config_parallel_ok": ok})
    return rec


# ------------------------------------------------------------------ auto drop
def _fresh(p: Path, since: float) -> bool:
    try:
        m = p.stat().st_mtime
    except FileNotFoundError:
        return False
    return m >= since and time.time() - m < LOOKBACK_S


def _primary_model() -> str:
    try:
        m = re.search(r"(?ms)^cron:\s*\n(?:\s+.*\n)*?\s+model:\s*(\S+)", CONFIG.read_text(encoding="utf-8"))
        return m.group(1) if m else ""
    except Exception:
        return ""


def limit_signals(since: float) -> list[str]:
    """Signs that a usage limit is being hit, newer than `since` (epoch seconds)."""
    out = []
    agy = STOCKY / "cache" / "agy"
    if _fresh(agy / "agy_out_of_usage", since):
        out.append("agy (Gemini) out of usage")
    if _fresh(agy / "claude_out_of_usage", since):
        out.append("claude -p hit its usage limit")
    eng_logs = Path(r"C:\Users\David\Desktop\stock-bot\stock-network\engine\logs")
    for p in eng_logs.glob("llm_cooldown_*"):
        if _fresh(p, since):
            out.append(f"engine forecaster {p.name[len('llm_cooldown_'):]} hit a usage limit")
    # Hermes agent runs: a limit error, or a run that had to fall back off the primary model.
    audit = STOCKY / "cron" / "usage_audit.jsonl"
    try:
        with open(audit, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - 400_000))
            tail = f.read().decode("utf-8", "replace").splitlines()[1:]
    except FileNotFoundError:
        tail = []
    primary = _primary_model()
    cutoff = max(since, time.time() - LOOKBACK_S)
    errs = fallbacks = 0
    for ln in tail:
        try:
            r = json.loads(ln)
            ts = dt.datetime.fromisoformat(r["ts"].replace("Z", "+00:00")).timestamp()
        except Exception:
            continue
        if ts < cutoff:
            continue
        if r.get("error") and LIMIT_RX.search(str(r["error"])):
            errs += 1
        # (2026-12-10) no longer counting runs on a non-primary model: the primary changes between
        # Haiku / Gemma / solar-mini and a run on a free fallback is not a usage limit. That rule dropped boost
        # to normal by mistake at 11:03 on 2026-12-10.
    if errs:
        out.append(f"{errs} Hermes run(s) hit a rate/usage limit")
    # Hermes logs provider 429s here even when the run then succeeds on a fallback model (usage_audit has no error then).
    # Our own account limits only: free-tier "at capacity upstream" 429s are not ours and do not count.
    try:
        with open(STOCKY / "logs" / "errors.log", "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - 300_000))
            elog = f.read().decode("utf-8", "replace").splitlines()[1:]
    except FileNotFoundError:
        elog = []
    hits = 0
    for ln in elog:
        if "RateLimitError" not in ln or "not your API key" in ln:
            continue
        try:
            ts = dt.datetime.strptime(ln[:19], "%Y-%m-%d %H:%M:%S").timestamp()
        except ValueError:
            continue
        if ts >= cutoff and ("exceed your account" in ln or "provider=anthropic" in ln):
            hits += 1
    if hits >= 3:
        out.append(f"{hits} Anthropic rate-limit errors (429) in Stocky's runs")
    return out


def auto_check(force: bool = False) -> list[str]:
    flag = _read_flag()
    if flag["mode"] != "boost":
        return []
    STATE.mkdir(parents=True, exist_ok=True)
    if flag.get("until"):
        try:
            if dt.datetime.now() >= dt.datetime.fromisoformat(flag["until"]):
                set_mode("auto", set_by="auto", reason=f"boost expired ({flag['until']})")
                return [f"boost expired at {flag['until']}"]
        except ValueError:
            pass
    if not force:
        try:
            if time.time() - CHECK_STAMP.stat().st_mtime < CHECK_EVERY_S:
                return []
        except FileNotFoundError:
            pass
    CHECK_STAMP.write_text(str(time.time()), encoding="utf-8")
    sig = limit_signals(float(flag.get("since_epoch") or 0))
    # DP 2026-12-10: "an agent that never sleeps ... choose models dynamically". A single pool at its limit
    # (agy, claude -p, an engine forecaster slot, Anthropic 429s that Hermes routes to solar-mini/Hy4) only pauses
    # that pool: each already cools down on its own. Boost drops only when Stocky's runs themselves fail on limits,
    # i.e. the whole fallback chain is exhausted. Pool signals are logged for the watchdog / router.
    fatal = [s for s in sig if "Hermes run(s) hit a rate/usage limit" in s and int(s.split()[0]) >= 3]
    if sig and not fatal:
        _log({"event": "pool_limited", "signals": sig})
        return []
    if fatal:
        # DP 2026-12-22/23 ("never sleeps"): while the Claude override is on, a burst of failed runs means Anthropic's per-minute
        # API limit at this width, so narrow the Claude lanes (12 -> 6 -> 3 -> 2) and stay in boost; drop only at 2 lanes.
        ov_p = STOCKY / "cache" / "pools" / "claude_override.json"
        try:
            ov = json.loads(ov_p.read_text(encoding="utf-8"))
        except Exception:
            ov = None
        if ov and int(ov.get("claude_lanes", 12)) > 2:
            ov["claude_lanes"] = max(2, int(ov.get("claude_lanes", 12)) // 2)
            ov_p.write_text(json.dumps(ov, indent=1), encoding="utf-8")
            # restart the signal window so the same errors are not counted again at the narrower width
            flag["since_epoch"] = time.time()
            FLAG.write_text(json.dumps(flag, indent=1), encoding="utf-8")
            _log({"event": "narrowed", "claude_lanes": ov["claude_lanes"], "signals": sig})
            return []
        if ov:   # at the narrowest width this is the plan's own limit (e.g. the 5-hour window): stay in boost and wait it out
            flag["since_epoch"] = time.time()
            FLAG.write_text(json.dumps(flag, indent=1), encoding="utf-8")
            _log({"event": "held_at_min", "signals": sig})
            return []
        set_mode("normal", set_by="auto", reason="usage limit: " + "; ".join(sig))
    return sig


def describe() -> str:
    f = _read_flag()
    head = f"Stocky mode: {f['mode'].upper()}"
    if f.get("until"):
        head += f" until {f['until']}"
    if f.get("since"):
        head += f" since {f['since']} (set by {f.get('set_by', '?')}{': ' + f['reason'] if f.get('reason') else ''})"
    s = settings(check=False)
    g = governor()
    lines = [head]
    if g:
        lines.append(f"  governor {g.get('decided_at')}: {g.get('summary', '')}")
        for k, v in (g.get("lane_caps") or {}).items():
            lines.append(f"  lanes on {k}: up to {v} at once")
    return "\n".join(lines + [f"  {k} = {v}" for k, v in s.items() if k != "mode"])


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    cmd = (argv[0] if argv else "status").lower()
    by = "manual"
    if "--by" in argv:
        by = argv[argv.index("--by") + 1]
    if cmd in ("status", "show"):
        current(check=True)
        print(describe())
    elif cmd == "check":
        sig = auto_check(force=True)
        print(("Limit signals: " + "; ".join(sig) + " -> switched to NORMAL") if sig else "No usage-limit signals.")
        print(describe())
    elif cmd in MODES or cmd in WORDS:
        until = argv[argv.index("--until") + 1] if "--until" in argv else None
        set_mode(cmd, set_by=by, reason="requested", until=until)
        print(describe())
    else:
        print(__doc__)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
