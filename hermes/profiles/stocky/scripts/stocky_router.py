"""Stocky router: send one model call to whichever capacity pool has room, with automatic failover.

    python D:/Hermes/profiles/stocky/scripts/stocky_router.py run --class research --label NVDA --prompt-file p.txt
    python D:/Hermes/profiles/stocky/scripts/stocky_router.py pick --class research     # show the order it would try
    python D:/Hermes/profiles/stocky/scripts/stocky_router.py classes

Claude, 2026-12-10 (DP: "token max on all of them by diverting the work dynamically"). Library use:
    R = runpy.run_path(".../stocky_router.py", run_name="stocky_router_lib"); R["route"]("research", prompt, label="NVDA")

Pools (live state from stocky_pools.py, re-probed if older than 15 min):
  claude      `claude -p` on DP's Claude Code subscription (web tools when the class needs them)
  agy_gemini  `agy -p --model gemini-...`   (Antigravity Gemini bucket, has web search)
  agy_claude  `agy -p --model claude-...`   (Antigravity's separate Claude/GPT bucket, has web search)
  nous        Nous Portal chat API with the OAuth token Hermes holds: included Plus usage, never paid credits.
              Only free or >= 50%-off models (stocky_pools.nous_catalog); no web search.
  gemma       local llama.cpp Gemma 4 12B (one slot, free, slow, no web search)

Each class lists candidates in quality order. route() tries the candidates whose pool is "plenty" first, then
"ok", then "conserve"; a pool that is out / down is skipped. A usage-limit answer marks the pool out
(stocky_pools.report_limit) and the call moves to the next candidate. Concurrency per pool is capped by the
governor (cache/pools/governor.json "router_slots"); a full pool is skipped rather than waited on, unless nothing
else is left.
Exit codes (CLI): 0 ok, 2 bad args, 3 failed, 4 every pool out / busy.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import runpy
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
STOCKY = Path(r"D:\Hermes\profiles\stocky")
STATE = STOCKY / "cache" / "pools"
RDIR = STATE / "router"
LOG = STATE / "router_log.jsonl"
GOV = STATE / "governor.json"
NOUS_AUTH = Path(r"D:/Hermes/shared/nous_auth.json")
TOKEN_LOCK = STATE / "nous_auth.lock"
NOUS_CHAT = "https://inference-api.nousresearch.com/v1/chat/completions"
AGY = r"C:\Users\David\AppData\Local\agy\bin\agy.exe"
CLAUDE = r"C:\Users\David\AppData\Roaming\npm\claude.cmd"
GEMMA_URL = "http://127.0.0.1:18434/v1/chat/completions"
GEMMA_MODEL = "Inkling-2-Mini-UD-IQ3_XXS"   # DP 2026-12-28: local model is now Inkling 2 Mini (pool id stays "gemma")
AGY_ARG_MAX = 24000          # longer prompts go to agy through a file in its workspace
NOUS_PREFERRED = ["tencent/hy4", "upstage/solar-pro-4-contributor", "upstage/solar-pro4", "upstage/solar-mini-4-5",
                  "upstage/solar-mini-4-5:free"]   # DP 2026-12-10: Hy4 (80% off) first, solar as the failover

# class -> candidates (backend, pool, needs). Quality order; the pool state decides among them.
CLASSES = {
    # web research leads (deep-dive lanes, validator follow-ups): web search matters most
    "research": [("agy:claude-sonnet-5-5-medium", "agy_claude"), ("agy:gemini-4-hydrogen-medium", "agy_gemini"),
                 ("claude:sonnet", "claude"), ("nous:best", "nous"), ("nous:free", "nous"), ("gemma", "gemma")],
    # heavy reasoning without web (red team drafts, synthesis)
    "reasoning": [("claude:opus", "claude"), ("agy:claude-opus-5-5-high", "agy_claude"),
                  ("agy:gemini-4-neon-high", "agy_gemini"), ("nous:best", "nous"), ("nous:free", "nous"), ("gemma", "gemma")],
    # cheap bulk text work (summaries, tagging, extraction): free tokens first
    "bulk": [("gemma", "gemma"), ("nous:free", "nous"), ("nous:best", "nous"), ("agy:gemini-4-hydrogen-low", "agy_gemini"),
             ("claude:haiku", "claude")],
    # no tools allowed at all (point-in-time work must not look anything up)
    "no_tools": [("claude-notools:opus", "claude"), ("nous:best", "nous"), ("nous:free", "nous"), ("gemma", "gemma")],
}
WEB_CLASSES = {"research"}
TIER = {"plenty": 0, "ok": 1, "busy": 1, "unknown": 2, "conserve": 2}
LIMIT_RX = re.compile(r"hit your .{0,20}limit|usage limit|rate.?limit|quota|resource.?exhausted|\b429\b|out of (usage|credits)|"
                      r"too many requests|credit balance|limit reached|exceeded", re.I)


def _pools():
    return runpy.run_path(str(HERE / "stocky_pools.py"), run_name="stocky_pools_lib")


def _gov():
    try:
        return json.loads(GOV.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return {}


# ------------------------------------------------------------------ Nous auth (moved here from stocky_agy.py)
def _read_auth():
    return json.loads(NOUS_AUTH.read_text(encoding="utf-8"))


def _write_auth(d):
    tmp = NOUS_AUTH.with_suffix(NOUS_AUTH.suffix + ".tmp")
    tmp.write_text(json.dumps(d, indent=2), encoding="utf-8")
    os.replace(tmp, NOUS_AUTH)


def _fresh(d):
    try:
        exp = dt.datetime.fromisoformat(d["expires_at"])
        exp = exp if exp.tzinfo else exp.replace(tzinfo=dt.timezone.utc)
        return time.time() < exp.timestamp() - 120
    except Exception:
        return False


def nous_token():
    """(access_token, portal_base_url); refreshes under a lock when within 2 minutes of expiry."""
    d = _read_auth()
    if not _fresh(d):
        STATE.mkdir(parents=True, exist_ok=True)
        deadline = time.time() + 30
        while True:
            try:
                fd = os.open(TOKEN_LOCK, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                break
            except FileExistsError:
                try:
                    if time.time() - TOKEN_LOCK.stat().st_mtime > 60:
                        TOKEN_LOCK.unlink()
                        continue
                except FileNotFoundError:
                    continue
                if time.time() > deadline:
                    raise TimeoutError("nous auth lock busy")
                time.sleep(0.2)
        try:
            d = _read_auth()
            if not _fresh(d):
                body = urllib.parse.urlencode({"grant_type": "refresh_token", "client_id": d.get("client_id", "")}).encode()
                req = urllib.request.Request(d["portal_base_url"].rstrip("/") + "/api/oauth/token", data=body,
                                             headers={"x-nous-refresh-token": d["refresh_token"],
                                                      "Content-Type": "application/x-www-form-urlencoded"})
                p = json.loads(urllib.request.urlopen(req, timeout=30).read())
                d = dict(d, access_token=p["access_token"],
                         expires_at=dt.datetime.fromtimestamp(time.time() + int(p.get("expires_in", 3600)),
                                                              dt.timezone.utc).isoformat())
                if p.get("refresh_token"):
                    d["refresh_token"] = p["refresh_token"]
                _write_auth(d)
        finally:
            os.close(fd)
            TOKEN_LOCK.unlink(missing_ok=True)
    return d["access_token"], d.get("portal_base_url", "https://portal.nousresearch.com").rstrip("/")


def nous_model(kind="best"):
    """The Nous model to use now: DP's preference order, limited to current free / >= 50%-off deals."""
    try:
        deals = json.loads((STATE / "nous_deals.json").read_text(encoding="utf-8")).get("deals", [])
    except (FileNotFoundError, ValueError):
        deals = []
    ids = {d["id"]: d for d in deals}
    if kind == "free":
        free = [d["id"] for d in deals if d["free"]]
        return free[0] if free else None
    for m in NOUS_PREFERRED:
        if m in ids:
            return m
    if deals:
        return deals[0]["id"]
    return "upstage/solar-mini-4-5:free" if not ids else None


