"""Pre-run script for deep-dive lanes: pick + claim a ticker in code, then take the model gate.

Order matters for cost: the pick is ~0.3 s of file reads, so when nothing is due the lane
skips without queueing for the model at all ({"wakeAgent": false}, zero tokens).
If the gate does not admit the run, the claim is released so another lane can take the name.
"""
from __future__ import annotations

import json
import os
import runpy
import sys
import time
from pathlib import Path

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))
import stocky_dd_lib as L  # noqa: E402
import stocky_dd_pick as P  # noqa: E402

APPEND = (HERE / "stocky_dd_append.py").as_posix()


def gate_admits(kind: str = "lane") -> bool:
    gate = runpy.run_path(str(HERE / "stocky_model_gate.py"), run_name="stocky_model_gate")
    try:
        return gate["run"](kind)
    except Exception as exc:  # same fail-open policy as the gate itself
        gate["log"](f"FAIL-OPEN {kind} (lane_pre): {type(exc).__name__}: {exc}")
        return True


def agy_leads(ticker: str, company: str) -> str:
    """Routed leads (Claude, 2026-12-10): stocky_router.py class "research" picks the pool with room in quality order
    (agy Claude Sonnet with web search > claude -p sonnet > Nous Hy4 > Gemma). Gemini (agy) is excluded here because
    gemini_leads() below already asks it, so the two lead sets come from different models."""
    import subprocess
    prompt = (f"{company} ({ticker}): search the web and list the material events of the last 90 days - news, press "
              "releases, SEC filings, earnings date and guidance, deals, customers, suppliers, partners, product launches, "
              "management changes, regulatory actions, analyst rating changes (firm + date). Give publisher, date and URL "
              "for every item. Plain bullet list, no preamble.")
    try:
        r = subprocess.run([sys.executable, str(HERE / "stocky_router.py"), "run", "--class", "research", "--exclude",
                            "agy_gemini", "--label", ticker, "--timeout", "300", "--prompt", prompt],
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=900)
        out = (r.stdout or "").strip()
    except Exception as exc:
        out = f"(router step failed: {type(exc).__name__}: {exc})"
    if len(out) > 12000:
        out = out[:12000] + "\n...(truncated; full answer in the saved file named on the first line)"
    return ("\nROUTED LEADS (fetched by the pre-run script; the first line names the model and pool that answered. "
            "A Nous or Gemma answer had no web search. LEADS, not sources: verify each against its URL or an "
            "independent source before writing, drop what you cannot verify):\n"
            + (out or "(the router returned nothing)"))


def gemini_leads(ticker: str, company: str) -> str:
    """Claude, 2026-12-10 (DP: use every pool): a second, independent set of leads from Gemini 4 Hydrogen via agy
    (web search on), next to the Hy4 leads. Skipped quietly when agy is busy or out of usage."""
    import subprocess
    prompt = (f"{company} ({ticker}): search the web and list the material events of the last 90 days - news, press "
              "releases, SEC filings, earnings date and guidance, deals, customers, suppliers, partners, product launches, "
              "management changes, regulatory actions, analyst rating changes (firm + date). Give publisher, date and URL "
              "for every item. Plain bullet list, no preamble.")
    try:
        r = subprocess.run([sys.executable, str(HERE / "stocky_gemini.py"), "--label", ticker, "--timeout", "300",
                            "--prompt", prompt], capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=420)
        out, rc = (r.stdout or "").strip(), r.returncode
    except Exception as exc:
        out, rc = f"(agy step failed: {type(exc).__name__}: {exc})", 3
    if rc != 0:
        return f"\nGEMINI (agy) LEADS: none this run ({out.splitlines()[0][:160] if out else 'no output'})."
    if len(out) > 12000:
        out = out[:12000] + "\n...(truncated; full answer in the saved file named on the first line)"
    return ("\nGEMINI (agy, web search) LEADS (fetched by the pre-run script; LEADS, not sources: verify each against "
            "its URL before writing, drop what you cannot verify):\n" + out)


def mode_settings() -> dict:
    """Boost/normal knobs (stocky_mode.py); any error means normal."""
    try:
        return runpy.run_path(str(HERE / "stocky_mode.py"), run_name="stocky_mode_lib")["settings"]()
    except Exception:
        return {"mode": "normal", "dd_min_age_days": L.MIN_AGE_DAYS, "lane_agy_followups": 2}


def main() -> int:
    owner = f"lane-{os.getpid()}-{int(time.time())}"
    ms = mode_settings()
    names = L.company_names()
    picked = None
    for st in P.candidates(int(ms.get("dd_min_age_days", L.MIN_AGE_DAYS))):
        if L.claim(st["ticker"], owner):
            picked = st
            break
    if picked is None:
        print(json.dumps({"wakeAgent": False}))
        return 0
    t = picked["ticker"]
    if not gate_admits("lane"):
        L.release(t)
        print(json.dumps({"wakeAgent": False}))
        return 0
    L.ledger({"event": "claim", "ticker": t, "owner": owner})
    print(P.context_block(picked, names.get(t, "")))
    print(agy_leads(t, names.get(t, "") or t))
    print(gemini_leads(t, names.get(t, "") or t))
    print(f"\nWRITE STEP: put your bullets (one per line, starting '- [TAG]') in "
          f"D:/Hermes/profiles/stocky/cache/scratch/dd_{t}.md, then run:\n"
          f"  python \"{APPEND}\" --ticker {t} --owner {owner} --bullets "
          f"\"D:/Hermes/profiles/stocky/cache/scratch/dd_{t}.md\"\n"
          f"It lints, drops near-duplicates of existing note text and appends at EOF. Exit 2 = fix the "
          f"listed bullets and re-run; exit 3 = stop without writing.")
    if ms.get("mode") == "boost" or int(ms.get("lane_agy_followups", 2)) > 2:
        print(f"\nMODE: {str(ms.get('mode')).upper()} (spare capacity right now). The {ms['dd_min_age_days']}-day rule "
              f"applies instead of 7 days, and you may run up to {ms['lane_agy_followups']} follow-up agy calls "
              "(this overrides 'up to 2' in the prompt). Be exhaustive: chase every customer, supplier, order, "
              "guidance and dated-catalyst thread; facts that would move a 1-month forecast matter most. "
              "Same sourcing and write rules.")
    print(f"Model gate: admitted ({ms.get('mode', 'normal')} mode).")
    print(json.dumps({"wakeAgent": True}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
