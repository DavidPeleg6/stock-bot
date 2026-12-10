---
name: stock-analysis
description: "Stock-network plan Q&A and append-only note enrichment."
version: 1.0.0
author: Claude Code
---

# stock-network Q&A (read-only)

Root: C:/Users/David/Desktop/stock-bot/stock-network. SOUL.md hard rules apply and override this skill.
Claude Code runs the pipeline. You read files and explain. You do NOT collect data, run analyses, build plans or create notes.

## Do NOT
- Run `claude -p`, yfinance, or any batch/parallel job. Call agy.exe directly or with any model other than Hydrogen (agy itself is wanted: see "agy with Hydrogen").
- Write to raw_data/, monthly_recommendations/, engine/, collectors/, ops/, monthly_learner/, status.json.
- Create company notes.
- Touch cron jobs only when David explicitly asks. Sanctioned after his explicit asks: model/provider/name edits, cloning the consolidated deep-dive lane into staggered hourly lanes, and adding a validator lane. Do not restructure Claude-owned script jobs (monthly close, weekly expansion) or any other job unprompted.
- Write analyses_summary.json, company_overview*.json, or any ratings/targets/allocation.

## agy with Hydrogen (David, 2026-12-08: use it frequently)
- Run `python D:/Hermes/profiles/stocky/scripts/stocky_agy.py --label <T> --prompt "..."` from the terminal. The script fixes the model to Gemini 4 Hydrogen (Medium), serializes calls across all Stocky runs, spaces them, logs a daily count (cap 400) and saves every answer under `D:/Hermes/profiles/stocky/cache/agy/<date>/`.
- Use it in every deep dive (one call per ticker, up to 2 follow-ups), in validator passes, and whenever the supervisor needs outside research or a second opinion.
- Its answer is a set of leads, not a source. Check each item against the URL it cites or another independent source before writing it; drop what you cannot verify.
- When agy is out of usage (quota error, one in the last hour, or the daily cap) the script sends the same prompt to `claude -p` (sonnet, WebSearch/WebFetch, 150/day) and says so in its first line (David, 2026-12-09). Never call `claude -p` yourself.
- Exit 3 (busy, failed, timed out) or 4 (agy and the claude -p fallback both out of usage): carry on with web_search alone.
- If the claude -p fallback's saved answer is only the quota/5-hour-limit text (no bullets), treat it as no leads and continue with web_search; do not re-call the same ticker until the quota resets.

## Answering a question
1. Read `monthly_recommendations/current.json` (note `asof`, `positions`) and check `ops/logs/validation_report.md` for flags on the ticker.
2. Universe: `raw_data/universe.json` "tickers". If the ticker is not there, say it is out of scope.
3. Name check: `status.json` "company" or `raw_data/fundamentals/<T>.json` profile.name (SIMO = Silicon Motion; ST = Sensata; STM = STMicroelectronics).
4. Pull facts from: `status.json` (price, analyst), `raw_data/fundamentals/<T>.json`, `raw_data/classical/<T>.json` (classical analysis, verdict, flags), `raw_data/graph.json` (suppliers, customers, competitors, partners; edge `what` may be empty).
   Engine/model questions (which model answers the 5 forecast questions, what boost changes) -> `references/forecast-engine.md`.
5. Reply short. Cite file + as-of date for each number. Missing -> "not in our data".
6. Odd data -> report to David/Claude (ticker, file, field, value). Do not fix.

## Commentary in a note (only when David asks)
Append 1-5 short lines under the note's final `## Stocky notes` heading. Touch nothing above it. Start with the date. No numbers unless taken from the files above.

## Enrichment duty (regular runs; always when Claude/agy are unavailable)
Add NEW facts to an existing universe note without overriding anything (see SOUL.md ENRICHMENT DUTY).

