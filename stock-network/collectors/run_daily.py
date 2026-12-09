"""Daily pipeline: universe -> refresh_prices -> correlations -> edge_stats -> signals (if status.json >6 days old or --force)
-> analyst_targets -> sec_events --events -> news -> build_graph -> daily_alert. A failing step is logged and the rest continue. Run: python collectors/run_daily.py [--force]"""
import sys, subprocess, time
sys.path.insert(0, __import__("os").path.dirname(__file__))
from common import *
from datetime import date, datetime

HERE = Path(__file__).resolve().parent


def run_step(name, args=()):
    t0 = time.time()
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    p = subprocess.run([sys.executable, str(HERE / f"{name}.py"), *args], capture_output=True, text=True,
                       encoding="utf-8", errors="replace", env=env, cwd=str(ROOT))
    out = (p.stdout or "") + (p.stderr or "")
    return {"step": name, "ok": p.returncode == 0, "seconds": round(time.time() - t0, 1), "output": out}


def status_age_days():
    d = load_json(STATUS, {}).get("last_update")
    try:
        return (date.today() - datetime.strptime(d, "%Y-%m-%d").date()).days
    except Exception:
        return 999


def run_pipeline(steps, label):
    results = []
    for name, args in steps:
        if name is None:
            continue
        r = run_step(name, args)
        results.append(r)
        log(f"[{'ok' if r['ok'] else 'FAIL'}] {name} ({r['seconds']}s)")
        tail = r["output"].strip().splitlines()
        if name == "daily_alert":
            log(r["output"].strip())
        elif tail:
            log("    " + "\n    ".join(tail[-6:] if not r["ok"] else tail[-3:]))
    bad = [r["step"] for r in results if not r["ok"]]
    log(f"\n{label} summary: {len(results) - len(bad)}/{len(results)} steps ok" + (f"; FAILED: {', '.join(bad)}" if bad else ""))
    save_json(RAW / f"last_{label}_run.json", {"date": today(), "steps": [{k: v for k, v in r.items() if k != "output"} | {"tail": r["output"].strip().splitlines()[-5:]} for r in results]})
    return results


def main():
    force = "--force" in sys.argv
    age = status_age_days()
    # Claude 2026-12-09: also rebuild when an expansion wave added names that status.json does not cover yet
    uni = set((load_json(RAW / "universe.json", {}) or {}).get("tickers", []))
    missing = uni - set(load_json(STATUS, {}).get("tickers", {}))
    if missing:
        log(f"signals forced: {len(missing)} universe tickers missing from status.json")
    sig = ("signals", ()) if (force or age > 6 or missing) else (None, ())
    if sig[0] is None:
        log(f"signals skipped (status.json is {age}d old)")
    run_pipeline([("universe", ()), ("refresh_prices", ()), ("correlations", ()), ("edge_stats", ()), sig,
                  ("analyst_targets", ()), ("sec_events", ("--events",)), ("news", ()), ("build_graph", ()), ("daily_alert", ())], "daily")


if __name__ == "__main__":
    main()
    sys.exit(0)
