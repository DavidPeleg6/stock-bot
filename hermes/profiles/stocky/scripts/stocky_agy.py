"""Stocky's research-lead call. Same command line as always; the model is now chosen by the router.

    python D:/Hermes/profiles/stocky/scripts/stocky_agy.py --label NVDA --prompt "..."
    python D:/Hermes/profiles/stocky/scripts/stocky_agy.py --label NVDA --prompt-file C:/path/prompt.txt

History: agy Gemini Hydrogen (2026-12-08) -> Tencent Hy4 on Nous only (Stocky, at DP's request, 2026-12-10 19:06)
-> router (Claude, 2026-12-10 night, DP: "token max on all of them by diverting the work dynamically").

stocky_router.py class "research" picks the pool with the most room, in this quality order:
  agy Claude Sonnet 5.5 (web search, agy's separate Claude bucket) > agy Gemini Hydrogen (web search)
  > claude -p sonnet (web search) > Nous Hy4 / solar (80% / 70% off, no web) > local Gemma (no web).
A pool at its usage limit is skipped and the call fails over to the next one by itself.
The answer is a LEAD: check every fact against the URL it gives (or another source) before writing it into a note.
The header line names the model that answered; a Nous or Gemma answer had no web search.
Exit codes: 0 ok, 2 bad args, 3 failed, 4 every pool out / daily cap (continue with web_search).
"""
import argparse
import datetime as dt
import runpy
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
DAY_DIR = Path(r"D:/Hermes/profiles/stocky/cache/router_calls")


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    ap = argparse.ArgumentParser()
    ap.add_argument("--label", default="research")
    ap.add_argument("--prompt")
    ap.add_argument("--prompt-file")
    ap.add_argument("--timeout", type=int, default=300)
    ap.add_argument("--class", dest="cls", default="research")
    ap.add_argument("--exclude", default="")
    a = ap.parse_args()
    try:
        ms = runpy.run_path(str(HERE / "stocky_mode.py"), run_name="stocky_mode_lib")["settings"]()
    except Exception:
        ms = {}
    cap = int(ms.get("agy_daily_cap", 400))
    day = DAY_DIR / dt.date.today().isoformat()
    n = len(list(day.glob("*.md"))) if day.exists() else 0
    if n >= cap:
        print(f"Research-lead daily cap {cap} reached ({ms.get('mode', 'normal')} mode). Continue with web_search.")
        return 4
    R = runpy.run_path(str(HERE / "stocky_router.py"), run_name="stocky_router_lib")
    args = ["run", "--class", a.cls, "--label", a.label, "--timeout", str(a.timeout)]
    if a.exclude:
        args += ["--exclude", a.exclude]
    args += ["--prompt-file", a.prompt_file] if a.prompt_file else ["--prompt", a.prompt or ""]
    return R["main"](args)


if __name__ == "__main__":
    sys.exit(main())