### Procedure
1. Pick targets with a backlog scan (`execute_code`): iterate `universe.json` "tickers", skip those with no note file, and regex-check each note for a recent `New data collected` section. Match the heading's em-dash `—` exactly and use a date window covering the last 2-3 days (e.g. `New data collected — 2026-12-0[456]`); an exact single-date match gives false positives on tickers already enriched yesterday.
2. Resolve identity BEFORE searching: look the ticker up in `status.json` ("company") or `raw_data/fundamentals/<T>.json`. Short/ambiguous symbols (e.g. `S`) return wrong companies on generic web searches. ADR/OTC tickers (NTDOY, MRAAY, SIEGY, TYOYY) must be searched under the underlying company name (Nintendo, Mitsubishi UFJ, Siemens, Tokyo Electron), never the ticker.
3. Read the target note's tail (last 20 lines via `offset=-20` in `read_file`) to locate the `## Stocky notes` heading and any existing dated subsections.
4. Gather facts via `web_search` — batch 3-5 related tickers per call for efficiency (fast pass only; a single-ticker deep dive uses the "Deep dive" procedure below). Tag web-sourced bullets with their source tier — `[CONFIRMED · T1]`, `[REPORTED · T2]`, `[UNCONFIRMED · T3]`, `[RUMOR · T4]`, `[UNRESOLVED · T<n>]` for contested attribution — and give every forward-looking signal a falsifiable line and a materiality note. Full framework: `references/signal-triage.md`.
5. Append data using `patch` (not `write_file`): find the `## Stocky notes` heading and insert
   `### New data collected — YYYY-MM-DD` followed by fact bullets and source citations.
   For 5+ tickers, one `execute_code` loop is safer than many patches: per ticker, skip if `New data collected — <today>` already appears anywhere in the file, locate `## Stocky notes`, skip blank lines after the heading, and insert the dated block by string splice — never rewriting existing text.
6. Verify: after patching, re-read the last 30 lines to confirm the new section landed correctly and nothing was overwritten.

### Multi-ticker fast pass (for 4+ tickers)
- First check existence with a single `execute_code` or `terminal` listing all target tickers — skip any that do not exist.
- Use a single `search_files` call across all tickers to find `## Stocky notes` lines.
- Then use a single `terminal "tail -5"` command to check the end of all files at once.
- Build each `old_string` individually based on what `tail` returned:
  - If `## Stocky notes\n\n` is at EOF → use `## Stocky notes\n\n` as anchor.
  - If content follows `## Stocky notes` (archived section, table row, generated footer, etc.) → use the ACTUAL LAST LINE of the file as anchor, NOT the `## Stocky notes` heading. Some notes have `## Stocky notes` mid-file with metrics tables or generated content continuing past it (e.g., ARM.md). Always read the file tail before patching.
  - If `## Stocky notes` has existing dated subsections → append after the last content line.
- **ONE TICKER PER PATCH CALL.** Never concatenate data from multiple tickers into a single `patch` call — each patch must contain ONLY that ticker's new data. Batching patches with identical old_strings causes accidental data collision (all data lands in the first matched file).
- After patching, re-read the target file's last 30 lines to verify the section landed correctly. Do this for every ticker, especially after a multi-ticker run.

### Deep dive (single ticker, when David asks to go deep)
David explicitly wants depth over speed on one company — multiple search rounds and verification passes are the expected mode, not wasted time. Procedure:
1. Read the note tail AND every existing `### New data collected` section; build a do-not-duplicate list (guidance figures, RPO totals, segment splits already written). The new section adds only non-duplicate facts.
2. Query `raw_data/graph.json` for the ticker's edges first — existing supplier/customer/competitor relationships tell you which threads to pull.
3. One thread at a time: partnerships/announcements, product/technology roadmap, upcoming earnings setup (date, guidance vs consensus, implied move), capex/facility expansion, product launches. For each thread: primary source (company PR/filing/deck) + 1-2 corroborating outlets + graph implication.
4. Universe-check every mentioned counterparty against `universe.json`; out-of-universe names go on the owning universe ticker's note with an explicit "not in raw_data/universe.json" note — never a new note.
5. Verification pass before writing: every planned bullet must trace to a retrieved result in context. Dates, quotes, and deal sizes that exist only in reasoning get re-searched or dropped.
6. One `patch` anchored on the file's actual last line; then verify line-count delta, stocknet marker balance (begin count = end count), and that older dated sections are intact.

