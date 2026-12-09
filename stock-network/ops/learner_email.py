"""Email the full viewer HTML after every learner run (Claude, 2026-12-09; DP's ask).

  --mark   called by ops/cron_entry.py monthly right after engine/run_monthly.py (learner):
           rebuild the viewer and queue it for emailing.
  --check  called by Claude's daily 07:39 run: prints JSON {"send": bool, "file", "subject"}.
           Also catches learner runs started by hand (new entry in monthly_learner/index.json).
  --sent   called by Claude after the email went out.
Paper simulation only. Read-only on Stocky's plan/engine files.
"""
import datetime as dt
import json
import os
import shutil
import subprocess
import sys

BASE = r"C:/Users/David/Desktop/stock-bot/stock-network"
VIEWER_DIR = r"C:/Users/David/Documents/Obsidian Vault/stock-network/viewer"
OUT = BASE + "/reports/learner_email"
PENDING, SENT = OUT + "/pending.json", OUT + "/sent.json"


def load(p, d=None):
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return d


def save(p, obj):
    with open(p, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=1)


def learner_sig():
    idx = load(BASE + "/monthly_learner/index.json", {}) or {}
    reps = idx.get("reports") or []
    return f"{len(reps)}|{json.dumps(reps[-1], sort_keys=True)[:300] if reps else ''}"


def mark(reason):
    os.makedirs(OUT, exist_ok=True)
    r = subprocess.run([sys.executable, "build_viewer.py"], cwd=VIEWER_DIR, capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=1800)
    stamp = dt.datetime.now().strftime("%Y-%m-%d")
    dst = f"{OUT}/stocky-viewer-{stamp}.html"
    shutil.copyfile(VIEWER_DIR + "/index.html", dst)
    cur = load(BASE + "/monthly_recommendations/current.json", {}) or {}
    save(PENDING, {"created": dt.datetime.now().isoformat(timespec="seconds"), "reason": reason,
                   "file": dst, "month": cur.get("month"), "sig": learner_sig(),
                   "build_exit": r.returncode, "build_tail": (r.stdout + r.stderr)[-400:]})
    print("queued", dst, "build exit", r.returncode)


def check():
    sent = load(SENT, {}) or {}
    if not os.path.exists(PENDING):
        sig = learner_sig()
        if sent.get("sig") is None:
            save(SENT, {"sig": sig, "at": None, "note": "baseline"})  # first run: baseline, no send
        elif sig != sent.get("sig"):
            mark("learner run detected in monthly_learner/index.json")
    p = load(PENDING)
    if not p:
        print(json.dumps({"send": False}))
        return
    print(json.dumps({"send": True, "file": p["file"], "month": p.get("month"),
                      "subject": f"Stocky viewer after learner run ({p.get('month') or ''}, {p['created'][:10]})",
                      "reason": p.get("reason"), "build_exit": p.get("build_exit")}))


def sent():
    p = load(PENDING, {}) or {}
    save(SENT, {"sig": p.get("sig") or learner_sig(), "at": dt.datetime.now().isoformat(timespec="seconds"),
                "file": p.get("file")})
    if os.path.exists(PENDING):
        os.replace(PENDING, OUT + "/last_sent_pending.json")
    print("marked sent")


if __name__ == "__main__":
    a = sys.argv[1] if len(sys.argv) > 1 else "--check"
    {"--mark": lambda: mark("monthly learner run (cron_entry monthly)"), "--check": check, "--sent": sent}[a]()
