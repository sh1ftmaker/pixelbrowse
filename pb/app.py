"""pixelbrowse application: event loop, modes, keymap, tabs, status bar.

Keys (normal mode)
  j/k ↓/↑ scroll · d/u half page · space/PgDn PgUp · gg/G top/bottom · h/l ←/→ horizontal
  f hints (follow) · F hints (new tab) · o open URL · O edit current URL · t new tab
  [ ] prev/next tab · w close tab · H/L back/forward · r reload · x stop
  / find · n/N next/prev match · R reader mode · D dark mode · + - zoom · 0 reset zoom
  i insert (focus first field) · Esc leave insert/hints/find · m bookmark · M bookmarks
  v video: play/pause + audio · , . seek ∓10s · s screenshot (PNG) · y yank URL (OSC52)
  : command line · ? help · q quit
Mouse/touch: tap = click, drag = scroll, wheel, right-click = back  (:mouse shows whether events arrive)
"""
from __future__ import annotations

import base64
import os
import sys
import time
from dataclasses import dataclass

from PIL import Image

from . import engine, gfx, tui
from .engine import BOLD, DIM, REVERSE, UNDER, Tab

HELP = __doc__

@dataclass
class VideoState:
    on: bool = False
    cast: object = None
    audio: object = None
    audio_started: float = 0.0
    fps: float = 0.0
    last_text: float = 0.0
    words_frame: engine.Frame | None = None


