"""Terminal I/O plumbing for a full-screen terminal web browser.

Stdlib only.  Provides:

* ``Key`` / ``Mouse`` / ``Resize`` / ``Paste`` event dataclasses
* ``parse_events(buf)`` -- pure, unit-testable escape-sequence parser
* ``Terminal`` -- raw tty context manager with ``read_event`` and ``prompt``
* ``Painter`` -- differential cell renderer (only changed runs are emitted)
* ``Store`` -- persistent history / bookmarks / session under ~/.config/pixelbrowse
* ``Spinner`` -- braille spinner frames

Run ``python -m pb.tui`` for self-tests and painter benchmarks.
"""
from __future__ import annotations

import fcntl
import json
import os
import select
import signal
import struct
import sys
import termios
import time
import tty
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Callable, Iterator

__all__ = [
    "Key", "Mouse", "Resize", "Paste", "Event", "parse_events",
    "Terminal", "Painter", "Store", "Spinner", "Cell",
]

# --------------------------------------------------------------------------- #
# Events
# --------------------------------------------------------------------------- #


@dataclass
class Key:
    """Keyboard event.  ``name`` is the printable character itself, or a symbolic
    name ("enter", "up", "f5", "ctrl-c", ...).  ``text`` is the printable char
    (for typing into forms) or None for special keys."""
    name: str
    ctrl: bool = False
    alt: bool = False
    shift: bool = False
    text: str | None = None


@dataclass
class Mouse:
    """Mouse event.  ``kind`` is press/release/drag/move/wheel_up/wheel_down.
    ``button`` is 1..3, 0 for wheel/move.  ``col``/``row`` are 0-based."""
    kind: str
    button: int
    col: int
    row: int
    ctrl: bool = False
    alt: bool = False
    shift: bool = False


@dataclass
class Resize:
    cols: int
    rows: int


@dataclass
class Paste:
    """Bracketed paste payload."""
    text: str


Event = Key | Mouse | Resize | Paste

ESC = 0x1B

# Final byte of "\x1b[<n>~" style keys.
_TILDE_KEYS: dict[int, str] = {
    1: "home", 2: "insert", 3: "delete", 4: "end", 5: "pgup", 6: "pgdn",
    7: "home", 8: "end",
    11: "f1", 12: "f2", 13: "f3", 14: "f4", 15: "f5",
    17: "f6", 18: "f7", 19: "f8", 20: "f9", 21: "f10", 23: "f11", 24: "f12",
}
# Final letter of CSI / SS3 keys.
_LETTER_KEYS: dict[str, str] = {
    "A": "up", "B": "down", "C": "right", "D": "left",
    "H": "home", "F": "end", "P": "f1", "Q": "f2", "R": "f3", "S": "f4",
    "Z": "backtab", "E": "kp5",
}
_CTRL_NAMES: dict[int, str] = {
    0x00: "ctrl-space", 0x09: "tab", 0x0D: "enter", 0x0A: "enter",
    0x1B: "esc", 0x7F: "backspace", 0x08: "backspace", 0x20: "space",
}


def _mods(m: int) -> tuple[bool, bool, bool]:
    """xterm modifier parameter (1-based) -> (shift, alt, ctrl)."""
    m = max(m - 1, 0)
    return bool(m & 1), bool(m & 2), bool(m & 4)


def _plain_key(b: int, alt: bool = False) -> Key:
    """Decode a single non-escape byte into a Key."""
    if b in _CTRL_NAMES:
        name = _CTRL_NAMES[b]
        text = " " if name == "space" else None
        return Key(name, ctrl=name.startswith("ctrl-"), alt=alt, text=text)
    if 1 <= b <= 26:
        return Key(f"ctrl-{chr(b + 96)}", ctrl=True, alt=alt)
    if b < 0x20:
        return Key(f"ctrl-{chr(b + 64).lower()}", ctrl=True, alt=alt)
    ch = chr(b)
    return Key(ch, alt=alt, shift=ch.isupper(), text=ch)


def _utf8_len(b: int) -> int:
    if b < 0x80:
        return 1
    if b >> 5 == 0b110:
        return 2
    if b >> 4 == 0b1110:
        return 3
    if b >> 3 == 0b11110:
        return 4
    return 1  # stray continuation byte: emit as-is


def _decode_char(buf: bytes, i: int) -> tuple[str | None, int]:
    """Decode one UTF-8 char at buf[i:].  Returns (char, next_index);
    char is None if the sequence is incomplete."""
    n = _utf8_len(buf[i])
    if i + n > len(buf):
        return None, i
    try:
        return buf[i:i + n].decode("utf-8"), i + n
    except UnicodeDecodeError:
        return buf[i:i + 1].decode("latin-1"), i + 1


def _x10_mouse(b: int, x: int, y: int) -> "Mouse":
    """Decode an X10-style button code (shared by X10 and URXVT encodings)."""
    shift, malt, ctrl = bool(b & 4), bool(b & 8), bool(b & 16)
    low = b & 3
    if b & 64:
        kind, button = ("wheel_up" if low == 0 else "wheel_down"), 0
    elif b & 32:
        kind, button = ("move" if low == 3 else "drag"), (0 if low == 3 else low + 1)
    elif low == 3:
        kind, button = "release", 0
    else:
        kind, button = "press", low + 1
    return Mouse(kind, button, max(0, x - 1), max(0, y - 1), ctrl=ctrl, alt=malt, shift=shift)


