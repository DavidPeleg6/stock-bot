import json, os, shutil

BASE = r"C:/Users/David/Desktop/stock-bot/stock-network"
ADD = BASE + "/raw_data/universe_additions.json"
shutil.copy2(ADD, r"D:/Hermes/profiles/stocky/cache/scratch/universe_additions_20261207_pre_wave2.json")

wave2 = "LLY,ABBV,GILD,ISRG,CAT,RTX,EOG,LNG,KMI,ROST,KO,PLD,SPG,WELL,WMT,COST,TJX,IRM,SCHW,BLK,MS,JPM,KKR,SPGI,GS".split(",")
print("wave2 names:", len(wave2), "unique:", len(set(wave2)))

adds = json.load(open(ADD, encoding="utf-8"))
uni = json.load(open(BASE + "/raw_data/universe.json", encoding="utf-8"))
existing = {str(t).upper() for t in adds.get("tickers", [])}
uset = {str(t).upper() for t in uni.get("tickers", [])}
new = [t for t in wave2 if t.upper() not in existing and t.upper() not in uset]
dup = [t for t in wave2 if t.upper() in existing or t.upper() in uset]
print("already present (skipped):", dup)

adds["tickers"] = list(adds.get("tickers", [])) + new
adds.setdefault("waves", []).append({
    "date": "2026-12-07",
    "source": "Stocky wave 2 (David-authorized scope widening; U1-U5 filing-audited, 25/63 admitted; cooldown exception recorded - audit depth substituted)",
    "tickers": new,
})
tmp = ADD + ".tmp"
with open(tmp, "w", encoding="utf-8") as f:
    json.dump(adds, f, indent=2, ensure_ascii=False)
    f.write("\n")
os.replace(tmp, ADD)
print("appended:", len(new), "| additions now:", len(adds["tickers"]), "| waves:", len(adds["waves"]))
