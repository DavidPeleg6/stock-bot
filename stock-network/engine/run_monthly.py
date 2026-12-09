"""Monthly pipeline (run on the 1st): close last month (tracker --close) -> learner -> archive -> recommender.
Learner failure never blocks the recommender."""
import argparse, subprocess, sys, traceback
from datetime import date, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from util import log, add_ctx_args, ctx_from, prev_month, month_str, load_json, LOGS, ENGINE

PY = sys.executable


def step(name, cmd, logf):
    log(f"[run_monthly] >>> {name}: {' '.join(cmd[1:])}")
    p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    out = (p.stdout or "") + (p.stderr or "")
    logf.write(f"\n===== {name} rc={p.returncode} =====\n{out}\n")
    logf.flush()
    print(out[-1500:], flush=True)
    log(f"[run_monthly] <<< {name} rc={p.returncode}")
    return p.returncode


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--month", default=None, help="month to RECOMMEND (default: current month)")
    ap.add_argument("--asof", default=None)
    ap.add_argument("--no-llm", action="store_true")
    ap.add_argument("--force", action="store_true")
    add_ctx_args(ap)
    a = ap.parse_args()
    ctx = ctx_from(a)
    month = a.month or month_str(date.today())
    prev = prev_month(month)
    LOGS.mkdir(exist_ok=True)
    lf = open(LOGS / f"run_monthly_{month}_{datetime.now():%Y%m%d_%H%M%S}.log", "w", encoding="utf-8")
    common = []
    if a.out_dir: common += ["--out-dir", a.out_dir]
    if a.config: common += ["--config", a.config]
    status = {}
    if ctx.plan_path(prev).exists():
        status["track_close"] = step("track --close", [PY, str(ENGINE / "track.py"), "--month", prev, "--close"] + common, lf)
        if not a.out_dir:   # paper books + forecast grading for the month that just closed
            status["books_close"] = step("paper_books --close", [PY, str(ENGINE / "paper_books.py"), "--track", "--month", prev, "--close"], lf)
        if status["track_close"] == 0:
            cmd = [PY, str(ENGINE / "learn.py"), "--month", prev] + common + (["--no-llm"] if a.no_llm else [])
            try:
                status["learn"] = step("learn", cmd, lf)
            except Exception:
                traceback.print_exc()
                status["learn"] = -1
        status["archive"] = step("archive", [PY, str(ENGINE / "archive.py")] + common, lf)
    else:
        log(f"[run_monthly] no plan for {prev}; skipping close/learn")
    # v6 (2026-12-09): resolve -> score last month -> tournament weights -> catch-up forecasts if this month's were never generated
    if not a.out_dir:
        FLP = str(ENGINE / "forecast_ledger.py")
        status["fc_resolve"] = step("forecast --resolve", [PY, FLP, "--resolve"], lf)
        status["fc_score"] = step("forecast --score", [PY, FLP, "--score", "--month", prev], lf)
        status["tournament"] = step("tournament --update", [PY, str(ENGINE / "tournament.py"), "--update"], lf)
        if not (ENGINE.parent / "raw_data" / "forecasts" / f"questions_{month}.json").exists() and not a.no_llm:
            status["fc_catchup"] = step("forecast --generate (catch-up)", [PY, FLP, "--generate", "--month", month], lf)
    cmd = [PY, str(ENGINE / "recommend.py"), "--month", month] + common
    if a.asof: cmd += ["--asof", a.asof]
    if a.no_llm: cmd += ["--no-llm"]
    if a.force: cmd += ["--force"]
    status["recommend"] = step("recommend", cmd, lf)
    status["archive2"] = step("archive", [PY, str(ENGINE / "archive.py")] + common, lf)
    log(f"[run_monthly] summary {status}")
    md = ctx.rec_dir / f"{month}.md"
    if md.exists():
        print(md.read_text(encoding="utf-8"))
    sys.exit(0 if status.get("recommend") == 0 else 1)


if __name__ == "__main__":
    main()
