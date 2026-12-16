#!/usr/bin/env python3
"""Single entry point for every Hermes cron job of the stock-network bot.

Usage: python ops/cron_entry.py <daily|intraday|weekly|relationships|expand|replan|monthly|forecast>

Each mode runs the pipeline steps as subprocesses (one failing step does not stop
the rest), logs full output to ops/logs/<mode>_<timestamp>.log, and prints only a
short markdown report on stdout (that is what Hermes delivers to the user).
Intraday prints nothing when there are no alerts, so quiet days stay quiet.
"""
import json, subprocess, sys, time
from datetime import datetime
from pathlib import Path
try:  # Claude 2026-12-09: emoji in alerts must never crash the run on a cp1252 console
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

# 2026-12-14: some cron runners use a Python without numpy (forecast_ledger import fails).
# Re-exec under the project interpreter once, guarded.
import os as _os
if "STOCKNET_UNDER_PY312" not in _os.environ:
    try:
        import numpy  # noqa: F401
    except Exception:
        _py312 = r"C:\Users\David\AppData\Local\Programs\Python\Python312\python.exe"
        if _os.path.exists(_py312) and sys.executable != _py312:
            _os.environ["STOCKNET_UNDER_PY312"] = "1"
            _os.execv(_py312, [_py312, __file__, *sys.argv[1:]])

ROOT = Path(__file__).resolve().parent.parent
PY = r"C:\Users\David\AppData\Local\Programs\Python\Python312\python.exe"
LOGS = ROOT / "ops" / "logs"
LOGS.mkdir(parents=True, exist_ok=True)
MODE = sys.argv[1] if len(sys.argv) > 1 else "daily"
LOG = LOGS / f"{MODE}_{datetime.now():%Y-%m-%d_%H%M}.log"
failures = []


def run(script, *args, timeout=3600, capture=False):
    path = ROOT / script
    if not path.exists():
        with LOG.open("a", encoding="utf-8") as f:
            f.write(f"\n### SKIP {script} (missing)\n")
        return ""
    t0 = time.time()
    try:
        p = subprocess.run([PY, str(path), *args], cwd=ROOT, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=timeout,
                           env={**__import__("os").environ, "PYTHONIOENCODING": "utf-8"})
        out, code = p.stdout + ("\n" + p.stderr if p.stderr.strip() else ""), p.returncode
    except subprocess.TimeoutExpired:
        out, code = "TIMEOUT", -1
    with LOG.open("a", encoding="utf-8") as f:
        f.write(f"\n### {script} {' '.join(args)} exit={code} {time.time() - t0:.0f}s\n{out}\n")
    if code != 0:
        failures.append(f"{script} (exit {code})")
    return p.stdout if code != -1 and capture else ""


def load(rel):
    try:
        return json.loads((ROOT / rel).read_text(encoding="utf-8"))
    except Exception:
        return None


def tracking_line():
    cur = load("monthly_recommendations/current.json")
    if not cur:
        return ""
    t = load(f"monthly_recommendations/{cur.get('month')}.tracking.json") or {}
    series = t.get("series") or t.get("daily") or []
    last = series[-1] if isinstance(series, list) and series else t.get("latest") or {}
    if not last:
        return ""
    val = last.get("portfolio_value") or last.get("value")
    ret = last.get("portfolio_return_pct") or last.get("return_pct")
    spy = last.get("spy_return_pct") or (last.get("benchmarks") or {}).get("SPY")
    bits = [f"**Portfolio {cur.get('month')}**"]
    if val is not None:
        bits.append(f"${val:,.0f}")
    if ret is not None:
        bits.append(f"{ret:+.2f}%")
    if spy is not None:
        bits.append(f"(SPY {spy:+.2f}%)" if isinstance(spy, (int, float)) else f"(SPY {spy})")
    return " ".join(bits)


def monthly_due():
    """The monthly loop is due when the live plan is for an earlier month than today's (close -> learn -> recommend not done yet)."""
    cur = load("monthly_recommendations/current.json") or {}
    return str(cur.get("month") or "") < f"{datetime.now():%Y-%m}"