def _parse_csi(buf: bytes, i: int, alt: bool) -> tuple[Event | None, int] | None:
    """Parse a CSI sequence starting at buf[i] == '['.  Returns
    (event_or_None, next_index), or None if the sequence is incomplete."""
    j = i + 1
    n = len(buf)
    # Bracketed paste: \x1b[200~ ... \x1b[201~
    if buf.startswith(b"200~", j):
        end = buf.find(b"\x1b[201~", j + 4)
        if end < 0:
            return None
        return Paste(buf[j + 4:end].decode("utf-8", "replace")), end + 6
    private = b""
    if j < n and buf[j] in b"<?=>":
        private = buf[j:j + 1]
        j += 1
    start = j
    while j < n and (0x30 <= buf[j] <= 0x3F):
        j += 1
    params = buf[start:j]
    while j < n and (0x20 <= buf[j] <= 0x2F):  # intermediates
        j += 1
    if j >= n:
        return None
    final = chr(buf[j])
    if not (0x40 <= buf[j] <= 0x7E):
        return None, j + 1  # malformed; swallow
    j += 1
    nums = [int(p) if p.isdigit() else 0 for p in params.split(b";")] if params else []

    if private == b"" and final == "M" and len(nums) == 3 and nums[0] >= 32:  # URXVT (1015) mouse
        b, x, y = nums[0] - 32, nums[1], nums[2]
        return _x10_mouse(b, x, y), j
    if private == b"<" and final in "Mm":  # SGR mouse
        if len(nums) < 3:
            return None, j
        b, x, y = nums[0], nums[1], nums[2]
        shift, malt, ctrl = bool(b & 4), bool(b & 8), bool(b & 16)
        low = b & 3
        if b & 64:
            kind = "wheel_up" if low == 0 else "wheel_down"
            button = 0
        elif b & 32:
            kind = "move" if low == 3 else "drag"
            button = 0 if low == 3 else low + 1
        elif final == "m" or low == 3:
            kind = "release"
            button = 0 if low == 3 else low + 1
        else:
            kind = "press"
            button = low + 1
        return Mouse(kind, button, x - 1, y - 1, ctrl=ctrl, alt=malt, shift=shift), j
    if private == b"?":
        return None, j  # DA / mode reports -- ignore
    if final in "IO" and not nums:
        return Key("focus_in" if final == "I" else "focus_out"), j
    if final == "~":
        if not nums:
            return None, j
        name = _TILDE_KEYS.get(nums[0])
        if name is None:
            return None, j
        shift, malt, ctrl = _mods(nums[1] if len(nums) > 1 else 1)
        return Key(name, ctrl=ctrl, alt=malt or alt, shift=shift), j
    if final in _LETTER_KEYS:
        name = _LETTER_KEYS[final]
        shift, malt, ctrl = _mods(nums[1] if len(nums) > 1 else 1)
        if name == "backtab":
            return Key("tab", ctrl=ctrl, alt=malt or alt, shift=True), j
        return Key(name, ctrl=ctrl, alt=malt or alt, shift=shift), j
    if final == "u" and nums:  # CSI u (kitty/fixterms) keys
        cp = nums[0]
        shift, malt, ctrl = _mods(nums[1] if len(nums) > 1 else 1)
        if cp < 0x20 or cp == 0x7F:
            k = _plain_key(cp, alt=malt or alt)
        else:
            ch = chr(cp)
            k = Key(ch, shift=shift, text=ch)
        k.ctrl = k.ctrl or ctrl
        k.alt = k.alt or malt or alt
        k.shift = k.shift or shift
        return k, j
    return None, j  # unknown CSI: swallow


def parse_events(buf: bytes) -> tuple[list[Event], bytes]:
    """Parse as many complete events as possible from ``buf``.

    Returns ``(events, remaining)`` where ``remaining`` is a (possibly empty)
    incomplete trailing sequence.  A lone trailing ESC is *not* consumed here;
    the caller decides (via timing) whether it is a bare escape key."""
    events: list[Event] = []
    i = 0
    n = len(buf)
    while i < n:
        b = buf[i]
        if b != ESC:
            ch, nxt = _decode_char(buf, i)
            if ch is None:
                break
            if len(ch.encode("utf-8")) == 1:
                events.append(_plain_key(b))
            else:
                events.append(Key(ch, text=ch))
            i = nxt
            continue
        # ESC
        if i + 1 >= n:
            break  # lone ESC at end: incomplete (caller resolves with timeout)
        nb = buf[i + 1]
        if nb == ord("[") and i + 2 < n and buf[i + 2] == ord("M"):
            # classic X10 mouse: ESC [ M Cb Cx Cy (each + 32); Cx/Cy may be UTF-8 for > 95
            if i + 5 >= n:
                break
            cb, cx, cy = buf[i + 3] - 32, buf[i + 4] - 32, buf[i + 5] - 32
            events.append(_x10_mouse(cb, cx, cy))
            i += 6
            continue
        if nb == ord("["):
            r = _parse_csi(buf, i + 1, alt=False)
            if r is None:
                break
            ev, i = r
            if ev is not None:
                events.append(ev)
            continue
        if nb == ord("O"):  # SS3
            if i + 2 >= n:
                break
            f = chr(buf[i + 2])
            name = _LETTER_KEYS.get(f)
            if name is None and f in "ABCDHFPQRS":
                name = f
            if name is not None:
                events.append(Key(name))
            i += 3
            continue
        if nb == ESC:
            # ESC ESC -> a bare esc, then re-examine the following ESC
            events.append(Key("esc"))
            i += 1
            continue
        # alt + key
        ch, nxt = _decode_char(buf, i + 1)
        if ch is None:
            break
        if len(ch.encode("utf-8")) == 1:
            k = _plain_key(nb, alt=True)
        else:
            k = Key(ch, alt=True, text=ch)
        events.append(k)
        i = nxt
    return events, buf[i:]


