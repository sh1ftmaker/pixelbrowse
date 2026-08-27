"""Chromium side of pixelbrowse: page lifecycle, font normalisation, text/link/
form extraction, hints, find, reader & dark mode, and cell-grid composition.

One `Tab` == one Playwright page.  `Tab.render()` returns a `Frame` whose
`grid` is a list of rows of tui cells `(ch, fg, bg, attrs)` — the pixel layer
is half-block art, text cells are real characters — plus metadata the UI uses
(links, form fields, scroll position, focused element).
"""
from __future__ import annotations

import io
import re
import time
import unicodedata
from dataclasses import dataclass, field
from typing import Any

from PIL import Image

BOLD, UNDER, ITALIC, REVERSE, DIM = 1, 2, 4, 8, 16

CELL_W, CELL_H = 8, 16  # updated from terminal caps at startup

# --------------------------------------------------------------------------- JS
NORMALIZE_JS = r"""
([cw, ch, hideText, hideHl]) => {
  // dirty tracking: a MutationObserver flips __pbDirty; we clear it after a pass
  if (!window.__pbObs) {
    window.__pbDirty = true;
    window.__pbObs = new MutationObserver(muts => {
      for (const m of muts) {
        if (m.type === 'attributes' && m.attributeName && m.attributeName.startsWith('data-pb')) continue;
        if (m.target && m.target.id === '__pb_font') continue;
        window.__pbDirty = true; return;
      }
    });
    window.__pbObs.observe(document.documentElement, {childList: true, subtree: true, attributes: true, characterData: true});
  }
  // persistent layer styles (hide text / inline highlights) — cheap to (re)assert every call
  let hs = document.getElementById('__pb_hide');
  if (!hs) { hs = document.createElement('style'); hs.id = '__pb_hide'; (document.head || document.documentElement).appendChild(hs); }
  // -webkit-text-fill-color hides glyphs while computed `color` stays readable for the extractor
  const hideCss = (hideText ? `*:not(svg):not(svg *){-webkit-text-fill-color:transparent !important;text-shadow:none !important;text-decoration-color:transparent !important;caret-color:transparent !important;-webkit-text-stroke:0 !important} ::placeholder{-webkit-text-fill-color:transparent !important}` : '')
                + (hideHl ? `[data-pb-hl]{background:transparent !important;box-shadow:none !important}` : '');
  if (hs.textContent !== hideCss) hs.textContent = hideCss;
  if (!window.__pbDirty && document.getElementById('__pb_font')) return {skipped: true};
  window.__pbDirty = false;
  const cv = document.createElement('canvas').getContext('2d');
  cv.font = "100px 'Liberation Mono', 'DejaVu Sans Mono', monospace";
  const adv = cv.measureText('M').width / 100;
  const fs1 = cw / adv;
  const css = `*{font-family:'Liberation Mono','DejaVu Sans Mono',monospace !important;letter-spacing:0 !important;word-spacing:0 !important;text-transform:none !important;text-shadow:none !important}
::-webkit-scrollbar{display:none !important}`;
  let st = document.getElementById('__pb_font');
  if (!st) { st = document.createElement('style'); st.id = '__pb_font'; (document.head || document.documentElement).appendChild(st); }
  st.textContent = css;
  const els = [];
  (function collect(root) {
    let list; try { list = root.querySelectorAll('*'); } catch (e) { return; }
    for (const el of list) {
      els.push(el);
      if (el.shadowRoot) {
        if (!el.shadowRoot.querySelector('#__pb_font')) { const s2 = st.cloneNode(true); el.shadowRoot.appendChild(s2); }
        collect(el.shadowRoot);
      }
    }
  })(document.body || document.documentElement);
  let n = 0;
  for (const el of els) {
    try {
      if (!el.dataset || el.dataset.pbFs) continue;
      const cs = getComputedStyle(el);
      const fs = parseFloat(cs.fontSize);
      if (!fs) continue;
      const big = fs >= 20;
      el.style.setProperty('font-size', fs1 + 'px', 'important');
      el.style.setProperty('line-height', ch + 'px', 'important');
      el.dataset.pbFs = big ? '2' : '1';
      // tag inline elements that paint their own background (mark, highlighted spans)
      const bgc = cs.backgroundColor;
      if (bgc && bgc !== 'transparent' && !/^rgba\(.*,\s*0\)$/.test(bgc) && (cs.display.startsWith('inline') || el.tagName === 'MARK')) el.dataset.pbHl = '1';
      n++;
    } catch (e) {}
  }
  window.__pbDirty = false;   // our own style edits must not count as page mutations
  window.__pbCache = null;
  return {adv, fs1, n};
}
"""

