"""Hermes cron wrapper -> stock-network ops/weekly_prescreen.py (managed by Claude Code, 2026-12-17).
Twice a day: the non-Claude first pass over every new Stocky note section and link (Nous checks all, agy re-checks flags).
Silent unless it fails; results go to ops/logs/prescreen/ for the Claude weekly moderator."""
import os, subprocess, sys, time
from pathlib import Path
NET = Path(r"C:\Users\David\Desktop\stock-bot\stock-network")
LOCK = NET / "ops" / "logs" / "prescreen" / "run.lock"
LOCK.parent.mkdir(parents=True, exist_ok=True)
if LOCK.exists() and time.time() - LOCK.stat().st_mtime < 6 * 3600:
    sys.exit(0)   # previous pass still running
LOCK.write_text(str(os.getpid()))
try:
    r = subprocess.run([sys.executable, str(NET / "ops" / "weekly_prescreen.py"), "--max-minutes", "330"], cwd=str(NET),
                       capture_output=True, text=True, encoding="utf-8", errors="replace",
                       env=dict(os.environ, PYTHONIOENCODING="utf-8"), timeout=6 * 3600)
    if r.returncode != 0:
        print("## Stocky prescreen failed\n" + ((r.stdout or "") + (r.stderr or ""))[-1500:])
finally:
    LOCK.unlink(missing_ok=True)