### Pitfalls
- **Partial-read write guards:** if `read_file` loaded a file with offset/limit (partial view), `patch`/`write_file` may refuse to write even after later full reads. Re-read the needed region before patching (negative offset for notes, near the `## Stocky notes` heading); for wholesale rewrites, write a new `_v2` file and `mv` it into place, archiving the old one.
- **Prepend before archived sections:** notes often have `### Archived stocky content (YYYY-MM-DD)` after `## Stocky notes`. Insert new data before those archived blocks so it stays visible.
- **Flexible old_string:** when a note has archived content after `## Stocky notes`, the `old_string` must be the last line of that archived content (e.g., the "Analyst Consensus" line or the archival note paragraph), not the `## Stocky notes` heading itself. Use the actual last line visible in the file tail as your anchor.
- **Non-chronological section ordering:** dated enrichment sections may appear out of date order (newest first, not newest last) because each `patch` appends after the `## Stocky notes` heading. Always use the file's actual last line as your anchor, not the most recent dated section.
- **Append-script date stamp:** `stocky_dd_append.py` dates each block from the host local date, so a run that crosses local midnight produces two section dates (e.g. `2026-12-09` and `2026-12-10`) for one run. Keep both; don't merge or re-date manually, since the script is the sanctioned writer.
- **Re-running the append script writes nothing new:** `stocky_dd_append.py` dedupes by TF-IDF against existing bullets, so re-running it with the same bullet file drops every bullet as a duplicate and writes nothing; soft `WARN` lines (e.g., a forward-looking bullet missing `Falsifiable:`) do not block exit 0. If a WARN matters, fix the source file and let the next run add only new bullets — do not re-run the identical file expecting an edit.
- **Append-linter false positives on ratings/deadlines:** the linter treats "price target", "due <date>" and "will <verb>" as forward-looking even for historical rating or legal facts; add a one-line `Falsifiable:` to those bullets, or `stocky_dd_append.py --check` will WARN (soft, exit 0).
- **Cron job race condition:** a keep-alive cron job can enrich the same tickers simultaneously. Before patching, re-read the file tail to check if another run already added data for today. If a `### New data collected — YYYY-MM-DD` section already exists AND covers the same facts, skip enrichment for that ticker this run rather than duplicating. A genuinely new run with new facts adds its own same-date section — never merge new facts into an existing same-date section, because that edits older content.
- **Cron-driven enrichment uses a reduced toolset:** write enrichment cron prompts so they complete with `read_file`, `search_files` and `web_search` alone; the `execute_code` backlog-scan and loop steps above assume an interactive session. Same constraint in any cron/delegation-started (unattended) turn: `execute_code` and `python -c/-e` are blocked — write a script file and run `python3 script.py` via terminal instead.
- **Cron failures split into two classes — never treat a hard 404 like a throttle:** HTTP 429, "rejected as too large", and timeouts are transient — check `hermes cron list` / jobs.json status+streak, let the next tick retry, change nothing until streaks climb. But `HTTP 404` splits by cause and only one is a rename: `Model '<X>' not found` = retired/misnamed model, or a stale `model.base_url` hijacking the provider (fix the default/pin; on a provider switch `hermes config unset model.base_url`, or every run silently goes to the local server). `…requires available credits — account balance too low to use paid models` = the model exists but the account has no paid quota — pick a `:free` model (`stealth/`-prefixed IDs are free SKUs) or add credits; a rename will not fix it and retrying is pointless. Either is permanent and never self-heals, and if `model.default` names a dead/unpayable model every unpinned job fails while the interactive chat quietly falls back to a working model and looks healthy. On a 404, stop retrying — fix the default or the job pin, then prove it with a probe job (fleet-operations.md). 429 diagnosis: the hermes-agent skill's background-systems reference (cron section).
- **Preserve user notes:** some notes contain hand-written content under `## Stocky notes` (e.g., "my own note about MU"). Never overwrite or delete those.
- **Skip recently enriched:** skip tickers enriched in the last 7 days during regular runs to avoid redundant data collection. Exception: a deep dive David explicitly asked for proceeds regardless of recent enrichment, using the do-not-duplicate list instead (read every existing dated section first; add only new facts).
- **Fact contamination from recall:** during long research, reasoning accumulates "remembered" facts that never appeared in any search result — wrong dates, invented items, half-remembered deal sizes. Every enrichment bullet must trace to a retrieved result in context; re-search or drop anything that exists only in memory.
- **Contested attribution:** when sources attribute the same announcement to different companies, record `[UNRESOLVED]` with both attributions and sources; do not pick the side that fits the narrative.
- **Unverifiable numbers:** market-reaction figures (intraday moves, % changes) that cannot be cross-checked against our data, and snippet numbers with an unclear referent, are excluded entirely rather than written with a caveat.
- **Don't grep the Hermes profile for project facts:** `D:/Hermes/profiles/stocky/sessions/` and `cache/` hold full request dumps and delegation transcripts; a broad search there floods context and repeats yourself. Search the project tree and `ops/logs` for project facts, and quote only the specific line you need.
- **Don't sum wave sizes to get the universe count:** `raw_data/universe_additions.json` top-level `tickers` is the live net list — retired names are removed from it while their admitting waves keep the records — so 30 base + 375 live additions = 405. Recomputing from wave entries double-counts every retirement. Cross-check against `len(universe["core"]) + len(universe["supply_chain"])`.

