# Stocky viewer (frontend)

A single self-contained HTML page that shows the stock bot's **paper-simulation** portfolio: current
monthly picks with entry/limit/stop and 1-month forecast, the paper books race, every pick/skip decision,
forecast calibration, per-ticker research coverage and the supply-chain network graph. Nothing here places
trades or is investment advice.

The page has no framework, no build step beyond string substitution, and no network requests: plain
HTML + CSS + vanilla JS, with every number inlined as one JSON object `D`. It is opened straight from disk
(`file://`) on DP's PC.

## Quick start (no live machine needed)

```bash
cd frontend/viewer
python devtools.py build            # -> dist/index.html, open it in a browser
python devtools.py build --watch    # rebuild on every save of template.html or data/data.json
```

Python 3.9+ standard library only. `index.html` in this folder is the last page the live machine built,
if you just want to look.

## Files

| Path | What it is | Edit it? |
|---|---|---|
| `template.html` | The page: all markup, CSS and JS. Contains the placeholder `__DATA_JSON__` exactly once (`const D = __DATA_JSON__;`). | **Yes. This is where frontend work happens.** |
| `data/data.json` | A real snapshot of `D` from the live build, pretty-printed. | Only to fake edge cases locally; overwritten by every sync. |
| `data/SCHEMA.md` | Generated description of every key in `D`, with types and sample values. | No, generated. |
| `index.html` | Latest page as built on the live machine. | No, generated. |
| `dist/` | Your local builds (git-ignored). | No. |
| `devtools.py` | build / extract / apply helper. | Yes, if needed. |
| `builder/build_viewer.py` | The live builder. Reads stocky.db, price files, the plan and Obsidian notes, computes `D`, and holds the template as `HTML = r"""..."""`. | Data logic only, see below. |
| `builder/*.py` | Small one-off DB scripts Stocky used (claims import, retirements). | Rarely. |
| `DESIGN.md` | Visual language, layout, performance rules. **Read before changing CSS or animation.** | Yes, keep it current. |
| `CLAUDE_SYNC.md` | Coordination log between Claude and Stocky (the Hermes agent that owns the viewer). | Append only, on the live machine. |
| `SUPERVISOR_LOG.md` | Stocky's supervisor log: when and why the page was rebuilt. | No, read-only context. |

## How the live page is produced

```
stocky.db + raw_data/*.json + monthly_recommendations/current.json + Obsidian company notes
        │
        ▼
builder/build_viewer.py   (computes D, then HTML.replace("__DATA_JSON__", json))
        │
        ▼
<Obsidian Vault>/stock-network/viewer/index.html     ← Stocky's supervisor reruns this ~every 40 min
```

`tools/sync_from_live.py` (repo root) copies all of the above into this folder and runs
`devtools.py extract`, so `template.html` and `data/data.json` always match the builder and page
of that sync.

## Getting a change live

1. Edit `template.html`, check it with `python devtools.py build` against `data/data.json`.
2. Commit and push (or open a PR).
3. On DP's PC, apply it to the live builder and rebuild:
   ```powershell
   cd "C:\Users\David\Documents\Obsidian Vault\stock-network\viewer"
   python <repo>\frontend\viewer\devtools.py apply --builder build_viewer.py   # keeps build_viewer.py.bak
   python build_viewer.py
   ```
4. Add a short item in `CLAUDE_SYNC.md` on the live machine so Stocky knows the page changed
   (Stocky edits the same builder; see "Coordination" below).

If you need a **new data field**, add it to the `DATA` dict in `builder/build_viewer.py` (that needs the
live machine to run), and to `data/data.json` by hand meanwhile so the template can be built locally.
Read it in the template defensively (`(D.x || {})`), because older snapshots won't have it.

## Rules that must hold

- **Self-contained.** No CDN scripts, web fonts or fetches; the page is opened from `file://` and must work offline.
- **One placeholder.** `__DATA_JSON__` appears exactly once, and the template never contains `"""` (it lives inside a Python raw string). `devtools.py apply` checks both.
- **Don't change the stocky.db schema** (tables `claims`, `plan_positions`, `decisions`, ...). The engine reads `claims` from it. Announce any change in `CLAUDE_SYNC.md` first.
- **Paper simulation wording stays.** The footer and Summary banner state that nothing is a real trade.
- **Performance:** see DESIGN.md. In short, no `backdrop-filter` on cards and no `filter: blur` on animated elements; canvases redraw on demand only.

## Coordination

Stocky (a Hermes agent on DP's PC) owns the viewer and edits `build_viewer.py` itself; Claude Code also
edits it. Changes are announced in `CLAUDE_SYNC.md` as items `C-YYYYMMDD-n` (Claude → Stocky) with
replies appended under "Stocky replies". If you change the template, pull the latest builder first
(`git pull` after a sync), since the live copy may have moved since your last checkout.
