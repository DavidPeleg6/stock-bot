#!/usr/bin/env python3
"""Add (or refresh) a "Tools & repos" tab in system_flow.html.

The tab content comes from the same TOOL_GROUPS / TOOL_LAYERS / TOOLS_NOT_USED tables that
ops/build_report.py uses, so both pages always list the same tools. Idempotent: everything this
script writes sits between <!-- flowtools:begin X --> / <!-- flowtools:end X --> markers.
Run: python ops/inject_flow_tools.py   (build_report.py also calls it)
"""
import html, re, sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "ops"))
import build_report as br  # noqa: E402

FLOW = ROOT / "system_flow.html"
e = lambda s: html.escape(str(s if s is not None else ""))

CSS = """
.app-shell>[hidden]{display:none!important}
.ft-tabs{display:flex;gap:8px;margin:14px 0 18px;border-bottom:1px solid var(--border-subtle)}
.ft-tabs button{background:none;border:0;border-bottom:2px solid transparent;color:var(--text-secondary);
 font:inherit;font-weight:600;padding:10px 14px;cursor:pointer}
.ft-tabs button[aria-selected=true]{color:var(--text-primary);border-bottom-color:var(--c-s1)}
#ft-panel{color:var(--text-primary);padding-bottom:40px}
#ft-panel h2{font-size:1.25rem;margin:28px 0 10px}
#ft-panel p.ft-sub{color:var(--text-secondary);margin:0 0 14px;max-width:70ch}
.ft-layers{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:10px}
.ft-layers div{background:var(--bg-item);border:1px solid var(--bg-item-border);border-radius:10px;padding:10px 12px;
 color:var(--text-secondary);font-size:.9rem}
.ft-layers b{display:block;color:var(--text-primary);margin-bottom:4px}
.ft-cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(300px,1fr));gap:12px}
.ft-card{background:var(--bg-card);border:1px solid var(--border-subtle);border-radius:12px;padding:14px 16px}
.ft-card h3{margin:0 0 4px;font-size:1.02rem}
.ft-card .ft-what{color:var(--text-secondary);margin:0 0 8px;font-size:.9rem}
.ft-card .ft-brings{margin:0 0 10px;line-height:1.45}
.ft-card dl{display:grid;grid-template-columns:auto 1fr;gap:4px 12px;margin:0;font-size:.85rem}
.ft-card dt{color:var(--text-muted)} .ft-card dd{margin:0;color:var(--text-secondary);overflow-wrap:anywhere}
#ft-panel a{color:var(--c-s1)}
#ft-panel table{width:100%;border-collapse:collapse;font-size:.9rem}
#ft-panel th,#ft-panel td{text-align:left;padding:8px 10px;border-bottom:1px solid var(--border-subtle);vertical-align:top}
#ft-panel thead th{color:var(--text-muted);font-weight:600}
"""

JS = """
(function(){
  var shell=document.querySelector('.app-shell'); if(!shell) return;
  var tabs=document.getElementById('ft-tabs'), panel=document.getElementById('ft-panel');
  function show(k){
    Array.prototype.forEach.call(shell.children,function(c){
      if(c.tagName==='HEADER'||c===tabs||c.tagName==='SCRIPT'||c.tagName==='STYLE') return;
      if(c===panel) c.hidden=(k!=='tools'); else c.hidden=(k==='tools');
    });
    tabs.querySelectorAll('button').forEach(function(b){b.setAttribute('aria-selected',b.dataset.k===k?'true':'false');});
  }
  tabs.addEventListener('click',function(ev){var b=ev.target.closest('button'); if(!b) return;
    history.replaceState(null,'',b.dataset.k==='tools'?'#tools':'#flow'); show(b.dataset.k);});
  show(location.hash==='#tools'?'tools':'flow');
})();
"""


