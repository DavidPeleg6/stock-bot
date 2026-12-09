import json
import sqlite3
import os
from datetime import datetime

# Paths
BASE = r"C:/Users/David/Desktop/stock-bot/stock-network"
VAULT = r"C:/Users/David/Documents/Obsidian Vault/stock-network"
OUT = os.path.join(VAULT, "viewer")
CURRENT_JSON = os.path.join(BASE, "monthly_recommendations/current.json")
DB_PATH = os.path.join(OUT, "stocky.db")

def import_current():
    if not os.path.exists(CURRENT_JSON):
        print(f"Error: {CURRENT_JSON} not found.")
        return

    with open(CURRENT_JSON, 'r', encoding='utf-8') as f:
        data = json.load(f)

    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()

    # Ensure tables exist (basic schema based on current.json structure)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS plans (
            ticker TEXT PRIMARY KEY,
            weight REAL,
            conviction REAL,
            reason TEXT,
            forecast_1m TEXT,
            trade TEXT,
            as_of TEXT
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS plan_positions (
            ticker TEXT PRIMARY KEY,
            current_weight REAL,
            target_weight REAL,
            status TEXT,
            FOREIGN KEY(ticker) REFERENCES plans(ticker)
        )
    """)

    # Clear existing to ensure fresh sync
    cur.execute("DELETE FROM plans")
    cur.execute("DELETE FROM plan_positions")

    positions = data.get("positions", [])
    as_of = data.get("as_of", datetime.now().isoformat())

    for pos in positions:
        ticker = pos.get("ticker")
        if not ticker:
            continue
            
        cur.execute("""
            INSERT INTO plans (ticker, weight, conviction, reason, forecast_1m, trade, as_of)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (
            ticker,
            pos.get("weight"),
            pos.get("conviction"),
            pos.get("reason"),
            pos.get("forecast_1m"),
            pos.get("trade"),
            as_of
        ))

        cur.execute("""
            INSERT INTO plan_positions (ticker, current_weight, target_weight, status)
            VALUES (?, ?, ?, ?)
        """, (
            ticker,
            pos.get("current_weight"),
            pos.get("target_weight"),
            pos.get("status")
        ))

    conn.commit()
    conn.close()
    print(f"Successfully imported {len(positions)} positions from {CURRENT_JSON} into {DB_PATH}")

if __name__ == "__main__":
    import_current()
