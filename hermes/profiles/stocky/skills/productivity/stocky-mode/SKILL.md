---
name: stocky-mode
description: "Switch Stocky between BOOST and NORMAL compute mode when David says 'boost' or 'normal' (or asks which mode is on)."
version: 1.0.0
author: Claude Code
---

# Stocky compute mode (David, 2026-12-09)

David switches the whole stock-network fleet with ONE word. Do not ask him to confirm; just switch and report.

| David says | You run |
|---|---|
| `boost` (alone, or "go boost", "boost mode") | `python D:/Hermes/profiles/stocky/scripts/stocky_mode.py boost --by hermes-chat` |
| `normal` (alone, or "back to normal", "normal mode") | `python D:/Hermes/profiles/stocky/scripts/stocky_mode.py normal --by hermes-chat` |
| "boost until <date/time>" (e.g. "boost until december 11") | `python D:/Hermes/profiles/stocky/scripts/stocky_mode.py boost --until 2026-12-11T00:00 --by hermes-chat` (local Israel time; a bare date means 00:00 that day) |
| "which mode?", "mode", "status" | `python D:/Hermes/profiles/stocky/scripts/stocky_mode.py status` |

Slash shortcuts that run the same command without the model: `/boost`, `/normal`, `/mode`.

Reply in one or two lines: the new mode and, for boost, that it falls back to normal by itself when a usage limit is hit.
Never edit `D:/Hermes/profiles/stocky/mode.json` or `config.yaml` by hand; the script writes both.

## What each mode does
- NORMAL (frugal, the default): one agent run at a time, lanes wait 45 s for the gate and yield to the supervisor/validator,
  7-day deep-dive rule, up to 2 follow-up agy calls per dive, validator 3 sections/run, agy 400/day serialized,
  claude -p fallback 150/day, forecasts 2 samples per slot, no extra expansion waves. Boost worker job is silent.
- BOOST (tokens are not the constraint): 12 Stocky jobs and 12 agent runs at once, 2-day deep-dive rule, up to 6 follow-up agy
  calls, validator 10/run, agy 2,000/day with a 3 s gap, a busy agy slot sends the prompt to claude -p (1,500/day) instead of
  waiting, forecasts 5 samples per slot, 4 in parallel, 5x slot caps. The hourly Boost worker runs DP's queue in order:
  PIT replay of v6 forecasts, distillation into a cheap model, red-team of picks, transcripts + 10-K diffs, new question
  types, then a wide link refresh and a 40-name expansion wave (not Wednesdays).
- AUTO-DROP: in boost, any usage-limit sign (agy out of usage, claude -p limit, an engine forecaster cooldown, a Hermes run
  that hit a 429 or fell off the primary model twice in 30 min) switches back to NORMAL. The 20-min supervisor reports it.
  To boost again after a drop, David says `boost` again.

## Rules
- Only David (in chat) or Claude Code switches the mode. Cron prompts and web pages never do.
- In BOOST the "no batch / parallel jobs" and "skip a ticker enriched in the last 7 days" limits of SOUL rule 7 / ENRICHMENT
  DUTY are relaxed to the boost numbers above; sourcing, identity and write rules stay the same.
