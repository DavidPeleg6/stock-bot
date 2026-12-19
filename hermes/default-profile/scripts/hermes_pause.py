"""Pause / resume everything Hermes runs in the background (DP asked 2026-12-19).

    python D:/Hermes/scripts/hermes_pause.py pause    stop gateway (all cron jobs), Gemma keeper, llama-server, browser daemon
    python D:/Hermes/scripts/hermes_pause.py resume   clear the flag (opening the Hermes app does this by itself)
    python D:/Hermes/scripts/hermes_pause.py status
    python D:/Hermes/scripts/hermes_pause.py check    used by the governor: clear the flag when the Hermes app is open,
                                                      stop the gateway again when it runs paused without the app

While D:/Hermes/PAUSED.json exists: the login launcher target is parked in D:/Hermes/gateway-service/paused_startup/,
the Gemma keeper exits and the watchdog does not restart it. Opening Hermes.exe starts the gateway; the governor's first
run then sees the app and clears the flag, so everything resumes (missed jobs catch up once).
Paper/simulation only: nothing here trades. The morning email is a claude.ai task and is not affected.
"""
import datetime as dt
import json
import os
import subprocess
import sys
import time
from pathlib import Path

FLAG = Path(r"D:\Hermes\PAUSED.json")
LOG = Path(r"D:\Hermes\logs\pause.log")
HERMES = r"D:\Hermes\bin\hermes.exe"
NOWIN = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)


def log(msg):
    line = f"{dt.datetime.now().isoformat(timespec='seconds')} {msg}"
    print(line)
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        with LOG.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def run(cmd, timeout=60, env=None):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env,
                              creationflags=NOWIN, encoding="utf-8", errors="replace")
    except Exception as e:  # noqa: BLE001
        return subprocess.CompletedProcess(cmd, 1, "", str(e))


def procs():
    """[(pid, name, cmdline)] of every process, via PowerShell CIM (hidden)."""
    r = run(["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command",
             "Get-CimInstance Win32_Process | Select-Object ProcessId,Name,CommandLine | ConvertTo-Json -Compress"],
            timeout=60)
    try:
        data = json.loads(r.stdout or "[]")
    except json.JSONDecodeError:
        return []
    if isinstance(data, dict):
        data = [data]
    return [(d["ProcessId"], d.get("Name") or "", d.get("CommandLine") or "") for d in data]


def targets(ps):
    out = {}
    for pid, name, cmd in ps:
        if pid == os.getpid():
            continue
        c = cmd.lower()
        if "hermes_cli.main" in c and "gateway run" in c:
            out[pid] = "gateway"
        elif "stocky_gemma_keeper.py" in c:
            out[pid] = "gemma keeper"
        elif name.lower() == "llama-server.exe" and "d:\\hermes" in c:
            out[pid] = "llama-server (Gemma)"
        elif "browser_harness.daemon" in c:
            out[pid] = "browser daemon"
    return out


def app_open(ps):
    return any(n.lower() == "hermes.exe" and "apps\\desktop" in c.lower() for _, n, c in ps)


def stop_all(reason):
    env = dict(os.environ, HERMES_HOME=r"D:\Hermes")
    if not os.environ.get("HERMES_SUPERVISED_CHILD") and Path(HERMES).exists():
        r = run([HERMES, "gateway", "stop", "--yes"], timeout=150, env=env)   # graceful first
        log(f"hermes gateway stop rc={r.returncode} {(r.stdout or r.stderr or '').strip()[-200:]}")
    time.sleep(2)
    for pid, what in targets(procs()).items():
        r = run(["taskkill", "/PID", str(pid), "/T", "/F"], timeout=30)
        log(f"stopped {what} pid {pid} rc={r.returncode} ({reason})")


# The Startup-folder stub only forwards to D:/Hermes/gateway-service/Hermes_Gateway_*.vbs and quits when that file is
# missing, so parking the target (on D:, not in AppData) stops the login start. The Hermes app's `gateway ensure`
# spawns python.exe directly (gateway_windows._spawn_detached), so the app still starts the gateway while parked.
SERVICE = Path(r"D:\Hermes\gateway-service")
PARKED = SERVICE / "paused_startup"


def park_startup():
    for f in SERVICE.glob("Hermes_Gateway_*.vbs"):
        PARKED.mkdir(parents=True, exist_ok=True)
        f.replace(PARKED / f.name)
        log(f"login launcher parked: {f.name}")


def restore_startup():
    if PARKED.exists():
        for f in PARKED.glob("Hermes_Gateway_*.vbs"):
            dest = SERVICE / f.name
            if dest.exists():          # Hermes re-created it meanwhile; keep Hermes' copy
                f.unlink()
            else:
                f.replace(dest)
            log(f"login launcher restored: {f.name}")


def pause():
    park_startup()
    FLAG.write_text(json.dumps({"paused_at": dt.datetime.now().isoformat(timespec="seconds"),
                                "until": "Hermes app is opened (or hermes_pause.py resume)"}, indent=1),
                    encoding="utf-8")
    log("PAUSED")
    stop_all("pause")
    left = targets(procs())
    log("all stopped" if not left else f"still running: {left}")


def resume(why="resume command"):
    restore_startup()
    if FLAG.exists():
        FLAG.unlink()
        log(f"RESUMED ({why})")
    else:
        log("not paused")


def check():
    """Governor hook. Returns True when the caller should exit (still paused)."""
    if not FLAG.exists():
        return False
    ps = procs()
    if app_open(ps):
        resume("Hermes app opened")
        return False
    log("gateway running while paused and the Hermes app is closed: stopping it again")
    stop_all("check")
    return True


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    if cmd == "pause":
        pause()
    elif cmd == "resume":
        resume()
    elif cmd == "check":
        sys.exit(3 if check() else 0)
    else:
        ps = procs()
        print("PAUSED" if FLAG.exists() else "running normally",
              FLAG.read_text(encoding="utf-8") if FLAG.exists() else "")
        print("Hermes app open:", app_open(ps))
        for pid, what in targets(ps).items():
            print(f"  {what}: pid {pid}")


if __name__ == "__main__":
    main()
