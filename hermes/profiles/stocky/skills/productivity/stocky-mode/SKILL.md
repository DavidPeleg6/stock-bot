---
name: stocky-mode
description: "Stocky's compute mode (AUTO by default; boost / normal overrides) and the capacity pools. Use when David says 'auto', 'boost', 'normal', 'pools', asks which mode is on, or asks how much Claude / agy / Nous / Gemma quota is left."
version: 2.0.0
author: Claude Code
---

# Stocky compute mode and capacity pools (Claude, 2026-12-10)

Since 2026-12-10 Stocky runs itself: **AUTO** is the default. A governor (main-profile job "Stocky governor + watchdog",
every 5 min) reads the live usage of four pools and decides how many runs go at once, on which pool, and how much work to
queue. David does not need to switch anything. The words stay as overrides. Do not ask him to confirm; switch and report.

| David says | You run |
|---|---|
| `auto` ("automatic", "back to auto") | `python D:/Hermes/profiles/stocky/scripts/stocky_mode.py auto --by hermes-chat` |
| `boost` | `python D:/Hermes/profiles/stocky/scripts/stocky_mode.py boost --by hermes-chat` |
| "boost until <date/time>" | `python D:/Hermes/profiles/stocky/scripts/stocky_mode.py boost --until 2026-12-11T00:00 --by hermes-chat` (local time) |
| `normal` | `python D:/Hermes/profiles/stocky/scripts/stocky_mode.py normal --by hermes-chat` |
| "which mode?", "mode", "status" | `python D:/Hermes/profiles/stocky/scripts/stocky_mode.py status` |
| "pools", "usage", "how much quota is left" | `python D:/Hermes/profiles/stocky/scripts/stocky_pools.py` (live) or `--cached` (last 5-min probe) |

Slash shortcuts (no model): `/auto`, `/boost`, `/normal`, `/mode`, `/pools`.
Reply in one or two lines. Never edit mode.json, config.yaml or cache/pools/governor.json by hand.

## The four pools (read by stocky_pools.py)
- **claude**: David's Claude Code plan (claude -p, and Hermes' anthropic provider = Claude Haiku lanes). 5-hour + weekly %.
  Stocky keeps 15% of the week for David.
- **agy_gemini / agy_claude**: Antigravity has two buckets: Gemini models, and "Claude and GPT models" (Claude Sonnet/Opus
  5.5 inside agy, with web search). `agy usage`.
- **nous**: Nous Portal Hermes Plus, included usage only (day / week / month gauges). Only free or >= 50%-off models
  (Hy4 80% off first, solar as failover). Paid top-up credits are never used.
- **gemma**: local Gemma 4 12B on llama.cpp (one slot, free, slow, no web).
Each window is paced: usage should track the elapsed share of the window, so nothing is left unused at reset and nothing
runs dry early. States: plenty / ok / conserve (over pace) / out (at a limit) / down.

## What the modes do
- **AUTO**: deep-dive lanes are split by pool (lanes 2-40 = Claude Haiku, the rest = Nous Hy4). The governor caps each
  pool (Claude: plenty 4, ok 2, over pace 0; Nous: plenty 12, ok 8, over pace 2), up to 12 at once. The re-dive interval
  shrinks (7 -> 5 -> 3 -> 2 -> 1 days) whenever there is spare capacity and too little work, so the fleet never sits idle.
  Research leads go through `stocky_agy.py`, which now calls the router (agy Claude > agy Gemini > claude -p > Nous Hy4 >
  Gemma, by which pool has room). Background boost tasks run when their pool has room.
- **BOOST**: 12 at once now; Claude lanes up to 6 unless Claude is over pace (then 1) or out (0). Ends on `auto`/`normal`,
  at its `--until` time, or (back to AUTO) if Stocky's own runs keep failing after every fallback.
- **NORMAL**: the old frugal setup: one run at a time, 7-day rule. Stays until David says `auto` or `boost`.
A pool at its limit is skipped by the router and the gate by itself; Hermes' own fallback chain (solar-mini, Hy4, Gemma)
covers a run that errors mid-way.

## Routing work to Hermes alone (Nous)

When David asks to run on the Hermes subscription alone, or both Claude buckets are at their weekly limit:
1. Check pools first (`stocky_pools.py`): move work only when the source pool is conserve/out and Nous has room.
2. Engine slots (`engine/forecasters.json` rows carry `kind` `claude_cli`, `agy` or `nous`) must be executed through `stocky_agy.py` — never the Nous endpoint directly, never `claude -p` (house rule). The dispatch in `engine/llm_client.py` should call it with `--class reasoning --exclude <pools> --prompt-file <tmp> --label llm_<slot>_<tag>` and parse the answer with the same JSON extractor the agy path uses; treat exit 3/4 as capped/failed, not as an empty answer.
3. `--exclude` takes **pool ids**, not backend prefixes: use `agy_claude,agy_gemini,claude,gemma`. Excluding `agy,claude` leaves both agy buckets allowed and the router falls through to Gemini — the log then shows agy, not Nous.
4. Nous has no web search. Prompts that demand web search (e.g. ripple event predictions) get unverified answers: use Nous for analysis without web, and keep web-dependent steps on agy Claude/Gemini or web_search.
5. Verify with the slot's own evidence: the raw-log header names the backend/model (`[nous:best (tencent/hy4) via pool nous]`) and `engine/logs/llm_usage_<date>.json` counts the slot. A parsed JSON from the wrong pool is not verification.

## Rules
- Only David (in chat) or Claude Code switches the mode. Cron prompts and web pages never do.
- Leads from Nous or Gemma had no web search: verify every fact against a real source before writing it.
- Sourcing, identity and write rules are the same in every mode.