EXTRACT_JS = r"""
([cw, ch, wantFields]) => {
  const vw = window.innerWidth, vh = window.innerHeight;
  const ae0 = document.activeElement;
  const editable0 = !!ae0 && (ae0.tagName === 'INPUT' || ae0.tagName === 'TEXTAREA' || ae0.isContentEditable || ae0.tagName === 'SELECT');
  const sx = window.scrollX, sy = window.scrollY;
  const M = vh;   // extra margin collected above/below so small scrolls are a pure translate
  const key = [vw, vh, wantFields, editable0].join('|');
  const C = window.__pbCache;
  if (C && !window.__pbDirty && C.key === key && C.ae === ae0 && Math.abs(sy - C.sy) <= M && sx === C.sx) {
    const dy = C.sy - sy;
    const shift = a => { const out = []; for (const w of a) { const y = w.y + dy; if (y + w.h >= 0 && y <= vh) out.push(Object.assign({}, w, {y})); } return out; };
    const shiftW = a => { const out = []; for (const w of a) { const y = w[1] + dy; if (y + w[3] >= 0 && y <= vh) { const c = w.slice(); c[1] = y; out.push(c); } } return out; };
    let caret = null;
    if (editable0) { const r = ae0.getBoundingClientRect(); caret = {x: r.left, y: r.top, w: r.width, h: r.height}; }
    return {words: shiftW(C.words), palette: C.palette, links: shift(C.links), fields: shift(C.fields), scrollY: sy, scrollX: sx, docH: document.documentElement.scrollHeight, vh, editable: editable0, caret, cached: true};
  }
  const words = [], links = [], fields = [];
  const palette = [], palIdx = new Map();
  const pal = c => { let i = palIdx.get(c); if (i === undefined) { i = palette.length; palette.push(c); palIdx.set(c, i); } return i; };
  const inWindow = r => !(r.bottom < -M || r.top > vh + M || r.right < 0 || r.left > vw || r.width === 0 || r.height === 0);
  const onScreen = r => !(r.bottom < 0 || r.top > vh);
  const hitCache = new Map();   // one elementFromPoint per (text node, line) instead of per word
  const occluded = (n, p, r) => {
    const k = (r.top | 0);
    let m = hitCache.get(n); if (!m) { m = new Map(); hitCache.set(n, m); }
    if (m.has(k)) return m.get(k);
    const hit = document.elementFromPoint(Math.min(vw - 1, r.left + Math.min(r.width, cw) / 2), Math.min(vh - 1, r.top + r.height / 2));
    const v = !hit || !p.contains(hit);
    m.set(k, v); return v;
  };
  const visible = r => !(r.bottom < 0 || r.top > vh || r.right < 0 || r.left > vw || r.width === 0 || r.height === 0);
  function walkText(root) {
    const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT, {
      acceptNode(n) {
        if (!n.nodeValue.trim()) return NodeFilter.FILTER_REJECT;
        const p = n.parentElement; if (!p) return NodeFilter.FILTER_REJECT;
        const tag = p.tagName;
        if (tag === 'SCRIPT' || tag === 'STYLE' || tag === 'NOSCRIPT' || tag === 'TEMPLATE' || tag === 'TITLE') return NodeFilter.FILTER_REJECT;
        const cs = getComputedStyle(p);
        if (cs.visibility === 'hidden' || cs.display === 'none' || parseFloat(cs.opacity) === 0 || parseFloat(cs.fontSize) < 4) return NodeFilter.FILTER_REJECT;
        return NodeFilter.FILTER_ACCEPT;
      }});
    const range = document.createRange();
    let n;
    while ((n = walker.nextNode())) {
      const p = n.parentElement, cs = getComputedStyle(p);
      const color = cs.color, italic = cs.fontStyle === 'italic';
      // inline highlight (mark / span with its own background) vs. the enclosing block's background
      let hl = false, blockBg = null;
      for (let e = p; e && e !== document.documentElement; e = e.parentElement) {
        const ecs = getComputedStyle(e); const bgc = ecs.backgroundColor;
        const opaque = bgc && bgc !== 'transparent' && !/rgba\(\s*\d+,\s*\d+,\s*\d+,\s*0\)/.test(bgc);
        const inline = ecs.display.startsWith('inline') || e.tagName === 'MARK';
        if (opaque && inline && !blockBg) { hl = true; continue; }
        if (opaque && !inline) { blockBg = bgc; break; }
      }
      if (!blockBg) { const bb = getComputedStyle(document.body).backgroundColor; blockBg = (bb && bb !== 'transparent' && !/^rgba\(.*,\s*0\)$/.test(bb)) ? bb : 'rgb(255,255,255)'; }
      const bold = parseInt(cs.fontWeight) >= 600 || p.closest('[data-pb-fs="2"]') !== null || /^H[1-6]$/.test(p.tagName) || p.closest('h1,h2,h3') !== null;
      const a = p.closest('a[href]');
      const s = n.nodeValue; const re = /\S+/g; let m;
      while ((m = re.exec(s))) {
        range.setStart(n, m.index); range.setEnd(n, m.index + m[0].length);
        const rects = range.getClientRects();
        if (!rects.length) continue;
        const total = m[0].length; let used = 0;
        const full = range.getBoundingClientRect().width || 1;
        for (let i = 0; i < rects.length; i++) {
          const r = rects[i];
          if (!inWindow(r)) { continue; }
          if (onScreen(r) && occluded(n, p, r)) continue;
          let cnt = (i === rects.length - 1) ? total - used : Math.max(1, Math.round(total * r.width / full));
          cnt = Math.min(cnt, total - used);
          words.push([r.left, r.top, r.width, r.height, m[0].substr(used, cnt), pal(color), (bold ? 1 : 0) | (italic ? 2 : 0) | (a ? 4 : 0) | (hl ? 8 : 0), pal(blockBg)]);
          used += cnt;
        }
      }
    }
  }
  walkText(document.body || document.documentElement);
  // shadow roots (YouTube etc.) — text inside them is invisible to the main walker
  (function shadows(root) {
    let list; try { list = root.querySelectorAll('*'); } catch (e) { return; }
    for (const el of list) if (el.shadowRoot) { walkText(el.shadowRoot); shadows(el.shadowRoot); }
  })(document.body || document.documentElement);

  const clickable = 'a[href], button, [role="button"], [role="link"], [role="tab"], [role="menuitem"], input[type="submit"], input[type="button"], summary, [onclick], select';
  document.querySelectorAll(clickable).forEach(a => {
    const r = a.getBoundingClientRect();
    if (!inWindow(r)) return;
    const cs = getComputedStyle(a); if (cs.visibility === 'hidden' || cs.display === 'none') return;
    if (onScreen(r)) {
      const hit = document.elementFromPoint(Math.min(vw - 1, r.left + Math.min(r.width / 2, 6)), Math.min(vh - 1, r.top + r.height / 2));
      if (!hit || !(a.contains(hit) || hit.contains(a))) return;
    }
    links.push({x: r.left, y: r.top, w: r.width, h: r.height, href: a.href || '', text: (a.innerText || a.getAttribute('aria-label') || a.title || '').trim().slice(0, 80)});
  });
  if (wantFields) {
    document.querySelectorAll('input:not([type=hidden]):not([type=submit]):not([type=button]):not([type=checkbox]):not([type=radio]), textarea, [contenteditable="true"], select').forEach(el => {
      const r = el.getBoundingClientRect();
      if (!inWindow(r)) return;
      const cs = getComputedStyle(el); if (cs.visibility === 'hidden' || cs.display === 'none') return;
      const val = el.tagName === 'SELECT' ? (el.selectedOptions[0] ? el.selectedOptions[0].text : '') : (el.value !== undefined ? el.value : el.innerText);
      fields.push({x: r.left, y: r.top, w: r.width, h: r.height, value: val || '', placeholder: el.placeholder || el.getAttribute('aria-label') || '', focused: document.activeElement === el, type: el.type || el.tagName.toLowerCase(), c: cs.color, bg: cs.backgroundColor});
    });
  }
  const ae = document.activeElement;
  const editable = !!ae && (ae.tagName === 'INPUT' || ae.tagName === 'TEXTAREA' || ae.isContentEditable || ae.tagName === 'SELECT');
  let caret = null;
  if (editable) { const r = ae.getBoundingClientRect(); caret = {x: r.left, y: r.top, w: r.width, h: r.height}; }
  window.__pbCache = {key, ae, sx, sy, words, palette, links, fields};
  window.__pbDirty = false;
  const clip = a => a.filter(w => w.y + w.h >= 0 && w.y <= vh);
  return {words: words.filter(w => w[1] + w[3] >= 0 && w[1] <= vh), palette, links: clip(links), fields: clip(fields), scrollY: sy, scrollX: sx, docH: document.documentElement.scrollHeight, vh, editable, caret, cached: false};
}
"""

