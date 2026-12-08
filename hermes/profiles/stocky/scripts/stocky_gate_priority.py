"""Pre-run gate for the Stocky supervisor and validator: first in the Gemma queue, waits up to 15 min."""
import runpy, sys
sys.argv = ["stocky_model_gate.py", "priority"]
runpy.run_path(r"D:\Hermes\profiles\stocky\scripts\stocky_model_gate.py", run_name="__main__")
