"""Run one agy (Antigravity) research call with Gemini 4 Hydrogen for Stocky, one call at a time.

    python D:/Hermes/profiles/stocky/scripts/stocky_gemini.py --label NVDA --prompt "..."

Claude, 2026-12-10 (DP: use every pool; agy was 98% unused after stocky_agy.py moved to Tencent Hy4 on Nous).
Deep-dive lanes now fetch leads from BOTH: Hy4 (stocky_agy.py) and Gemini Hydrogen via agy (this script), so the
Antigravity quota is used too. agy has web search, so its leads usually carry URLs.

Shares the agy lock / last_call spacing with engine/llm_client.py (cache/agy/). Daily cap and gap come from the
boost/normal mode (stocky_mode.py: agy_daily_cap, agy_min_gap_s). A quota error writes cache/agy/agy_out_of_usage and
pauses agy for an hour; there is no claude -p fallback here (Hy4 already gives the lane its leads, and claude -p shares
DP's Claude plan). Exit codes: 0 ok, 2 bad args, 3 failed/busy, 4 out of usage or daily cap.
"""
import argparse
import datetime as dt
import os
import re
import runpy
import subprocess
import sys
import time
from pathlib import Path

AGY = r"C:\Users\David\AppData\Local\agy\bin\agy.exe"
MODEL = "Gemini 4 Hydrogen (Medium)"
# DP 2026-12-28: use the Gemini quota fully. While the agy Gemini pool has plenty of room, leads come from Gemini 4 Neon
# (the balanced model DP picked); Hydrogen otherwise.
try:
    if runpy.run_path(str(Path(__file__).parent / "stocky_pools.py"), run_name="stocky_pools_lib")["state_of"]("agy_gemini") == "plenty":
        MODEL = "gemini-4-neon-medium"
except Exception:
    pass
ROOT = Path(r"D:\Hermes\profiles\stocky\cache\agy")
LOCK, LAST, COOLDOWN = ROOT / "agy.lock", ROOT / "last_call", ROOT / "agy_out_of_usage"
COOLDOWN_S = 3600
USAGE_RX = re.compile(r"quota|rate.?limit|resource.?exhausted|usage limit|out of (usage|credits)|limit (reached|exceeded)|"
                      r"too many requests|\b429\b|exhausted", re.I)


def settings():
    try:
        return runpy.run_path(str(Path(__file__).parent / "stocky_mode.py"), run_name="stocky_mode_lib")["settings"]()
    except Exception:
        return {"mode": "normal"}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--label", default="research")
    ap.add_argument("--prompt")
    ap.add_argument("--prompt-file")
    ap.add_argument("--timeout", type=int, default=300)
    a = ap.parse_args()
    prompt = Path(a.prompt_file).read_text(encoding="utf-8") if a.prompt_file else a.prompt
    if not prompt or not prompt.strip():
        print("usage: --prompt TEXT or --prompt-file PATH")
        sys.exit(2)
    ms = settings()
    cap, gap_s = int(ms.get("agy_daily_cap", 400)), int(ms.get("agy_min_gap_s", 10))
    lock_wait = int(ms.get("agy_lock_wait_s", 900))
    ROOT.mkdir(parents=True, exist_ok=True)
    day = ROOT / dt.date.today().isoformat()
    day.mkdir(exist_ok=True)
    cnt_f = day / "count"
    try:
        if time.time() - COOLDOWN.stat().st_mtime < COOLDOWN_S:
            print("agy is out of usage (paused for an hour). Continue with the Hy4 leads and web_search.")
            sys.exit(4)
    except FileNotFoundError:
        pass
    deadline = time.time() + lock_wait
    while True:
        try:
            fd = os.open(LOCK, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            break
        except FileExistsError:
            try:
                if time.time() - LOCK.stat().st_mtime > 20 * 60:
                    LOCK.unlink()
                    continue
            except FileNotFoundError:
                continue
            if time.time() > deadline:
                print("agy busy (another run holds it). Continue with the Hy4 leads and web_search.")
                sys.exit(3)
            time.sleep(2)
    try:
        count = int(cnt_f.read_text()) if cnt_f.exists() else 0
        if count >= cap:
            print(f"agy daily cap {cap} reached. Continue with the Hy4 leads and web_search.")
            sys.exit(4)
        try:
            gap = time.time() - LAST.stat().st_mtime
            if gap < gap_s:
                time.sleep(gap_s - gap)
        except FileNotFoundError:
            pass
        try:
            r = subprocess.run([AGY, "-p", prompt, "--model", MODEL, "--print-timeout", f"{a.timeout}s"], capture_output=True,
                               text=True, encoding="utf-8", errors="replace", timeout=a.timeout + 60)
            out = (r.stdout or "") + (("\n[stderr]\n" + r.stderr) if r.returncode and r.stderr else "")
            code = r.returncode
        except subprocess.TimeoutExpired:
            out, code = f"agy timed out after {a.timeout}s", 124
        cnt_f.write_text(str(count + 1))
        LAST.write_text(f"stocky_gemini {dt.datetime.now().isoformat(timespec='seconds')}")
        if code != 0 and USAGE_RX.search(out):
            COOLDOWN.write_text(out[-500:], encoding="utf-8")
            print("agy is out of usage. Continue with the Hy4 leads and web_search.")
            sys.exit(4)
    finally:
        os.close(fd)
        LOCK.unlink(missing_ok=True)
    label = re.sub(r"[^A-Za-z0-9_.-]", "_", a.label)[:40]
    path = day / f"{dt.datetime.now():%H%M%S}_{label}.md"
    path.write_text(f"# agy {MODEL} | {label} | exit {code}\n\n## Prompt\n{prompt}\n\n## Answer\n{out}\n", encoding="utf-8")
    print(f"[agy {MODEL} | exit {code} | saved {path}]")
    print(out)
    sys.exit(0 if code == 0 else 3)


if __name__ == "__main__":
    main()
