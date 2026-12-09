# Viewer design notes

DP wants a visually polished, interactive page. The current look ("v2", 2026-12-08) replaced a plain
table version DP called "pretty bad". Keep the bar at least this high.

## Visual language

- Dark neon on near-black. Tokens live in `:root` at the top of `template.html`:
  `--bg #05070f`, `--bg2 #0a0f1e`, glass panels `--glass` / `--glass2`, hairlines `--line` / `--line2`,
  text `--fg` / `--mut` / `--dim`, accents `--cy` (cyan) `--vi` (violet) `--pk` (pink) `--am` (amber),
  `--up` green / `--dn` red for gains and losses, and `--grad` (cyan → violet → pink) for highlights.
  Use the variables, don't add new hex values inline.
- Gains are always `--up`, losses `--dn`. Money and percentages use tabular figures.
- Motion: cards fade/slide in once (`.reveal`, IntersectionObserver), numbers count up, light tilt on hover.
  `prefers-reduced-motion` turns all of it off; keep that working.

## Layout

- Sticky top nav with 8 tabs, keyboard shortcuts 1-8, deep links via `#tab-id`:
  `summary` (default), `plan`, `books`, `decisions`, `calibration`, `tickers`, `coverage`, `graph`.
- Each tab renders lazily the first time it is shown (`RENDER[id]`, `DONE[id]` in the script).
- Clicking any ticker opens the company drawer (`openDrawer(tk)`) with sparkline, scores, thesis and claims.
- Grid helpers: `.row` with `.r2`, `.r3`, `.r12`, `.r21`; collapses to one column under 1000px.
- Charts are hand-written SVG helpers (`sparkSVG`, `donut`, `hbars`, `race`, `ring`, `basketChart`).
  The network tab is a canvas force-directed graph (`#gcv`); `#bgnet` is the hero background canvas.

## Performance rules (learned the hard way, 2026-12-08)

The page got slow. The cause was **not** data size (about 1 MB of JSON is fine); it was the GPU
re-blurring animated content behind glass cards.

- No `backdrop-filter` on cards or anything that sits over animated content. Glass is faked with
  semi-opaque backgrounds (`--glass`). The two remaining uses (sticky nav, drawer scrim) sit over
  static content; don't add more.
- No `filter: blur()` on animated or frequently repainted elements.
- Canvases redraw on demand: the graph loop stops when its tab is hidden or the simulation has cooled
  (`alpha`) and nothing is dirty. Don't add always-on `requestAnimationFrame` loops.
- Measure before and after a visual change: fps per tab in headless Chrome (puppeteer) and console
  errors. A change that drops a tab under ~50 fps on a normal laptop needs rethinking.
