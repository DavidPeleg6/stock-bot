#!/usr/bin/env python3
"""Recreate the Hermes cron jobs from hermes/cron/*.json on a fresh Hermes install.

    python setup/create_hermes_jobs.py            # print the commands (dry run)
    python setup/create_hermes_jobs.py --apply    # run them
    add --all to also recreate the retired learner job and the dated one-off re-plan

Copy the wrapper scripts first (hermes/profiles/stocky/scripts/*.py into both
%HERMES_HOME%\\scripts and %HERMES_HOME%\\profiles\\stocky\\scripts), and the stock-analysis skill
into the stocky profile, because `hermes cron create --script` and `--skill` look them up there.
Jobs that were paused on the original machine are created paused. Job ids are new.
"""
import json, shutil, subprocess, sys
from pathlib import Path

KIT = Path(__file__).resolve().parent.parent
FILES = {
    None: KIT / "hermes" / "cron" / "jobs.default-profile.json",   # default profile
    "stocky": KIT / "hermes" / "cron" / "jobs.stocky-profile.json",
}


# Kept in the export for the record, not recreated: the old agent learner (its prompt predates the
# "Stocky never writes plans" rule and the monthly run already does learning) and the dated one-off re-plan.
SKIP = ("merged into monthly run", "one-off")


def commands():
    for profile, path in FILES.items():
        for j in json.loads(path.read_text(encoding="utf-8"))["jobs"]:
            if any(s in j["name"] for s in SKIP) and "--all" not in sys.argv:
                continue
            sched = j["schedule"]
            expr = sched.get("expr") or (f"every {sched['minutes']}m" if sched.get("minutes") else sched.get("display"))
            cmd = ["hermes"] + (["-p", profile] if profile else []) + ["cron", "create", expr]
            if not j.get("no_agent") and j.get("prompt"):
                cmd.append(j["prompt"])
            cmd += ["--name", j["name"], "--deliver", j.get("deliver") or "local"]
            if j.get("script"):
                cmd += ["--script", j["script"]]
            if j.get("no_agent"):
                cmd.append("--no-agent")
            for s in j.get("skills") or []:
                cmd += ["--skill", s]
            if not j.get("enabled", True):
                cmd += ["--paused", "--paused-reason", "paused on the original machine"]
            yield j["name"], cmd


def main():
    apply = "--apply" in sys.argv
    if apply and not shutil.which("hermes"):
        sys.exit("hermes is not on PATH")
    for name, cmd in commands():
        shown = " ".join(c if " " not in c and len(c) < 60 else repr(c[:60] + ("..." if len(c) > 60 else "")) for c in cmd)
        print(f"# {name}\n{shown}\n")
        if apply:
            r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
            print(r.stdout.strip() or r.stderr.strip())


if __name__ == "__main__":
    main()
