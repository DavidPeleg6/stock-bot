#!/usr/bin/env python3
"""Refresh this rebuild kit from the live stock-bot install (read-only on the live side).

    python tools/sync_from_live.py            # copy + sanitize + secret scan
    python tools/sync_from_live.py --check    # only run the secret scan on the kit

What it copies (see SOURCES below): the stock-network code (collectors/, engine/, ops/),
seed data that is expensive to rebuild (universe, exclusions, relationship research, classical
narratives, model_config), the Hermes "stocky" profile (SOUL, memories, custom skills, cron wrapper
scripts, cron job definitions), the Claude Code scheduled tasks and project memory, and AGENTS.md.

What it never copies: .env files, auth.json, *.db, state/session/cache folders, logs, prices,
fundamentals (re-downloadable), monthly plans (live state), the Obsidian vault contents.
The viewer frontend (builder, latest page, data snapshot) goes to frontend/viewer/; stocky.db never does.
Hermes config.yaml is rewritten to config.example.yaml with credentials and personal URLs replaced.
Live paths (C:/Users/David/..., D:/Hermes) are kept as-is in copied files; setup/patch_paths.py
rewrites them for a new machine.
"""
import json, re, shutil, sys
from pathlib import Path

KIT = Path(__file__).resolve().parent.parent
LIVE_NET = Path(r"C:\Users\David\Desktop\stock-bot\stock-network")
LIVE_BOT = LIVE_NET.parent
HERMES = Path(r"D:\Hermes")
STOCKY = HERMES / "profiles" / "stocky"
CLAUDE = Path.home() / ".claude"
CLAUDE_MEM = CLAUDE / "projects" / "C--Users-David-Desktop-stock-bot-stock-network" / "memory"

SKIP_DIRS = {"__pycache__", "logs", "output", "_raw", "model_config_history"}
SKIP_SUFFIX = {".pyc", ".log", ".out", ".parquet", ".db", ".lock"}


def copy_tree(src, dst, skip_dirs=SKIP_DIRS):
    for p in sorted(src.rglob("*")):
        rel = p.relative_to(src)
        if any(part in skip_dirs for part in rel.parts) or p.is_dir() or p.suffix in SKIP_SUFFIX:
            continue
        out = dst / rel
        out.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(p, out)


def copy(src, dst):
    if src.exists():
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
    else:
        print(f"  missing (skipped): {src}")


def sanitize_hermes_config(src, dst):
    text = src.read_text(encoding="utf-8")
    text = re.sub(r"(password_hash:\s*).+", r"\1<bcrypt hash from `hermes dashboard set-password` or leave blank>", text)
    text = re.sub(r"(\bsecret:\s*).+", r"\1<random string, e.g. python -c \"import secrets;print(secrets.token_hex(32))\">", text)
    text = re.sub(r"(username:\s*).+", r"\1<your-dashboard-user>", text)
    text = re.sub(r"(\bapi_key:\s*).+", r"\1<your local server key>", text)   # llama.cpp key (2026-12-10)
    text = re.sub(r"(public_url:\s*).+", r"\1https://<your-machine>.<your-tailnet>.ts.net", text)
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_text("# Sanitized copy of the live stocky profile config.yaml. Fill the <...> values.\n" + text, encoding="utf-8")


def export_cron(src, dst):
    """Keep only the fields needed to recreate a job; drop run state."""
    keep = ("id", "name", "schedule", "enabled", "script", "no_agent", "prompt", "skills", "deliver", "model", "provider")
    jobs = json.loads(src.read_text(encoding="utf-8")).get("jobs", [])
    out = [{k: j.get(k) for k in keep} for j in jobs]
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_text(json.dumps({"jobs": out}, indent=2, ensure_ascii=False), encoding="utf-8")


def sync_frontend(live_viewer):
    """Viewer frontend -> frontend/viewer/. See frontend/viewer/README.md.

    Copies the live builder scripts, the latest built page and the coordination logs, then runs
    devtools.py extract to refresh template.html, data/data.json and data/SCHEMA.md.
    README.md, DESIGN.md and devtools.py there are hand-written and never touched. stocky.db is not copied.
    """
    import subprocess
    fv = KIT / "frontend" / "viewer"
    b = fv / "builder"
    if b.exists():
        shutil.rmtree(b)
    for p in sorted(live_viewer.glob("*.py")):
        if "backup" not in p.name:      # old builder backups live in git history instead
            copy(p, b / p.name)
    for f in ("index.html", "CLAUDE_SYNC.md", "SUPERVISOR_LOG.md"):
        copy(live_viewer / f, fv / f)
    subprocess.run([sys.executable, str(fv / "devtools.py"), "extract"], check=True)


