"""Apply the staged Stocky wave 3 (Claude Code orchestrated, Haiku-audited 2026-12-09).
DO NOT RUN until DP approves: PORTFOLIO_PLAN §6 freezes universe growth (~306) and requires a 14-day cooldown.
Follows references/fleet-operations.md: backup -> dedupe -> append + wave record (atomic) -> verify -> rebuild -> verify."""
import json, os, shutil, subprocess, sys
from datetime import datetime

BASE = r"C:/Users/David/Desktop/stock-bot/stock-network"
ADD = BASE + "/raw_data/universe_additions.json"
AUDIT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "wave3_audit.json")
PY = r"C:/Users/David/AppData/Local/Programs/Python/Python312/python.exe"

audit = json.load(open(AUDIT, encoding="utf-8"))
wave = [a["ticker"] for a in audit["admitted"]]
assert len(wave) == len(set(wave)), "duplicate tokens in wave"
shutil.copy2(ADD, rf"D:/Hermes/profiles/stocky/cache/scratch/universe_additions_{datetime.now():%Y%m%d_%H%M}_pre_wave3.json")

adds = json.load(open(ADD, encoding="utf-8"))
uni = json.load(open(BASE + "/raw_data/universe.json", encoding="utf-8"))
excl = json.load(open(BASE + "/raw_data/universe_exclusions.json", encoding="utf-8")).get("excluded", {})
present = {t.upper() for t in adds["tickers"]} | {t.upper() for t in uni["tickers"]} | {t.upper() for t in excl}
new = [t for t in wave if t.upper() not in present]
print("already present (skipped):", [t for t in wave if t not in new])

before = len(adds["tickers"])
adds["tickers"] += new
adds["waves"].append({"date": datetime.now().strftime("%Y-%m-%d"),
    "source": "Stocky wave 3 (Claude Code orchestrated; 12 Haiku U1-U5 auditors + 5 Haiku skeptics, audited 2026-12-09; "
              "DP-authorized; record viewer/wave3_audit.json)", "tickers": new})
tmp = ADD + ".tmp"
with open(tmp, "w", encoding="utf-8") as f:
    json.dump(adds, f, indent=2, ensure_ascii=False); f.write("\n")
os.replace(tmp, ADD)

chk = json.load(open(ADD, encoding="utf-8"))
assert len(chk["tickers"]) - before == len(new) and all(t in chk["tickers"] for t in new)
print("appended", len(new), new)

subprocess.run([PY, "collectors/universe.py"], cwd=BASE, check=True, env={**os.environ, "PYTHONIOENCODING": "utf-8"})
u = json.load(open(BASE + "/raw_data/universe.json", encoding="utf-8"))
T = u["tickers"]
assert len(T) == len(set(T)), "duplicates in universe.json"
assert set(T) == set(u["core"]) | set(u["supply_chain"]) and not set(u["core"]) & set(u["supply_chain"])
assert all(t in T for t in new)
print("universe.json now", len(T), "tickers. Next: data collection for the new names (same-day apply sequence, §6(d)).")
