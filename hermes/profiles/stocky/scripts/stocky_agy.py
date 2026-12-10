"""Run one Tencent Hy4 call via the Nous Portal for Stocky, one call at a time.

    python D:/Hermes/profiles/stocky/scripts/stocky_agy.py --label NVDA --prompt "..."
    python D:/Hermes/profiles/stocky/scripts/stocky_agy.py --label NVDA --prompt-file C:/path/prompt.txt

David, 2026-12-10: agy (Gemini 4 Hydrogen) is fully replaced by Tencent Hy4
(``tencent/hy4``) on the Nous Portal inference endpoint, using the Portal OAuth
credential already held by Hermes (D:/Hermes/shared/nous_auth.json, refreshed here
if it is within 2 minutes of expiry). The model is fixed so no caller can drift.
Calls are serialized across all Stocky runs with a lock and a minimum gap, logged
with a daily count, and saved under cache/hy4/<date>/.

Hy4 has no web-search tool here: the answer comes from its own knowledge, so treat
it as a lead, not a source. Check every fact against the URL/source it gives (or an
independent source) before writing it into a note.
Exit codes: 0 ok, 2 bad args, 3 failed/timed out, 4 usage limit or daily cap
(callers should continue with web_search).
"""
import argparse
import datetime as dt
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

MODEL = "tencent/hy4"
INFERENCE_URL = "https://inference-api.nousresearch.com/v1/chat/completions"
ROOT = Path(r"D:/Hermes/profiles/stocky/cache/hy4")
LOCK = ROOT / "hy4.lock"
LAST = ROOT / "last_call"
AUTH = Path(r"D:/Hermes/shared/nous_auth.json")
TOKEN_LOCK = ROOT / "nous_auth.lock"
MIN_GAP_S = 10
DAILY_CAP = 400
LOCK_WAIT_S = 15 * 60
MAX_TOKENS = 16000
REFRESH_SKEW_S = 120


def mode_settings():
    """Boost/normal knobs from stocky_mode.py (David, 2026-12-09). Any error means normal."""
    try:
        import runpy
        return runpy.run_path(str(Path(__file__).parent / "stocky_mode.py"), run_name="stocky_mode_lib")["settings"]()
    except Exception:
        return {"mode": "normal"}


MS = mode_settings()
DAILY_CAP = int(MS.get("agy_daily_cap", DAILY_CAP))
MIN_GAP_S = int(MS.get("agy_min_gap_s", MIN_GAP_S))
LOCK_WAIT_S = int(MS.get("agy_lock_wait_s", LOCK_WAIT_S))


def _read_auth():
    return json.loads(AUTH.read_text(encoding="utf-8"))


def _write_auth(d):
    tmp = AUTH.with_suffix(AUTH.suffix + ".tmp")
    tmp.write_text(json.dumps(d, indent=2), encoding="utf-8")
    os.replace(tmp, AUTH)


def _token_lock():
    ROOT.mkdir(parents=True, exist_ok=True)
    deadline = time.time() + 30
    while True:
        try:
            return os.open(TOKEN_LOCK, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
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


def _refresh(d):
    body = urllib.parse.urlencode(
        {"grant_type": "refresh_token", "client_id": d.get("client_id", "")}).encode()
    req = urllib.request.Request(
        d["portal_base_url"].rstrip("/") + "/api/oauth/token", data=body,
        headers={"x-nous-refresh-token": d["refresh_token"],
                 "Content-Type": "application/x-www-form-urlencoded"})
    try:
        r = urllib.request.urlopen(req, timeout=30)
        p = json.loads(r.read())
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"token refresh HTTP {e.code}: {e.read().decode(errors='replace')[:300]}")
    out = dict(d)
    out["access_token"] = p["access_token"]
    out["expires_at"] = dt.datetime.fromtimestamp(
        time.time() + int(p.get("expires_in", 3600)), dt.timezone.utc).isoformat()
    if p.get("refresh_token"):
        out["refresh_token"] = p["refresh_token"]
    _write_auth(out)
    return out["access_token"]