def run_monthly_loop():
    """Close -> learn -> recommend, then rebuild notes/report/viewer + email. Guarded by a lock so the scheduled run on the 1st and a
    catch-up from the daily job never overlap; a lock older than 6 h (process killed by a Hermes restart) is taken over."""
    import os
    lock = LOGS / "monthly.lock"
    if lock.exists() and time.time() - lock.stat().st_mtime < 9 * 3600:   # v6: stale after 9 h (catch-up forecasts can take hours)
        return "Monthly loop already running (lock " + str(lock) + "); skipped."
    lock.write_text(f"{os.getpid()} {datetime.now().isoformat(timespec='seconds')}", encoding="utf-8")
    try:
        run("engine/run_monthly.py", timeout=6 * 3600)
        run("ops/build_obsidian.py", "--no-backup", timeout=1800)
        run("ops/build_report.py", timeout=600)
        run("ops/learner_email.py", "--mark", timeout=1800)  # Claude 2026-12-09: rebuild viewer + queue email to DP after every learner run
    finally:
        lock.unlink(missing_ok=True)
    cur = load("monthly_recommendations/current.json") or {}
    md = ROOT / "monthly_recommendations" / f"{cur.get('month', '')}.md"
    return md.read_text(encoding="utf-8") if md.exists() else "Monthly run finished but no report was produced."


def v6_daily():
    """Stocky v6 daily steps: ripple detect/predict (Opus), residual + score, forecast resolution, options snapshot, A9 re-ask."""
    run("engine/ripple.py", "--detect", "--predict", timeout=2 * 3600)
    run("engine/ripple.py", "--residual", "--score", timeout=900)
    run("engine/forecast_ledger.py", "--resolve", timeout=1800)
    run("engine/market_implied.py", "--snapshot", timeout=1800)
    msg = ""
    try:
        sys.path.insert(0, str(ROOT / "engine"))
        import forecast_ledger as FL
        cur = load("monthly_recommendations/current.json") or {}
        m = cur.get("month")
        marker = ROOT / "raw_data" / "forecasts" / f"reask_done_{m}"
        if m and FL.reask_due() and not marker.exists() and FL.qpath(m).exists():
            run("engine/forecast_ledger.py", "--reask", "--month", m, timeout=4 * 3600)
            marker.write_text(datetime.now().isoformat(timespec="seconds"), encoding="utf-8")
        fl = (load(f"raw_data/forecasts/flips_{m}.json") or {}).get("flips") or []
        if fl:
            msg = "🔁 Forecast flips (blind re-ask, A9; main book unchanged, paper book v6_blind_exit sells): " + ", ".join(
                f'{x["ticker"]} p {x["p_orig"]:.2f}->{x["p_reask"]:.2f} (q {x["q_reask"]:.2f})' for x in fl)
    except Exception as e:
        msg = f"v6 re-ask check failed: {e!r}"
    return msg


def forecast_due(now=None):
    """Generate next month's forecasts on the last weekday of the month (or later if they are still missing)."""
    from datetime import timedelta
    now = now or datetime.now()
    nxt = now + timedelta(days=1)
    while nxt.weekday() >= 5:
        nxt += timedelta(days=1)
    nm = f"{nxt:%Y-%m}"
    if nm == f"{now:%Y-%m}":
        return None
    return nm


def footer():
    return f"\n\n⚠️ Failed steps: {', '.join(failures)} — log: {LOG}" if failures else ""


if MODE == "daily":
    run("collectors/run_daily.py", timeout=3000)
    run("engine/run_daily.py", timeout=900)
    alert = run("collectors/daily_alert.py", capture=True).strip()
    run("ops/validate_data.py", "--no-spot", timeout=900)   # babysitter: writes ops/logs/validation_report.md
    run("ops/build_obsidian.py", "--no-backup", timeout=1800)
    run("ops/build_report.py", timeout=600)
    vf = load("raw_data/validation_flags.json") or {}
    n_err = sum(1 for fs in vf.values() for f in (fs if isinstance(fs, list) else [])
                if "ERROR" in (str(f.get("severity", "")) if isinstance(f, dict) else str(f)))
    if n_err:
        alert += "\n\n🧪 Data validator: " + str(n_err) + " ERROR findings — see ops/logs/validation_report.md"
    v6msg = v6_daily()
    if v6msg:
        alert += "\n\n" + v6msg
    line = tracking_line()
    catch = ""
    if datetime.now().day >= 2 and monthly_due():
        # Self-healing (Claude 2026-12-09): the 1st-of-month loop was missed (PC off, Hermes restart killed it): run it now.
        catch = "## Catch-up: monthly close -> learn -> recommend\n\n" + run_monthly_loop()
    print("\n\n".join(x for x in [alert, line, catch] if x) + footer())