# ------------------------------------------------------------------ backends
class Limit(Exception):
    pass


def _limit_text(s):
    return bool(LIMIT_RX.search(s or ""))


def call_claude(alias, prompt, timeout, web, tools=True):
    if not tools:
        cmd = [CLAUDE, "-p", "--model", alias, "--disallowedTools",
               "WebSearch,WebFetch,Bash,Read,Write,Edit,Glob,Grep,Task,NotebookEdit,TodoWrite", "--output-format", "json"]
    elif web:
        cmd = [CLAUDE, "-p", "--model", alias, "--allowedTools", "WebSearch,WebFetch", "--output-format", "json"]
    else:
        cmd = [CLAUDE, "-p", "--model", alias, "--output-format", "json"]
    r = subprocess.run(cmd, input=prompt, capture_output=True, text=True, encoding="utf-8", errors="replace",
                       timeout=timeout, cwd=tempfile.gettempdir(), creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    out = (r.stdout or "").strip()
    try:
        j = json.loads(out)
        text = j.get("result") or ""
        if j.get("is_error") and _limit_text(text):
            raise Limit(text[:300])
        if j.get("is_error"):
            raise RuntimeError(text[:300])
        mu = j.get("modelUsage") or {}
        return text, {"model": next(iter(mu), alias), "cost_usd_equiv": j.get("total_cost_usd")}
    except ValueError:
        blob = out + (r.stderr or "")
        if _limit_text(blob):
            raise Limit(blob[-300:])
        raise RuntimeError(f"claude rc={r.returncode}: {blob[-300:]}")


def call_agy(model, prompt, timeout):
    tmpdir = None
    arg = prompt
    cmd_extra = []
    if len(prompt) > AGY_ARG_MAX:
        tmpdir = Path(tempfile.mkdtemp(prefix="stocky_agy_"))
        (tmpdir / "TASK.md").write_text(prompt, encoding="utf-8")
        arg = (f"Your full task is in the file {tmpdir / 'TASK.md'}. Read that whole file first, then do exactly what it "
               "asks and reply with the answer only.")
        cmd_extra = ["--add-dir", str(tmpdir)]
    try:
        r = subprocess.run([AGY, "-p", arg, "--model", model, "--print-timeout", f"{timeout}s", *cmd_extra],
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout + 60,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    finally:
        if tmpdir:
            for p in tmpdir.glob("*"):
                p.unlink(missing_ok=True)
            tmpdir.rmdir()
    out = (r.stdout or "").strip()
    if r.returncode != 0 or not out:
        blob = out + (r.stderr or "")
        if _limit_text(blob):
            raise Limit(blob[-300:])
        raise RuntimeError(f"agy rc={r.returncode}: {blob[-300:]}")
    if _limit_text(out[:400]) and len(out) < 600:
        raise Limit(out[:300])
    return out, {"model": model}


def _chat_http(url, headers, body, timeout):
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers={**headers, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            j = json.loads(r.read())
    except urllib.error.HTTPError as e:
        txt = e.read().decode(errors="replace")[:500]
        if e.code in (402, 429) or _limit_text(txt):
            raise Limit(f"HTTP {e.code}: {txt}")
        raise RuntimeError(f"HTTP {e.code}: {txt}")
    msg = j["choices"][0]["message"]
    text = msg.get("content") or msg.get("reasoning_content") or ""
    return text, {"model": j.get("model") or body["model"], "usage": j.get("usage")}


def call_nous(kind, prompt, timeout):
    model = nous_model("free" if kind == "free" else "best")
    if not model:
        raise RuntimeError("no free or discounted Nous model listed right now")
    for attempt in range(2):
        token, _ = nous_token()
        try:
            return _chat_http(NOUS_CHAT, {"Authorization": "Bearer " + token},
                              dict({"model": model, "messages": [{"role": "user", "content": prompt}], "max_tokens": 16000},
                                   # STOCKY_NOUS_REASONING=off|<tokens>|low|medium|high (ops/weekly_prescreen.py sets off: Hy4 ignores token caps)
                                   **({"reasoning": ({"enabled": False} if os.environ["STOCKY_NOUS_REASONING"] == "off"
                                                     else {"max_tokens": int(os.environ["STOCKY_NOUS_REASONING"])}
                                                     if os.environ["STOCKY_NOUS_REASONING"].isdigit()
                                                     else {"effort": os.environ["STOCKY_NOUS_REASONING"]})}
                                      if os.environ.get("STOCKY_NOUS_REASONING") else {})),
                              timeout)
        except RuntimeError as e:
            if "HTTP 401" in str(e) and attempt == 0:
                d = _read_auth()
                d["expires_at"] = "2000-01-01T00:00:00+00:00"   # force a refresh
                _write_auth(d)
                continue
            raise


def call_gemma(prompt, timeout):
    key = None
    try:
        m = re.search(r"(?m)^\s+api_key:\s*(\S+)", (STOCKY / "config.yaml").read_text(encoding="utf-8"))
        key = m.group(1) if m else None
    except OSError:
        pass
    return _chat_http(GEMMA_URL, {"Authorization": "Bearer " + key} if key else {},
                      {"model": GEMMA_MODEL, "messages": [{"role": "user", "content": prompt}], "max_tokens": 8000},
                      timeout)


def call_backend(backend, prompt, timeout, web):
    kind, _, arg = backend.partition(":")
    if kind == "claude":
        return call_claude(arg, prompt, timeout, web)
    if kind == "claude-notools":
        return call_claude(arg, prompt, timeout, web=False, tools=False)
    if kind == "agy":
        return call_agy(arg, prompt, timeout)
    if kind == "nous":
        return call_nous(arg, prompt, timeout)
    if kind == "gemma":
        return call_gemma(prompt, timeout)
    raise ValueError(backend)


# ------------------------------------------------------------------ per-pool concurrency
def _pid_alive(pid):
    if pid <= 0:
        return False
    try:
        import ctypes
        k32 = ctypes.windll.kernel32
        h = k32.OpenProcess(0x1000, False, int(pid))
        if not h:
            return False
        code = ctypes.c_ulong()
        ok = k32.GetExitCodeProcess(h, ctypes.byref(code))
        k32.CloseHandle(h)
        return bool(ok) and code.value == 259
    except Exception:
        return True


class Slot:
    """Take one of N concurrent slots for a pool (files cache/pools/router/<pool>.<i>.slot). Stale after 2 h."""

    def __init__(self, pool, n):
        self.pool, self.n, self.fd, self.path = pool, max(1, int(n)), None, None

    def try_take(self):
        RDIR.mkdir(parents=True, exist_ok=True)
        for i in range(self.n):
            p = RDIR / f"{self.pool}.{i}.slot"
            try:
                self.fd = os.open(p, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(self.fd, str(os.getpid()).encode())
                self.path = p
                return True
            except FileExistsError:
                try:   # a slot whose process is gone (killed, rebooted) or older than 2 h is free again
                    pid = int(p.read_text() or 0)
                    if time.time() - p.stat().st_mtime > 2 * 3600 or not _pid_alive(pid):
                        p.unlink()
                        if self.try_take():
                            return True
                except (FileNotFoundError, ValueError, PermissionError):
                    pass
        return False

    def release(self):
        if self.fd is not None:
            os.close(self.fd)
            self.path.unlink(missing_ok=True)
            self.fd = None


def order(cls):
    """Candidates for a class, best first, with each pool's state."""
    P = _pools()
    st = P["load"](max_age_s=15 * 60)
    if st is None:
        try:
            st = P["probe_all"]()
        except Exception:
            st = P["load"]() or {"pools": {}}
    ranked = []
    for i, (backend, pool) in enumerate(CLASSES[cls]):
        s = P["state_of"](pool, max_age_s=6 * 3600)
        if s in ("out", "down") or (pool == "claude" and s == "conserve"):   # DP 2026-12-16: Claude only within Stocky's share
            ranked.append((99, i, backend, pool, s))
            continue
        if backend.startswith("nous") and not nous_model("free" if backend.endswith("free") else "best"):
            ranked.append((99, i, backend, pool, "no deal"))
            continue
        ranked.append((TIER.get(s, 2), i, backend, pool, s))
    ranked.sort()
    return ranked


def _log(rec):
    STATE.mkdir(parents=True, exist_ok=True)
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(json.dumps({"ts": dt.datetime.now().isoformat(timespec="seconds"), **rec}) + "\n")


def route(cls, prompt, label="call", timeout=300, allow=None):
    """Run prompt on the best available backend for cls. Returns (text, info). Raises Limit if every pool is out."""
    if cls not in CLASSES:
        raise ValueError(f"unknown class {cls}")
    P = _pools()
    slots = (_gov().get("router_slots") or {})
    tried = []
    cands = [c for c in order(cls) if c[0] < 99 and (allow is None or c[3] in allow)]
    # first pass: skip pools whose router slots are full; second pass: wait briefly for the best one
    for wait_s in (0, 120):
        for tier, _, backend, pool, s in cands:
            if any(t[0] == backend for t in tried):
                continue
            slot = Slot(pool, slots.get(pool, 2))
            deadline = time.time() + wait_s
            while not slot.try_take():
                if time.time() >= deadline:
                    slot = None
                    break
                time.sleep(3)
            if slot is None:
                continue
            t0 = time.time()
            try:
                text, info = call_backend(backend, prompt, timeout, cls in WEB_CLASSES)
                info.update(backend=backend, pool=pool, pool_state=s, secs=round(time.time() - t0), tried=[t[0] for t in tried])
                _log({"class": cls, "label": label, "backend": backend, "pool": pool, "ok": True, "secs": info["secs"],
                      "model": info.get("model"), "chars": len(text)})
                return text, info
            except Limit as e:
                P["report_limit"](pool, f"{backend}: {e}")
                tried.append((backend, f"limit: {str(e)[:120]}"))
                _log({"class": cls, "label": label, "backend": backend, "pool": pool, "ok": False, "limit": True,
                      "detail": str(e)[:200]})
            except Exception as e:
                tried.append((backend, f"{type(e).__name__}: {str(e)[:120]}"))
                _log({"class": cls, "label": label, "backend": backend, "pool": pool, "ok": False,
                      "detail": f"{type(e).__name__}: {str(e)[:200]}", "secs": round(time.time() - t0)})
            finally:
                slot.release()
        if tried and all("limit" not in t[1] for t in tried) and len(tried) >= len(cands):
            break
    raise Limit("no pool could take the call: " + "; ".join(f"{b} ({why})" for b, why in tried) if tried
                else "every pool is out, down or busy")


def main(argv=None):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["run", "pick", "classes"])
    ap.add_argument("--class", dest="cls", default="research")
    ap.add_argument("--label", default="call")
    ap.add_argument("--prompt")
    ap.add_argument("--prompt-file")
    ap.add_argument("--timeout", type=int, default=300)
    ap.add_argument("--save-dir", default=str(STOCKY / "cache" / "router_calls"))
    ap.add_argument("--exclude", default="", help="comma-separated pools to skip (e.g. agy_gemini when it already ran)")
    a = ap.parse_args(argv)
    if a.cmd == "classes":
        for k, v in CLASSES.items():
            print(k + ": " + " > ".join(b for b, _ in v))
        return 0
    if a.cmd == "pick":
        for tier, _, backend, pool, s in order(a.cls):
            print(f"{'SKIP' if tier == 99 else 'tier ' + str(tier):<7} {backend:<34} pool={pool:<11} state={s}")
        return 0
    prompt = Path(a.prompt_file).read_text(encoding="utf-8") if a.prompt_file else a.prompt
    if not prompt or not prompt.strip():
        print("usage: run --prompt TEXT | --prompt-file PATH")
        return 2
    try:
        excl = {x.strip() for x in a.exclude.split(",") if x.strip()}
        allow = {p for _, p in CLASSES[a.cls]} - excl if excl else None
        text, info = route(a.cls, prompt, label=a.label, timeout=a.timeout, allow=allow)
        code = 0
    except Limit as e:
        text, info, code = "", {"backend": "none", "error": str(e)}, 4
    except Exception as e:
        text, info, code = "", {"backend": "none", "error": f"{type(e).__name__}: {e}"}, 3
    day = Path(a.save_dir) / dt.date.today().isoformat()
    day.mkdir(parents=True, exist_ok=True)
    path = day / f"{dt.datetime.now():%H%M%S}_{re.sub(r'[^A-Za-z0-9_.-]', '_', a.label)[:40]}.md"
    path.write_text(f"# {info.get('backend')} ({info.get('model')}) | {a.label} | exit {code} | {json.dumps(info)[:600]}\n\n"
                    f"## Prompt\n{prompt}\n\n## Answer\n{text}\n", encoding="utf-8")
    print(f"[{info.get('backend')} ({info.get('model')}) via pool {info.get('pool')} | exit {code} | saved {path}]")
    print(text if code == 0 else info.get("error"))
    return code


if __name__ == "__main__":
    sys.exit(main())