class App:
    def __init__(self, urls: list[str], args):
        self.args = args
        self.caps = gfx.detect()
        if args.cell:
            cw, ch = (int(v) for v in args.cell.lower().split("x"))
        else:
            cw, ch = (self.caps.cell_w, self.caps.cell_h) if 4 <= self.caps.cell_w <= 30 and 8 <= self.caps.cell_h <= 60 else (8, 16)
        engine.CELL_W, engine.CELL_H = cw, ch
        # Pixel protocols are opt-in: detection inside tmux / web terminals is unreliable
        # (a false "kitty" answer leaves the page black with only text cells drawn).
        self.detected_mode = gfx.best_mode(self.caps)
        self.gfx_mode = args.gfx or os.environ.get("PB_GFX") or "half"
        if self.gfx_mode not in ("kitty", "sixel", "iterm", "half"):
            self.gfx_mode = "half"
        self.store = tui.Store()
        self.term: tui.Terminal | None = None
        self.painter: tui.Painter | None = None
        self.cols, self.rows = 80, 24
        self.eng: engine.Engine | None = None
        self.tab: Tab | None = None
        self.mode = "normal"          # normal | hint | insert
        self.hint_buf = ""
        self.hint_new_tab = False
        self.pending_g = False
        self.message = ""
        self.message_until = 0.0
        self.dirty = True
        self.last_frame: engine.Frame | None = None
        self.video = VideoState()
        self.spinner = tui.Spinner()
        self.help_visible = False
        self.kitty_id = 1
        self.start_urls = urls
        self.cast = None
        self.cast_tab = None
        self.last_nudge = 0.0
        self.press: tuple | None = None
        self.dragged = 0
        self.last_mouse = None
        self.mouse_debug = False

    # ------------------------------------------------------------ helpers
    def say(self, msg: str, secs: float = 3.0) -> None:
        self.message, self.message_until = msg, time.time() + secs
        self.dirty = True

    def page_rows(self) -> int:
        return max(4, self.rows - 2)

    KEYBARS = {
        "normal": [("f", "links"), ("o", "url"), ("t", "tab"), ("[ ]", "tabs"), ("w", "close"), ("H L", "back/fwd"),
                   ("j k ␣", "scroll"), ("/", "find"), ("i", "type"), ("R", "reader"), ("D", "dark"), ("v", "video"),
                   ("m", "bookmark"), ("r", "reload"), ("+ -", "zoom"), (":", "cmd"), ("?", "help"), ("q", "quit")],
        "hint":   [("a-z", "type the label"), ("Esc", "cancel")],
        "insert": [("type", "into the field"), ("Tab", "next field"), ("Enter", "submit"), ("Esc", "leave insert mode")],
    }

    def keybar_cells(self) -> list[tuple]:
        bg = (30, 32, 40)
        cells: list[tuple] = []
        def add(txt, fg, attrs=0):
            for ch in txt:
                if len(cells) < self.cols:
                    cells.append((ch, fg, bg, attrs))
        add(" ", (0, 0, 0))
        for key, desc in self.KEYBARS[self.mode]:
            if len(cells) + len(key) + len(desc) + 3 > self.cols:
                break
            add(key, (255, 215, 90), BOLD); add(" " + desc + "  ", (170, 175, 190))
        while len(cells) < self.cols:
            cells.append((" ", (0, 0, 0), bg, 0))
        return cells

    def open_url(self, url: str, new_tab: bool = False) -> None:
        url = normalize_url(url)
        if new_tab or self.tab is None:
            self.tab = self.eng.new_tab(None)
        else:
            self.leave_video()
        if url in ("about:blank", "about:home", "pb:home"):
            self.show_home()
        else:
            self.tab.goto(url)
        self.dirty = True

    def show_home(self) -> None:
        from .home import home_html
        try:
            self.tab.page.set_content(home_html(self.store, self.cols), wait_until="domcontentloaded")
            self.tab.display_url = "pb:home"
        except Exception:
            pass

    def switch_tab(self, delta: int) -> None:
        tabs = self.eng.tabs
        if not tabs:
            return
        i = tabs.index(self.tab) if self.tab in tabs else 0
        self.leave_video()
        self.tab = tabs[(i + delta) % len(tabs)]
        self.dirty = True

    def close_tab(self) -> None:
        self.leave_video()
        self.eng.close_tab(self.tab)
        if not self.eng.tabs:
            self.open_url("about:home", new_tab=True)
        self.tab = self.eng.tabs[-1]
        self.dirty = True

    # ------------------------------------------------------------ video
    def toggle_video(self) -> None:
        from . import live
        if self.video.on:
            try:
                live.video_control(self.tab.page, "pause")
            except Exception:
                pass
            self.leave_video()
            self.say("video paused")
            return
        rect = None
        try:
            rect = live.video_rect(self.tab.page)
        except Exception:
            pass
        if not rect:
            self.say("no <video> on this page")
            return
        try:
            live.video_control(self.tab.page, "play")
        except Exception:
            pass
        cast = self.ensure_cast()
        if cast is None:
            self.say("screencast unavailable"); return
        self.video.cast = cast
        self.video.on = True
        if not self.args.no_audio:
            try:
                self.video.audio = live.Audio(self.tab.url)
                self.video.audio.start()
                self.video.audio_started = time.time()
            except Exception as e:
                self.video.audio = None
                self.say(f"audio unavailable: {e}")
        self.say("video: playing (v pause, , . seek)")

    def leave_video(self) -> None:
        if self.video.audio is not None:
            try:
                self.video.audio.stop()
            except Exception:
                pass
        self.video = VideoState()
        self.dirty = True

    def seek(self, secs: float) -> None:
        from . import live
        try:
            live.video_control(self.tab.page, f"seek{'+' if secs > 0 else '-'}{abs(int(secs))}")
        except Exception:
            pass
        if self.video.audio is not None:
            t = None
            try:
                t = live.get_video_time(self.tab.page)
            except Exception:
                pass
            if t is not None:
                try:
                    self.video.audio.seek(t, absolute=True)
                except Exception:
                    pass

    # ------------------------------------------------------------ rendering
    # ---- screencast as the pixel source for every frame (cheap, damage-driven)
    def ensure_cast(self):
        from . import live
        if self.cast_tab is not self.tab or self.cast is None:
            self.drop_cast()
            try:
                self.cast = live.Screencast(self.tab.page, self.cols * engine.CELL_W, self.page_rows() * engine.CELL_H,
                                            fps_cap=max(15, self.args.fps), fmt="jpeg", quality=80)
                self.cast.start()
                self.cast_tab = self.tab
            except Exception:
                self.cast = None
        return self.cast

    def drop_cast(self):
        if self.cast is not None:
            try:
                self.cast.stop()
            except Exception:
                pass
        self.cast = None; self.cast_tab = None

    def fresh_pixels(self, wait: float = 0.15):
        """Latest screencast frame; nudge Chromium and pump briefly so a frame
        reflecting the newest state arrives.  Falls back to a screenshot."""
        cast = self.ensure_cast()
        if cast is None:
            return None
        try:
            cast.nudge()
            got = cast.wait(wait) or cast.latest()
        except Exception:
            got = None
        if not got:
            return None
        img = got[0]
        want = (self.cols * engine.CELL_W, self.page_rows() * engine.CELL_H)
        if img.size != want:
            img = img.resize(want)
        return img

    def build_frame(self) -> engine.Frame:
        rows = self.page_rows()
        no_bg = self.gfx_mode == "kitty"
        if self.video.on and self.video.cast is not None:
            got = self.video.cast.latest()
            img = got[0] if got else None
            now = time.time()
            if img is not None and self.video.words_frame is not None and now - self.video.last_text < 0.5:
                # fast path: new pixels, reuse the text overlay from the last full extraction
                f = engine.Frame(self.cols, rows)
                f.paint_pixels(img.resize((self.cols * engine.CELL_W, rows * engine.CELL_H)) if img.size != (self.cols * engine.CELL_W, rows * engine.CELL_H) else img, gfx.halfblock_rows)
                wf = self.video.words_frame
                f.words, f.links, f.fields = wf.words, wf.links, wf.fields
                f.scroll_y, f.doc_h, f.vh, f.editable, f.caret = wf.scroll_y, wf.doc_h, wf.vh, wf.editable, wf.caret
                f.place_words(f.words, no_bg); f.place_fields(f.fields)
                return f
            f = self.tab.render(self.cols, rows, image=img, halfblock_rows=gfx.halfblock_rows, no_bg=no_bg)
            self.video.words_frame = f
            self.video.last_text = now
            self.video.fps = getattr(self.video.cast, "fps", 0.0)
            if self.video.audio is not None:
                try:
                    from . import live
                    if self.video.audio.ready():
                        t = live.get_video_time(self.tab.page)
                        if t is not None:
                            self.video.audio.sync_to(t)
                    elif time.time() - self.video.audio_started > 25:
                        raise RuntimeError("mpv never became ready (no audio device?)")
                except Exception as e:
                    try:
                        self.video.audio.stop()
                    except Exception:
                        pass
                    self.video.audio = None
                    self.say(f"audio off: {str(e)[:50]}")
            return f
        # nudge Chromium only when something may have changed; otherwise reuse the newest frame
        need_fresh = self.dirty or self.tab.loading or time.time() - self.last_nudge > 1.0
        if need_fresh:
            img = self.fresh_pixels(); self.last_nudge = time.time()
        else:
            got = self.cast.latest() if self.cast is not None else None
            img = got[0] if got else None
            if img is not None:
                want = (self.cols * engine.CELL_W, rows * engine.CELL_H)
                if img.size != want:
                    img = img.resize(want)
        return self.tab.render(self.cols, rows, image=img, halfblock_rows=gfx.halfblock_rows, no_bg=no_bg)

    def status_cells(self, f: engine.Frame) -> list[tuple]:
        tabs = self.eng.tabs
        idx = tabs.index(self.tab) + 1 if self.tab in tabs else 1
        pct = int(min(100, 100 * (f.scroll_y + f.vh) / max(1.0, f.doc_h)))
        mode = {"normal": "", "hint": " HINT " + self.hint_buf, "insert": " INSERT "}[self.mode]
        if self.tab.loading:
            mode = f" {self.spinner.next()} loading" + mode
        title = (self.tab.title or self.tab.url or "")[: max(10, self.cols // 3)]
        flags = "".join(x for x, on in (("R", self.tab.reader), ("D", self.tab.dark), ("V", self.video.on)) if on)
        right = f" {pct:3d}% "
        if self.video.on:
            right = f" {self.video.fps:4.1f}fps" + right
        if self.tab.zoom != 1.0:
            right = f" {int(self.tab.zoom * 100)}%z" + right
        if self.gfx_mode != "half":
            right = f" {self.gfx_mode}" + right
        if flags:
            right = f" [{flags}]" + right
        if len(tabs) > 1:
            right = f" ⎘{idx}/{len(tabs)}" + right
        msg = self.message if time.time() < self.message_until else ""
        url = engine.defang_url(self.tab.display_url if self.tab.url == "about:blank" else self.tab.url)
        left = f" {mode}{title}  {msg or url}"
        nz = left.count(engine.ZWSP)
        space = self.cols - len(right) + nz
        left = left[:space].ljust(space)
        line = left + right
        base_bg = (48, 48, 56) if self.mode == "normal" else ((90, 60, 20) if self.mode == "hint" else (20, 70, 40))
        cells = []
        for ch in line:
            if ch == engine.ZWSP:
                if cells:
                    pc = cells[-1]; cells[-1] = (pc[0] + ch, pc[1], pc[2], pc[3])
                continue
            if len(cells) >= self.cols:
                break
            i = len(cells)
            attrs = 0
            fg = (220, 220, 220)
            if i < len(mode) + 1 and mode:
                attrs = BOLD; fg = (255, 220, 120)
            cells.append((ch, fg, base_bg, attrs))
        while len(cells) < self.cols:
            cells.append((" ", (220, 220, 220), base_bg, 0))
        return cells

    def compose(self, f: engine.Frame) -> tuple[list[list[tuple]], tuple[int, int] | None]:
        grid = [row[:] for row in f.grid]
        if self.mode == "hint":
            taken = [bytearray(self.cols) for _ in grid]
            for lab, l in zip(engine.hint_labels(len(f.links)), f.links):
                if self.hint_buf and not lab.startswith(self.hint_buf):
                    continue
                r = f.row_of(l["y"], l["h"]); c = int(round(l["x"] / engine.CELL_W))
                if not (0 <= r < len(grid)):
                    continue
                n = len(lab)
                # prefer the empty cells just left of the link so its text stays readable
                left = c - n
                if left >= 0 and not any(f.text_mask[r][left:c]) and not any(taken[r][left:c]):
                    c = left
                for i, ch in enumerate(lab):
                    if 0 <= c + i < self.cols:
                        grid[r][c + i] = (ch, (0, 0, 0), (255, 215, 0) if i >= len(self.hint_buf) else (255, 140, 0), BOLD)
                        taken[r][c + i] = 1
        if self.help_visible:
            lines = HELP.strip("\n").split("\n")
            w = min(self.cols - 4, max(len(l) for l in lines) + 4)
            top = max(0, (len(grid) - len(lines) - 2) // 2); left = max(0, (self.cols - w) // 2)
            for i in range(len(lines) + 2):
                r = top + i
                if r >= len(grid):
                    break
                text = ("" if i in (0, len(lines) + 1) else lines[i - 1]).ljust(w - 4)
                s = "  " + text[: w - 4] + "  "
                for j, ch in enumerate(s):
                    if left + j < self.cols:
                        grid[r][left + j] = (ch, (240, 240, 240), (30, 30, 40), BOLD if i == 1 else 0)
        if self.gfx_mode == "kitty":
            # let the kitty image (z=-1) show through non-text cells
            for r in range(len(f.grid)):
                m = f.text_mask[r]
                grid[r] = [(" ", None, None, 0) if not m[c] else grid[r][c] for c in range(self.cols)]
        grid.insert(0, self.keybar_cells())
        grid.append(self.status_cells(f))
        cursor = None
        if self.mode == "insert" and f.caret:
            r = f.row_of(f.caret["y"], f.caret["h"]) + 1
            c = int(f.caret["x"] // engine.CELL_W) + min(int(f.caret["w"] // engine.CELL_W) - 1, len(next((x["value"] for x in f.fields if x.get("focused")), "")))
            cursor = (max(0, min(self.cols - 1, c)), max(1, min(self.rows - 2, r)))
        return grid, cursor

    def draw(self) -> None:
        try:
            f = self.build_frame()
        except Exception as e:  # page closed mid-render etc.
            self.say(f"render error: {str(e)[:60]}")
            return
        self.last_frame = f
        if f.editable and self.mode == "normal" and not self.help_visible:
            self.mode = "insert"
        if not f.editable and self.mode == "insert":
            self.mode = "normal"
        grid, cursor = self.compose(f)
        out = ""
        if self.gfx_mode == "kitty" and f.image is not None:
            out += gfx.kitty_image(f.image, 0, 1, self.cols, self.page_rows(), self.kitty_id, self.caps)
        self.painter.paint(grid, cursor)
        if self.gfx_mode == "sixel" and self.video.on and f.image is not None:
            # real pixels for the video rectangle only (sixel can't sit under text)
            try:
                from . import live
                vr = live.video_rect(self.tab.page)
                if vr:
                    c0, r0 = int(vr["x"] // engine.CELL_W), int(vr["y"] // engine.CELL_H) + 1
                    cw = max(1, int(vr["width"] // engine.CELL_W)); rh = max(1, int(vr["height"] // engine.CELL_H))
                    crop = f.image.crop((int(vr["x"]), int(vr["y"]), int(vr["x"] + vr["width"]), int(vr["y"] + vr["height"])))
                    out += gfx.sixel_image(crop, c0, r0, cw, rh, self.caps)
                    self.painter.invalidate_region(r0, c0, rh, cw) if hasattr(self.painter, "invalidate_region") else None
            except Exception:
                pass
        if out:
            self.term.write(out); self.term.flush()
        self.dirty = False

    # ------------------------------------------------------------ input
    def handle(self, ev) -> bool:
        """Returns False to quit."""
        f = self.last_frame
        if isinstance(ev, tui.Resize):
            self.cols, self.rows = ev.cols, ev.rows
            self.eng.resize(self.cols, self.page_rows())
            self.drop_cast()
            self.painter.invalidate(); self.dirty = True
            return True
        if isinstance(ev, tui.Paste):
            if self.mode == "insert":
                for ch in ev.text:
                    self.tab.type_key(ch, ch)
                self.dirty = True
            return True
        if isinstance(ev, tui.Mouse):
            return self.handle_mouse(ev)
        if not isinstance(ev, tui.Key):
            return True
        k = ev.name
        if self.help_visible:
            self.help_visible = False; self.dirty = True
            return True
        if self.mode == "hint":
            return self.handle_hint(ev, f)
        if self.mode == "insert":
            if k == "esc":
                self.tab.blur(); self.mode = "normal"; self.dirty = True
            elif k == "tab" or (ev.text and not ev.ctrl and not ev.alt) or k in ("enter", "backspace", "delete", "left", "right", "up", "down", "home", "end", "space"):
                self.tab.type_key(k, ev.text); self.dirty = True
            elif k == "ctrl-c":
                return False
            return True
        # ---- normal mode
        if self.pending_g:
            self.pending_g = False
            if k == "g":
                self.tab.scroll_to(0); self.dirty = True
            return True
        pr = self.page_rows()
        actions = {
            "j": lambda: self.tab.scroll_by(3), "down": lambda: self.tab.scroll_by(3),
            "k": lambda: self.tab.scroll_by(-3), "up": lambda: self.tab.scroll_by(-3),
            "d": lambda: self.tab.scroll_by(pr // 2), "u": lambda: self.tab.scroll_by(-(pr // 2)),
            "space": lambda: self.tab.scroll_by(pr - 2), "pgdn": lambda: self.tab.scroll_by(pr - 2),
            "pgup": lambda: self.tab.scroll_by(-(pr - 2)),
            "h": lambda: self.tab.scroll_by(0, -8), "left": lambda: self.tab.scroll_by(0, -8),
            "l": lambda: self.tab.scroll_by(0, 8), "right": lambda: self.tab.scroll_by(0, 8),
            "G": lambda: self.tab.scroll_to("end"), "end": lambda: self.tab.scroll_to("end"), "home": lambda: self.tab.scroll_to(0),
            "H": lambda: self.tab.back() or self.say("no history"), "L": lambda: self.tab.forward(),
            "r": lambda: self.tab.reload(), "x": lambda: self.tab.stop(),
            "R": lambda: self.say("reader " + ("on" if self.tab.toggle_reader() else "off")),
            "D": lambda: self.say("dark " + ("on" if self.tab.toggle_dark() else "off")),
            "+": lambda: self.tab.set_zoom(self.tab.zoom + 0.1), "=": lambda: self.tab.set_zoom(self.tab.zoom + 0.1),
            "-": lambda: self.tab.set_zoom(self.tab.zoom - 0.1), "0": lambda: self.tab.set_zoom(1.0),
            "[": lambda: self.switch_tab(-1), "]": lambda: self.switch_tab(1),
            "w": self.close_tab, "v": self.toggle_video,
            ",": lambda: self.seek(-10), ".": lambda: self.seek(10),
            "n": lambda: self.tab.find(self.tab.find_query) if self.tab.find_query else self.say("no search"),
            "N": lambda: self.tab.find(self.tab.find_query, backwards=True) if self.tab.find_query else None,
            "m": lambda: (self.store.add_bookmark(self.tab.url, self.tab.title), self.say("bookmarked")),
            "y": self.yank, "s": self.screenshot,
            "?": lambda: setattr(self, "help_visible", True),
            "i": self.focus_first_field,
            "ctrl-l": lambda: self.painter.invalidate(),
        }
        if k in actions:
            actions[k](); self.dirty = True
            return True
        if k == "g":
            self.pending_g = True
        elif k == "f" or k == "F":
            if f and f.links:
                self.mode, self.hint_buf, self.hint_new_tab = "hint", "", k == "F"; self.dirty = True
            else:
                self.say("no links on screen")
        elif k == "o" or k == "t" or k == "O":
            init = self.tab.url if k == "O" else ""
            u = self.term.prompt(("new tab> " if k == "t" else "open> "), initial=init, completer=self.store.complete, history=[h[0] for h in self.store.history(50)])
            self.painter.invalidate()
            if u:
                self.open_url(u, new_tab=(k == "t"))
            self.dirty = True
        elif k == "/":
            q = self.term.prompt("/", initial=self.tab.find_query)
            self.painter.invalidate()
            if q is not None:
                if q == "":
                    self.tab.find("")
                elif not self.tab.find(q):
                    self.say(f"not found: {q}")
            self.dirty = True
        elif k == "M":
            bms = self.store.bookmarks()
            if not bms:
                self.say("no bookmarks")
            else:
                u = self.term.prompt("bookmark> ", completer=lambda p: [b["url"] for b in bms if p.lower() in (b["url"] + b.get("title", "")).lower()], history=[b["url"] for b in bms])
                self.painter.invalidate()
                if u:
                    self.open_url(u)
            self.dirty = True
        elif k == ":":
            cmd = self.term.prompt(":", completer=self.complete_cmd)
            self.painter.invalidate(); self.dirty = True
            if cmd is not None and not self.command(cmd):
                return False
        elif k in ("q", "ctrl-c"):
            return False
        elif k == "esc":
            self.tab.find(""); self.dirty = True
        return True

    def handle_hint(self, ev, f) -> bool:
        k = ev.name
        if k == "esc":
            self.mode = "normal"; self.dirty = True
            return True
        if ev.text and ev.text in engine.HINT_CHARS:
            self.hint_buf += ev.text
            labels = engine.hint_labels(len(f.links))
            if self.hint_buf in labels:
                link = f.links[labels.index(self.hint_buf)]
                self.mode = "normal"
                if self.hint_new_tab and link.get("href"):
                    self.open_url(link["href"], new_tab=True)
                else:
                    self.leave_video()
                    self.tab.click_link(link)
                    self.tab.settle(0.3)
            elif not any(l.startswith(self.hint_buf) for l in labels):
                self.mode = "normal"
            self.dirty = True
        return True

    def handle_mouse(self, ev: tui.Mouse) -> bool:
        self.last_mouse = ev
        if self.mouse_debug:
            self.say(f"mouse {ev.kind} b{ev.button} @ col {ev.col} row {ev.row}", 4)
        if ev.kind == "wheel_down":
            self.tab.scroll_by(3)
        elif ev.kind == "wheel_up":
            self.tab.scroll_by(-3)
        elif ev.kind == "press":
            # remember where the press started; the click happens on release so a
            # touch-drag can scroll instead of mis-clicking
            self.press = (ev.col, ev.row, ev.button, time.time())
            self.dragged = 0
            return True
        elif ev.kind == "drag" and self.press is not None:
            dy = ev.row - self.press[1]
            if dy != 0:
                self.tab.scroll_by(-dy)          # content follows the finger
                self.press = (self.press[0], ev.row, self.press[2], self.press[3])
                self.dragged += abs(dy)
        elif ev.kind == "release" and self.press is not None:
            col, row, button, t0 = self.press
            self.press = None
            if self.dragged:
                return True
            if not (1 <= row <= self.page_rows()):
                return True
            if button == 1 or (button == 0 and ev.button in (0, 1)):
                if self.mode == "hint":
                    self.mode = "normal"
                self.tab.click_cell(col, row - 1)
                self.tab.settle(0.2)
            elif button == 3:
                self.tab.back()
        else:
            return True
        self.dirty = True
        return True

    def focus_first_field(self) -> None:
        f = self.last_frame
        if f and f.fields:
            x = f.fields[0]
            self.tab.click_cell(int(x["x"] // engine.CELL_W) + 1, f.row_of(x["y"], x["h"]))
            self.mode = "insert"
        else:
            self.say("no input fields on screen")

    def yank(self) -> None:
        b64 = base64.b64encode(self.tab.url.encode()).decode()
        seq = f"\x1b]52;c;{b64}\x07"
        if self.caps.tmux:
            seq = gfx.wrap_tmux(seq)
        self.term.write(seq); self.term.flush()
        self.say("URL copied (OSC 52)")

    def screenshot(self) -> None:
        f = self.last_frame
        if f is None:
            return
        path = os.path.expanduser(f"~/pixelbrowse-{int(time.time())}.png")
        try:
            engine.Tab.hide_text = False; self.tab.normalize()
            self.tab.page.screenshot(path=path)
            engine.Tab.hide_text = True; self.tab.normalize()
            self.say(f"saved {path}")
        except Exception as e:
            self.say(f"screenshot failed: {e}")

    # ------------------------------------------------------------ commands
    COMMANDS = ["open", "tab", "tabs", "close", "quit", "q", "bookmarks", "history", "zoom", "gfx", "reader", "dark",
                "help", "video", "audio", "seek", "cell", "fps", "back", "forward", "reload", "session", "hl", "mouse"]

    def complete_cmd(self, text: str) -> list[str]:
        if " " in text:
            cmd, _, rest = text.partition(" ")
            if cmd in ("open", "tab"):
                return [f"{cmd} {u}" for u in self.store.complete(rest)]
            if cmd == "gfx":
                return [f"gfx {m}" for m in ("half", "auto", "kitty", "sixel", "iterm")]
            return []
        return [c for c in self.COMMANDS if c.startswith(text)]

    def command(self, cmd: str) -> bool:
        cmd = cmd.strip()
        if not cmd:
            return True
        name, _, arg = cmd.partition(" ")
        arg = arg.strip()
        if name in ("q", "quit"):
            return False
        if name == "open" and arg:
            self.open_url(arg)
        elif name == "tab" and arg:
            self.open_url(arg, new_tab=True)
        elif name == "tabs":
            self.say(" | ".join(f"{i + 1}:{(t.title or t.url)[:20]}" for i, t in enumerate(self.eng.tabs)), 6)
        elif name == "close":
            self.close_tab()
        elif name == "bookmarks":
            self.say(" | ".join(b["url"][:40] for b in self.store.bookmarks()[:6]) or "none", 8)
        elif name == "history":
            self.say(" | ".join(h[0][:40] for h in self.store.history(6)) or "none", 8)
        elif name == "zoom" and arg:
            self.tab.set_zoom(float(arg.rstrip("%")) / (100 if arg.endswith("%") or float(arg) > 5 else 1))
        elif name == "gfx":
            if arg == "auto":
                arg = self.detected_mode
            if arg in ("half", "kitty", "sixel", "iterm"):
                self.gfx_mode = arg; self.painter.invalidate()
                self.say(f"gfx {arg}" + (" — if the page goes black, use :gfx half" if arg != "half" else ""), 6)
            else:
                self.say(f"gfx is {self.gfx_mode}; detected {self.detected_mode}. usage: gfx half|kitty|sixel|iterm|auto", 8)
        elif name == "mouse":
            self.mouse_debug = not self.mouse_debug
            lm = self.last_mouse
            self.say(("mouse debug on — " if self.mouse_debug else "mouse debug off — ") +
                     (f"last event: {lm.kind} b{lm.button} @ {lm.col},{lm.row}" if lm else "no mouse events received yet"), 8)
        elif name == "hl":
            engine.Frame.strip_highlights = not engine.Frame.strip_highlights
            self.say("highlight stripping " + ("on" if engine.Frame.strip_highlights else "off"))
        elif name == "reader":
            self.tab.toggle_reader()
        elif name == "dark":
            self.tab.toggle_dark()
        elif name == "help":
            self.help_visible = True
        elif name == "video":
            self.toggle_video()
        elif name == "audio":
            self.args.no_audio = not self.args.no_audio; self.say("audio " + ("off" if self.args.no_audio else "on"))
        elif name == "seek" and arg:
            self.seek(float(arg))
        elif name == "fps" and arg:
            self.args.fps = int(arg)
        elif name == "back":
            self.tab.back()
        elif name == "forward":
            self.tab.forward()
        elif name == "reload":
            self.tab.reload()
        elif name == "session":
            self.store.save_session([t.url for t in self.eng.tabs]); self.say("session saved")
        else:
            self.say(f"unknown command: {cmd}")
        self.dirty = True
        return True

    # ------------------------------------------------------------ main loop
    def run(self) -> None:
        with tui.Terminal() as term:
            self.term = term
            self.cols, self.rows = term.size()
            self.painter = tui.Painter(term)
            term.set_title("pixelbrowse")
            self.eng = engine.Engine(self.cols, self.page_rows(), chromium=self.args.chromium, dark=self.args.dark)
            urls = self.start_urls or (self.store.load_session() if self.args.restore else []) or ["about:home"]
            for u in urls:
                self.open_url(u, new_tab=True)
            self.tab = self.eng.tabs[0]
            hint = f" · terminal reports {self.detected_mode}: try :gfx {self.detected_mode}" if self.detected_mode != "half" else ""
            self.say(f"gfx {self.gfx_mode}{hint}", 8)
            last_url = ""
            last_paint = 0.0
            try:
                while True:
                    if self.tab not in self.eng.tabs:
                        if not self.eng.tabs:
                            self.eng.new_tab("about:blank")
                        self.tab = self.eng.tabs[-1]
                    if self.tab.url != last_url and self.tab.url not in ("about:blank", ""):
                        last_url = self.tab.url
                        self.store.add_history(self.tab.url, self.tab.title)
                        term.set_title((self.tab.title or self.tab.url)[:60] + " — pixelbrowse")
                    now = time.time()
                    interval = (1.0 / max(1, self.args.fps)) if self.video.on else (0.25 if self.tab.loading else 1.0)
                    if self.dirty or now - last_paint >= interval or (self.message and now < self.message_until + 0.1):
                        self.draw(); last_paint = time.time()
                    if self.video.on and self.video.cast is not None:
                        # screencast frames only arrive while a Playwright call is in flight
                        try:
                            self.video.cast.pump(1.0 / max(1, self.args.fps))
                        except Exception:
                            pass
                        ev = term.read_event(timeout=0)
                    else:
                        ev = term.read_event(timeout=(0.15 if self.tab.loading else 0.5))
                    if ev is None:
                        continue
                    if not self.handle(ev):
                        break
                    if self.video.on and self.video.cast is not None:
                        try:
                            self.video.cast.nudge()
                        except Exception:
                            pass
            finally:
                try:
                    self.store.save_session([t.url for t in self.eng.tabs if t.url and t.url != "about:blank"])
                except Exception:
                    pass
                self.leave_video()
                self.eng.close()


def normalize_url(u: str) -> str:
    u = u.strip()
    if not u:
        return "about:blank"
    if u.startswith(("http://", "https://", "file://", "about:", "pb:")):
        return u
    if " " in u or ("." not in u and u not in ("localhost",)):
        from urllib.parse import quote_plus
        return "https://duckduckgo.com/html/?q=" + quote_plus(u)
    return "https://" + u


def snapshot(args) -> None:
    """Headless composed-frame render (used for screenshots/tests)."""
    import io as _io
    from . import tui as _tui
    cols, rows = (int(v) for v in args.size.lower().split("x"))
    app = App(args.urls, args)
    app.cols, app.rows = cols, rows
    fake = _io.BytesIO()
    app.term = _tui.Terminal(out=fake)
    app.painter = _tui.Painter(app.term)
    app.eng = engine.Engine(cols, app.page_rows(), chromium=args.chromium, dark=args.dark)
    for u in (args.urls or ["about:home"]):
        app.open_url(u, new_tab=True)
    app.tab = app.eng.tabs[0]; app.tab.settle(3); time.sleep(1.0)
    app.draw()
    for ch in args.keys:
        app.handle(_tui.Key(name=ch, text=ch)); app.draw()
    if app.video.on and app.video.cast is not None:
        for _ in range(30):
            app.video.cast.pump(0.1)
        app.draw()
    f = app.last_frame
    grid, _ = app.compose(f)
    lines = []
    for row in grid:
        parts = []
        for ch, fg, bg, attrs in row:
            if ch == "":
                continue
            sgr = "0"
            if attrs & BOLD: sgr += ";1"
            if attrs & DIM: sgr += ";2"
            if attrs & UNDER: sgr += ";4"
            if fg: sgr += ";38;2;%d;%d;%d" % fg
            if bg: sgr += ";48;2;%d;%d;%d" % bg
            parts.append(f"\x1b[{sgr}m{ch}")
        lines.append("".join(parts) + "\x1b[0m")
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    import ansi2png
    ansi2png.render_lines(lines, args.once, scale=2)
    app.eng.close()
    print(args.once)


def main(argv=None) -> None:
    import argparse
    ap = argparse.ArgumentParser(prog="pixelbrowse", description="A real browser, rendered in your terminal.")
    ap.add_argument("urls", nargs="*", help="URL(s) or search terms to open (one tab each)")
    ap.add_argument("--gfx", choices=["half", "kitty", "sixel", "iterm"], default=None, help="pixel backend (default: auto-detect)")
    ap.add_argument("--cell", default=None, help="pixels per terminal cell WxH (default: detect, else 8x16)")
    ap.add_argument("--fps", type=int, default=12, help="video mode frame cap")
    ap.add_argument("--no-audio", action="store_true", help="never start mpv for audio")
    ap.add_argument("--dark", action="store_true", help="prefer dark colour scheme")
    ap.add_argument("--restore", action="store_true", help="reopen last session's tabs")
    ap.add_argument("--chromium", default=None, help="path to chromium binary")
    ap.add_argument("--once", default=None, metavar="PNG", help="headless: render one composed frame to PNG and exit")
    ap.add_argument("--size", default="120x40", help="COLSxROWS for --once")
    ap.add_argument("--keys", default="", help="for --once: keys to feed before the snapshot, e.g. 'jjf'")
    args = ap.parse_args(argv)
    if args.once:
        snapshot(args); return
    if not sys.stdin.isatty():
        print("pixelbrowse needs a terminal", file=sys.stderr); sys.exit(2)
    App(args.urls, args).run()


if __name__ == "__main__":
    main()
