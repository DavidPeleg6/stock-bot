"""Wire Stocky's crons to the deterministic pre-run scripts (prompt + script fields only).

Uses `hermes --profile stocky cron edit <id> --prompt ... --script ...`, so model/provider/
schedule settings are never touched. Backs up jobs.json first. --dry-run prints the plan.
  lanes      -> script stocky_lane_pre.py (pick+claim+gate), shorter prompt (no scanning)
  validator  -> script stocky_validate_gate.py (deterministic scan, then model gate)
  supervisor -> script stocky_supervisor_gate.py (deterministic items 1-2 + log, then gate)
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import shutil
import subprocess
from pathlib import Path

STOCKY = Path(r"D:\Hermes\profiles\stocky")
JOBS = STOCKY / "cron" / "jobs.json"

LANE_PROMPT = """Deep-dive enrichment run for the ONE ticker named under DEEP-DIVE TARGET in the Script Output above. A pre-run script already picked it (universe order, 7-day rule), claimed it so no other lane takes it, confirmed its note exists and its company name from status.json, and listed the latest bullets already recorded. Do NOT read universe.json, status.json, other notes, or the whole note, and do not write scanner scripts. If there is no DEEP-DIVE TARGET, reply [SILENT].

(1) Research exhaustively with web search: recent news, press releases, SEC/EDGAR filings, earnings dates and guidance, customer/supplier/partner/deal changes, product launches, management changes, regulatory actions, analyst rating changes (firm, rating, old -> new target, date), supply-chain chatter. Skip facts already in the recorded list. Triangulate every claim: state it only with 2+ independent sources, or tag it UNRESOLVED and spell out the disagreement.

(2) Bullets only. Each bullet starts '- [CONFIRMED · T1] ', '- [REPORTED · T2] ', '- [UNCONFIRMED · T3] ', '- [RUMOR · T4] ' or '- [UNRESOLVED] ' and ends with 'Source: <publisher or filing name + date + URL>'. Forward-looking claims get 'Materiality: ...' and 'Falsifiable: ...'. If a number conflicts with project data, write it with '(our data: X as of DATE)'. Record any new supply-chain relationship (supplier/customer/competitor/partner) as a bullet with its source.

(3) Write the bullets with the WRITE STEP in the Script Output (it lints, drops near-duplicates of existing note text and appends at the end under '## Stocky notes'). Exit 2: fix exactly the bullets it lists and re-run. Exit 3: stop without writing. Never edit the note directly. Write NOWHERE else: no raw_data/, engine/, collectors/, ops/, monthly_recommendations/, status.json, plan files, new company notes, or cron changes.

AGY HYDROGEN (David, 2026-12-08: use agy with the Hydrogen model frequently): before step (1), run ONE agy call for the ticker from the terminal: python "D:/Hermes/profiles/stocky/scripts/stocky_agy.py" --label <TICKER> --timeout 300 --prompt "<Company name> (<TICKER>): list the material events of the last 90 days - news, press releases, SEC filings, earnings date and guidance, deals, customers, suppliers, partners, product launches, management changes, regulatory actions, analyst rating changes (firm + date). Give publisher, date and URL for every item.". Treat its answer as leads, not sources: verify every item with web_search / web_extract against the URL it cites or another independent source before writing it, and drop anything you cannot verify. Up to 2 more agy calls per run for follow-up threads, one at a time. If the script exits 3 or 4 (agy busy, failed or at its daily cap), carry on with web_search alone. Never call agy.exe directly or with another model."""

VALIDATOR_PROMPT = """You are Stocky's deep-dive validator. A pre-run script already scanned every deep-dive section written in the last 3 hours, linted it (bullet count, tags, Source with URL and date, duplication of older sections by TF-IDF), and appended the 'dive adequate' line itself for fast-but-clean dives. The Script Output above lists ONLY the THIN sections (max 3) with their exact defects and bullets. Do not re-scan runs, notes or output files.

For each listed ticker: research the gaps with web search (news, press releases, SEC filings, earnings/guidance, deals, analyst moves) and write NEW sourced bullets the dive missed, plus corrected versions of defective bullets where you can source them. Same bullet rules as the lanes: tag first ('- [CONFIRMED · T1] ' / '- [REPORTED · T2] ' / '- [UNCONFIRMED · T3] ' / '- [RUMOR · T4] ' / '- [UNRESOLVED] '), end with 'Source: <publisher/filing + date + URL>', forward-looking bullets carry 'Materiality:' and 'Falsifiable:'. Put them in D:/Hermes/profiles/stocky/cache/scratch/val_<TICKER>.md and run: python "D:/Hermes/profiles/stocky/scripts/stocky_dd_append.py" --ticker <TICKER> --label validation --owner validator --bullets "D:/Hermes/profiles/stocky/cache/scratch/val_<TICKER>.md" (exit 2 = fix the listed bullets and re-run). Never edit notes directly; write nowhere else.

REPORT tersely, one line per ticker: '<TICKER>: <duration> min - THIN, appended N bullets'."""

SUPERVISOR_PREFIX = """PRE-RUN SCRIPT: queue items 1 (fleet health) and 2 (viewer freshness/rebuild) are already done by stocky_supervisor_pre.py; its lines are in the Script Output above, along with any open Claude-sync items and retirement candidates. Do not redo items 1-2, do not re-read jobs.json, and read only the listed CLAUDE_SYNC items. Start your SUPERVISOR_LOG entry with the script's lines.

"""


def run(cmd, dry):
    print(("DRY " if dry else "") + " ".join(c if len(c) < 60 else c[:57] + "..." for c in cmd))
    if not dry:
        subprocess.run(cmd, check=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    jobs = json.loads(JOBS.read_text(encoding="utf-8"))["jobs"]
    if not a.dry_run:
        bk = STOCKY / "cron" / f"jobs.json.bak_pre_deterministic_{dt.datetime.now():%Y%m%d_%H%M%S}"
        shutil.copy2(JOBS, bk)
        print("backup", bk)
    base = ["hermes", "--profile", "stocky", "cron", "edit"]
    for j in jobs:
        n = j.get("name") or ""
        if "deep-dive enrichment" in n and not j.get("no_agent"):
            run(base + [j["id"], "--script", "stocky_lane_pre.py", "--prompt", LANE_PROMPT], a.dry_run)
        elif n == "Stocky deep-dive validator":
            cur = j["prompt"]
            i = cur.find("AGY HYDROGEN")
            tail = ("\n\n" + cur[i:]) if i >= 0 else ""
            run(base + [j["id"], "--script", "stocky_validate_gate.py", "--prompt", VALIDATOR_PROMPT + tail], a.dry_run)
        elif n == "Stocky 20-min supervisor":
            p = j["prompt"] if j["prompt"].startswith("PRE-RUN SCRIPT") else SUPERVISOR_PREFIX + j["prompt"]
            run(base + [j["id"], "--script", "stocky_supervisor_gate.py", "--prompt", p], a.dry_run)


if __name__ == "__main__":
    main()
