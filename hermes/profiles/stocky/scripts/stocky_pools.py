"""Stocky capacity pools: read the live usage of every compute pool Stocky can spend, and pace it.

    python D:/Hermes/profiles/stocky/scripts/stocky_pools.py            # probe now, print the table
    python D:/Hermes/profiles/stocky/scripts/stocky_pools.py --json     # probe now, print status JSON
    python D:/Hermes/profiles/stocky/scripts/stocky_pools.py --cached   # print the last probe (no network)

Claude, 2026-12-10 (DP: "find a way to gain access and view them ... token max on all of them").
Writes D:/Hermes/profiles/stocky/cache/pools/status.json (read by the router, the governor, the gate, the engine).
Stdlib only: Hermes runs this with its own Python.

Pools and how each is read (all verified 2026-12-10):
  claude     Claude Code subscription (claude -p, and Hermes' anthropic provider = the same OAuth account).
             `hermes usage --provider anthropic --json` (Anthropic's OAuth usage endpoint): 5-hour + weekly used %.
  agy_gemini Antigravity, Gemini bucket. `agy usage`: weekly + 5-hour "remaining" %.
  agy_claude Antigravity, "Claude and GPT models" bucket (claude-opus/sonnet-5-5 inside agy). Same command.
  nous       Nous Portal, Hermes Plus plan. Portal GET /api/oauth/account (OAuth token Hermes already holds):
             day / week / month usage-window gauges in basis points. Paid top-up credits are never used
             (keep_going_on_credits false, purchased 0): we only spend included usage.
             GET /v1/models gives the live price list; a model is a "deal" when it is free or its price is at
             least DEAL_MIN_DISCOUNT below its listed original price.
  gemma      Local llama.cpp router on 127.0.0.1:18434 (Gemma 4 12B, one slot): /health + /slots (busy or idle).

Pacing (the point of "token max"): a quota that resets is wasted if it is not used by the reset, and a quota spent
too early starves the rest of the window. For each window we compute where usage SHOULD be now if spending were
even across the window (elapsed fraction x cap), plus a small lead; `room` is that target minus actual use.
  short windows (5 h, day): use-it-or-lose-it, target = cap
  long windows (week, month): target = min(cap, elapsed x cap + LEAD)
Pool state from the tightest window: plenty (room >= 0.04), ok (room > 0), conserve (over pace on a long window),
out (short window spent, or a limit error in the last LIMIT_FRESH_S), down (cannot reach it).
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

STOCKY = Path(r"D:\Hermes\profiles\stocky")
STATE = STOCKY / "cache" / "pools"
STATUS = STATE / "status.json"
HISTORY = STATE / "history.jsonl"
SIGNALS = STATE / "signals.jsonl"          # limit errors reported by the router / engine (append-only)
NOUS_AUTH = Path(r"D:/Hermes/shared/nous_auth.json")
AGY = r"C:\Users\David\AppData\Local\agy\bin\agy.exe"
HERMES = r"D:\Hermes\bin\hermes.exe"
GEMMA_URL = "http://127.0.0.1:18434"
GEMMA_MODEL = "Inkling-2-Mini-UD-IQ3_XXS"   # DP 2026-12-28: local model is now Inkling 2 Mini (pool id stays "gemma")
NOUS_INFER = "https://inference-api.nousresearch.com/v1"

LEAD = 0.05                 # may run this far ahead of even pacing on a long window
LIMIT_FRESH_S = 20 * 60     # a limit error this recent marks the pool out
DEAL_MIN_DISCOUNT = 0.50    # Nous: a paid model counts as a deal at >= 50% off its original price
CATALOG_EVERY_S = 3600

# Caps: the share of each window Stocky may use. The rest is kept for DP's own use and the engine.
CAPS = {
    # DP 2026-12-16: "be frugal ... stocky should only take up to 20% of the 5 hour limit every time" and last the week.
    # The usage API reports the whole account (DP's own use included), so Stocky stops all Claude work once the 5-hour
    # window is at 20% and keeps to half the week, paced (the other half is DP's).
    "claude": {"five_hour": 0.20, "week": 0.50},
    "agy_gemini": {"five_hour": 0.95, "week": 0.90},    # engine's gemini-neon forecaster + plan reviews
    "agy_claude": {"five_hour": 0.95, "week": 0.95},
    # DP 2026-12-16: "I don't mind the usage in the Hermes account going wild": no pacing, use it all; past a limit the
    # governor moves the Nous lanes to the free model, which Nous never counts.
    "nous": {"day": 1.00, "week": 1.00, "month": 1.00},
}

# Temporary override (DP 2026-12-22: "boost now and disregard the limitations on claude usage for now"; "hermes is out of
# tokens, so temporarily take over its load"). While cache/pools/claude_override.json exists (and is not past its
# optional "until"), the Claude caps come from it, and the governor gives Claude the lanes Nous cannot run.
# Hand back:  python D:/Hermes/profiles/stocky/scripts/stocky_pools.py --claude-override off
OVERRIDE = Path(r"D:\Hermes\profiles\stocky\cache\pools\claude_override.json")


def claude_override():
    try:
        o = json.loads(OVERRIDE.read_text(encoding="utf-8"))
    except Exception:
        return None
    try:
        if o.get("until") and dt.datetime.now() >= dt.datetime.fromisoformat(o["until"]):
            return None
    except ValueError:
        pass
    return o


_o = claude_override()
if _o:
    CAPS["claude"] = {"five_hour": float(_o.get("five_hour", 1.0)), "week": float(_o.get("week", 1.0))}
LENGTH_S = {"five_hour": 5 * 3600, "day": 86400, "week": 7 * 86400, "month": 30 * 86400}
SHORT = {"five_hour", "day"}


# ------------------------------------------------------------------ helpers
def _now():
    return dt.datetime.now(dt.timezone.utc)


def _iso(d):
    return d.astimezone().isoformat(timespec="minutes") if d else None


def _parse_ts(s):
    if not s:
        return None
    try:
        d = dt.datetime.fromisoformat(str(s).replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=dt.timezone.utc)
    except ValueError:
        return None


def window(name, used, resets_at, cap):
    """One quota window with its pacing target and room."""
    now = _now()
    length = LENGTH_S[name]
    elapsed = None
    if resets_at:
        start = resets_at - dt.timedelta(seconds=length)
        elapsed = min(1.0, max(0.0, (now - start).total_seconds() / length))
    if name in SHORT or elapsed is None or cap >= 1.0:   # cap 1.0 = unpaced: spend freely up to the limit
        target = cap
    else:
        target = min(cap, elapsed * cap + LEAD)
    return {"name": name, "used": round(used, 4), "cap": cap, "target": round(target, 4),
            "room": round(target - used, 4), "elapsed": None if elapsed is None else round(elapsed, 3),
            "resets_at": _iso(resets_at)}


def classify(windows, limit_hit=None):
    if limit_hit:
        return "out", limit_hit
    if not windows:
        return "unknown", "no usage reading"
    for w in windows:
        if w["name"] in SHORT and w["room"] <= 0:
            return "out", f"{w['name']} window at {w['used']:.0%} (cap {w['cap']:.0%}), resets {w['resets_at']}"
    tight = min(windows, key=lambda w: w["room"])
    if tight["room"] <= 0:
        return "conserve", (f"{tight['name']} {tight['used']:.0%} used vs {tight['target']:.0%} pace target, "
                            f"resets {tight['resets_at']}")
    if tight["room"] < 0.04:
        return "ok", f"{tight['name']} {tight['used']:.0%} used, {tight['room']:.0%} room to pace"
    return "plenty", f"{tight['name']} {tight['used']:.0%} used, {tight['room']:.0%} room to pace"


def recent_signal(pool):
    """A limit error the router or engine reported for this pool in the last LIMIT_FRESH_S."""
    if pool == "agy_gemini":   # stocky_gemini.py marks agy out this way (pauses agy for an hour)
        try:
            f = STOCKY / "cache" / "agy" / "agy_out_of_usage"
            if time.time() - f.stat().st_mtime < 3600:
                return "stocky_gemini.py: agy out of usage " + f.read_text(encoding="utf-8", errors="replace")[:120]
        except (FileNotFoundError, OSError):
            pass
    try:
        with open(SIGNALS, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - 100_000))
            lines = f.read().decode("utf-8", "replace").splitlines()[1:]
    except FileNotFoundError:
        return None
    cutoff = time.time() - LIMIT_FRESH_S
    for ln in reversed(lines):
        try:
            r = json.loads(ln)
        except ValueError:
            continue
        if r.get("pool") == pool and r.get("epoch", 0) >= cutoff:
            until = r.get("until_epoch")
            if until and time.time() >= until:
                continue
            return f"limit error {r.get('ts')}: {str(r.get('detail'))[:120]}"
    return None


def report_limit(pool, detail, until_epoch=None):
    """Called by the router / engine when a call hits a usage or rate limit."""
    STATE.mkdir(parents=True, exist_ok=True)
    rec = {"ts": dt.datetime.now().isoformat(timespec="seconds"), "epoch": time.time(), "pool": pool,
           "detail": str(detail)[:400]}
    if until_epoch:
        rec["until_epoch"] = until_epoch
    with open(SIGNALS, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec) + "\n")


def _run(cmd, timeout=60, env=None):
    r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout,
                       env=env, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return r.returncode, (r.stdout or "") + (r.stderr or "")


# ------------------------------------------------------------------ probes
def probe_claude():
    env = dict(os.environ, HERMES_HOME=str(STOCKY))
    rc, out = _run([HERMES, "usage", "--provider", "anthropic", "--json"], timeout=90, env=env)
    m = re.search(r"\{.*\}", out, re.S)
    if not m:
        return {"pool": "claude", "state": "unknown", "why": f"hermes usage rc={rc}: {out.strip()[:160]}", "windows": []}
    j = json.loads(m.group(0))
    ws = []
    for w in j.get("windows") or []:
        name = {"Current session": "five_hour", "Current week": "week"}.get(w.get("label"))
        if name and w.get("used_percent") is not None:
            ws.append(window(name, float(w["used_percent"]) / 100, _parse_ts(w.get("resets_at")), CAPS["claude"][name]))
    state, why = classify(ws, recent_signal("claude"))
    return {"pool": "claude", "label": "Claude Code subscription", "state": state, "why": why, "windows": ws,
            "source": "Anthropic OAuth usage API via `hermes usage`"}


def probe_agy():
    rc, out = _run([AGY, "usage"], timeout=60)
    rows = {}
    for ln in out.splitlines():
        parts = [p.strip() for p in ln.split("\t")]
        if len(parts) >= 3 and parts[2].endswith("%"):
            bucket = "agy_gemini" if parts[0].lower().startswith("gemini") else "agy_claude"
            name = "week" if "weekly" in parts[1].lower() else "five_hour"
            remaining = float(parts[2].rstrip("%")) / 100
            rows.setdefault(bucket, []).append((name, 1 - remaining, _parse_ts(parts[3]) if len(parts) > 3 else None))
    res = []
    for bucket, label in (("agy_gemini", "Antigravity: Gemini models"), ("agy_claude", "Antigravity: Claude + GPT models")):
        ws = [window(n, u, r, CAPS[bucket][n]) for n, u, r in rows.get(bucket, [])]
        if not ws:
            res.append({"pool": bucket, "label": label, "state": "unknown",
                        "why": f"agy usage rc={rc}: {out.strip()[:160]}", "windows": []})
            continue
        state, why = classify(ws, recent_signal(bucket))
        # A bucket at 0% used with no reset time has not started a window: it is all available.
        res.append({"pool": bucket, "label": label, "state": state, "why": why, "windows": ws, "source": "`agy usage`"})
    return res


def nous_token():
    """The Portal OAuth access token Hermes keeps in D:/Hermes/shared/nous_auth.json (refreshed by stocky_router)."""
    d = json.loads(NOUS_AUTH.read_text(encoding="utf-8"))
    exp = _parse_ts(d.get("expires_at"))
    if exp and (exp - _now()).total_seconds() < 120:
        import runpy
        return runpy.run_path(str(Path(__file__).parent / "stocky_router.py"), run_name="stocky_router_lib")["nous_token"]()
    return d["access_token"], d.get("portal_base_url", "https://portal.nousresearch.com").rstrip("/")


def _get(url, token, timeout=30):
    req = urllib.request.Request(url, headers={"Authorization": "Bearer " + token, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def nous_catalog(token, force=False):
    """Free and discounted models (cached for an hour). Each: id, discount (0..1), free, tools, ctx."""
    cache = STATE / "nous_deals.json"
    try:
        c = json.loads(cache.read_text(encoding="utf-8"))
        if not force and time.time() - c.get("epoch", 0) < CATALOG_EVERY_S:
            return c
    except (FileNotFoundError, ValueError):
        pass
    j = _get(NOUS_INFER + "/models", token, timeout=60)
    deals = []
    for x in j.get("data", []):
        p = x.get("pricing") or {}
        try:
            prompt, compl = float(p.get("prompt", "nan")), float(p.get("completion", "nan"))
        except (TypeError, ValueError):
            continue
        free = prompt == 0 and compl == 0
        orig = p.get("original") or {}
        disc = 0.0
        try:
            if orig:
                op, oc = float(orig.get("prompt", 0)), float(orig.get("completion", 0))
                if op + oc > 0:
                    disc = 1 - (prompt + compl * 4) / (op + oc * 4)   # weight output 4:1, typical agent mix
        except (TypeError, ValueError):
            pass
        if free or disc >= DEAL_MIN_DISCOUNT:
            arch = x.get("architecture") or {}
            if "text" not in (arch.get("output_modalities") or ["text"]):
                continue
            deals.append({"id": x["id"], "free": free, "discount": round(1.0 if free else disc, 3),
                          "prompt_per_m": round(prompt * 1e6, 4), "completion_per_m": round(compl * 1e6, 4),
                          "tools": "tools" in (x.get("supported_parameters") or []),
                          "ctx": x.get("context_length"), "expires": x.get("expiration_date")})
    deals.sort(key=lambda d: (-d["discount"], d["prompt_per_m"]))
    c = {"epoch": time.time(), "fetched": dt.datetime.now().isoformat(timespec="minutes"), "deals": deals,
         "models_total": len(j.get("data", []))}
    STATE.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps(c, indent=1), encoding="utf-8")
    return c


def probe_nous():
    try:
        token, portal = nous_token()
        acct = _get(portal + "/api/oauth/account", token)
    except Exception as e:
        return {"pool": "nous", "label": "Nous Portal (Hermes Plus)", "state": "down",
                "why": f"portal unreachable: {type(e).__name__}: {str(e)[:120]}", "windows": []}
    uw = acct.get("usage_window") or {}
    ws = []
    for g in uw.get("gauges") or []:
        name = g.get("id")
        if name in CAPS["nous"] and g.get("used_bp") is not None:
            r = g.get("resets_at_ms")
            ws.append(window(name, g["used_bp"] / 10000, dt.datetime.fromtimestamp(r / 1000, dt.timezone.utc) if r else None,
                             CAPS["nous"][name]))
    state, why = classify(ws, recent_signal("nous"))
    if acct.get("paid_service_access", {}).get("allowed") is False:
        state, why = "out", f"paid access off: {acct['paid_service_access'].get('reason')}"
    try:
        deals = nous_catalog(token)
    except Exception as e:
        deals = {"deals": [], "error": f"{type(e).__name__}: {e}"}
    sub = acct.get("subscription") or {}
    return {"pool": "nous", "label": f"Nous Portal ({sub.get('plan', 'plan ?')})", "state": state, "why": why, "windows": ws,
            "source": "Portal /api/oauth/account usage gauges",
            "spends_credits": bool(uw.get("keep_going_on_credits")) or bool(uw.get("auto_top_up_enabled")),
            "purchased_credits": acct.get("purchased_credits_remaining"),
            "deals": [d for d in deals.get("deals", [])][:15], "deals_fetched": deals.get("fetched")}


def probe_gemma():
    key = None
    try:
        m = re.search(r"(?m)^\s+api_key:\s*(\S+)", (STOCKY / "config.yaml").read_text(encoding="utf-8"))
        key = m.group(1) if m else None
    except OSError:
        pass
    hdr = {"Authorization": "Bearer " + key} if key else {}
    out = {"pool": "gemma", "label": f"Local {GEMMA_MODEL} (llama.cpp, 1 slot)", "windows": [],
           "source": "llama.cpp /health + /slots"}
    try:
        urllib.request.urlopen(urllib.request.Request(GEMMA_URL + "/health", headers=hdr), timeout=5).read()
    except Exception as e:
        out.update(state="down", why=f"server not answering: {type(e).__name__}")
        return out
    try:
        slots = json.loads(urllib.request.urlopen(urllib.request.Request(
            f"{GEMMA_URL}/slots?model={GEMMA_MODEL}", headers=hdr), timeout=5).read())
        busy = sum(1 for s in slots if s.get("is_processing"))
        out.update(state="busy" if busy >= len(slots) else "plenty", slots=len(slots), busy=busy,
                   why=f"{busy}/{len(slots)} slot busy" + (" (model not loaded yet: loads on first call)" if not slots else ""))
    except urllib.error.HTTPError as e:
        out.update(state="plenty", why=f"up; model not loaded (loads on first call, HTTP {e.code})", slots=1, busy=0)
    except Exception as e:
        out.update(state="plenty", why=f"up; slot read failed ({type(e).__name__})", slots=1, busy=0)
    try:
        rc, g = _run(["nvidia-smi", "--query-gpu=utilization.gpu,memory.used,memory.total", "--format=csv,noheader,nounits"], 10)
        u, mu, mt = [int(x) for x in g.strip().splitlines()[0].split(",")]
        out["gpu"] = {"util_pct": u, "mem_used_mb": mu, "mem_total_mb": mt}
    except Exception:
        pass
    return out


def probe_all():
    pools = []
    for fn in (probe_claude, probe_agy, probe_nous, probe_gemma):
        t0 = time.time()
        try:
            r = fn()
        except Exception as e:
            name = fn.__name__.replace("probe_", "")
            r = {"pool": name, "state": "unknown", "why": f"probe failed: {type(e).__name__}: {str(e)[:160]}", "windows": []}
        for p in (r if isinstance(r, list) else [r]):
            p["probe_s"] = round(time.time() - t0, 1)
            pools.append(p)
    st = {"checked_at": dt.datetime.now().isoformat(timespec="seconds"), "epoch": time.time(),
          "pools": {p["pool"]: p for p in pools}}
    STATE.mkdir(parents=True, exist_ok=True)
    tmp = STATUS.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, indent=1), encoding="utf-8")
    os.replace(tmp, STATUS)
    with open(HISTORY, "a", encoding="utf-8") as f:
        f.write(json.dumps({"ts": st["checked_at"], **{k: {"state": v.get("state"),
                            **{w["name"]: w["used"] for w in v.get("windows", [])}} for k, v in st["pools"].items()}}) + "\n")
    return st


def load(max_age_s=None):
    """The last probe (no network). None if missing or older than max_age_s."""
    try:
        st = json.loads(STATUS.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return None
    if max_age_s and time.time() - st.get("epoch", 0) > max_age_s:
        return None
    return st


def state_of(pool, max_age_s=1800):
    """'plenty' | 'ok' | 'conserve' | 'out' | 'down' | 'busy' | 'unknown' for one pool, with fresh limit signals applied."""
    st = load(max_age_s)
    p = (st or {}).get("pools", {}).get(pool)
    sig = recent_signal(pool)
    if sig:
        return "out"
    return (p or {}).get("state", "unknown")


def throughput(minutes=60):
    """Tokens Stocky actually used in the last `minutes`, per model: Hermes agent runs (agent.log API call lines; the Hermes
    dashboard does not count cron runs) plus direct router calls (agy / Nous / Gemma outside Hermes, counted as calls)."""
    import collections
    now = dt.datetime.now()
    tok, calls = collections.defaultdict(int), collections.Counter()
    rx = re.compile(r"^(\S+ \S+),\d+ .*API call #\d+: model=(\S+) provider=\S+ in=(\d+) out=(\d+)")
    try:
        with open(STOCKY / "logs" / "agent.log", "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - 8_000_000))
            lines = f.read().decode("utf-8", "replace").splitlines()[1:]
    except FileNotFoundError:
        lines = []
    for ln in lines:
        m = rx.search(ln)
        if not m:
            continue
        try:
            t = dt.datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")
        except ValueError:
            continue
        if (now - t).total_seconds() <= minutes * 60:
            tok[m.group(2)] += int(m.group(3)) + int(m.group(4))
            calls[m.group(2)] += 1
    rcalls = collections.Counter()
    try:
        for ln in open(STATE / "router_log.jsonl", encoding="utf-8"):
            r = json.loads(ln)
            if r.get("ok") and (now - dt.datetime.fromisoformat(r["ts"])).total_seconds() <= minutes * 60:
                rcalls[r.get("model") or r.get("backend")] += 1
    except (FileNotFoundError, ValueError):
        pass
    return {"minutes": minutes, "hermes_tokens": dict(tok), "hermes_calls": dict(calls), "router_calls": dict(rcalls)}


def table(st):
    lines = [f"Stocky capacity pools, checked {st['checked_at']} (PC local time)"]
    for k, p in st["pools"].items():
        lines.append(f"\n{p.get('label', k)} [{k}]: {p.get('state', '?').upper()}  ({p.get('why', '')})")
        for w in p.get("windows", []):
            lines.append(f"   {w['name']:<10} used {w['used']:>5.0%}   pace target {w['target']:>4.0%}   cap {w['cap']:.0%}"
                         f"   resets {w['resets_at'] or '-'}")
        if k == "nous":
            ds = ", ".join(f"{d['id']} ({'free' if d['free'] else f'-{d['discount']:.0%}'})" for d in p.get("deals", [])[:8])
            lines.append(f"   deals: {ds or 'none listed'}")
            lines.append(f"   paid top-up credits: {p.get('purchased_credits')}; spends credits past limits: "
                         f"{p.get('spends_credits')}")
        if k == "gemma" and p.get("gpu"):
            g = p["gpu"]
            lines.append(f"   GPU {g['util_pct']}% busy, {g['mem_used_mb']}/{g['mem_total_mb']} MB")
    try:
        tp = throughput(60)
        total = sum(tp["hermes_tokens"].values())
        lines.append(f"\nStocky's own use, last 60 min: {total / 1e6:.1f}M tokens in Hermes runs ("
                     + ", ".join(f"{k} {v / 1e6:.1f}M" for k, v in sorted(tp["hermes_tokens"].items(), key=lambda x: -x[1]))
                     + "); direct router calls: " + (", ".join(f"{k} {v}" for k, v in tp["router_calls"].items()) or "none"))
    except Exception as e:
        lines.append(f"(throughput unavailable: {e})")
    return "\n".join(lines)


def main(argv):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    if "--claude-override" in argv:   # on [until ISO] | off
        v = argv[argv.index("--claude-override") + 1] if len(argv) > argv.index("--claude-override") + 1 else "on"
        if v == "off":
            OVERRIDE.unlink(missing_ok=True)
            print("Claude override off: caps back to 20% of each 5-hour window and half the week; Nous lanes back.")
            return 0
        OVERRIDE.parent.mkdir(parents=True, exist_ok=True)
        rest = argv[argv.index("--claude-override") + 2:]
        OVERRIDE.write_text(json.dumps({"five_hour": 1.0, "week": 1.0, "claude_lanes": 12, "take_over_nous": True,
                                        "nous_lanes": 0, "until": rest[0] if rest and not rest[0].startswith("-") else None,
                                        "set_at": dt.datetime.now().isoformat(timespec="seconds"),
                                        "reason": "DP 2026-12-22: boost, ignore Claude limits for now; Hermes (Nous) out of tokens"},
                                       indent=1), encoding="utf-8")
        print(f"Claude override on: {OVERRIDE}")
        return 0
    st = load() if "--cached" in argv else probe_all()
    if not st:
        print("no probe yet")
        return 1
    print(json.dumps(st, indent=1) if "--json" in argv else table(st))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
