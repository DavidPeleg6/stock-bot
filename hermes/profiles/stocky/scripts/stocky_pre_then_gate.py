"""Run a deterministic pre-run script, then take the model gate only if it wants the agent.

Used by stocky_validate_gate.py and stocky_supervisor_gate.py. The pre script's stdout (minus its
final wakeAgent line) is passed through as the agent's context.
"""
from __future__ import annotations

import io
import json
import runpy
import sys
from contextlib import redirect_stdout
from pathlib import Path

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))
import stocky_dd_lib  # noqa: E402,F401  (utf-8 stdout)


def main(pre_script: str, gate_kind: str = "priority") -> int:
    buf = io.StringIO()
    with redirect_stdout(buf):
        mod = runpy.run_path(str(HERE / pre_script), run_name="stocky_pre")
        mod["main"]([])
    lines = [ln for ln in buf.getvalue().splitlines()]
    wake = True
    if lines and lines[-1].strip().startswith("{"):
        try:
            wake = json.loads(lines[-1]).get("wakeAgent", True) is not False
            lines = lines[:-1]
        except ValueError:
            pass
    print("\n".join(lines))
    if not wake:
        print(json.dumps({"wakeAgent": False}))
        return 0
    gate = runpy.run_path(str(HERE / "stocky_model_gate.py"), run_name="stocky_model_gate")
    try:
        ok = gate["run"](gate_kind)
    except Exception as exc:
        gate["log"](f"FAIL-OPEN {gate_kind} (pre_then_gate): {type(exc).__name__}: {exc}")
        ok = True
    print(json.dumps({"wakeAgent": bool(ok)}))
    return 0
