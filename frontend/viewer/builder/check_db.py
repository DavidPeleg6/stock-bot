import sqlite3
import os

db_path = "C:/Users/David/Documents/Obsidian Vault/stock-network/viewer/stocky.db"
conn = sqlite3.connect(db_path)
cur = conn.cursor()
cur.execute("SELECT name FROM sqlite_master WHERE type='table';")
tables = cur.fetchall()
print("Tables:")
for t in tables:
    print(f" - {t[0]}")

# Let's check the imp_plan_positions table schema
cur.execute("PRAGMA table_info(imp_plan_positions);")
schema = cur.fetchall()
print("\nimp_plan_positions schema:")
for col in schema:
    print(f" - {col[1]} ({col[2]})")

conn.close()
