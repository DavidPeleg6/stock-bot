"""Validator pre-run: deterministic scan, then the priority model gate."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent))
from stocky_pre_then_gate import main

sys.exit(main("stocky_dd_validate_pre.py"))