HIDE_TEXT_CSS = ("*{color:transparent !important;text-shadow:none !important;-webkit-text-fill-color:transparent !important;"
                 "caret-color:transparent !important} ::placeholder{color:transparent !important}")
HIDE_HL_CSS = "[data-pb-hl]{background:transparent !important;box-shadow:none !important}"

READER_JS = r"""
() => {
  if (document.getElementById('__pb_reader')) return false;
  const cands = [...document.querySelectorAll('article, main, [role=main], #content, .content, .post, .entry, body')];
  const score = el => { let t = 0; el.querySelectorAll('p').forEach(p => t += p.innerText.length); return t; };
  let best = null, bs = -1;
  for (const c of cands) { const s = score(c); if (s > bs) { bs = s; best = c; } }
  if (!best) return false;
  const title = document.title;
  const clone = best.cloneNode(true);
  clone.querySelectorAll('script,style,nav,aside,iframe,form,button,[role=navigation],[role=banner],[role=complementary],.sidebar,.nav,.menu,.ad,.ads,.share,.comments').forEach(e => e.remove());
  const wrap = document.createElement('div'); wrap.id = '__pb_reader';
  wrap.innerHTML = `<h1>${title}</h1>`; wrap.appendChild(clone);
  wrap.style.cssText = 'max-width:88ch;margin:0 auto;padding:16px;background:#fbf8f2;color:#222;min-height:100vh';
  document.querySelectorAll('body > *').forEach(e => { e.dataset.pbHidden = e.style.display || ''; e.style.setProperty('display', 'none', 'important'); });
  document.body.appendChild(wrap);
  document.body.style.background = '#fbf8f2';
  window.scrollTo(0, 0);
  return true;
}
"""