elif MODE == "intraday":
    run("collectors/universe.py")
    run("collectors/refresh_prices.py", timeout=1200)
    run("engine/run_daily.py", timeout=900)
    alert = run("collectors/daily_alert.py", capture=True).strip()
    data = load(f"raw_data/alerts/{datetime.now():%Y-%m-%d}.json") or {}
    flagged = data.get("alerts") or data.get("flagged") or []
    if flagged or failures:
        print("## ⏱ Intraday check\n\n" + alert + "\n\n" + tracking_line() + footer())
    # else: print nothing -> nothing delivered

elif MODE == "weekly":
    run("collectors/run_weekly.py", timeout=5400)
    shifts = load("raw_data/corr_shifts.json") or {}
    sec = load("raw_data/sec_signals.json") or {}
    n_shift = len(shifts.get("shifts", [])) if isinstance(shifts.get("shifts"), list) else len(shifts.get("shifts", {}) or {})
    buys = [t for t, v in (sec.get("tickers") or {}).items() if (v.get("insider") or {}).get("cluster_buy")]
    print(f"## 🗓 Weekly signals refresh — {datetime.now():%Y-%m-%d}\n"
          f"- Correlation shifts > 0.10: {n_shift}\n"
          f"- Insider cluster buys: {', '.join(buys) or 'none'}\n"
          f"- status.json, edge stats, SEC/8-K events and graph rebuilt." + footer())

elif MODE == "relationships":
    run("collectors/universe.py")
    run("collectors/agy_relationships.py", "--workers", "4", timeout=2 * 3600)  # new tickers only
    run("collectors/maintain_links.py", timeout=2 * 3600)  # small: what changed in existing links
    run("collectors/edge_stats.py")
    run("collectors/build_graph.py")
    run("collectors/fundamentals.py", timeout=3600)          # classical statements/ratios (quarterly data)
    run("collectors/classical_narrative.py", timeout=3 * 3600)  # agy narrative only where fundamentals changed
    run("ops/build_obsidian.py", "--no-backup", timeout=1800)
    g = load("raw_data/graph.json") or {}
    cands = g.get("expansion_candidates") or []
    top = ", ".join(f"{c.get('ticker')}({c.get('links', c.get('count', '?'))})" for c in cands[:10]) if isinstance(cands, list) else ""
    print(f"## 🔗 Monthly relationship research (agy) — {datetime.now():%Y-%m-%d}\n"
          f"- Graph: {len(g.get('nodes', {}))} nodes, {len(g.get('edges', []))} active edges, "
          f"{len(g.get('ended_edges', []))} ended\n"
          f"- Top expansion candidates: {top or 'n/a'}" + footer())

elif MODE == "expand":
    # Background growth toward 1,000 tracked companies along supply-chain links (the original plan):
    # each wave admits the best-linked out-of-universe counterparties, researches their own links
    # (which surfaces the next wave's candidates), then collects prices and fundamentals for them.
    import os
    CAP, WAVE = 1000, int(os.environ.get("STOCKNET_WAVE", "20"))
    before = set((load("raw_data/universe.json") or {}).get("tickers", []))
    if len(before) >= CAP:
        sys.exit(0)  # done: stay silent
    run("collectors/expand_universe.py", "--max-wave", str(WAVE), "--cap", str(CAP), "--min-cap", "2",
        "--allow-otc", "--exclude", "F", "DIS", "SIRI", "--apply", "--replan", timeout=3600)
    run("collectors/universe.py")
    after = set((load("raw_data/universe.json") or {}).get("tickers", []))
    added = sorted(after - before)
    if added:
        # agy research is quota-guarded (collectors/agy_relationships.quota_ok: stops below 30% weekly), so a
        # wave never starves the monthly review; tickers skipped for quota are picked up by the next wave.
        os.environ["AGY_MODEL"] = os.environ.get("STOCKNET_RESEARCH_MODEL", "gemini-4-hydrogen-medium")
        run("collectors/agy_relationships.py", "--workers", "6", timeout=4 * 3600)
        os.environ.pop("AGY_MODEL", None)
        run("collectors/refresh_prices.py", timeout=1800)
        run("collectors/fundamentals.py", "--skip-fresh-hours", "480", timeout=3 * 3600)
        run("collectors/correlations.py", timeout=1800)
        run("collectors/edge_stats.py")
        run("collectors/signals.py", "--force", timeout=1800)
        run("collectors/build_graph.py")
    print(f"## 🌱 Universe expansion wave — {datetime.now():%Y-%m-%d}\n"
          f"- Tracked companies: {len(before)} → {len(after)} (target {CAP})\n"
          f"- Added: {', '.join(added) or 'none eligible this wave'}" + footer())

