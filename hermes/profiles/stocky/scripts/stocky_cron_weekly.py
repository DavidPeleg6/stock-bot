"""Hermes cron wrapper -> stock-network ops/cron_entry.py weekly (managed by Claude Code)."""
import runpy, sys
sys.argv = ["cron_entry.py", "weekly"]
runpy.run_path(r"C:\Users\David\Desktop\stock-bot\stock-network\ops\cron_entry.py", run_name="__main__")
