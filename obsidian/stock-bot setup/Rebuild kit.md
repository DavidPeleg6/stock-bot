---
tags: [stock-bot, setup]
updated: 2026-12-06
---
# Rebuild kit

Back to [[Stock bot setup]].

Location on the original machine: `C:\Users\David\Desktop\stock-bot\stock-network\rebuild-kit\`.

## Holds
- `SETUP.md`, `README.md`, `AGENTS.md`, `.env.example`
- `docs/architecture.html` (interactive system flow + Tools & repos tab) and `docs/setup-overview.html`
- `stock-network/`: pipeline code plus seed data (universe, exclusions, ~209 relationship research files, classical narratives, model weights)
- `hermes/`: stocky SOUL, memories, custom skills, wrapper scripts, sanitized config, exported cron jobs
- `claude-code/`: the two scheduled task prompts with their schedules, and the project memory
- `obsidian/`: these notes
- `setup/`: `patch_paths.py`, `create_hermes_jobs.py`, `bootstrap.py`

## Leaves out
Secrets (`.env`, Hermes `auth.json`, dashboard credentials, API keys, the personal Tailscale address),
live state (prices, fundamentals, SEC cache, plans, logs, Hermes databases) and the vault contents.

## Keeping it current
`python tools\sync_from_live.py` copies from the live install (read-only there), rewrites the Hermes
config into a template and ends with a secret scan that fails on anything that looks like a credential.