elif MODE == "replan":
    # Re-issue the current month's plan at fresh prices on the day the money is available
    # (python ops/cron_entry.py replan). Archives the plan it replaces, refreshes data, runs a new
    # agy-reviewed recommendation, restarts tracking from the new entry prices and rebuilds everything.
    import shutil
    cur = load("monthly_recommendations/current.json") or {}
    month = cur.get("month") or f"{datetime.now():%Y-%m}"
    sup = ROOT / "monthly_recommendations" / "_superseded"
    sup.mkdir(exist_ok=True)
    stamp = f"{datetime.now():%Y%m%d_%H%M}"
    for suffix in (".json", ".md", ".tracking.json"):
        f = ROOT / "monthly_recommendations" / f"{month}{suffix}"
        if f.exists():
            shutil.copy2(f, sup / f"pre_replan_{stamp}_{f.name}")
    run("collectors/run_daily.py", timeout=3000)
    run("collectors/signals.py", "--force", timeout=1800)
    run("engine/recommend.py", "--month", month, "--force", timeout=3 * 3600)
    run("engine/run_daily.py", timeout=900)
    run("ops/validate_data.py", "--no-spot", timeout=900)
    run("ops/build_obsidian.py", "--no-backup", timeout=1800)
    run("ops/build_report.py", timeout=600)
    md = ROOT / "monthly_recommendations" / f"{month}.md"
    head = (f"## 🔁 Funding-day re-plan for {month} — {datetime.now():%Y-%m-%d %H:%M}\n\n"
            "Prices as of the last US close; previous plan archived in monthly_recommendations/_superseded/.\n\n")
    print(head + (md.read_text(encoding="utf-8") if md.exists() else "Re-plan ran but produced no report.") + footer())

elif MODE == "monthly":
    if not monthly_due() and "--force" not in sys.argv:
        print("Monthly loop already done for this month; nothing to do.")
        sys.exit(0)
    run("collectors/refresh_prices.py", timeout=1800)   # close the month and pick at the latest prices
    print(run_monthly_loop() + footer())

elif MODE == "forecast":
    # Stocky v6: on the last trading day (18:00) generate next month's forecast ledger (all enabled slots); silent otherwise.
    nm = forecast_due()
    force_m = next((x for x in sys.argv[2:] if len(x) >= 7 and x[:4].isdigit()), None)
    nm = force_m or nm
    if not nm:
        sys.exit(0)
    if (ROOT / "raw_data" / "forecasts" / f"questions_{nm}.json").exists() and "--force" not in sys.argv and not force_m:
        sys.exit(0)
    run("collectors/refresh_prices.py", timeout=1800)
    run("engine/neglect.py", timeout=1800)
    run("engine/forecast_ledger.py", "--generate", "--month", nm, timeout=8 * 3600)
    rows = [l for l in (ROOT / "raw_data" / "forecasts" / "ledger.jsonl").read_text(encoding="utf-8").splitlines() if f'"month": "{nm}"' in l]         if (ROOT / "raw_data" / "forecasts" / "ledger.jsonl").exists() else []
    print(f"## 🔮 v6 forecasts for {nm} — {datetime.now():%Y-%m-%d %H:%M}\n- ledger rows: {len(rows)}" + footer())

else:
    print(f"unknown mode {MODE}")
    sys.exit(2)