# --------------------------------------------------------------------------- #
# Terminal
# --------------------------------------------------------------------------- #

_ENTER = (
    "\x1b[?1049h"        # alternate screen
    "\x1b[?25l"          # hide cursor
    "\x1b[?1000;1002;1015;1006h"  # mouse press/release, drag; URXVT then SGR encoding (last wins where supported)
    "\x1b[?1004h"        # focus events
    "\x1b[?2004h"        # bracketed paste
)
_LEAVE = (
    "\x1b[?2004l\x1b[?1004l\x1b[?1000;1002;1015;1006l"
    "\x1b[0m\x1b[?25h\x1b[?1049l"
)


class Terminal:
    """Raw-mode full-screen terminal context manager.

    ``out`` / ``inp`` may be overridden (e.g. an ``io.BytesIO`` for tests);
    when ``out`` is not a tty, no mode switching or signal handling happens.
    """

    def __init__(self, out: IO[bytes] | None = None, inp: IO[bytes] | None = None) -> None:
        self.out: IO[bytes] = out if out is not None else sys.stdout.buffer
        self.inp: IO[bytes] = inp if inp is not None else sys.stdin.buffer
        self._buf: list[str] = []
        self._pending = b""
        self._queue: list[Event] = []
        self._saved_attrs: list | None = None
        self._active = False
        self._old_handlers: dict[int, object] = {}
        try:
            self._in_fd: int | None = self.inp.fileno()
        except (AttributeError, OSError, ValueError):
            self._in_fd = None
        try:
            self._out_fd: int | None = self.out.fileno()
        except (AttributeError, OSError, ValueError):
            self._out_fd = None
        self.is_tty = self._out_fd is not None and os.isatty(self._out_fd)

    # -- lifecycle --------------------------------------------------------- #
    def __enter__(self) -> "Terminal":
        if self.is_tty and self._in_fd is not None and os.isatty(self._in_fd):
            self._saved_attrs = termios.tcgetattr(self._in_fd)
            tty.setraw(self._in_fd, termios.TCSANOW)
            for sig in (signal.SIGTERM, signal.SIGHUP):
                self._old_handlers[sig] = signal.signal(sig, self._on_term)
            self._old_handlers[signal.SIGWINCH] = signal.signal(signal.SIGWINCH, self._on_winch)
        self.write(_ENTER)
        self.flush()
        self._active = True
        return self

    def __exit__(self, *exc: object) -> None:
        self.restore()

    def restore(self) -> None:
        """Leave alternate screen / raw mode; idempotent."""
        if not self._active:
            return
        self._active = False
        try:
            self.write(_LEAVE)
            self.flush()
        finally:
            if self._saved_attrs is not None and self._in_fd is not None:
                termios.tcsetattr(self._in_fd, termios.TCSAFLUSH, self._saved_attrs)
                self._saved_attrs = None
            for sig, h in self._old_handlers.items():
                try:
                    signal.signal(sig, h)  # type: ignore[arg-type]
                except (ValueError, TypeError):
                    pass
            self._old_handlers.clear()

    def _on_term(self, signum: int, frame: object) -> None:
        self.restore()
        signal.signal(signum, signal.SIG_DFL)
        os.kill(os.getpid(), signum)

    def _on_winch(self, signum: int, frame: object) -> None:
        cols, rows = self.size()
        self._queue.append(Resize(cols, rows))

    # -- output ------------------------------------------------------------ #
    def write(self, s: str) -> None:
        self._buf.append(s)

    def flush(self) -> None:
        if self._buf:
            data = "".join(self._buf).encode("utf-8", "replace")
            self._buf.clear()
            self.out.write(data)
        self.out.flush()

    def size(self) -> tuple[int, int]:
        """(cols, rows)."""
        for fd in (self._out_fd, self._in_fd):
            if fd is None:
                continue
            try:
                rows, cols = struct.unpack("HHHH", fcntl.ioctl(fd, termios.TIOCGWINSZ, b"\0" * 8))[:2]
                if cols and rows:
                    return cols, rows
            except OSError:
                pass
        sz = os.get_terminal_size() if sys.stdout.isatty() else os.terminal_size((80, 24))
        return sz.columns, sz.lines

    def bell(self) -> None:
        self.write("\x07")
        self.flush()

    def set_title(self, s: str) -> None:
        self.write(f"\x1b]0;{s}\x07")

    def show_cursor(self, on: bool = True) -> None:
        self.write("\x1b[?25h" if on else "\x1b[?25l")

    def move(self, col: int, row: int) -> None:
        self.write(f"\x1b[{row + 1};{col + 1}H")

    # -- input ------------------------------------------------------------- #
    def _readable(self, timeout: float | None) -> bool:
        if self._in_fd is None:
            return True
        try:
            r, _, _ = select.select([self._in_fd], [], [], timeout)
        except InterruptedError:
            return False
        return bool(r)

    def _read_some(self) -> bytes:
        if self._in_fd is not None:
            try:
                return os.read(self._in_fd, 4096)
            except (BlockingIOError, InterruptedError):
                return b""
        return self.inp.read1(4096) if hasattr(self.inp, "read1") else self.inp.read(4096)  # type: ignore[attr-defined]

    def read_event(self, timeout: float | None = None) -> Event | None:
        """Return the next input event, or None on timeout.

        Never blocks forever on a partial escape sequence: continuation bytes
        are awaited for at most ~30 ms, after which a lone ESC is reported as
        the escape key (and a partial CSI is discarded)."""
        deadline = None if timeout is None else time.monotonic() + timeout
        esc_wait = 0.03
        while True:
            if self._queue:
                return self._queue.pop(0)
            if self._pending:
                events, self._pending = parse_events(self._pending)
                if events:
                    self._queue.extend(events)
                    continue
                # incomplete sequence: wait briefly for more bytes
                if not self._readable(esc_wait):
                    pend = self._pending
                    self._pending = b""
                    if pend == b"\x1b":
                        return Key("esc")
                    if len(pend) >= 2 and pend[0] == ESC and pend[1] not in b"[O":
                        # alt + (incomplete utf-8) -> drop
                        continue
                    if pend.startswith(b"\x1b[200~"):
                        self._pending = pend  # paste still streaming; keep waiting
                        if not self._readable(remaining := (None if deadline is None else max(0.0, deadline - time.monotonic()))):
                            return None
                    continue
                self._pending += self._read_some()
                continue
            wait = None if deadline is None else max(0.0, deadline - time.monotonic())
            if not self._readable(wait):
                if self._queue:  # SIGWINCH may have fired during select
                    continue
                return None
            data = self._read_some()
            if not data:
                if self._queue:
                    continue
                if self._in_fd is None:
                    return None  # EOF on a fake input
                if deadline is not None and time.monotonic() >= deadline:
                    return None
                time.sleep(0.01)
                continue
            self._pending += data

    # -- command-line prompt ---------------------------------------------- #
    def prompt(self, label: str, initial: str = "",
               completer: Callable[[str], list[str]] | None = None,
               history: list[str] | None = None) -> str | None:
        """Vim-style single-line editor on the last screen row.

        Returns the entered text on Enter, None on Esc.  Tab cycles through
        ``completer(text)`` candidates; Up/Down walk ``history``."""
        cols, rows = self.size()
        row = rows - 1
        text = initial
        cur = len(text)
        hist = list(history or [])
        hidx = len(hist)
        saved = ""
        cands: list[str] = []
        cidx = -1

        def redraw() -> None:
            avail = max(cols - len(label) - 1, 1)
            start = max(0, cur - avail + 1)
            vis = text[start:start + avail]
            self.move(0, row)
            self.write("\x1b[0m\x1b[2K" + label + vis)
            self.move(len(label) + cur - start, row)
            self.flush()

        self.show_cursor(True)
        try:
            redraw()
            while True:
                ev = self.read_event()
                if ev is None:
                    continue
                if isinstance(ev, Resize):
                    cols, rows = ev.cols, ev.rows
                    row = rows - 1
                    redraw()
                    continue
                if isinstance(ev, Paste):
                    text = text[:cur] + ev.text + text[cur:]
                    cur += len(ev.text)
                    cands = []
                    redraw()
                    continue
                if not isinstance(ev, Key):
                    continue
                k = ev.name
                if k != "tab":
                    cands = []
                    cidx = -1
                if k == "enter":
                    return text
                if k == "esc" or k == "ctrl-c":
                    return None
                if k == "tab":
                    if completer is not None:
                        if not cands:
                            cands = list(completer(text))
                            cidx = -1
                        if cands:
                            cidx = (cidx - 1 if ev.shift else cidx + 1) % len(cands)
                            text = cands[cidx]
                            cur = len(text)
                        else:
                            self.bell()
                elif k == "backspace":
                    if cur > 0:
                        text = text[:cur - 1] + text[cur:]
                        cur -= 1
                    elif not text:
                        return None  # backspace on empty line closes (vim)
                elif k == "delete" or k == "ctrl-d":
                    text = text[:cur] + text[cur + 1:]
                elif k == "left" or k == "ctrl-b":
                    cur = max(0, cur - 1)
                elif k == "right" or k == "ctrl-f":
                    cur = min(len(text), cur + 1)
                elif k == "home" or k == "ctrl-a":
                    cur = 0
                elif k == "end" or k == "ctrl-e":
                    cur = len(text)
                elif k == "ctrl-u":
                    text = text[cur:]
                    cur = 0
                elif k == "ctrl-k":
                    text = text[:cur]
                elif k == "ctrl-w":
                    j = cur
                    while j > 0 and text[j - 1] == " ":
                        j -= 1
                    while j > 0 and text[j - 1] != " ":
                        j -= 1
                    text = text[:j] + text[cur:]
                    cur = j
                elif k == "up" or k == "ctrl-p":
                    if hist and hidx > 0:
                        if hidx == len(hist):
                            saved = text
                        hidx -= 1
                        text = hist[hidx]
                        cur = len(text)
                elif k == "down" or k == "ctrl-n":
                    if hist and hidx < len(hist):
                        hidx += 1
                        text = hist[hidx] if hidx < len(hist) else saved
                        cur = len(text)
                elif ev.text is not None and not ev.ctrl and not ev.alt:
                    text = text[:cur] + ev.text + text[cur:]
                    cur += len(ev.text)
                redraw()
        finally:
            self.show_cursor(False)
            self.move(0, row)
            self.write("\x1b[0m\x1b[2K")
            self.flush()


