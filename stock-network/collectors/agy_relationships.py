#!/usr/bin/env python3
"""Stage 1: research business relationships for every ticker in the universe with agy (Gemini).

Writes one JSON per ticker to raw_data/agy_research/relationships/<TICKER>.json.
Default: researches ONLY tickers with no existing file (initial build for new tickers). Use --refresh-older-than DAYS
to force a full refresh of files older than DAYS. Monthly upkeep is maintain_links.py; discovery is discover_links.py.
"""
import argparse, json, os, re, subprocess, sys, time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RAW = ROOT / "raw_data"
OUT = RAW / "agy_research" / "relationships"
PROMPT = Path(__file__).resolve().parent / "prompts" / "relationships.txt"
AGY = os.environ.get("AGY_BIN", r"C:\Users\David\AppData\Local\agy\bin\agy.exe")
MODEL = os.environ.get("AGY_MODEL", "gemini-4-hydrogen-medium")


def universe():
    u = RAW / "universe.json"
    if u.exists():
        return json.loads(u.read_text(encoding="utf-8"))["tickers"]
    rel = json.loads((RAW / "relationships.json").read_text(encoding="utf-8"))
    return rel["core_tickers"] + rel["supply_chain_tickers"]


def extract_json(text, key="relationships"):
    text = re.sub(r"```(?:json)?", "", text)
    start = text.find("{")
    while start != -1:
        depth = 0
        for i in range(start, len(text)):
            if text[i] == "{":
                depth += 1
            elif text[i] == "}":
                depth -= 1
                if depth == 0:
                    try:
                        obj = json.loads(text[start:i + 1])
                        if key in obj:
                            return obj
                    except json.JSONDecodeError:
                        pass
                    break
        start = text.find("{", start + 1)
    return None


def call_agy(prompt, timeout=1200):
    """One agy call (cwd=%TEMP%); returns combined stdout+stderr ('' on timeout). Shared by maintain/discover."""
    try:
        p = subprocess.run([AGY, "-p", prompt, "--model", MODEL, "--print-timeout", f"{timeout}s"],
                           capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=timeout + 60, cwd=os.environ.get("TEMP", "."))
        return p.stdout + chr(10) + p.stderr
    except subprocess.TimeoutExpired:
        return ""


CALLS = {"n": 0}
_QUOTA = {"t": 0, "rows": {}}


def quota_remaining(model=None):
    """Weekly and five-hour % remaining for the model's family from `agy usage` (cached 2 min); None if unknown."""
    model = model or MODEL
    if time.time() - _QUOTA["t"] > 120:
        try:
            out = subprocess.run([AGY, "usage"], capture_output=True, text=True, encoding="utf-8",
                                 errors="replace", timeout=90).stdout
            rows = {}
            for line in out.splitlines():
                parts = [x.strip() for x in line.split("	")]
                if len(parts) >= 3 and parts[2].endswith("%"):
                    rows[(parts[0], parts[1])] = float(parts[2].rstrip("%"))
            _QUOTA.update(t=time.time(), rows=rows)
        except Exception:
            return None, None
    fam = "Gemini Models" if model.startswith("gemini") else "Claude and GPT models"
    return (_QUOTA["rows"].get((fam, "Weekly Limit Remaining")), _QUOTA["rows"].get((fam, "Five Hour Limit Remaining")))


def quota_ok(model=None):
    """False when the family's weekly quota is below AGY_MIN_WEEKLY (default 30%) or five-hour below 10%,
    so background research can never starve the monthly recommendation review."""
    wk, fh = quota_remaining(model)
    floor = float(os.environ.get("AGY_MIN_WEEKLY", "30"))
    return not ((wk is not None and wk < floor) or (fh is not None and fh < 10))


def research(ticker, tickers, timeout):
    others = ", ".join(t for t in tickers if t != ticker)
    prompt = (PROMPT.read_text(encoding="utf-8")
              .replace("{TICKER}", ticker).replace("{NAME}", ticker).replace("{UNIVERSE}", others))
    for attempt in range(2):
        if not quota_ok():
            return ticker, "skipped (agy quota floor)", 0
        CALLS["n"] += 1
        t0 = time.time()
        try:
            p = subprocess.run([AGY, "-p", prompt, "--model", MODEL, "--print-timeout", f"{timeout}s"],
                               capture_output=True, text=True, encoding="utf-8", errors="replace",
                               timeout=timeout + 60, cwd=os.environ.get("TEMP", "."))
            out = p.stdout + "\n" + p.stderr
        except subprocess.TimeoutExpired:
            out = ""
        obj = extract_json(out)
        if obj:
            obj["ticker"] = ticker
            obj["_meta"] = {"model": MODEL, "researched_at": datetime.now().isoformat(timespec="seconds"),
                            "seconds": round(time.time() - t0)}
            (OUT / f"{ticker}.json").write_text(json.dumps(obj, indent=2, ensure_ascii=False), encoding="utf-8")
            return ticker, "ok", len(obj.get("relationships", []))
        (OUT / f"{ticker}.raw.txt").write_text(out, encoding="utf-8")
    return ticker, "failed", 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--tickers", nargs="*")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--max-age-days", type=int, default=None, help="deprecated alias of --refresh-older-than")
    ap.add_argument("--refresh-older-than", type=int, default=None, metavar="DAYS",
                    help="also re-research tickers whose file is older than DAYS (default: only never-researched)")
    ap.add_argument("--timeout", type=int, default=1200)
    a = ap.parse_args()
    OUT.mkdir(parents=True, exist_ok=True)
    tickers = universe()
    days = a.refresh_older_than if a.refresh_older_than is not None else a.max_age_days
    todo = []
    for t in (a.tickers or tickers):
        f = OUT / f"{t}.json"
        if f.exists() and (days is None or datetime.fromtimestamp(f.stat().st_mtime) > datetime.now() - timedelta(days=days)):
            continue
        todo.append(t)
    print(f"researching {len(todo)} tickers with {MODEL}: {' '.join(todo)}", flush=True)
    with ThreadPoolExecutor(a.workers) as ex:
        for t, status, n in ex.map(lambda t: research(t, tickers, a.timeout), todo):
            print(f"{datetime.now():%H:%M:%S} {t}: {status} ({n} relationships)", flush=True)
    print(f"agy calls made: {CALLS['n']}", flush=True)


if __name__ == "__main__":
    sys.exit(main())
