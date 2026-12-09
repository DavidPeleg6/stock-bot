"""Run one agy research call with Gemini 4 Hydrogen (Medium) for Stocky, one call at a time.

    python D:/Hermes/profiles/stocky/scripts/stocky_agy.py --label NVDA --prompt "..."
    python D:/Hermes/profiles/stocky/scripts/stocky_agy.py --label NVDA --prompt-file C:/path/prompt.txt

David's standing preference: agy always runs with the Hydrogen model (never heavy-duty models).
The model is fixed here so no caller can drift. Calls are serialized across all Stocky runs with a
lock and a minimum gap, and logged with a daily count, to respect the shared Antigravity quota.
The full answer is printed and saved under cache/agy/<date>/. agy output is a research lead, not a
source: every fact taken from it must be checked against the URL it cites before it is written.
When agy is out of usage (quota error, a quota error in the last hour, or the daily cap) the same prompt
goes to `claude -p` (sonnet, WebSearch/WebFetch only), capped at 150 calls a day.
Exit codes: 0 ok, 2 bad args, 3 failed or timed out, 4 agy and the claude -p fallback both out of usage.
"""
import argparse
import datetime as dt
import os
import re
import subprocess
import sys
import time
from pathlib import Path

AGY = r"C:\Users\David\AppData\Local\agy\bin\agy.exe"
MODEL = "Gemini 4 Hydrogen (Medium)"
ROOT = Path(r"D:\Hermes\profiles\stocky\cache\agy")
LOCK = ROOT / "agy.lock"
LAST = ROOT / "last_call"
MIN_GAP_S = 10
DAILY_CAP = 400
LOCK_WAIT_S = 15 * 60

# Fallback when agy is out of usage (David, 2026-12-09): its quota error, a recent quota error
# (COOLDOWN_S), or DAILY_CAP reached -> the same prompt goes to `claude -p` with web tools.
CLAUDE = r"C:\Users\David\AppData\Roaming\npm\claude.cmd"
CLAUDE_MODEL = "sonnet"
CLAUDE_DAILY_CAP = 150
COOLDOWN = ROOT / "agy_out_of_usage"
COOLDOWN_S = 60 * 60
USAGE_RX = re.compile(r"quota|rate.?limit|resource.?exhausted|usage limit|out of (usage|credits)|"
                      r"limit (reached|exceeded)|too many requests|\b429\b|exhausted", re.I)


def mode_settings():
    """Boost/normal knobs from stocky_mode.py (David, 2026-12-09). Any error means the normal values."""
    try:
        import runpy
        return runpy.run_path(str(Path(__file__).parent / "stocky_mode.py"), run_name="stocky_mode_lib")["settings"]()
    except Exception:
        return {"mode": "normal"}


MS = mode_settings()
DAILY_CAP = int(MS.get("agy_daily_cap", DAILY_CAP))
MIN_GAP_S = int(MS.get("agy_min_gap_s", MIN_GAP_S))
LOCK_WAIT_S = int(MS.get("agy_lock_wait_s", LOCK_WAIT_S))
CLAUDE_DAILY_CAP = int(MS.get("claude_p_daily_cap", CLAUDE_DAILY_CAP))
BUSY_TO_CLAUDE = bool(MS.get("agy_busy_to_claude", False))
CLAUDE_LIMIT = ROOT / "claude_out_of_usage"   # read by stocky_mode.auto_check (boost -> normal)


def acquire():
    """Take the serialized agy slot. Returns None in boost when agy stays busy (prompt goes to claude -p)."""
    ROOT.mkdir(parents=True, exist_ok=True)
    deadline = time.time() + LOCK_WAIT_S
    while True:
        try:
            return os.open(LOCK, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            try:
                if time.time() - LOCK.stat().st_mtime > 20 * 60:   # stale: holder was killed
                    LOCK.unlink()
                    continue
            except FileNotFoundError:
                continue
            if time.time() > deadline:
                if BUSY_TO_CLAUDE:
                    return None
                print("agy busy: another Stocky run held the agy lock for 15 min. Continue with web_search.")
                sys.exit(3)
            time.sleep(2)


def release(fd):
    os.close(fd)
    LOCK.unlink(missing_ok=True)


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
    claude_file = day_dir / "claude_count"
    engine = f"agy {MODEL}"
    fd = acquire()
    try:
        count = int(count_file.read_text()) if count_file.exists() else 0
        if fd is not None and LAST.exists():
            gap = time.time() - LAST.stat().st_mtime
            if gap < MIN_GAP_S:
                time.sleep(MIN_GAP_S - gap)
        agy_busy = fd is None   # boost: agy slot stayed busy, so this prompt goes to claude -p in parallel
        agy_out_of_usage = agy_busy or count >= DAILY_CAP or in_cooldown()
        if not agy_out_of_usage:
            try:
                r = subprocess.run([AGY, "-p", prompt, "--model", MODEL, "--print-timeout", f"{a.timeout}s"],
                                   capture_output=True, text=True, encoding="utf-8", errors="replace",
                                   timeout=a.timeout + 60)
                out, code = (r.stdout or "") + (("\n[stderr]\n" + r.stderr) if r.returncode and r.stderr else ""), r.returncode
            except subprocess.TimeoutExpired:
                out, code = f"agy timed out after {a.timeout}s", 124
            count_file.write_text(str(count + 1))
            if code != 0 and USAGE_RX.search(out):
                agy_out_of_usage = True
                COOLDOWN.write_text(out[-500:], encoding="utf-8")   # skip agy for COOLDOWN_S
        if agy_out_of_usage:
            # David, 2026-12-09: when agy runs out of usage, fall back to `claude -p`.
            ccount = int(claude_file.read_text()) if claude_file.exists() else 0
            if ccount >= CLAUDE_DAILY_CAP:
                print(f"agy is out of usage and the claude -p fallback hit its daily cap {CLAUDE_DAILY_CAP}. "
                      "Continue with web_search.")
                sys.exit(4)
            engine = f"claude -p {CLAUDE_MODEL} ({'agy busy, boost mode' if agy_busy else 'agy out of usage'})"
            try:
                r = subprocess.run([CLAUDE, "-p", "--model", CLAUDE_MODEL, "--allowedTools", "WebSearch,WebFetch"],
                                   input=prompt, capture_output=True, text=True, encoding="utf-8",
                                   errors="replace", timeout=a.timeout + 60)
                out, code = (r.stdout or "") + (("\n[stderr]\n" + r.stderr) if r.returncode and r.stderr else ""), r.returncode
            except subprocess.TimeoutExpired:
                out, code = f"claude -p timed out after {a.timeout}s", 124
            claude_file.write_text(str(ccount + 1))
            if code != 0 and USAGE_RX.search(out[:2000]):
                CLAUDE_LIMIT.write_text(out[-500:], encoding="utf-8")   # boost -> normal (stocky_mode)
        if fd is not None:
            LAST.write_text(today)
    finally:
        if fd is not None:
            release(fd)

    label = re.sub(r"[^A-Za-z0-9_.-]", "_", a.label)[:40]
    path = day_dir / f"{dt.datetime.now():%H%M%S}_{label}.md"
    path.write_text(f"# {engine} | {label} | exit {code}\n\n## Prompt\n{prompt}\n\n## Answer\n{out}\n",
                    encoding="utf-8")
    print(f"[{engine} | exit {code} | saved {path}]")
    print(out)
    sys.exit(0 if code == 0 else 3)


def in_cooldown():
    try:
        return time.time() - COOLDOWN.stat().st_mtime < COOLDOWN_S
    except FileNotFoundError:
        return False


if __name__ == "__main__":
    main()
