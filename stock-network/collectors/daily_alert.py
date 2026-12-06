"""Daily alert scan: |1d move|>5%, intraday session move>4%, volume>2.5x 20d avg, new 52w high/low. Lists graph neighbors with
edge type + hypothesis, marks held positions (latest monthly_recommendations/*.json `positions`). Prints markdown, writes
raw_data/alerts/YYYY-MM-DD.json. Always exits 0. Run: python collectors/daily_alert.py"""
import sys
sys.path.insert(0, __import__("os").path.dirname(__file__))
from common import *
import pandas as pd


def neighbors(graph, t):
    out = []
    for e in graph.get("edges", []):
        if e["from"] == t:
            other, rel = e["to"], ("customer" if e["directed"] else e["type"])
        elif e["to"] == t:
            other, rel = e["from"], ("supplier" if e["directed"] else e["type"])
        else:
            continue
        out.append({"ticker": other, "relation": rel, "type": e["type"], "strength": e.get("strength"),
                    "hypothesis": e.get("hypothesis"), "role": e.get("role")})
    return out


def held():
    files = sorted((ROOT / "monthly_recommendations").glob("*.json"))
    if not files:
        return set(), None
    try:
        d = load_json(files[-1])
        return {p["ticker"] for p in d.get("positions", []) if isinstance(p, dict) and "ticker" in p}, files[-1].name
    except Exception as e:
        log(f"  could not read {files[-1].name}: {e}")
        return set(), None


def main():
    uni = load_universe()
    graph = load_json(RAW / "graph.json", {"edges": []})
    intr = load_json(RAW / "intraday.json", {}).get("tickers", {})
    pos, posfile = held()
    alerts = []
    for t in uni["tickers"]:
        f = OHLCV / f"{t}.csv"
        if not f.exists():
            continue
        df = pd.read_csv(f, index_col=0, parse_dates=True, encoding="utf-8").dropna(subset=["Close"])
        if len(df) < 30:
            continue
        c, v = df["Close"], df["Volume"]
        last = float(c.iloc[-1])
        flags, d1 = [], (last / float(c.iloc[-2]) - 1) * 100
        if abs(d1) > 5:
            flags.append(f"1d move {d1:+.1f}%")
        i = intr.get(t)
        if i and abs(i["session_pct"]) > 4:
            flags.append(f"intraday session {i['session_pct']:+.1f}% ({i['session_date']})")
        avg20 = float(v.iloc[-21:-1].mean())
        if avg20 > 0 and float(v.iloc[-1]) > 2.5 * avg20:
            flags.append(f"volume {v.iloc[-1] / avg20:.1f}x 20d avg")
        prior = c.iloc[-253:-1]
        if last >= prior.max():
            flags.append("new 52w high")
        elif last <= prior.min():
            flags.append("new 52w low")
        if flags:
            move = i["session_pct"] if i and abs(i["session_pct"]) > abs(d1) else d1
            alerts.append({"ticker": t, "flags": flags, "move_pct": round(move, 2), "move_1d_pct": round(d1, 2),
                           "price": round(last, 2), "date": c.index[-1].strftime("%Y-%m-%d"),
                           "held": t in pos, "neighbors": neighbors(graph, t)})
    d = today()
    save_json(ALERTS / f"{d}.json", {"date": d, "positions_file": posfile, "held": sorted(pos), "n_alerts": len(alerts), "alerts": alerts})
    lines = [f"# Daily alerts {d}", f"{len(alerts)} of {len(uni['tickers'])} tickers flagged" + (f"; held: {', '.join(sorted(pos))}" if pos else "; no positions file"), ""]
    for a in alerts:
        lines.append(f"## {a['ticker']} {a['move_pct']:+.1f}%{' [HELD]' if a['held'] else ''} - {'; '.join(a['flags'])}")
        for n in sorted(a["neighbors"], key=lambda n: -{"critical": 4, "strong": 3, "moderate": 2, "weak": 1}.get(n["strength"], 0))[:6]:
            txt = n["hypothesis"] or n["role"] or ""
            lines.append(f"- {n['ticker']} ({n['relation']}, {n['strength']}) - {txt[:160]}")
        lines.append("")
    print("\n".join(lines))


if __name__ == "__main__":
    try:
        main()
    except Exception:
        import traceback
        traceback.print_exc()
    sys.exit(0)
