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
- Run agy/Gemini, `claude -p`, yfinance, or any batch/parallel job. (Old versions of this skill said to; that was wrong and burned shared quota.)
- Write to raw_data/, monthly_recommendations/, engine/, collectors/, ops/, monthly_learner/, status.json.
- Create company notes or schedule/edit cron jobs.
- Write analyses_summary.json, company_overview*.json, or any ratings/targets/allocation.

## Answering a question
1. Read `monthly_recommendations/current.json` (note `asof`, `positions`) and check `ops/logs/validation_report.md` for flags on the ticker.
2. Universe: `raw_data/universe.json` "tickers". If the ticker is not there, say it is out of scope.
3. Name check: `status.json` "company" or `raw_data/fundamentals/<T>.json` profile.name (SIMO = Silicon Motion; ST = Sensata; STM = STMicroelectronics).
4. Pull facts from: `status.json` (price, analyst), `raw_data/fundamentals/<T>.json`, `raw_data/classical/<T>.json` (classical analysis, verdict, flags), `raw_data/graph.json` (suppliers, customers, competitors, partners; edge `what` may be empty).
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
4. Gather facts via `web_search` — batch 3-5 related tickers per call for efficiency.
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

### Pitfalls
- **Patch partial-read warning:** if `read_file` loaded the note with offset/limit (partial view), the patch tool may refuse to write. Always re-read near the `## Stocky notes` heading (use negative offset) before patching, so the tool sees the full file.
- **Prepend before archived sections:** notes often have `### Archived stocky content (YYYY-MM-DD)` after `## Stocky notes`. Insert new data before those archived blocks so it stays visible.
- **Flexible old_string:** when a note has archived content after `## Stocky notes`, the `old_string` must be the last line of that archived content (e.g., the "Analyst Consensus" line or the archival note paragraph), not the `## Stocky notes` heading itself. Use the actual last line visible in the file tail as your anchor.
- **Non-chronological section ordering:** dated enrichment sections may appear out of date order (newest first, not newest last) because each `patch` appends after the `## Stocky notes` heading. Always use the file's actual last line as your anchor, not the most recent dated section.
- **Cron job race condition:** a keep-alive cron job can enrich the same tickers simultaneously. Before patching, re-read the file tail to check if another run already added data for today. If a `### New data collected — YYYY-MM-DD` section already exists, skip enrichment for that ticker this run rather than duplicating.
- **Preserve user notes:** some notes contain hand-written content under `## Stocky notes` (e.g., "my own note about MU"). Never overwrite or delete those.
- **Skip recently enriched:** skip tickers enriched in the last 7 days to avoid redundant data collection.

## Anomaly alerts
Use `raw_data/intraday.json` and `status.json` for holdings in current.json. Report: ticker, move, as-of, why it might matter (graph.json links), what to check. Do not recommend trades beyond explaining the current plan.