# --------------------------------------------------------------------------- #
# Painter
# --------------------------------------------------------------------------- #

RGB = tuple[int, int, int] | None
Cell = tuple[str, RGB, RGB, int]

_ATTR_CODES: tuple[tuple[int, str], ...] = ((1, "1"), (2, "4"), (4, "3"), (8, "7"), (16, "2"))


def _sgr(fg: RGB, bg: RGB, attrs: int) -> str:
    parts = ["0"]
    if attrs:
        parts.extend(code for bit, code in _ATTR_CODES if attrs & bit)
    if fg is not None:
        parts.append(f"38;2;{fg[0]};{fg[1]};{fg[2]}")
    if bg is not None:
        parts.append(f"48;2;{bg[0]};{bg[1]};{bg[2]}")
    return "\x1b[" + ";".join(parts) + "m"


class Painter:
    """Differential renderer.

    ``paint(frame)`` compares against the previous frame and emits only the
    changed cells, coalescing horizontal runs with identical style into a
    single SGR + text run.  Output is wrapped in synchronized-output mode
    (``CSI ?2026 h/l``) so terminals show a tear-free frame."""

    BOLD = 1
    UNDER = 2
    ITALIC = 4
    REVERSE = 8
    DIM = 16

    def __init__(self, term: Terminal) -> None:
        self.term = term
        self._prev: list[list[Cell]] | None = None
        self._sgr_cache: dict[tuple[RGB, RGB, int], str] = {}

    def invalidate(self) -> None:
        """Forget the previous frame so the next paint repaints everything."""
        self._prev = None

    def paint_full(self, frame: list[list[Cell]], cursor: tuple[int, int] | None = None) -> int:
        self.invalidate()
        return self.paint(frame, cursor)

    def paint(self, frame: list[list[Cell]], cursor: tuple[int, int] | None = None) -> int:
        """Emit changes between the previous frame and ``frame``.

        Returns the number of cells written.  If ``cursor`` is (col, row) the
        cursor is shown there afterwards; otherwise it stays hidden."""
        prev = self._prev
        full = prev is None or len(prev) != len(frame)
        out: list[str] = ["\x1b[?2026h"]
        if full:
            out.append("\x1b[2J")
        w = out.append
        sgr_cache = self._sgr_cache
        cur_style: tuple[RGB, RGB, int] | None = None
        written = 0
        for y, line in enumerate(frame):
            pline = None if full else prev[y]  # type: ignore[index]
            if pline is line:
                continue
            if pline is not None and len(pline) != len(line):
                pline = None
            x = 0
            n = len(line)
            while x < n:
                cell = line[x]
                if pline is not None and pline[x] == cell:
                    x += 1
                    continue
                # start of a changed run at x
                w(f"\x1b[{y + 1};{x + 1}H")
                while x < n:
                    cell = line[x]
                    if pline is not None and pline[x] == cell:
                        # skip small unchanged gaps (cheaper than a cursor move)
                        if (x + 1 < n and pline[x + 1] != line[x + 1]) or \
                           (x + 2 < n and pline[x + 2] != line[x + 2]):
                            pass  # re-emit this cell to keep the run going
                        else:
                            break
                    ch, fg, bg, attrs = cell
                    if ch == "":
                        x += 1
                        continue  # right half of a wide char
                    style = (fg, bg, attrs)
                    if style != cur_style:
                        s = sgr_cache.get(style)
                        if s is None:
                            s = sgr_cache[style] = _sgr(fg, bg, attrs)
                        w(s)
                        cur_style = style
                    w(ch)
                    written += 1
                    x += 1
        w("\x1b[0m")
        if cursor is not None:
            w(f"\x1b[{cursor[1] + 1};{cursor[0] + 1}H\x1b[?25h")
        else:
            w("\x1b[?25l")
        w("\x1b[?2026l")
        self.term.write("".join(out))
        self.term.flush()
        # keep a shallow copy so the caller can mutate its frame in place
        self._prev = [list(row) for row in frame]
        return written


