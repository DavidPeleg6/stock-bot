"""Hermes cron wrapper -> stock-network ops/cron_entry.py replan (managed by Claude Code).
One-off funding-day re-plan: fresh prices + new agy-reviewed plan on the day the money is available."""
import runpy, sys
sys.argv = ["cron_entry.py", "replan"]
runpy.run_path(r"C:\Users\David\Desktop\stock-bot\stock-network\ops\cron_entry.py", run_name="__main__")