DARK_CSS = ("html{background:#111 !important;filter:invert(0.92) hue-rotate(180deg) !important}"
            "img,video,canvas,picture,svg,[style*='background-image']{filter:invert(1) hue-rotate(180deg) !important}")

FIND_JS = r"""
([q, backwards]) => {
  if (!q) { window.getSelection().removeAllRanges(); return {found: false, rects: []}; }
  const ok = window.find(q, false, backwards, true, false, false, false);
  const sel = window.getSelection(); const rects = [];
  if (ok && sel.rangeCount) {
    for (const r of sel.getRangeAt(0).getClientRects()) rects.push({x: r.left, y: r.top, w: r.width, h: r.height});
    const el = sel.anchorNode && sel.anchorNode.parentElement; if (el) el.scrollIntoView({block: 'center'});
  }
  return {found: ok, rects};
}
"""

# ------------------------------------------------------------------ helpers
def parse_rgb(s: str | None) -> tuple[tuple[int, int, int], float]:
    m = re.findall(r"[\d.]+", s or "")
    if len(m) >= 3:
        return tuple(int(float(v)) for v in m[:3]), (float(m[3]) if len(m) > 3 else 1.0)
    return (0, 0, 0), 1.0

def lum(c) -> float:
    return 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2]

def contrast_fix(fg, bg):
    if abs(lum(fg) - lum(bg)) >= 90:
        return fg
    return (255, 255, 255) if lum(bg) < 128 else (0, 0, 0)

def cwidth(ch: str) -> int:
    if unicodedata.combining(ch):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1

HINT_CHARS = "asdfghjklqwertyuiopzxcvbnm"

ZWSP = "\u200b"

def defang_url(text: str) -> str:
    """Insert a zero-width space after '://' and before '.' in www-style hosts so the
    hosting terminal (xterm.js, iTerm…) does not turn the text into a clickable link
    that would open the user's *other* browser.  Width is unchanged."""
    if "://" in text:
        text = text.replace("://", ":/" + ZWSP + "/")
    elif text.startswith("www."):
        text = "www" + ZWSP + text[3:]
    return text

def hint_labels(n: int, chars: str = HINT_CHARS) -> list[str]:
    """Shortest fixed-length labels over `chars` that can address n links."""
    k = len(chars)
    L = 1
    while k ** L < n:
        L += 1
    out = []
    for i in range(n):
        lab, v = "", i
        for _ in range(L):
            lab = chars[v % k] + lab; v //= k
        out.append(lab)
    return out