def sync():
    net = KIT / "stock-network"
    for d in ("collectors", "engine", "ops"):
        if (net / d).exists():
            shutil.rmtree(net / d)
        copy_tree(LIVE_NET / d, net / d)
    for f in ("forecast_calibration.json", "stops_shorts_study.json", "analyst_study.json"):   # small study outputs the engine reads
        copy(LIVE_NET / "engine" / "output" / f, net / "engine" / "output" / f)
    copy(LIVE_NET / ".claude" / "launch.json", net / ".claude" / "launch.json")
    copy(LIVE_NET / "system_flow.html", net / "system_flow.html")
    copy(LIVE_BOT / "AGENTS.md", KIT / "AGENTS.md")

    seeds = net / "raw_data"
    if seeds.exists():
        shutil.rmtree(seeds)
    for f in ("universe.json", "universe_additions.json", "universe_exclusions.json",
              "relationships_seed.json", "radar_protect.json"):
        if (LIVE_NET / "raw_data" / f).exists():
            copy(LIVE_NET / "raw_data" / f, seeds / f)
    ar = LIVE_NET / "raw_data" / "agy_research"
    copy_tree(ar / "relationships", seeds / "agy_research" / "relationships")
    for f in ("discovered_links.json", "link_updates.json", "discovery_rejections.json"):
        copy(ar / f, seeds / "agy_research" / f)
    copy_tree(LIVE_NET / "raw_data" / "classical", seeds / "classical")
    # Stocky v6 state (small): forecast ledger + questions/scores/tournament, ripple events/predictions, neglect map.
    # Not mirrored: raw_data/options/ (option-chain caches) and raw_data/forecasts/earnings/ (yfinance caches).
    fsrc = LIVE_NET / "raw_data" / "forecasts"
    if fsrc.exists():
        for f in fsrc.iterdir():
            if f.is_file() and f.suffix in (".json", ".jsonl") and not f.name.endswith(".lock"):
                copy(f, seeds / "forecasts" / f.name)
    for f in ("events.jsonl", "predictions.jsonl", "scores.json", "residual.json"):
        copy(LIVE_NET / "raw_data" / "ripple" / f, seeds / "ripple" / f)
    copy(LIVE_NET / "raw_data" / "neglect.json", seeds / "neglect.json")

    h = KIT / "hermes"
    if h.exists():
        shutil.rmtree(h)
    p = h / "profiles" / "stocky"
    for f in ("SOUL.md", "profile.yaml"):
        copy(STOCKY / f, p / f)
    for f in ("MEMORY.md", "USER.md"):
        copy(STOCKY / "memories" / f, p / "memories" / f)
    for rel in ("research/stock-analysis/SKILL.md", "note-taking/obsidian/SKILL.md", "productivity/stocky-mode/SKILL.md"):
        copy(STOCKY / "skills" / rel, p / "skills" / rel)
    copy_tree(STOCKY / "scripts", p / "scripts")
    sanitize_hermes_config(STOCKY / "config.yaml", p / "config.example.yaml")
    export_cron(STOCKY / "cron" / "jobs.json", h / "cron" / "jobs.stocky-profile.json")
    export_cron(HERMES / "cron" / "jobs.json", h / "cron" / "jobs.default-profile.json")
    copy(HERMES / "SOUL.md", h / "default-profile" / "SOUL.md")
    for f in sorted((HERMES / "scripts").glob("stocky_cron_*.py")):   # default-profile cron wrappers (incl. the boost worker)
        copy(f, h / "default-profile" / "scripts" / f.name)
    for name in ("stocky_governor.py", "stocky_watchdog.py", "stocky_cron_prescreen.py",         # governor + watchdog (main-profile job, 2026-12-10)
                 "hermes_pause.py", "stocky_gemma_keeper.py", "start_gemma_keeper.ps1"):         # pause switch (2026-12-19), Gemma keeper
        if (HERMES / "scripts" / name).exists():
            copy(HERMES / "scripts" / name, h / "default-profile" / "scripts" / name)
    copy(STOCKY / "mode.json", p / "mode.json")   # current compute mode (boost/normal)

    c = KIT / "claude-code"
    for t in ("stocknet-daily-enrichment-correction", "stocknet-weekly-expansion"):
        copy(CLAUDE / "scheduled-tasks" / t / "SKILL.md", c / "scheduled-tasks" / t / "SKILL.md")
    if (c / "memory").exists():
        shutil.rmtree(c / "memory")
    for m in CLAUDE_MEM.glob("*.md"):
        copy(m, c / "memory" / m.name)
    # Master Plan (Stocky's portfolio plan) and its reviews. The viewer goes to frontend/viewer/ (below).
    vault = Path.home() / "Documents" / "Obsidian Vault" / "stock-network"
    o = KIT / "obsidian" / "stock-network"
    for f in ("PORTFOLIO_PLAN.md", "PORTFOLIO_PLAN_v1.md"):
        copy(vault / f, o / f)
    # Old location of the viewer files; they now live in frontend/viewer/.
    if (o / "viewer").exists():
        shutil.rmtree(o / "viewer")
    sync_frontend(vault / "viewer")
    # Reviews of the plan (e.g. Claude's critique) so they travel with it.
    for p in sorted((vault / "reviews").glob("*.md")):
        copy(p, o / "reviews" / p.name)
    import subprocess
    subprocess.run([sys.executable, str(KIT / "tools" / "build_architecture.py"), "--live", str(LIVE_NET)], check=False)
    # docs/ = every claude.ai artifact as HTML (DP 2026-12-09). Regenerated pages are refreshed here; hand-provided pages
    # (docs/stocky-v6-architecture.html) are never touched or deleted by this script.
    try:
        import json as _json
        cur = _json.loads((LIVE_NET / "monthly_recommendations" / "current.json").read_text(encoding="utf-8"))
        m = cur.get("month", "")
        name = "december-plan-2026-12.html" if m == "2026-12" else f"plan-{m}.html"
        copy(LIVE_NET / "reports" / "index.html", KIT / "docs" / name)
    except Exception as e:
        print(f"plan page not copied: {e!r}")
    redact_emails()
    print("sync done")


