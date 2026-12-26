"""Stocky daily morning email builder (Claude, 2026-12-09).

Reads Stocky's live files (read-only) and writes an email-safe HTML report:
  reports/daily_email/<YYYY-MM-DD>.html  and  reports/daily_email/latest.html
  reports/daily_email/latest.json  (subject + plain-text summary)
Paper simulation only. Never writes to Stocky's plan, DB or engine files.
"""
import datetime as dt
import html
import json
import os

BASE = r"C:/Users/David/Desktop/stock-bot/stock-network"
MR = BASE + "/monthly_recommendations"
OUTDIR = BASE + "/reports/daily_email"
VIEWER = "file:///C:/Users/David/Documents/Obsidian%20Vault/stock-network/viewer/index.html"


def load(path, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default if default is not None else {}


def as_dict(x):
    if isinstance(x, dict):
        return x
    if isinstance(x, str):
        try:
            import ast
            v = ast.literal_eval(x)
            return v if isinstance(v, dict) else {}
        except Exception:
            return {}
    return {}


def num(x, d=2, sign=False, suffix=""):
    if x is None or x == "":
        return "&mdash;"
    try:
        x = float(x)
    except Exception:
        return html.escape(str(x))
    s = f"{x:+,.{d}f}" if sign else f"{x:,.{d}f}"
    return s + suffix


def col(x):
    try:
        x = float(x)
    except Exception:
        return "#475569"
    return "#059669" if x > 0 else "#dc2626" if x < 0 else "#475569"


def esc(s):
    return html.escape(str(s or ""))


plan = load(MR + "/current.json")
month = plan.get("month") or dt.date.today().strftime("%Y-%m")
trk = load(f"{MR}/{month}.tracking.json")
books = load(f"{MR}/{month}.books.json")
ledger = load(MR + "/ledger.json")

today = dt.date.today()
trk_pos = {p.get("ticker"): p for p in (trk.get("positions") or []) if isinstance(p, dict)}
bm = trk.get("benchmarks_pct") or {}
# Stocky may re-plan mid-month (e.g. funding day). If tracking.json still describes the old plan,
# do not mix its P&L into the new picks.
_plan_tk = {q.get("ticker") for q in (plan.get("positions") or []) if isinstance(q, dict)}
_plan_entry = next((q.get("entry_date") for q in (plan.get("positions") or []) if isinstance(q, dict) and q.get("entry_date")), None)
stale_plan = bool(trk) and (set(trk_pos) != _plan_tk or (_plan_entry and trk.get("entry_date") != _plan_entry))
if stale_plan:
    trk_pos = {}

# ---- positions -------------------------------------------------------------
rows, alerts, earnings = [], [], []
for q in plan.get("positions") or []:
    if not isinstance(q, dict):
        continue
    tk = q.get("ticker")
    t = as_dict(q.get("trade"))
    f = as_dict(q.get("forecast_1m"))
    sc = as_dict(q.get("scores"))
    live = trk_pos.get(tk, {})
    last, stop = live.get("last"), t.get("stop_loss")
    dist = None
    if last and stop:
        try:
            dist = (float(last) / float(stop) - 1) * 100
        except Exception:
            dist = None
    if dist is not None and dist < 10:
        alerts.append(f"{tk} is {dist:.1f}% above its stop ({num(stop)})")
    if live.get("stopped") or (dist is not None and dist <= 0):
        alerts.append(f"{tk} has hit its stop-loss")
    ed = sc.get("earnings_date")
    if ed:
        try:
            dd = (dt.date.fromisoformat(str(ed)[:10]) - today).days
            if 0 <= dd <= 14:
                earnings.append((dd, tk, str(ed)[:10]))
        except Exception:
            pass
    rows.append({"tk": tk, "w": q.get("actual_weight", q.get("weight")), "sh": q.get("shares"),
                 "entry": q.get("entry_price"), "limit": t.get("entry_limit"), "stop": stop,
                 "stop_pct": t.get("stop_loss_pct"), "last": last, "pnl": live.get("pnl_pct"),
                 "exp": f.get("exp_return_pct"), "p10": f.get("p10_pct"), "p90": f.get("p90_pct"),
                 "dist": dist, "catalyst": q.get("catalyst") or ""})
rows.sort(key=lambda r: (r["pnl"] is None, -(r["pnl"] or 0)))

ls = plan.get("long_short") or {}
shorts = [s for s in (ls.get("shorts") or []) if isinstance(s, dict)]

# ---- books race ------------------------------------------------------------
book_label = {"momentum_top12": "Momentum top 12", "main_with_stops": "Main book + stops",
              "sleeves_30_70": "30/70 sleeves (shadow)", "long_short_130_30": "Long/short 130/30",
              "engine_no_ai": "Engine without AI", "ew_universe": "Equal-weight universe"}
race = []
for k, b in (books.get("books") or {}).items():
    if isinstance(b, dict):
        race.append((book_label.get(k, k), b.get("return_pct"), b.get("max_drawdown_pct"), b.get("n_stopped")))
race.append(("Main book (v4 max-return)", books.get("main_book_pct", trk.get("pnl_pct")), trk.get("max_drawdown_pct"), None))
race.append(("SPY", books.get("spy_pct", bm.get("SPY")), None, None))
race.sort(key=lambda r: -(r[1] if r[1] is not None else -999))

# ---- calendar --------------------------------------------------------------
notes = []
asof = trk.get("as_of") or books.get("as_of")
if stale_plan:
    notes.insert(0, f"Stocky re-planned on {str(plan.get('created_at') or '')[:10]}: new picks entered at the {plan.get('asof')} close "
                 f"(entry {_plan_entry}). Live P&L for the new plan hasn't been tracked yet, so the P&L columns are blank "
                 f"and the books race below still shows the old plan.")
if asof:
    try:
        d0 = dt.date.fromisoformat(str(asof)[:10])
        # NYSE full-day closures (Claude 2026-12-26): do not count market holidays as missed days
        _nyse_closed = {"2026-01-01","2026-01-19","2026-02-16","2026-04-03","2026-05-25","2026-06-19","2026-07-03",
                        "2026-09-07","2026-11-26","2026-12-25","2027-01-01","2027-01-18","2027-02-15","2027-03-26",
                        "2027-05-31","2027-06-18","2027-07-05","2027-09-06","2027-11-25","2027-12-24"}
        missed = sum(1 for i in range(1, (today - d0).days)
                     if (d0 + dt.timedelta(days=i)).weekday() < 5 and (d0 + dt.timedelta(days=i)).isoformat() not in _nyse_closed)
        if missed >= 1:
            notes.append(f"Price marks are from the {asof} close and {missed} newer trading day{'s' if missed != 1 else ''} "
                         f"{'have' if missed != 1 else 'has'} no marks. Stocky's tracking job may be stalled or the PC was off.")
    except Exception:
        pass
created = str(plan.get("created_at") or "")[:10]
if created and created < "2026-12-10" <= today.isoformat():
    notes.append("Funding-day re-plan was due 2026-12-10 but current.json is still from " + created + ".")
for dd, tk, ed in sorted(earnings):
    notes.append(f"{tk} reports earnings {'today' if dd == 0 else 'in %d day%s' % (dd, '' if dd == 1 else 's')} ({ed}).")
try:
    nxt = (dt.date(today.year + (today.month == 12), today.month % 12 + 1, 1))
    notes.append(f"{(nxt - today).days} days until the next monthly rebalance ({nxt.isoformat()}).")
except Exception:
    pass

# ---- HTML ------------------------------------------------------------------
pnl_pct = None if stale_plan else trk.get("pnl_pct")
alpha = None if stale_plan else trk.get("alpha_spy_pp")
if stale_plan:
    trk = dict(trk, value=None, entry_date=_plan_entry)
fc = (plan.get("forecast_1m_portfolio") or {}).get("exp_return_pct")
S = "font-family:Segoe UI,Helvetica,Arial,sans-serif;"
TD = "padding:6px 8px;border-bottom:1px solid #e2e8f0;font-size:13px;"
TH = "padding:6px 8px;border-bottom:2px solid #cbd5e1;font-size:11px;text-transform:uppercase;letter-spacing:.05em;color:#64748b;text-align:left;"


def kpi(label, value, color="#0f172a"):
    return (f'<td style="padding:12px 14px;background:#f8fafc;border:1px solid #e2e8f0;border-radius:10px;">'
            f'<div style="{S}font-size:22px;font-weight:700;color:{color};">{value}</div>'
            f'<div style="{S}font-size:11px;color:#64748b;text-transform:uppercase;letter-spacing:.08em;">{label}</div></td>')


h = [f'<div style="{S}max-width:760px;margin:0 auto;color:#0f172a;">']
h.append(f'<div style="background:linear-gradient(120deg,#0e7490,#6d28d9,#be185d);background-color:#4c1d95;color:#fff;padding:18px 22px;border-radius:12px;">'
         f'<div style="font-size:12px;letter-spacing:.2em;text-transform:uppercase;opacity:.85;">Stocky daily brief</div>'
         f'<div style="font-size:24px;font-weight:800;">{today.strftime("%A, %B %d %Y")}</div>'
         f'<div style="font-size:13px;opacity:.9;">Plan {esc(month)} &middot; entered {esc(trk.get("entry_date") or "")} &middot; marks as of {esc(asof)} close &middot; paper simulation</div></div>')
h.append('<table role="presentation" cellspacing="8" style="width:100%;margin:10px 0;"><tr>')
h.append(kpi("Main book", num(pnl_pct, 2, True, "%"), col(pnl_pct)))
h.append(kpi("Book value (plan started $" + num(trk.get("capital") or plan.get("capital"), 0) + ")", ("$" + num(trk.get("value"), 0)) if trk.get("value") is not None else "&mdash;"))
_sc = trk.get("start_capital") or plan.get("start_capital") or 30000
h.append(kpi("Since start ($" + num(_sc, 0) + ")", num(trk.get("total_return_pct"), 2, True, "%"), col(trk.get("total_return_pct"))))
h.append(kpi("SPY", num(bm.get("SPY"), 2, True, "%"), col(bm.get("SPY"))))
h.append(kpi("vs SPY", num(alpha, 2, True, " pp"), col(alpha)))
h.append(kpi("1-month forecast", num(fc, 2, True, "%"), col(fc)))
h.append("</tr></table>")

if alerts or notes:
    h.append(f'<div style="background:#fffbeb;border:1px solid #fcd34d;border-radius:10px;padding:10px 14px;margin:6px 8px 14px;font-size:13px;">'
             f'<b>Worth knowing today</b><ul style="margin:6px 0 0;padding-left:18px;">'
             + "".join(f'<li style="color:#b91c1c;">{esc(a)}</li>' for a in alerts)
             + "".join(f"<li>{esc(n)}</li>" for n in notes) + "</ul></div>")

h.append('<h3 style="margin:16px 8px 6px;font-size:15px;">Long picks: entry, stop-loss and live P&amp;L</h3>')
h.append(f'<table cellspacing="0" style="width:100%;border-collapse:collapse;{S}"><tr>'
         + "".join(f'<th style="{TH}">{c}</th>' for c in ["Ticker", "Wt", "Entry", "Limit", "Stop", "Last", "P&amp;L", "Stop room", "1M fcst (p10 / p90)"]) + "</tr>")
for r in rows:
    w = num((r["w"] or 0) * 100, 1, False, "%") if r["w"] is not None else "&mdash;"
    room_c = "#dc2626" if (r["dist"] is not None and r["dist"] < 10) else "#475569"
    h.append(f'<tr><td style="{TD}font-weight:700;">{esc(r["tk"])}</td><td style="{TD}">{w}</td>'
             f'<td style="{TD}">{num(r["entry"])}</td><td style="{TD}">{num(r["limit"])}</td>'
             f'<td style="{TD}">{num(r["stop"])} <span style="color:#94a3b8;">({num(r["stop_pct"], 0, False, "%")})</span></td>'
             f'<td style="{TD}">{num(r["last"])}</td>'
             f'<td style="{TD}font-weight:700;color:{col(r["pnl"])};">{num(r["pnl"], 2, True, "%")}</td>'
             f'<td style="{TD}color:{room_c};">{num(r["dist"], 1, False, "%")}</td>'
             f'<td style="{TD}">{num(r["exp"], 1, True, "%")} <span style="color:#94a3b8;">({num(r["p10"], 0, True)} / {num(r["p90"], 0, True)})</span></td></tr>')
h.append("</table>")

if shorts:
    h.append(f'<h3 style="margin:18px 8px 6px;font-size:15px;">Short leg ({esc(ls.get("name") or "long/short")}, expected {num(ls.get("expected_month_return_pct"), 2, True, "%")} for the month)</h3>')
    h.append(f'<table cellspacing="0" style="width:100%;border-collapse:collapse;{S}"><tr>'
             + "".join(f'<th style="{TH}">{c}</th>' for c in ["Ticker", "Wt", "Entry limit", "Stop (buy-to-cover)", "Why"]) + "</tr>")
    for s in shorts:
        t = as_dict(s.get("trade"))
        h.append(f'<tr><td style="{TD}font-weight:700;">{esc(s.get("ticker"))}</td>'
                 f'<td style="{TD}">{num((s.get("weight") or 0) * 100, 1, False, "%")}</td>'
                 f'<td style="{TD}">{num(t.get("entry_limit"))}</td><td style="{TD}">{num(t.get("stop_loss"))}</td>'
                 f'<td style="{TD}color:#475569;">{esc((s.get("why") or "")[:140])}</td></tr>')
    h.append("</table>")

h.append('<h3 style="margin:18px 8px 6px;font-size:15px;">Paper books race (month to date)</h3>')
h.append(f'<table cellspacing="0" style="width:100%;border-collapse:collapse;{S}"><tr>'
         + "".join(f'<th style="{TH}">{c}</th>' for c in ["Book", "Return", "Max drawdown", "Stopped"]) + "</tr>")
for name, ret, mdd, nst in race:
    bold = "font-weight:700;" if name in ("SPY",) or name.startswith("Main book (") else ""
    h.append(f'<tr><td style="{TD}{bold}">{esc(name)}</td><td style="{TD}color:{col(ret)};{bold}">{num(ret, 2, True, "%")}</td>'
             f'<td style="{TD}">{num(mdd, 2, True, "%")}</td><td style="{TD}">{"" if nst is None else nst}</td></tr>')
h.append("</table>")

om = ledger.get("open_month") or {}
if ledger:
    h.append(f'<p style="margin:14px 8px;font-size:13px;color:#475569;">Ledger since start: {num(ledger.get("cumulative_return_pct"), 2, True, "%")} closed months, '
             f'book value ${num(ledger.get("book_value"), 0)} = {num(ledger.get("total_return_pct"), 2, True, "%")} since the ${num(ledger.get("start_capital"), 0)} start; '
             f'open plan {num(om.get("return_pct"), 2, True, "%")} vs TECH100 {num(om.get("tech100_return_pct"), 2, True, "%")}.</p>')

h.append(f'<p style="margin:18px 8px 4px;font-size:12px;color:#94a3b8;">Full interactive viewer on DavidPC: Documents\\Obsidian Vault\\stock-network\\viewer\\index.html. '
         f'Generated {dt.datetime.now().strftime("%Y-%m-%d %H:%M")} Jerusalem from Stocky\'s live files. Paper simulation only; no trades are placed and nothing here is investment advice.</p></div>')

body = "".join(h)
subject = (f"Stocky {today.strftime('%a %b %d')}: " + (f"new plan, {len(rows)} picks (tracking pending)" if stale_plan else f"book {num(pnl_pct, 2, True, '%')} vs SPY {num(bm.get('SPY'), 2, True, '%')}")
           + (f" | {len(alerts)} alert{'s' if len(alerts) != 1 else ''}" if alerts else ""))
text = [subject, ""] + [f"- {a}" for a in alerts] + [f"- {n}" for n in notes] + [""] + [
    f"{r['tk']}: entry {num(r['entry'])}, stop {num(r['stop'])}, last {num(r['last'])}, P&L {num(r['pnl'], 2, True, '%')}" for r in rows]

os.makedirs(OUTDIR, exist_ok=True)
for name in (today.isoformat() + ".html", "latest.html"):
    with open(os.path.join(OUTDIR, name), "w", encoding="utf-8") as f:
        f.write(body)
with open(os.path.join(OUTDIR, "latest.json"), "w", encoding="utf-8") as f:
    json.dump({"date": today.isoformat(), "subject": subject, "text": "\n".join(text),
               "html_file": os.path.join(OUTDIR, "latest.html")}, f, indent=1)
print("subject:", subject)
print("bytes:", len(body), "| alerts:", len(alerts), "| notes:", len(notes))