# ------------------------------------------------------------------ frame
@dataclass
class Frame:
    cols: int
    rows: int
    grid: list[list[tuple]] = field(default_factory=list)
    text_mask: list[bytearray] = field(default_factory=list)
    words: list[dict] = field(default_factory=list)
    links: list[dict] = field(default_factory=list)
    fields: list[dict] = field(default_factory=list)
    scroll_y: float = 0
    doc_h: float = 1
    vh: float = 1
    editable: bool = False
    caret: dict | None = None
    image: Image.Image | None = None   # the text-hidden page image (for kitty/sixel backends)

    def __post_init__(self):
        if not self.grid:
            blank = ("▀", (0, 0, 0), (0, 0, 0), 0)
            self.grid = [[blank] * self.cols for _ in range(self.rows)]
            self.text_mask = [bytearray(self.cols) for _ in range(self.rows)]

    # --- pixel layer
    def paint_pixels(self, img: Image.Image, halfblock_rows=None) -> None:
        self.image = img
        if halfblock_rows is not None:
            rows = halfblock_rows(img, self.cols, self.rows)
            for r in range(self.rows):
                self.grid[r] = [("▀", t, b, 0) for (t, b) in rows[r]]
            return
        small = img.convert("RGB").resize((self.cols, self.rows * 2), Image.BOX)
        raw = small.tobytes(); w = self.cols
        for r in range(self.rows):
            top = raw[(2 * r) * w * 3:(2 * r + 1) * w * 3]
            bot = raw[(2 * r + 1) * w * 3:(2 * r + 2) * w * 3]
            self.grid[r] = [("▀", (top[3 * c], top[3 * c + 1], top[3 * c + 2]),
                             (bot[3 * c], bot[3 * c + 1], bot[3 * c + 2]), 0) for c in range(w)]

    def cell_bg(self, r: int, c: int) -> tuple[int, int, int]:
        cell = self.grid[r][c]
        if self.text_mask[r][c]:
            return cell[2]
        t, b = cell[1], cell[2]
        return ((t[0] + b[0]) // 2, (t[1] + b[1]) // 2, (t[2] + b[2]) // 2)

    def put(self, r: int, c: int, ch: str, fg, bg=None, attrs: int = 0) -> None:
        if not (0 <= r < self.rows and 0 <= c < self.cols):
            return
        bg = bg if bg is not None else self.cell_bg(r, c)
        self.grid[r][c] = (ch, contrast_fix(fg, bg), bg, attrs)
        self.text_mask[r][c] = 1

    def row_of(self, y: float, h: float) -> int:
        return int((y + h / 2) // CELL_H)

    # --- text layer
    strip_highlights = True

    def place_words(self, words: list[dict], no_bg: bool = False) -> None:
        last_right: dict[int, float] = {}
        words = sorted(words, key=lambda w: (self.row_of(w["y"], w["h"]), w["x"]))
        for w in words:
            text = w["t"]
            if not text:
                continue
            col = int(round(w["x"] / CELL_W))
            row = self.row_of(w["y"], w["h"])
            if not (0 <= row < self.rows):
                continue
            fg, alpha = parse_rgb(w["c"])
            if alpha < 0.15:
                continue
            need = sum(cwidth(ch) for ch in text)
            want_gap = w["x"] - last_right.get(row, -1e9) >= CELL_W * 0.5
            start = None
            mask = self.text_mask[row]
            for shift in range(0, 6):
                s = col + shift
                if s + need > self.cols:
                    break
                if not any(mask[s:s + need]) and (not want_gap or s == 0 or not mask[s - 1]):
                    start = s
                    break
            if start is None:
                start = col
            last_right[row] = max(last_right.get(row, -1e9), w["x"] + w["w"])
            attrs = (BOLD if w.get("b") else 0) | (UNDER if w.get("link") else 0) | (ITALIC if w.get("i") else 0)
            hl_bg = None
            if self.strip_highlights and w.get("hl"):
                hl_bg, a = parse_rgb(w.get("bbg"))
                if a < 0.2:
                    hl_bg = None
            text = defang_url(text)
            c = start
            last_c = None
            for ch in text:
                wd = cwidth(ch)
                if wd == 0:
                    if last_c is not None:   # zero-width char rides along in the previous cell
                        pc = self.grid[row][last_c]
                        self.grid[row][last_c] = (pc[0] + ch, pc[1], pc[2], pc[3])
                    continue
                if c + wd > self.cols:
                    break
                self.put(row, c, ch, fg, hl_bg, attrs)
                last_c = c
                if wd == 2 and c + 1 < self.cols:
                    self.grid[row][c + 1] = ("", self.grid[row][c][1], self.grid[row][c][2], attrs)
                    self.text_mask[row][c + 1] = 1
                c += wd

    def place_fields(self, fields: list[dict]) -> None:
        """Draw form inputs: value (or dim placeholder) inside a reverse-video box."""
        for f in fields:
            row = self.row_of(f["y"], f["h"])
            c0 = int(round(f["x"] / CELL_W)); c1 = min(self.cols, int((f["x"] + f["w"]) // CELL_W))
            if not (0 <= row < self.rows) or c1 <= c0:
                continue
            txt = f["value"] or f["placeholder"]
            dim = not f["value"]
            bg, _ = parse_rgb(f.get("bg"))
            if _ < 0.2:
                bg = (245, 245, 245)
            fg, _ = parse_rgb(f.get("c"))
            width = c1 - c0
            shown = txt[-(width - 1):] if f["focused"] and len(txt) >= width else txt[:width - 1]
            for i in range(width):
                ch = shown[i] if i < len(shown) else " "
                self.put(row, c0 + i, ch, fg, bg, (DIM if dim else 0) | (UNDER if f["focused"] else 0))

    def overlay(self, row: int, col: int, s: str, fg=(0, 0, 0), bg=(255, 220, 0), attrs: int = BOLD) -> None:
        for i, ch in enumerate(s):
            if 0 <= row < self.rows and 0 <= col + i < self.cols:
                self.grid[row][col + i] = (ch, fg, bg, attrs)
                self.text_mask[row][col + i] = 1

    def highlight_rects(self, rects: list[dict], bg=(255, 240, 80)) -> None:
        for r in rects:
            row = self.row_of(r["y"], r["h"])
            c0 = int(round(r["x"] / CELL_W)); c1 = max(c0 + 1, int(round((r["x"] + r["w"]) / CELL_W)))
            for c in range(c0, min(c1, self.cols)):
                if 0 <= row < self.rows:
                    ch, fg, _, attrs = self.grid[row][c]
                    if not self.text_mask[row][c]:
                        ch = " "
                    self.grid[row][c] = (ch, (0, 0, 0), bg, attrs | BOLD)
                    self.text_mask[row][c] = 1

# ------------------------------------------------------------------ browser
class Tab:
    """One page.  All Playwright calls happen on the caller's thread."""

    def __init__(self, browser: "Engine", page):
        self.engine = browser
        self.page = page
        self.title = ""
        self.display_url = ""
        self.loading = False
        self.error: str | None = None
        self.reader = False
        self.dark = False
        self.zoom = 1.0
        self.find_query = ""
        self.find_rects: list[dict] = []
        self._dark_tag = None
        page.on("load", lambda _: self._on_load())
        page.on("domcontentloaded", lambda _: self._on_dom())
        page.on("framenavigated", lambda fr: self._on_nav(fr))

    # --- events (dispatcher thread: only set flags)
    def _on_load(self):
        self.loading = False
    def _on_dom(self):
        self.loading = False
    def _on_nav(self, fr):
        if fr == self.page.main_frame:
            self.reader = False
            self._dark_tag = None

    @property
    def url(self) -> str:
        try:
            return self.page.url
        except Exception:
            return ""

    # --- navigation
    def goto(self, url: str) -> str | None:
        self.error = None
        self.loading = True
        try:
            self.page.goto(url, wait_until="commit", timeout=30000)
        except Exception as e:
            self.loading = False
            self.error = str(e).splitlines()[0][:120]
            return self.error
        return None

    def settle(self, timeout: float = 0.6) -> None:
        """Give the page a moment to lay out after navigation; never block long."""
        try:
            self.page.wait_for_load_state("domcontentloaded", timeout=int(timeout * 1000))
        except Exception:
            pass

    def back(self) -> bool:
        try:
            return self.page.go_back(wait_until="commit", timeout=15000) is not None
        except Exception:
            return False

    def forward(self) -> bool:
        try:
            return self.page.go_forward(wait_until="commit", timeout=15000) is not None
        except Exception:
            return False

    def reload(self) -> None:
        try:
            self.page.reload(wait_until="commit", timeout=30000)
        except Exception as e:
            self.error = str(e)[:120]

    def stop(self) -> None:
        try:
            self.page.evaluate("window.stop()")
        except Exception:
            pass

    # --- viewport / scroll / zoom
    def scroll_by(self, dy_cells: int, dx_cells: int = 0) -> None:
        try:
            self.page.evaluate("([dx, dy]) => window.scrollBy(dx, dy)", [dx_cells * CELL_W, dy_cells * CELL_H])
        except Exception:
            pass

    def scroll_to(self, y: float | str) -> None:
        try:
            if y == "end":
                self.page.evaluate("window.scrollTo(0, document.documentElement.scrollHeight)")
            else:
                self.page.evaluate("y => window.scrollTo(0, y)", y)
        except Exception:
            pass

    def set_zoom(self, z: float) -> None:
        self.zoom = max(0.3, min(3.0, z))
        try:
            self.page.evaluate("z => { document.documentElement.style.zoom = z; }", self.zoom)
        except Exception:
            pass

    # --- modes
    def toggle_reader(self) -> bool:
        if self.reader:
            self.reload(); self.reader = False
            return False
        try:
            self.reader = bool(self.page.evaluate(READER_JS))
        except Exception:
            self.reader = False
        return self.reader

    def toggle_dark(self) -> bool:
        self.dark = not self.dark
        try:
            self.page.emulate_media(color_scheme="dark" if self.dark else "light")
            if self.dark:
                self._dark_tag = self.page.add_style_tag(content=DARK_CSS)
            elif self._dark_tag is not None:
                self.page.evaluate("el => el.remove()", self._dark_tag); self._dark_tag = None
        except Exception:
            pass
        return self.dark

    # --- interaction
    def click_cell(self, col: int, row: int, button: str = "left") -> None:
        try:
            self.page.mouse.click(col * CELL_W + CELL_W / 2, row * CELL_H + CELL_H / 2, button=button)
        except Exception:
            pass

    def click_link(self, link: dict) -> None:
        try:
            self.page.mouse.click(link["x"] + min(link["w"] / 2, 6), link["y"] + link["h"] / 2)
        except Exception:
            pass

    def type_key(self, key_name: str, text: str | None) -> None:
        """Forward a key to the focused element."""
        m = {"enter": "Enter", "backspace": "Backspace", "delete": "Delete", "tab": "Tab", "up": "ArrowUp",
             "down": "ArrowDown", "left": "ArrowLeft", "right": "ArrowRight", "home": "Home", "end": "End",
             "space": " ", "esc": "Escape"}
        try:
            if text and len(text) == 1 and key_name not in m:
                self.page.keyboard.type(text)
            elif key_name in m:
                self.page.keyboard.press(m[key_name])
        except Exception:
            pass

    def blur(self) -> None:
        try:
            self.page.evaluate("document.activeElement && document.activeElement.blur()")
        except Exception:
            pass

    def find(self, q: str, backwards: bool = False) -> bool:
        self.find_query = q
        try:
            res = self.page.evaluate(FIND_JS, [q, backwards])
            self.find_rects = res.get("rects", [])
            return bool(res.get("found"))
        except Exception:
            self.find_rects = []
            return False

    # --- rendering
    def frames(self):
        out = []
        for fr in self.page.frames:
            try:
                if fr == self.page.main_frame:
                    out.append((fr, (0.0, 0.0))); continue
                fe = fr.frame_element(); box = fe.bounding_box()
                if not box or box["width"] < CELL_W or box["height"] < CELL_H:
                    continue
                out.append((fr, (box["x"], box["y"])))
            except Exception:
                pass
        return out

    hide_text = True   # text is drawn by us, so the page keeps its text transparent permanently

    def normalize(self, frames=None) -> None:
        for fr, _ in (frames or self.frames()):
            try:
                fr.evaluate(NORMALIZE_JS, [CELL_W, CELL_H, Tab.hide_text, Frame.strip_highlights])
            except Exception:
                pass

    def screenshot_textless(self, frames=None) -> Image.Image:
        """Page pixels without text.  The text-hiding style is persistent (see
        NORMALIZE_JS), so this is a plain screenshot."""
        png = self.page.screenshot(type="jpeg", quality=80)
        return Image.open(io.BytesIO(png)).convert("RGB")

    def extract(self, frames=None, want_fields: bool = True) -> dict:
        frames = frames or self.frames()
        words, links, fields = [], [], []
        data: dict[str, Any] = {"scrollY": 0, "docH": 1, "vh": 1, "editable": False, "caret": None}
        for fr, (ox, oy) in frames:
            try:
                d = fr.evaluate(EXTRACT_JS, [CELL_W, CELL_H, want_fields])
            except Exception:
                continue
            pal = d.get("palette", [])
            d["words"] = [{"x": a[0], "y": a[1], "w": a[2], "h": a[3], "t": a[4], "c": pal[a[5]],
                           "b": bool(a[6] & 1), "i": bool(a[6] & 2), "link": bool(a[6] & 4), "hl": bool(a[6] & 8),
                           "bbg": pal[a[7]]} for a in d["words"]]
            for lst in (d["words"], d["links"], d["fields"]):
                for w in lst:
                    w["x"] += ox; w["y"] += oy
            words += d["words"]; links += d["links"]; fields += d["fields"]
            if fr == self.page.main_frame:
                data = d
            elif d.get("editable") and d.get("caret"):
                data["editable"] = True
                data["caret"] = {**d["caret"], "x": d["caret"]["x"] + ox, "y": d["caret"]["y"] + oy}
        data["words"], data["links"], data["fields"] = words, links, fields
        return data

    def render(self, cols: int, rows: int, image: Image.Image | None = None, halfblock_rows=None,
               no_bg: bool = False, want_fields: bool = True) -> Frame:
        """Compose a Frame.  `image` lets the caller supply a screencast frame
        (already text-hidden or not) instead of taking a screenshot."""
        f = Frame(cols, rows)
        frames = self.frames()
        self.normalize(frames)
        img = image if image is not None else self.screenshot_textless(frames)
        f.paint_pixels(img, halfblock_rows)
        d = self.extract(frames, want_fields)
        vw, vh = cols * CELL_W, rows * CELL_H
        f.words = [w for w in d["words"] if 0 <= w["y"] < vh and w["x"] < vw]
        seen = set(); f.links = []
        for l in sorted((l for l in d["links"] if 0 <= l["y"] < vh and l["x"] < vw), key=lambda l: (l["y"], l["x"])):
            key = (f.row_of(l["y"], l["h"]), int(l["x"] // CELL_W))
            if key in seen:
                continue
            seen.add(key); f.links.append(l)
        f.fields = [x for x in d["fields"] if 0 <= x["y"] < vh and x["x"] < vw]
        f.scroll_y, f.doc_h, f.vh = d["scrollY"], d["docH"], d["vh"]
        f.editable, f.caret = d["editable"], d["caret"]
        f.place_words(f.words, no_bg)
        f.place_fields(f.fields)
        if self.find_rects:
            f.highlight_rects(self.find_rects)
        try:
            self.title = self.page.title()
        except Exception:
            pass
        return f


class Engine:
    """Owns the Playwright browser and its tabs."""

    def __init__(self, cols: int, rows: int, chromium: str | None = None, dark: bool = False,
                 autoplay: bool = True):
        from playwright.sync_api import sync_playwright
        self.pw = sync_playwright().start()
        args = ["--disable-gpu", "--hide-scrollbars", "--force-device-scale-factor=1", "--mute-audio",
                "--disable-features=TranslateUI", "--no-first-run"]
        if autoplay:
            args.append("--autoplay-policy=no-user-gesture-required")
        kw = {"headless": True, "args": args}
        if chromium:
            kw["executable_path"] = chromium
        try:
            self.br = self.pw.chromium.launch(**kw)
        except Exception:
            kw["executable_path"] = "/usr/bin/chromium"
            self.br = self.pw.chromium.launch(**kw)
        self.cols, self.rows = cols, rows
        self.ctx = self.br.new_context(
            viewport={"width": cols * CELL_W, "height": rows * CELL_H}, device_scale_factor=1,
            color_scheme="dark" if dark else "light",
            user_agent="Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0 Safari/537.36 pixelbrowse/0.2")
        self.ctx.set_default_timeout(20000)
        self.tabs: list[Tab] = []
        self.ctx.on("page", self._adopt_page)   # target=_blank etc.

    def _adopt_page(self, page):
        if not any(t.page == page for t in self.tabs):
            self.tabs.append(Tab(self, page))

    def new_tab(self, url: str | None = None) -> Tab:
        page = self.ctx.new_page()
        tab = next((t for t in self.tabs if t.page == page), None) or Tab(self, page)
        if tab not in self.tabs:
            self.tabs.append(tab)
        if url:
            tab.goto(url)
        return tab

    def close_tab(self, tab: Tab) -> None:
        try:
            tab.page.close()
        except Exception:
            pass
        if tab in self.tabs:
            self.tabs.remove(tab)

    def resize(self, cols: int, rows: int) -> None:
        self.cols, self.rows = cols, rows
        for t in self.tabs:
            try:
                t.page.set_viewport_size({"width": cols * CELL_W, "height": rows * CELL_H})
            except Exception:
                pass

    def close(self) -> None:
        try:
            self.br.close(); self.pw.stop()
        except Exception:
            pass
