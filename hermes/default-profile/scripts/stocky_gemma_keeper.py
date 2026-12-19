"""Keep the local Gemma llama-server (127.0.0.1:18434) up (Claude, 2026-12-16).

Why: Hermes boots its managed llama-server lazily, inside whichever Hermes process first asks for the
llamacpp model, and that process's supervisor owns the restarts. On Dec 15 the gateway restarted while
every cron job was routed to cloud models, so nothing asked for Gemma, and Stocky's fallback stayed down.

This keeper is a long-lived, single-instance process. It boots the server through Hermes's own
ensure_local_runtime() with the stocky profile config. The supervisor then restarts crashes with backoff.
If /health still fails for 3 checks in a row, the keeper boots it again. stocky_watchdog.py launches the
keeper detached whenever Gemma is down and no keeper is alive, so it also comes back after a reboot.

Run:  D:\\Hermes\\tools\\python-3.14.9+20261021-win32-x64\\python.exe D:\\Hermes\\scripts\\stocky_gemma_keeper.py
"""
import os
import sys
import time
import urllib.request
from pathlib import Path

HOME = Path(r"D:\Hermes\profiles\stocky")
LOCK = HOME / "cache" / "gemma_keeper.pid"
LOG = HOME / "logs" / "gemma_keeper.log"
HEALTH = "http://127.0.0.1:18434/health"


def log(msg):
    LOG.parent.mkdir(parents=True, exist_ok=True)
    with LOG.open("a", encoding="utf-8") as f:
        f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + msg + "\n")


def healthy():
    try:
        urllib.request.urlopen(HEALTH, timeout=5)
        return True
    except Exception as e:
        return getattr(e, "code", None) in (401, 403, 404)   # answering, just guarded


def pid_alive(pid):
    try:
        import ctypes
        h = ctypes.windll.kernel32.OpenProcess(0x1000, False, int(pid))   # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        code = ctypes.c_ulong()
        ctypes.windll.kernel32.GetExitCodeProcess(h, ctypes.byref(code))
        ctypes.windll.kernel32.CloseHandle(h)
        return code.value == 259   # STILL_ACTIVE
    except Exception:
        return False


def keeper_alive():
    try:
        return pid_alive(int(LOCK.read_text().strip()))
    except Exception:
        return False


def boot():
    os.environ.pop("PYTHONHOME", None)
    os.environ.pop("PYTHONPATH", None)
    os.environ["HERMES_HOME"] = str(HOME)
    if r"D:\Hermes\hermes-agent" not in sys.path:
        sys.path.insert(0, r"D:\Hermes\hermes-agent")
    import hermes_bootstrap  # noqa: F401  (puts Hermes's own site-packages on sys.path, as the gateway launcher does)
    from hermes_cli.config import load_config
    from hermes_cli.local_runtime import bootstrap
    sup = bootstrap.ensure_local_runtime(load_config(), force=True)
    log(f"boot: supervisor={'started' if sup is not None else 'none (adopted or unavailable)'}; healthy={healthy()}")
    return sup


PAUSE_FLAG = Path(r"D:\Hermes\PAUSED.json")   # hermes_pause.py: DP paused Hermes until the app is opened again


def main():
    if PAUSE_FLAG.exists():
        print("Hermes is paused (D:/Hermes/PAUSED.json); not starting Gemma")
        return
    if keeper_alive():
        print("keeper already running")
        return
    LOCK.parent.mkdir(parents=True, exist_ok=True)
    LOCK.write_text(str(os.getpid()))
    log(f"keeper start pid={os.getpid()}")
    sup = None
    if not healthy():
        sup = boot()
    fails = 0
    while True:
        time.sleep(60)
        if PAUSE_FLAG.exists():
            log("Hermes paused; keeper exiting")
            return
        if healthy():
            fails = 0
            continue
        fails += 1
        if fails >= 3:
            log("health failed 3 checks in a row; re-booting")
            try:
                from hermes_cli.local_runtime import bootstrap
                if sup is not None:
                    bootstrap.shutdown_local_runtime()
                    bootstrap._SUPERVISOR = None
            except Exception as e:
                log(f"shutdown error {e!r}")
            try:
                sup = boot()
            except Exception as e:
                log(f"boot error {e!r}")
            fails = 0


if __name__ == "__main__":
    if sys.stdout is None:   # pythonw: no console streams; keep prints/logging from dying silently
        sys.stdout = sys.stderr = open(LOG.with_suffix(".out"), "a", encoding="utf-8", buffering=1)
    try:
        main()
    except BaseException as e:
        log(f"keeper exited: {e!r}")
        raise