def panel_html():
    out = ['<h2>Tools and repos</h2><p class="ft-sub">Every open-source library, data source and off-the-shelf '
           'tool the pipeline runs on, what each one adds to the analysis, where it is used, and what was '
           'considered and left out.</p><div class="ft-layers">'
           + "".join(f"<div><b>{e(a)}</b>{e(b)}</div>" for a, b in br.TOOL_LAYERS) + "</div>"]
    for gname, items in br.TOOL_GROUPS:
        cards = []
        for name, pk, what, brings, used, lic, url in items:
            ver = ""
            if pk:
                ver = f"<dt>Installed</dt><dd>{e(' / '.join(f'{n} {br.pkg_version(n)}' for n in pk[:1] if True))}</dd>"
                if len(pk) > 1 and pk[0] in ("pandas",):
                    ver = f"<dt>Installed</dt><dd>{e(' / '.join(f'{n} {br.pkg_version(n)}' for n in pk))}</dd>"
                if pk[0] == "PyPortfolioOpt":
                    ver = f"<dt>Installed</dt><dd>PyPortfolioOpt {e(br.pkg_version(*pk))}</dd>"
            cards.append(f'<article class="ft-card"><h3>{e(name)}</h3><p class="ft-what">{e(what)}</p>'
                         f'<p class="ft-brings">{e(brings)}</p><dl><dt>Used in</dt><dd>{e(used)}</dd>'
                         f'<dt>License</dt><dd>{e(lic)}</dd>{ver}<dt>Link</dt><dd><a href="{e(url)}" '
                         f'rel="noopener" target="_blank">{e(url.split("//", 1)[1])}</a></dd></dl></article>')
        out.append(f"<h2>{e(gname)}</h2><div class=\"ft-cards\">{''.join(cards)}</div>")
    rows = "".join(f'<tr><th scope="row">{e(n)}</th><td>{e(w)}</td><td><a href="{e(u)}" rel="noopener" '
                   f'target="_blank">{e(u.split("//", 1)[1])}</a></td></tr>' for n, w, u in br.TOOLS_NOT_USED)
    out.append('<h2>Considered and not used</h2><div style="overflow-x:auto"><table><thead><tr><th>Tool</th>'
               f'<th>Why not</th><th>Link</th></tr></thead><tbody>{rows}</tbody></table></div>')
    return "".join(out)


def put(doc, name, content, anchor_re, after=True):
    b, en = f"<!-- flowtools:begin {name} -->", f"<!-- flowtools:end {name} -->"
    block = f"{b}{content}{en}"
    if b in doc:
        return re.sub(re.escape(b) + r".*?" + re.escape(en), lambda m: block, doc, flags=re.S)
    m = re.search(anchor_re, doc, flags=re.S)
    if not m:
        raise SystemExit(f"anchor for {name} not found")
    i = m.end() if after else m.start()
    return doc[:i] + block + doc[i:]


def main():
    doc = FLOW.read_text(encoding="utf-8")
    doc = put(doc, "css", f"<style>{CSS}</style>", r"</head>", after=False)
    tabs = ('<nav id="ft-tabs" class="ft-tabs" role="tablist" aria-label="Views">'
            '<button type="button" role="tab" data-k="flow">System flow</button>'
            '<button type="button" role="tab" data-k="tools">Tools &amp; repos</button></nav>')
    doc = put(doc, "tabs", tabs, r'<div class="app-shell">.*?</header>')
    doc = put(doc, "panel", f'<section id="ft-panel" role="tabpanel" hidden>{panel_html()}</section>',
              r"(</div>\s*)(<script|</body>)", after=False) if "flowtools:begin panel" not in doc else \
        put(doc, "panel", f'<section id="ft-panel" role="tabpanel" hidden>{panel_html()}</section>', r"$")
    doc = put(doc, "js", f"<script>{JS}</script>", r"</body>", after=False)
    FLOW.write_text(doc, encoding="utf-8")
    print("system_flow.html: tools tab refreshed")


if __name__ == "__main__":
    main()