## Fleet & expansion operations (David-authorized)

David runs the enrichment fleet and universe waves through Stocky directly. Standing rules:

- **Universe durability:** `universe.json` is generated (seed + `raw_data/universe_additions.json`); never edit it directly — a rebuild wipes direct edits. Append to the additions file (tickers + wave record), rebuild, verify. Procedure + asserts: `references/fleet-operations.md`.
- **Audit before apply:** every expansion wave gets two independent subagent audits (profile model chain) plus an agy Hydrogen cross-check (validity: listed / not acquired away / not already in; skeptic: scope, quality bar, retirement) before anything is applied. After every bulk append, assert the count landed and spot-check per-ticker presence — a fused/typo'd token silently drops one name and invents a fake one.
- **Scope:** expansion is NOT tech-only — any best-improving investable stock qualifies (David). The weekly pipeline job's own waves stay tech/link-only (its rule); Stocky waves carry the broader mandate via the additions file. Never edit the weekly job's logic.
- **Lanes and models (2026-12-08):** tinsel-alpha was removed. Every agent job is UNPINNED. Cron model chain (2026-12-09, David): cron.model claude-haiku-5-5 (anthropic, David's Claude Code subscription) -> fallback_providers local gemma-4-12b-it-Q6_K -> solar-mini-4-5:free. Previously: primary local gemma-4-12b-it-Q6_K (llamacpp router, 127.0.0.1:18434, one request at a time; the router holds one model, so the default profile's Gemma and this Gemma swap in and out), fallback upstage/solar-mini-4-5:free via nous (free tier, heavily rate-limited; Hermes applies its 429/Retry-After cooldowns). Never pin a job: a pinned job loses the fallback chain. Every agent job has a pre-run gate script (`stocky_gate_lane.py` for lanes/probes, `stocky_gate_priority.py` for supervisor/validator) that admits one run at a time onto Gemma; lanes that find it busy skip the tick silently (`wakeAgent=false`), which is normal. Gate log: `cache/model_gate/gate.log`. First HTTP 429 in jobs.json = solar throttle onset; report counts, trim only when David says. Change the profile default with `hermes config set` (direct config.yaml edits are refused) and unset stale `model.base_url` when switching providers. Detail: `references/fleet-operations.md`.
- **<5-minute rule:** a dive that appended in under 5 minutes is presumed cursory → independent re-validation (validator lane or a fresh subagent). Fast runs that appended nothing (already-enriched skips) are honest, not suspect. Measurement + correction format: `references/fleet-operations.md`; tagging rules: `references/signal-triage.md`.
- **Viewer deliverables:** standalone single-file HTML (embedded data, no fetch) + SQLite DB in the vault `viewer/` folder; open it in the preview pane and QA the rendered output before reporting it works. Lanes never write the DB directly — importer batches only.

### Growth gates (policy, not code)
- Hard cap 1,000. Before applying a wave, check the count: at 800+ it becomes one-in-one-out; at 950+ no net adds without a same-wave retirement. `expand_universe.py` enforces only its own `--cap`/`--min-cap` — check these gates yourself.
- Cadence: cron `expand` waves are 20 by default; boost sets `STOCKNET_WAVE=40` (`stocky_cron_boost.py`). Wednesday is Claude's weekly expansion task — don't stack a Stocky wave on it.
- agy research is quota-guarded: a wave is skipped when the family's weekly agy usage is below the 30% floor (or under 10% in 5 hours) — those names wait for the next wave.
- One wave at a time; manual Stocky waves stay ≤25 tickers, after a clean validator pass and the 14-day cooldown.

## Anomaly alerts
Use `raw_data/intraday.json` and `status.json` for holdings in current.json. Report: ticker, move, as-of, why it might matter (graph.json links), what to check. Do not recommend trades beyond explaining the current plan.
