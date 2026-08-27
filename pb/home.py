"""Built-in start page: bookmarks, recent history, keys — rendered by Chromium
so it gets the same hints/mouse handling as any site."""
from __future__ import annotations

import html


def home_html(store, cols: int) -> str:
    bms = store.bookmarks()[:24]
    hist = store.history(30)
    def li(url, title):
        t = html.escape(title or url)[:70]
        return f'<li><a href="{html.escape(url)}">{t}</a><span class="u">{html.escape(url)[:60]}</span></li>'
    bm = "".join(li(b["url"], b.get("title", "")) for b in bms) or "<li class='dim'>none yet — press m on a page</li>"
    hs = "".join(li(u, t) for u, t, _ in hist) or "<li class='dim'>empty</li>"
    return f"""<!doctype html><html><head><meta charset="utf-8"><title>pixelbrowse</title>
<style>
 body{{margin:0;padding:16px 24px;background:#14161c;color:#d7d9e0;font-family:monospace}}
 h1{{margin:0 0 4px;color:#f5c542;font-size:16px}} h2{{color:#8fbcff;font-size:13px;margin:16px 0 4px}}
 .wrap{{display:grid;grid-template-columns:1fr 1fr;gap:24px}}
 ul{{list-style:none;margin:0;padding:0}} li{{margin:0 0 2px;white-space:nowrap;overflow:hidden}}
 a{{color:#e8e8ff}} .u{{color:#6d7280;margin-left:8px}} .dim{{color:#6d7280}}
 .keys{{color:#9aa0ad}} .keys b{{color:#f5c542}}
 form{{margin:8px 0 0}} input{{background:#1f2230;color:#fff;border:1px solid #444;padding:4px 8px;width:60%}}
</style></head><body>
<h1>pixelbrowse</h1>
<div class="keys"><b>o</b> open URL · <b>f</b> follow link · <b>/</b> find · <b>t</b> new tab · <b>[ ]</b> switch tabs · <b>R</b> reader · <b>D</b> dark · <b>v</b> video · <b>?</b> all keys</div>
<form action="https://duckduckgo.com/html/" method="get"><input name="q" placeholder="search DuckDuckGo… (press i to type)"></form>
<div class="wrap"><div><h2>Bookmarks</h2><ul>{bm}</ul></div><div><h2>Recent</h2><ul>{hs}</ul></div></div>
</body></html>"""