def get_token():
    d = _read_auth()
    try:
        exp = dt.datetime.fromisoformat(d["expires_at"])
        if exp.tzinfo is None:
            exp = exp.replace(tzinfo=dt.timezone.utc)
        if time.time() < exp.timestamp() - REFRESH_SKEW_S:
            return d["access_token"]
    except Exception:
        pass
    fd = _token_lock()
    try:
        d = _read_auth()  # re-read: someone may have refreshed
        try:
            exp = dt.datetime.fromisoformat(d["expires_at"])
            if exp.tzinfo is None:
                exp = exp.replace(tzinfo=dt.timezone.utc)
            if time.time() < exp.timestamp() - REFRESH_SKEW_S:
                return d["access_token"]
        except Exception:
            pass
        return _refresh(d)
    finally:
        os.close(fd)
        TOKEN_LOCK.unlink(missing_ok=True)


def acquire():
    """Take the serialized Hy4 slot. Exits 4 if busy past the wait."""
    ROOT.mkdir(parents=True, exist_ok=True)
    deadline = time.time() + LOCK_WAIT_S
    while True:
        try:
            return os.open(LOCK, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            try:
                if time.time() - LOCK.stat().st_mtime > 20 * 60:  # stale: holder was killed
                    LOCK.unlink()
                    continue
            except FileNotFoundError:
                continue
            if time.time() > deadline:
                print("Hy4 busy: another Stocky run held the lock. Continue with web_search.")
                sys.exit(4)
            time.sleep(2)


def release(fd):
    os.close(fd)
    LOCK.unlink(missing_ok=True)


def call_hy4(prompt, timeout):
    body = {"model": MODEL,
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": MAX_TOKENS}
    last = ""
    for attempt in range(2):
        try:
            token = get_token()
        except Exception as e:
            return "", 4, f"auth: {e}"
        req = urllib.request.Request(
            INFERENCE_URL, data=json.dumps(body).encode(),
            headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"})
        try:
            r = urllib.request.urlopen(req, timeout=timeout + 120)
            j = json.loads(r.read())
            msg = j["choices"][0]["message"]
            out = msg.get("content") or ""
            if not out.strip():
                out = msg.get("reasoning_content") or ""
            return out, 0, json.dumps(j.get("usage") or {})
        except urllib.error.HTTPError as e:
            last = f"HTTP {e.code}: {e.read().decode(errors='replace')[:500]}"
            if e.code == 401 and attempt == 0:
                continue  # token rotated elsewhere; refresh and retry once
            if e.code == 429 or re.search(r"quota|usage limit|rate.?limit|exhausted", last, re.I):
                return "", 4, last
            return "", 3, last
        except urllib.error.URLError as e:
            return "", 3, f"network: {e}"
        except TimeoutError:
            return "", 3, f"timeout after {timeout}s"
        except Exception as e:
            return "", 3, f"{type(e).__name__}: {e}"
    return "", 3, last


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--label", default="research")
    ap.add_argument("--prompt")
    ap.add_argument("--prompt-file")
    ap.add_argument("--timeout", type=int, default=300, help="seconds")
    a = ap.parse_args()
    prompt = Path(a.prompt_file).read_text(encoding="utf-8") if a.prompt_file else a.prompt
    if not prompt or not prompt.strip():
        print("usage: --prompt TEXT or --prompt-file PATH")
        sys.exit(2)

    today = dt.date.today().isoformat()
    day_dir = ROOT / today
    day_dir.mkdir(parents=True, exist_ok=True)
    count_file = day_dir / "count"
    fd = acquire()
    engine = f"{MODEL} via Nous"
    try:
        count = int(count_file.read_text()) if count_file.exists() else 0
        if fd is not None and LAST.exists():
            gap = time.time() - LAST.stat().st_mtime
            if gap < MIN_GAP_S:
                time.sleep(MIN_GAP_S - gap)
        if count >= DAILY_CAP:
            print(f"Hy4 daily cap {DAILY_CAP} reached. Continue with web_search.")
            sys.exit(4)
        out, code, usage = call_hy4(prompt, a.timeout)
        count_file.write_text(str(count + 1))
        if fd is not None:
            LAST.write_text(today)
    finally:
        if fd is not None:
            release(fd)

    label = re.sub(r"[^A-Za-z0-9_.-]", "_", a.label)[:40]
    path = day_dir / f"{dt.datetime.now():%H%M%S}_{label}.md"
    path.write_text(f"# {engine} | {label} | exit {code} | usage {usage}\n\n"
                    f"## Prompt\n{prompt}\n\n## Answer\n{out}\n", encoding="utf-8")
    print(f"[{engine} | exit {code} | saved {path}]")
    print(out)
    sys.exit(0 if code == 0 else code)


if __name__ == "__main__":
    main()
