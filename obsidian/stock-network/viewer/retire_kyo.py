import json, os, shutil

BASE = r"C:/Users/David/Desktop/stock-bot/stock-network"
ADD = BASE + "/raw_data/universe_additions.json"
shutil.copy2(ADD, r"D:/Hermes/profiles/stocky/cache/scratch/universe_additions_20261207_pre_kyo_retire.json")

adds = json.load(open(ADD, encoding="utf-8"))
before = {str(t).upper() for t in adds.get("tickers", [])}
adds["tickers"] = [t for t in adds["tickers"] if str(t).upper() != "KYO"]
after = {str(t).upper() for t in adds["tickers"]}
print("KYO in additions before:", "KYO" in before, "| after:", "KYO" in after)

adds.setdefault("waves", []).append({
    "date": "2026-12-07",
    "tickers": [],
    "removed": ["KYO"],
    "removed_reason": {"KYO": "NYSE ADR line delisted 2018 (successor OTC KYOCY; sponsored program terminated 2026-06-05, unsponsored CUSIP 501556302). Price refresh 2026-12-07: no data found. Sources: Citi DR notices Mar-Jun 2026."},
    "source": "Stocky retirement (hard kill: dead line; phase-1 validity-auditor error)",
})
tmp = ADD + ".tmp"
with open(tmp, "w", encoding="utf-8") as f:
    json.dump(adds, f, indent=2, ensure_ascii=False)
    f.write("\n")
os.replace(tmp, ADD)

arch = BASE + "/raw_data/_removed_tickers"
os.makedirs(arch, exist_ok=True)
for rel in ("ohlcv/KYO.csv", "fundamentals/KYO.json", "classical/KYO.json"):
    p = os.path.join(BASE, "raw_data", rel)
    if os.path.exists(p):
        shutil.move(p, os.path.join(arch, os.path.basename(p)))
        print("archived:", rel)
    else:
        print("absent:", rel)
print("retirement wave appended; additions tickers now:", len(adds["tickers"]))