def redact_emails():
    """Personal addresses in copied prompts/jobs become a placeholder (Claude 2026-12-16; they blocked auto-push Dec 10-16)."""
    rx = re.compile(r"[A-Za-z0-9._%+-]+@(gmail|outlook|hotmail|yahoo)\.com")
    for p in KIT.rglob("*"):
        if not p.is_file() or ".git" in p.parts or "tools" in p.parts or p.suffix not in {".md", ".json", ".yaml", ".yml", ".py", ".txt", ".html"}:
            continue
        try:
            t = p.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        if rx.search(t):
            p.write_text(rx.sub("<your-email>", t), encoding="utf-8")


SECRET_PATTERNS = [
    (r"(?<![A-Za-z0-9-])sk-[A-Za-z0-9_-]{20,}", "API key (sk-)"),
    (r"AIza[0-9A-Za-z_-]{30,}", "Google API key"),
    (r"gh[pousr]_[A-Za-z0-9]{30,}", "GitHub token"),
    (r"\$2[aby]\$\d\d\$[./A-Za-z0-9]{50,}", "bcrypt hash"),
    (r"xox[abp]-[A-Za-z0-9-]{10,}", "Slack token"),
    (r"\d{8,10}:[A-Za-z0-9_-]{35}", "Telegram bot token"),
    (r"tailc[0-9a-f]+\.ts\.net", "personal Tailscale hostname"),
    (r"[A-Za-z0-9._%+-]+@(gmail|outlook|hotmail|yahoo)\.com", "personal email"),
    (r"(?i)(api[_-]?key|secret|password|token)\s*[:=]\s*['\"]?[A-Za-z0-9/+_-]{16,}", "credential assignment"),
]


def scan():
    bad = 0
    for p in KIT.rglob("*"):
        if not p.is_file() or ".git" in p.parts or "dist" in p.parts or p.name in ("sync_from_live.py", "auto_push.log") or p.suffix in {".png", ".zip"}:
            continue
        text = p.read_text(encoding="utf-8", errors="ignore")
        for rx, label in SECRET_PATTERNS:
            for m in re.finditer(rx, text):
                bad += 1
                print(f"  SECRET? {label}: {p.relative_to(KIT)} -> {m.group(0)[:40]}")
    for name in (".env", "auth.json"):
        for p in KIT.rglob(name):
            bad += 1
            print(f"  FORBIDDEN FILE: {p.relative_to(KIT)}")
    print(f"secret scan: {'clean' if not bad else f'{bad} finding(s)'}")
    return bad


if __name__ == "__main__":
    if "--check" not in sys.argv:
        sync()
    sys.exit(1 if scan() else 0)
