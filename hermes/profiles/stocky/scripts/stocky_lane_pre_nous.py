"""Deep-dive lane pre-run for the nous pool: the Nous deal model, Hy4 80% off (lanes 41-100).

Claude, 2026-12-10: lanes are split by pool so Stocky spends several quotas at once; the model gate admits this lane only
while the governor's cap for the nous pool has room (cache/pools/governor.json lane_caps). Everything else is
stocky_lane_pre.py.
"""
import os
import runpy
import sys
from pathlib import Path

os.environ["STOCKY_POOL"] = "nous"
sys.exit(runpy.run_path(str(Path(__file__).parent / "stocky_lane_pre.py"), run_name="stocky_lane_pre_lib")["main"]())
