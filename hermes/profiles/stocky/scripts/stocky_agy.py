"""Run one agy research call with Gemini 4 Hydrogen (Medium) for Stocky, one call at a time.

    python D:/Hermes/profiles/stocky/scripts/stocky_agy.py --label NVDA --prompt "..."
    python D:/Hermes/profiles/stocky/scripts/stocky_agy.py --label NVDA --prompt-file C:/path/prompt.txt

David's standing preference: agy always runs with the Hydrogen model (never heavy-duty models).
The model is fixed here so no caller can drift. Calls are serialized across all Stocky runs with a
lock and a minimum gap, and logged with a daily count, to respect the shared Antigravity quota.
The full answer is printed and saved under cache/agy/<date>/. agy output is a research lead, not a
source: every fact taken from it must be checked against the URL it cites before it is written.
Exit codes: 0 ok, 2 bad args, 3 agy failed or timed out, 4 daily cap reached.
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


def acquire():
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
    fd = acquire()
    try:
        count = int(count_file.read_text()) if count_file.exists() else 0
        if count >= DAILY_CAP:
            print(f"agy daily cap {DAILY_CAP} reached for {today}. Continue with web_search.")
            sys.exit(4)
        if LAST.exists():
            gap = time.time() - LAST.stat().st_mtime
            if gap < MIN_GAP_S:
                time.sleep(MIN_GAP_S - gap)
        try:
            r = subprocess.run([AGY, "-p", prompt, "--model", MODEL, "--print-timeout", f"{a.timeout}s"],
                               capture_output=True, text=True, encoding="utf-8", errors="replace",
                               timeout=a.timeout + 60)
            out, code = (r.stdout or "") + (("\n[stderr]\n" + r.stderr) if r.returncode and r.stderr else ""), r.returncode
        except subprocess.TimeoutExpired:
            out, code = f"agy timed out after {a.timeout}s", 124
        LAST.write_text(today)
        count_file.write_text(str(count + 1))
    finally:
        release(fd)

    label = re.sub(r"[^A-Za-z0-9_.-]", "_", a.label)[:40]
    path = day_dir / f"{dt.datetime.now():%H%M%S}_{label}.md"
    path.write_text(f"# agy {MODEL} | {label} | exit {code}\n\n## Prompt\n{prompt}\n\n## Answer\n{out}\n",
                    encoding="utf-8")
    print(f"[agy {MODEL} | exit {code} | saved {path}]")
    print(out)
    sys.exit(0 if code == 0 else 3)


if __name__ == "__main__":
    main()