# --------------------------------------------------------------------------- #
# Store
# --------------------------------------------------------------------------- #


class Store:
    """Persistent browser state under ``~/.config/pixelbrowse/``.

    * history.jsonl -- {url,title,ts} per line, capped to ``HISTORY_CAP``
    * bookmarks.json -- [{url,title,tags}]
    * session.json   -- list of open tab urls
    """

    HISTORY_CAP = 5000

    def __init__(self, root: str | os.PathLike[str] | None = None) -> None:
        if root is None:
            base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
            root = os.path.join(base, "pixelbrowse")
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.history_path = self.root / "history.jsonl"
        self.bookmarks_path = self.root / "bookmarks.json"
        self.session_path = self.root / "session.json"
        self._history: list[tuple[str, str, float]] = self._load_history()
        self._bookmarks: list[dict] = self._load_json(self.bookmarks_path, [])

    # -- helpers ----------------------------------------------------------- #
    @staticmethod
    def _load_json(path: Path, default):
        try:
            with open(path, encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return default

    @staticmethod
    def _save_json(path: Path, data) -> None:
        tmp = path.with_suffix(path.suffix + ".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
        os.replace(tmp, path)

    def _load_history(self) -> list[tuple[str, str, float]]:
        items: list[tuple[str, str, float]] = []
        try:
            with open(self.history_path, encoding="utf-8") as f:
                for line in f:
                    try:
                        d = json.loads(line)
                        items.append((str(d["url"]), str(d.get("title", "")), float(d.get("ts", 0))))
                    except (ValueError, KeyError, TypeError):
                        continue
        except OSError:
            pass
        return items[-self.HISTORY_CAP:]

    def _rewrite_history(self) -> None:
        tmp = self.history_path.with_suffix(".jsonl.tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            for url, title, ts in self._history:
                f.write(json.dumps({"url": url, "title": title, "ts": ts}, ensure_ascii=False) + "\n")
        os.replace(tmp, self.history_path)

    # -- history ----------------------------------------------------------- #
    def add_history(self, url: str, title: str = "") -> None:
        entry = (url, title, time.time())
        self._history.append(entry)
        if len(self._history) > self.HISTORY_CAP:
            self._history = self._history[-self.HISTORY_CAP:]
            self._rewrite_history()
        else:
            with open(self.history_path, "a", encoding="utf-8") as f:
                f.write(json.dumps({"url": url, "title": title, "ts": entry[2]}, ensure_ascii=False) + "\n")

    def iter_history(self) -> Iterator[tuple[str, str, float]]:
        """Most-recent-first, unique by url."""
        seen: set[str] = set()
        for item in reversed(self._history):
            if item[0] in seen:
                continue
            seen.add(item[0])
            yield item

    def history(self, limit: int = 100) -> list[tuple[str, str, float]]:
        out: list[tuple[str, str, float]] = []
        for item in self.iter_history():
            out.append(item)
            if len(out) >= limit:
                break
        return out

    def clear_history(self) -> None:
        self._history = []
        self._rewrite_history()

    # -- bookmarks --------------------------------------------------------- #
    def add_bookmark(self, url: str, title: str = "", tags: list[str] | None = None) -> None:
        self._bookmarks = [b for b in self._bookmarks if b.get("url") != url]
        self._bookmarks.append({"url": url, "title": title, "tags": list(tags or [])})
        self._save_json(self.bookmarks_path, self._bookmarks)

    def remove_bookmark(self, url: str) -> bool:
        before = len(self._bookmarks)
        self._bookmarks = [b for b in self._bookmarks if b.get("url") != url]
        if len(self._bookmarks) != before:
            self._save_json(self.bookmarks_path, self._bookmarks)
            return True
        return False

    def bookmarks(self) -> list[dict]:
        return [dict(b) for b in self._bookmarks]

    def is_bookmarked(self, url: str) -> bool:
        return any(b.get("url") == url for b in self._bookmarks)

    # -- session ----------------------------------------------------------- #
    def save_session(self, urls: list[str]) -> None:
        self._save_json(self.session_path, list(urls))

    def load_session(self) -> list[str]:
        data = self._load_json(self.session_path, [])
        return [str(u) for u in data] if isinstance(data, list) else []

    # -- completion -------------------------------------------------------- #
    def complete(self, prefix: str, limit: int = 20) -> list[str]:
        """URL suggestions whose url or title contains ``prefix`` (case-insensitive);
        bookmarks first, then history most-recent-first."""
        q = prefix.lower().strip()
        out: list[str] = []
        seen: set[str] = set()
        for b in self._bookmarks:
            u = b.get("url", "")
            if u not in seen and (q in u.lower() or q in str(b.get("title", "")).lower()):
                seen.add(u)
                out.append(u)
        for u, t, _ in self.iter_history():
            if u not in seen and (q in u.lower() or q in t.lower()):
                seen.add(u)
                out.append(u)
            if len(out) >= limit:
                break
        return out[:limit]


# --------------------------------------------------------------------------- #
# Spinner
# --------------------------------------------------------------------------- #


class Spinner:
    FRAMES = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"

    def __init__(self) -> None:
        self._i = 0

    def next(self) -> str:
        ch = self.FRAMES[self._i % len(self.FRAMES)]
        self._i += 1
        return ch


# --------------------------------------------------------------------------- #
# Self-tests
# --------------------------------------------------------------------------- #


def _selftest() -> None:  # pragma: no cover
    import io
    import random
    import tempfile

    fails = 0

    def check(cond: bool, msg: str) -> None:
        nonlocal fails
        print(("  ok   " if cond else "  FAIL ") + msg)
        if not cond:
            fails += 1

    print("[parser]")
    def one(b: bytes):
        evs, rest = parse_events(b)
        return evs, rest
    evs, rest = one(b"\x1b[A\x1b[B\x1b[C\x1b[D")
    check([e.name for e in evs] == ["up", "down", "right", "left"] and rest == b"", "arrows")
    evs, _ = one(b"\x1b[1;5A")
    check(evs[0].name == "up" and evs[0].ctrl and not evs[0].shift, "ctrl-up")
    evs, _ = one(b"\x1b[1;2C")
    check(evs[0].name == "right" and evs[0].shift, "shift-right")
    evs, _ = one(b"\x1b[15~")
    check(evs[0].name == "f5", "F5")
    evs, _ = one(b"\x1bOP\x1bOA")
    check([e.name for e in evs] == ["f1", "up"], "SS3 f1/up")
    evs, _ = one(b"\x1b[<0;10;5M")
    m = evs[0]
    check(isinstance(m, Mouse) and m.kind == "press" and m.button == 1 and (m.col, m.row) == (9, 4), "mouse press")
    evs, _ = one(b"\x1b[<0;10;5m")
    check(evs[0].kind == "release" and evs[0].button == 1, "mouse release")
    evs, _ = one(b"\x1b[<64;1;1M\x1b[<65;1;1M")
    check([e.kind for e in evs] == ["wheel_up", "wheel_down"], "wheel")
    evs, _ = one(b"\x1b[<32;3;4M")
    check(evs[0].kind == "drag" and evs[0].button == 1, "drag")
    evs, _ = one(b"\x1b[<35;3;4M")
    check(evs[0].kind == "move" and evs[0].button == 0, "move")
    evs, _ = one(b"\x1b[<28;3;4M")  # 16 ctrl + 8 alt + 4 shift + button 1
    check(evs[0].ctrl and evs[0].alt and evs[0].shift and evs[0].button == 1 and evs[0].kind == "press", "mouse modifiers")
    evs, _ = one(b"\x1b[<2;7;7M")
    check(evs[0].button == 3, "right button")
    evs, rest = one(b"\x1b[200~hello\nworld\x1b[201~x")
    check(isinstance(evs[0], Paste) and evs[0].text == "hello\nworld" and evs[1].name == "x", "bracketed paste")
    evs, rest = one(b"\x1b[200~partial")
    check(evs == [] and rest == b"\x1b[200~partial", "incomplete paste kept")
    evs, _ = one(b"\x1bx")
    check(evs[0].name == "x" and evs[0].alt, "alt-x")
    evs, _ = one("é".encode())
    check(evs[0].name == "é" and evs[0].text == "é", "utf-8 é")
    evs, _ = one("日".encode())
    check(evs[0].name == "日" and evs[0].text == "日", "utf-8 日")
    evs, rest = one("日".encode()[:2])
    check(evs == [] and rest == "日".encode()[:2], "incomplete utf-8 kept")
    evs, _ = one(b"\x03")
    check(evs[0].name == "ctrl-c" and evs[0].ctrl, "ctrl-c")
    evs, _ = one(b"\x7f\x08")
    check([e.name for e in evs] == ["backspace", "backspace"], "backspace")
    evs, _ = one(b"\r\t A")
    check([e.name for e in evs] == ["enter", "tab", "space", "A"] and evs[3].shift and evs[3].text == "A", "enter/tab/space/A")
    evs, rest = one(b"\x1b")
    check(evs == [] and rest == b"\x1b", "lone ESC kept for timeout")
    evs, rest = one(b"\x1b[1;5")
    check(evs == [] and rest == b"\x1b[1;5", "partial CSI kept")
    evs, _ = one(b"\x1b[I\x1b[O")
    check([e.name for e in evs] == ["focus_in", "focus_out"], "focus events")
    evs, _ = one(b"\x1b[3;5~")
    check(evs[0].name == "delete" and evs[0].ctrl, "ctrl-delete")
    evs, _ = one(b"\x1b[Z")
    check(evs[0].name == "tab" and evs[0].shift, "backtab")

    print("[painter]")
    W, H = 200, 60
    rnd = random.Random(1)
    def rand_cell() -> Cell:
        return (chr(rnd.randint(33, 126)), (rnd.randint(0, 255),) * 3, None, 0)
    def frame_styled() -> list[list[Cell]]:
        # realistic: long runs of same style
        fr = []
        for y in range(H):
            fg = (y * 4 % 256, 100, 200)
            fr.append([(chr(33 + (x + y) % 90), fg, (20, 20, 30), 0) for x in range(W)])
        return fr
    class _Sink(io.BytesIO):
        pass
    sink = _Sink()
    t = Terminal(out=sink, inp=io.BytesIO())
    p = Painter(t)
    f1 = frame_styled()
    t0 = time.perf_counter(); n = p.paint(f1); t1 = time.perf_counter()
    b_full = len(sink.getvalue()); sink.seek(0); sink.truncate()
    print(f"  full 200x60 (styled rows): {(t1 - t0) * 1000:.2f} ms, {n} cells, {b_full} bytes")
    f2 = [list(r) for r in f1]
    for _ in range(W * H // 100):
        f2[rnd.randrange(H)][rnd.randrange(W)] = rand_cell()
    t0 = time.perf_counter(); n = p.paint(f2); t1 = time.perf_counter()
    b_1pct = len(sink.getvalue()); sink.seek(0); sink.truncate()
    print(f"  1% changed:                {(t1 - t0) * 1000:.2f} ms, {n} cells, {b_1pct} bytes")
    t0 = time.perf_counter(); n = p.paint(f2); t1 = time.perf_counter()
    b_same = len(sink.getvalue()); sink.seek(0); sink.truncate()
    print(f"  unchanged:                 {(t1 - t0) * 1000:.2f} ms, {n} cells, {b_same} bytes")
    check(n == 0, "unchanged frame writes 0 cells")
    f3 = [[rand_cell() for _ in range(W)] for _ in range(H)]
    t0 = time.perf_counter(); n = p.paint(f3); t1 = time.perf_counter()
    b_rand = len(sink.getvalue()); sink.seek(0); sink.truncate()
    print(f"  full random styles:        {(t1 - t0) * 1000:.2f} ms, {n} cells, {b_rand} bytes")
    check(n == W * H, "full random paints all cells")
    # wide char handling + cursor
    fw = [[("日", None, None, 0), ("", None, None, 0), ("x", None, None, Painter.BOLD)]]
    p.paint_full(fw, cursor=(2, 0))
    o = sink.getvalue().decode(); sink.seek(0); sink.truncate()
    check("日" in o and "\x1b[1;3H" not in o.split("日")[1].split("x")[0] and "\x1b[?25h" in o and "\x1b[0;1m" in o, "wide char skip, bold, cursor shown")
    check(o.startswith("\x1b[?2026h") and o.endswith("\x1b[?2026l"), "synchronized output wrapper")

    print("[store]")
    with tempfile.TemporaryDirectory() as d:
        s = Store(d)
        s.add_history("https://a.example/", "Alpha")
        s.add_history("https://b.example/", "Beta")
        s.add_history("https://a.example/", "Alpha again")
        h = s.history(10)
        check([u for u, _, _ in h] == ["https://a.example/", "https://b.example/"], "history unique, recent first")
        s.add_bookmark("https://c.example/", "Gamma", ["x"])
        s.add_bookmark("https://c.example/", "Gamma2")
        check(len(s.bookmarks()) == 1 and s.bookmarks()[0]["title"] == "Gamma2", "bookmark dedupe")
        s.save_session(["https://a.example/", "https://c.example/"])
        s2 = Store(d)
        check(s2.load_session() == ["https://a.example/", "https://c.example/"], "session round-trip")
        check([u for u, _, _ in s2.history(10)] == ["https://a.example/", "https://b.example/"], "history reload")
        check(s2.complete("gam") == ["https://c.example/"], "complete by title")
        check(s2.complete("example")[0] == "https://c.example/" and len(s2.complete("example")) == 3, "complete bookmarks first")
        check(s2.remove_bookmark("https://c.example/") and not s2.bookmarks(), "remove bookmark")
        for i in range(Store.HISTORY_CAP + 50):
            s2.add_history(f"https://n{i}.example/", "")
        s3 = Store(d)
        check(len(s3._history) == Store.HISTORY_CAP and s3.history(1)[0][0].startswith(f"https://n{Store.HISTORY_CAP + 49}"), "history cap")

    print("[spinner]")
    sp = Spinner()
    check("".join(sp.next() for _ in range(10)) == Spinner.FRAMES and sp.next() == Spinner.FRAMES[0], "spinner cycles")

    print("[pty]")
    import pty
    pid, fd = pty.fork()
    if pid == 0:  # child
        try:
            with Terminal() as term:
                cols, rows = term.size()
                ev = term.read_event(timeout=5)
                term.restore()
            sys.stdout.write(f"RESULT size={cols}x{rows} ev={ev!r}\n")
            sys.stdout.flush()
        finally:
            os._exit(0)
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", 30, 100, 0, 0))
    time.sleep(0.3)
    os.write(fd, b"\x1b[A")
    out = b""
    end = time.monotonic() + 5
    while time.monotonic() < end:
        r, _, _ = select.select([fd], [], [], 0.2)
        if r:
            try:
                chunk = os.read(fd, 4096)
            except OSError:
                break
            if not chunk:
                break
            out += chunk
        if b"RESULT" in out and b"\n" in out.split(b"RESULT", 1)[1]:
            break
    os.waitpid(pid, 0)
    txt = out.decode("utf-8", "replace")
    res = txt[txt.find("RESULT"):].splitlines()[0] if "RESULT" in txt else ""
    print("  child: " + res)
    check("name='up'" in res, "pty child received 'up'")
    check("\x1b[?1049h" in txt and "\x1b[?1049l" in txt and "\x1b[?1006h" in txt or "1006h" in txt, "alt screen + mouse enable/disable emitted")

    print(f"\n{'ALL OK' if not fails else f'{fails} FAILURES'}")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    _selftest()
