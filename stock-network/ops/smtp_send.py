"""Send Stocky's emails straight from the PC over Gmail SMTP, with no Claude usage (Claude, 2026-12-09).

  python ops/smtp_send.py daily     build reports/daily_email (ops/daily_email.py) and send latest.html, once per day
  python ops/smtp_send.py learner   send the queued viewer from ops/learner_email.py (--check), then mark it --sent

Credentials (never in the repo): D:/Hermes/.env or environment variables
  STOCKY_SMTP_USER=<gmail address>   STOCKY_SMTP_APP_PASSWORD=<16-char Gmail app password>   STOCKY_EMAIL_TO=<recipient>
Without them this script logs "no SMTP credentials" and exits 0, so the Claude-run email trigger stays the sender.
Sent markers: reports/daily_email/smtp_sent.json — a sender that sees today's date there must not send again.
"""
import datetime as dt
import json
import os
import smtplib
import subprocess
import sys
from email.message import EmailMessage

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(BASE, "reports", "daily_email")
MARK = os.path.join(OUT, "smtp_sent.json")
ENV_FILES = [r"D:\Hermes\.env", os.path.join(BASE, ".env")]


def env():
    vals = {}
    for f in ENV_FILES:
        try:
            for line in open(f, encoding="utf-8"):
                line = line.strip()
                if line.startswith("STOCKY_") and "=" in line:
                    k, v = line.split("=", 1)
                    vals[k.strip()] = v.strip().strip('"').strip("'")
        except OSError:
            pass
    for k in ("STOCKY_SMTP_USER", "STOCKY_SMTP_APP_PASSWORD", "STOCKY_EMAIL_TO"):
        if os.environ.get(k):
            vals[k] = os.environ[k]
    return vals


def load(p, d=None):
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return d


def send(subject, text, html=None, attach=None):
    e = env()
    user, pw = e.get("STOCKY_SMTP_USER"), e.get("STOCKY_SMTP_APP_PASSWORD")
    to = e.get("STOCKY_EMAIL_TO") or user
    if not (user and pw):
        print("smtp_send: no SMTP credentials configured; skipped (Claude trigger remains the sender)")
        return False
    m = EmailMessage()
    m["Subject"], m["From"], m["To"] = subject, user, to
    m.set_content(text or subject)
    if html:
        m.add_alternative(html, subtype="html")
    if attach:
        with open(attach, "rb") as f:
            m.add_attachment(f.read(), maintype="text", subtype="html", filename=os.path.basename(attach))
    for attempt in range(3):
        try:
            with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=60) as s:
                s.login(user, pw)
                s.send_message(m)
            print("smtp_send: sent", subject)
            return True
        except Exception as ex:  # network blips: retry; auth errors repeat and end as a logged failure
            print(f"smtp_send: attempt {attempt + 1} failed: {type(ex).__name__}: {ex}")
    return False


def mark(kind, value):
    d = load(MARK, {}) or {}
    d[kind] = value
    os.makedirs(OUT, exist_ok=True)
    with open(MARK, "w", encoding="utf-8") as f:
        json.dump(d, f, indent=1)


def daily():
    today = dt.date.today().isoformat()
    if (load(MARK, {}) or {}).get("daily") == today:
        print("smtp_send: daily already sent today")
        return
    subprocess.run([sys.executable, os.path.join(BASE, "ops", "daily_email.py")], cwd=BASE, timeout=900)
    meta = load(os.path.join(OUT, "latest.json"), {}) or {}
    html_p = os.path.join(OUT, "latest.html")
    html = open(html_p, encoding="utf-8").read() if os.path.exists(html_p) else None
    if send(meta.get("subject") or f"Stocky {today}", meta.get("text"), html):
        mark("daily", today)


def learner():
    r = subprocess.run([sys.executable, os.path.join(BASE, "ops", "learner_email.py"), "--check"], cwd=BASE,
                       capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=1800)
    try:
        info = json.loads(r.stdout.strip().splitlines()[-1])
    except Exception:
        print("smtp_send: learner check unreadable:", r.stdout[-300:], r.stderr[-300:])
        return
    if not info.get("send"):
        print("smtp_send: no learner viewer queued")
        return
    text = ("Stocky's monthly learner run finished. The full viewer HTML is attached: download it and open it in a "
            "browser (Gmail's preview won't run the interactive parts). Paper simulation only.")
    if send(info["subject"], text, attach=info["file"]):
        subprocess.run([sys.executable, os.path.join(BASE, "ops", "learner_email.py"), "--sent"], cwd=BASE, timeout=120)
        mark("learner", dt.datetime.now().isoformat(timespec="seconds"))


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    {"daily": daily, "learner": learner}[sys.argv[1] if len(sys.argv) > 1 else "daily"]()
