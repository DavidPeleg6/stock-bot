"""Scheduled progress push (Claude, 2026-12-09, DP request): sync live files into this kit, then commit and push to
github.com/DavidPeleg6/stock-bot (private, branch main) when anything changed.

Run by the Windows scheduled task "StockBot auto-push" every 6 hours. Never pushes when the secret scan finds
anything. Log: tools/auto_push.log (kept to the last 500 lines; git-ignored via .git/info/exclude).
"""
import subprocess, sys, time
from datetime import datetime
from pathlib import Path

KIT = Path(__file__).resolve().parent.parent
PY = r"C:\Users\David\AppData\Local\Programs\Python\Python312\python.exe"
GIT = r"C:\Program Files\Git\cmd\git.exe"
LOG = KIT / "tools" / "auto_push.log"
ENV = {**__import__("os").environ, "PYTHONIOENCODING": "utf-8", "GIT_TERMINAL_PROMPT": "0"}


def log(msg):
    lines = LOG.read_text(encoding="utf-8").splitlines() if LOG.exists() else []
    lines.append(f"{datetime.now():%Y-%m-%d %H:%M} {msg}")
    LOG.write_text("\n".join(lines[-500:]) + "\n", encoding="utf-8")


def sh(*cmd, timeout=1800):
    p = subprocess.run(cmd, cwd=KIT, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout, env=ENV,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))   # run from pythonw: no cmd flashes (DP 2026-12-19)
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def main():
    ex = KIT / ".git" / "info" / "exclude"
    if "tools/auto_push.log" not in (ex.read_text(encoding="utf-8") if ex.exists() else ""):
        with ex.open("a", encoding="utf-8") as f:
            f.write("\ntools/auto_push.log\n")
    rc, out = sh(PY, str(KIT / "tools" / "sync_from_live.py"), timeout=3600)
    if rc != 0:
        log("ABORT: sync/secret scan failed, nothing pushed: " + " | ".join(  # never log the matched values
            l.split(" -> ")[0] for l in out.strip().splitlines()[-5:]))
        return 1
    sh(GIT, "add", "-A")
    rc, _ = sh(GIT, "diff", "--cached", "--quiet")
    stat = ""
    if rc != 0:
        _, stat = sh(GIT, "diff", "--cached", "--shortstat")
        msg = (f"Auto-sync live progress {datetime.now():%Y-%m-%d %H:%M}\n\n{stat.strip()}\n\n"
               "Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>")
        rc, out = sh(GIT, "commit", "-q", "-m", msg)
        if rc != 0:
            log("ABORT: commit failed: " + out.strip()[-300:])
            return 1
    sh(GIT, "fetch", "-q", "origin", "main", timeout=600)
    _, ahead = sh(GIT, "rev-list", "--count", "origin/main..HEAD")
    if ahead.strip() in ("", "0"):
        log("no changes")
        return 0
    stat = stat or f"{ahead.strip()} unpushed commit(s)"
    for i in range(4):
        rc, out = sh(GIT, "push", "-u", "origin", "main", timeout=600)
        if rc == 0:
            log("pushed: " + stat.strip())
            return 0
        if "rejected" in out or "non-fast-forward" in out:   # someone pushed from elsewhere: rebase our sync commit on top
            sh(GIT, "pull", "--rebase", "-q", "origin", "main", timeout=600)
        time.sleep(4 * 2 ** i)
    log("PUSH FAILED (commit kept locally, next run retries): " + out.strip()[-300:])
    return 1


if __name__ == "__main__":
    sys.exit(main())
