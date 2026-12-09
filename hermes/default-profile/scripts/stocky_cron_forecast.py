"""Hermes cron wrapper -> stock-network ops/cron_entry.py forecast (Stocky v6; managed by Claude Code).
Runs weekdays 18:00; silent unless today is the last weekday of the month (generates next month's forecast ledger)."""
import runpy, sys
sys.argv = ["cron_entry.py", "forecast"]
runpy.run_path(r"C:\Users\David\Desktop\stock-bot\stock-network\ops\cron_entry.py", run_name="__main__")
