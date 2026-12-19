"""Stocky watchdog (Claude, 2026-12-10; DP: "I don't want to babysit it every couple of hours").

Hermes script job, every 30 min, no agent. Silent when all is well. When something is wrong it tries the safe fix itself,
then prints ONE alert (delivered to DP like any Stocky job), at most once per 3 hours per problem. State and the latest
health snapshot: D:/Hermes/profiles/stocky/cache/watchdog/ (status.json is readable by any report or Claude session).

Checks:
  1. Quiet fleet: no Stocky agent run finished in the last 2 h although deep-dives are due.
  2. Dead model: Stocky's cron model answers 404 "model not found" (what happened to stealth/tinsel-alpha on 2026-12-08)
     -> fix: put the cron model back to claude-haiku-5-5 (anthropic), the documented primary.
  3. Rate limits: >= 3 Anthropic 429s in the last hour (boost drops itself; this only explains a quiet spell).
  4. Boost worker: the same task failed twice in a row (its error tail is included).
  5. Script jobs: any Stocky script job whose last run failed (daily data, intraday, forecast, boost worker).
  6. Gemma fallback: the local llama.cpp server does not answer.
  7. Nothing to do: in normal mode every name was deep-dived inside the 7-day rule, so lanes sit idle (once a day).
"""
import datetime as dt
import json
import re
import runpy
import time
import urllib.request
from pathlib import Path

STOCKY = Path(r"D:\Hermes\profiles\stocky")
MAIN = Path(r"D:\Hermes")
STATE = STOCKY / "cache" / "watchdog"
QUIET_H = 2
REALERT_S = 3 * 3600
GOOD_MODEL = ("claude-haiku-5-5", "anthropic")


def jl_tail(p, nbytes=600_000):
    try:
        with open(p, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - nbytes))
            return f.read().decode("utf-8", "replace").splitlines()[1:]
    except FileNotFoundError:
        return []


def ts_of(line):
    try:
        return dt.datetime.strptime(line[:19], "%Y-%m-%d %H:%M:%S").timestamp()
    except ValueError:
        return None


def cron_model():
    txt = (STOCKY / "config.yaml").read_text(encoding="utf-8")
    m = re.search(r"(?m)^cron:\n((?:[ \t]+.*\n)+)", txt)
    blk = m.group(1) if m else ""
    g = lambda k: (re.search(rf"(?m)^\s+{k}:\s*(\S+)", blk) or [None, None])[1]
    return g("model"), g("model_provider")


def set_cron_model(model, provider):
    p = STOCKY / "config.yaml"
    txt = p.read_text(encoding="utf-8")
    new = re.sub(r"(?m)^(cron:\n(?:[ \t]+.*\n)*?[ \t]+model:[ \t]*)\S+", lambda m: m.group(1) + model, txt, count=1)
    new = re.sub(r"(?m)^(cron:\n(?:[ \t]+.*\n)*?[ \t]+model_provider:[ \t]*)\S+", lambda m: m.group(1) + provider, new, count=1)
    if new != txt:
        (STOCKY / "backups").mkdir(exist_ok=True)
        (STOCKY / "backups" / f"config.yaml.watchdog_{dt.datetime.now():%Y%m%d_%H%M}").write_text(txt, encoding="utf-8")
        p.write_text(new, encoding="utf-8")
        return True
    return False


