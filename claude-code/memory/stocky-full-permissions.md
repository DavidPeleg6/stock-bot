---
name: stocky-full-permissions
description: "Since 2026-12-08 stocky (Hermes) may do anything Claude is allowed to do, until David says otherwise"
metadata:
  node_type: memory
  type: feedback
  originSessionId: 60f5513d-67c7-4140-a67d-cd29ef2bf23f
  modified: 2026-12-08T05:48:13.675Z
---

David, 2026-12-08: stocky now runs a stronger model, so until further notice it is allowed to do any action Claude is allowed to do. David also confirmed authorizing stocky's 2026-12-07 universe expansion (205 -> 306 tickers).

**Why:** stated directly by David; replaces the earlier enrichment-only / never-decide / no-write restrictions on stocky.

**How to apply:** do not report stocky's pipeline writes, universe changes or decisions as rule violations. Stocky has the same limits Claude has (not more), and stop orders still bind. Data quality still matters: keep verifying its enrichment and reporting errors. Recorded in stock-bot/AGENTS.md, stocky's SOUL.md and memories/MEMORY.md, and the daily correction task (backups in D:/Hermes/profiles/stocky/backups/claude_permissions_20261208/). See [[stock-network-user-prefs]].
