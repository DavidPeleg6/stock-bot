"""Pre-run gate for Stocky deep-dive lanes and probes: wait up to 45s for the Gemma slot, else skip this tick."""
import runpy, sys
sys.argv = ["stocky_model_gate.py", "lane"]
runpy.run_path(r"D:\Hermes\profiles\stocky\scripts\stocky_model_gate.py", run_name="__main__")