def main():
    STATE.mkdir(parents=True, exist_ok=True)
    now = time.time()
    st_path = STATE / "alerts.json"
    sent = json.loads(st_path.read_text()) if st_path.exists() else {}
    problems, fixes, info = [], [], {}

    try:
        mode = runpy.run_path(str(STOCKY / "scripts" / "stocky_mode.py"), run_name="stocky_mode_lib")["settings"](check=True)
    except Exception as e:
        mode = {"mode": "normal", "dd_min_age_days": 7}
        problems.append(("mode", f"could not read the boost/normal mode ({e!r}); running as normal"))
    info["mode"] = mode.get("mode")

    # agent runs finished recently
    recent = 0
    for ln in jl_tail(STOCKY / "cron" / "usage_audit.jsonl"):
        try:
            r = json.loads(ln)
            t = dt.datetime.fromisoformat(r["ts"].replace("Z", "+00:00")).timestamp()
        except Exception:
            continue
        if now - t < QUIET_H * 3600 and not r.get("error"):
            recent += 1
    info["agent_runs_last_2h"] = recent

    # deep-dives due
    try:
        import sys
        sys.path.insert(0, str(STOCKY / "scripts"))
        import stocky_dd_pick as P
        due = len(list(P.candidates(int(mode.get("dd_min_age_days", 7)))))
    except Exception as e:
        due = None
        info["due_error"] = repr(e)[:200]
    info["deep_dives_due"] = due

    # errors.log: dead model / rate limits in the last hour
    dead, r429 = 0, 0
    for ln in jl_tail(STOCKY / "logs" / "errors.log", 400_000):
        t = ts_of(ln)
        if t is None or now - t > 3600:
            continue
        if "not found" in ln and "Model" in ln and "404" in ln:
            dead += 1
        if "RateLimitError" in ln and "not your API key" not in ln and ("exceed your account" in ln or "provider=anthropic" in ln):
            r429 += 1
    model, prov = cron_model()
    info.update({"cron_model": model, "cron_provider": prov, "dead_model_errors_1h": dead, "anthropic_429_1h": r429})
    if dead >= 3:
        if (model, prov) != GOOD_MODEL and set_cron_model(*GOOD_MODEL):
            fixes.append(f"Stocky's cron model {model} ({prov}) answers 404 'model not found'; switched it back to "
                         f"{GOOD_MODEL[0]} ({GOOD_MODEL[1]}). Backup in profiles/stocky/backups/.")
        else:
            problems.append(("dead_model", f"{dead} 'model not found' errors in the last hour on {model}"))
    if r429 >= 3:
        problems.append(("rate_limit", f"{r429} Anthropic rate-limit errors (429) in the last hour; runs fall back to local Gemma "
                                       f"(slow) until the limit resets. Boost {'is on' if mode.get('mode') == 'boost' else 'is off'}."))

    if recent == 0 and due:
        problems.append(("quiet", f"No Stocky agent run finished in the last {QUIET_H} h although {due} deep-dives are due "
                                  f"(mode {mode.get('mode')}, model {model})."))
    if due == 0 and mode.get("mode") == "normal":
        problems.append(("idle_normal", "Normal mode: every company was deep-dived within the last 7 days, so the lanes sit "
                                        "idle until names age out. Say 'boost' to refresh them every 2 days."))
        sent.setdefault("idle_normal_every", 24 * 3600)

    # boost worker failures
    q = STOCKY / "cache" / "mode" / "boost_queue.json"
    if q.exists():
        bq = json.loads(q.read_text(encoding="utf-8"))
        fails = [k for k, v in bq.items() if isinstance(v, dict) and v.get("rc") not in (0, None)]
        info["boost_tasks_failed"] = fails
        if fails and mode.get("mode") == "boost":
            problems.append(("boost_tasks", f"Boost tasks failing: {', '.join(fails)} (they retry hourly)"))

    # script jobs
    try:
        jobs = json.loads((MAIN / "cron" / "jobs.json").read_text(encoding="utf-8"))["jobs"]
        bad = [f"{j['name']}: {str(j.get('last_error'))[:160]}" for j in jobs
               if j.get("enabled") and j.get("last_status") not in (None, "ok") and j.get("id") != "watchdog"
               and not (j.get("last_status") == "delivery_failed" and not j.get("last_error"))]  # manual runs have no chat to deliver to
        info["script_jobs_failing"] = bad
        if bad:
            problems.append(("script_jobs", "Script jobs failing: " + " | ".join(bad)))
    except Exception as e:
        info["jobs_error"] = repr(e)[:200]

    # Pipeline freshness (Claude 2026-12-12): a script job can report "ok" while a step inside it failed
    # (tracking stalled Dec 10-12 on a KeyError after the re-plan and nobody was told).
    try:
        import glob
        import re
        SN = Path(r"C:\Users\David\Desktop\stock-bot\stock-network")
        cur = json.loads((SN / "monthly_recommendations" / "current.json").read_text(encoding="utf-8"))
        trk = json.loads((SN / "monthly_recommendations" / f"{cur['month']}.tracking.json").read_text(encoding="utf-8"))
        bars = json.loads((SN / "raw_data" / "price_data.json").read_text(encoding="utf-8"))
        tk = bars.get("tickers") or {}
        ref = tk.get("SPY") or tk.get("AAPL") or {}   # {date: close}
        last_bar = max(ref) if isinstance(ref, dict) and ref else None
        as_of = str(trk.get("as_of") or "")[:10]
        info["tracking_as_of"], info["last_price_bar"] = as_of, last_bar
        if last_bar and as_of and as_of < str(last_bar)[:10]:
            problems.append(("tracking_stale", f"Plan tracking stopped at {as_of} although prices run to {str(last_bar)[:10]} "
                                               f"(engine/run_daily.py / track.py failing?)."))
        logs = sorted(glob.glob(str(SN / "ops" / "logs" / "daily_20*.log")))
        if logs:
            txt = Path(logs[-1]).read_text(encoding="utf-8", errors="replace")
            failed = sorted(set(re.findall(r"^### (\S+)[^\n]*exit=(?!0\b)\d+", txt, re.M)))
            info["daily_failed_steps"] = failed
            age_h = (now - Path(logs[-1]).stat().st_mtime) / 3600
            if failed:
                problems.append(("daily_steps", f"Last daily run ({Path(logs[-1]).name}) had failing steps: {', '.join(failed)}."))
            if age_h > 80:   # Tue-Sat schedule: Sat -> Tue is the longest normal gap (~72 h)
                problems.append(("daily_missing", f"No daily pipeline run for {age_h:.0f} h (last {Path(logs[-1]).name})."))
    except Exception as e:
        info["pipeline_check_error"] = repr(e)[:200]

    # GitHub auto-push (Claude 2026-12-16: it aborted silently Dec 10-16)
    try:
        apl = Path(r"C:\Users\David\Desktop\stock-bot\stock-network\rebuild-kit\tools\auto_push.log")
        lines = apl.read_text(encoding="utf-8", errors="replace").strip().splitlines()
        good = [l for l in lines if " pushed:" in l or " no changes" in l]
        info["auto_push_last_ok"] = good[-1][:16] if good else None
        if lines and ("ABORT" in lines[-1] or "FAILED" in lines[-1]) and (
                not good or (now - dt.datetime.strptime(good[-1][:16], "%Y-%m-%d %H:%M").timestamp()) > 24 * 3600):
            problems.append(("auto_push", f"GitHub auto-push has not succeeded since {info['auto_push_last_ok']}: {lines[-1][17:200]}"))
    except Exception as e:
        info["auto_push_check_error"] = repr(e)[:200]

    # Gemma
    try:
        urllib.request.urlopen("http://127.0.0.1:18434/health", timeout=5)
        info["gemma"] = "up"
    except Exception as e:
        code = getattr(e, "code", None)
        info["gemma"] = "up" if code in (401, 403, 404) else f"down ({type(e).__name__})"
        if info["gemma"].startswith("down"):
            # Claude 2026-12-16: start the keeper (boots Hermes's managed llama-server and keeps it up) instead of only alerting
            started = False
            try:
                import subprocess
                pidf = STOCKY / "cache" / "gemma_keeper.pid"
                alive = False
                if pidf.exists():
                    r = subprocess.run(["tasklist", "/FI", f"PID eq {pidf.read_text().strip()}", "/NH"],
                                       capture_output=True, text=True, timeout=20)
                    alive = "python" in r.stdout.lower()
                if not alive:
                    # via WMI so the keeper is not inside this script job's process tree (Hermes kills that tree when the
                    # job ends) and runs console python hidden (pythonw makes Hermes's bootstrap relaunch and exit).
                    r2 = subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
                                         r"D:\Hermes\scripts\start_gemma_keeper.ps1"], capture_output=True, text=True, timeout=60,
                                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                    info["gemma_keeper_start"] = (r2.stdout or r2.stderr).strip()[:120]
                    started = True
            except Exception as e2:
                info["gemma_keeper_error"] = repr(e2)[:200]
            if started:
                fixes.append("Local Gemma server was down; started the Gemma keeper to boot it and keep it up.")
            else:
                problems.append(("gemma", "The local Gemma server (127.0.0.1:18434), Stocky's fallback model, is not answering "
                                          "(keeper is running or failed to start; see profiles/stocky/logs/gemma_keeper.log)."))

    info["checked_at"] = dt.datetime.now().isoformat(timespec="seconds")
    info["problems"] = [p for _, p in problems]
    info["fixes"] = fixes
    (STATE / "status.json").write_text(json.dumps(info, indent=1), encoding="utf-8")

    out = []
    for key, text in problems:
        every = sent.get(f"{key}_every", REALERT_S)
        if now - sent.get(key, 0) >= every:
            out.append(f"- {text}")
            sent[key] = now
    for f in fixes:
        out.append(f"- FIXED: {f}")
    st_path.write_text(json.dumps(sent), encoding="utf-8")
    if out:
        print("## 🐕 Stocky watchdog\n" + "\n".join(out))


if __name__ == "__main__":
    main()
