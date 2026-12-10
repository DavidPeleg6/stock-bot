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
  7-day deep-dive rule, up to 2 follow-up research calls (Hy4 via stocky_agy.py) per dive, validator 3 sections/run,
  research 400/day serialized, forecasts 2 samples per slot, no extra expansion waves. Boost worker job is silent.
- BOOST (tokens are not the constraint): the mode's job/gate caps at once (12/12 in the documented config; check `status`),
  2-day deep-dive rule, up to 6 follow-up research calls (Hy4), validator 10/run, research 2,000/day with a 3 s gap,
  forecasts 5 samples per slot, 4 in parallel, 5x slot caps. The hourly Boost worker runs DP's queue in order:
  PIT replay of v6 forecasts, distillation into a cheap model, red-team of picks, transcripts + 10-K diffs, new question
  types, then a wide link refresh and a 40-name expansion wave (not Wednesdays).
- AUTO-DROP: in boost, any usage-limit sign (agy out of usage, claude -p limit, an engine forecaster cooldown, a Hermes run
  that hit a 429 or fell off the primary model twice in 30 min) switches back to NORMAL. The 20-min supervisor reports it.
  To boost again after a drop, David says `boost` again.

## Changing the model/provider default
- Research calls already run on Tencent Hy4 via `stocky_agy.py` (Nous inference); `agy.exe` is retired for Stocky. To change the fleet default: `hermes config set cron.model <model-id>` and `hermes config set cron.model_provider <provider>` — both, or the model keeps its old provider and fails. Never hand-edit `config.yaml` (direct edits are refused).
- Unpinned cron jobs resolve `cron.model` at fire time, so the change moves the whole fleet; pinned jobs keep their model. Verify with `hermes config get cron.model` / `cron.model_provider`, then one real run; watch the gate log for 429s.
- Pitfall: a rate-limited default can trigger the auto-drop to NORMAL within minutes; repeated fallbacks mean the default doesn't fit the load, not that the mode failed.
- Pitfall: replacing a CLI wrapper with a direct API call needs its own credential/refresh and loses the CLI's tools (e.g. web search). Check what tools the model has before swapping; a completion-only model cannot research.

## Rules
- Only David (in chat) or Claude Code switches the mode. Cron prompts and web pages never do.
- In BOOST the "no batch / parallel jobs" and "skip a ticker enriched in the last 7 days" limits of SOUL rule 7 / ENRICHMENT
  DUTY are relaxed to the boost numbers above; sourcing, identity and write rules stay the same.
