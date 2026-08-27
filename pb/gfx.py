"""Terminal graphics capability detection and image encoders.

This module answers two questions for a terminal web browser that paints
page pixels into a character-cell grid:

1. *What can this terminal do?*  :func:`detect` probes the tty (kitty
   graphics, sixel via DA1, cell pixel size via ``CSI 16 t`` / ``CSI 14 t``)
   with a hard timeout and returns a :class:`Caps` record.  Environment
   heuristics (``$TERM_PROGRAM``, ``$KITTY_WINDOW_ID``, ``$COLORTERM``,
   ``$TMUX``) fill in what cannot be probed, and ``PB_GFX`` forces a mode.

2. *How do I draw?*  :func:`kitty_image`, :func:`sixel_image` and
   :func:`iterm_image` turn a Pillow image into an escape string that places
   it at a cell position scaled to a cell rectangle.  :func:`halfblock_rows`
   is a fast pixel-to-cell sampler for the universal ``▀`` fallback.

Only the standard library and Pillow are used.
"""

from __future__ import annotations

import base64
import io
import os
import select
import sys
import termios
import time
import tty
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover
    from PIL.Image import Image

__all__ = [
    "Caps",
    "detect",
    "wrap_tmux",
    "kitty_image",
    "kitty_delete",
    "sixel_image",
    "iterm_image",
    "best_mode",
    "halfblock_rows",
]

ESC = "\x1b"
ST = "\x1b\\"
KITTY_CHUNK = 4096  # bytes of base64 payload per APC chunk


@dataclass
class Caps:
    """Capabilities of the controlling terminal."""

    truecolor: bool
    kitty: bool  # kitty graphics protocol supported
    sixel: bool
    iterm: bool  # iTerm2 inline images (OSC 1337)
    tmux: bool  # running inside tmux (need passthrough wrapping)
    cell_w: int  # pixel width of one cell (fallback 8)
    cell_h: int  # pixel height of one cell (fallback 16)
    cols: int
    rows: int
    sync_output: bool = True  # assume CSI ?2026 h/l is safe to use


# --------------------------------------------------------------------------
# tmux passthrough
# --------------------------------------------------------------------------


def wrap_tmux(seq: str) -> str:
    """Wrap ``seq`` in a tmux DCS passthrough (``ESC P tmux ; ... ESC \\``).

    Every ``ESC`` inside the payload is doubled, as tmux requires.  tmux must
    have ``allow-passthrough on`` for the inner sequence to reach the outer
    terminal.
    """
    return ESC + "Ptmux;" + seq.replace(ESC, ESC + ESC) + ST


def _maybe_wrap(seq: str, caps: Caps) -> str:
    return wrap_tmux(seq) if caps.tmux else seq


# --------------------------------------------------------------------------
# Detection
# --------------------------------------------------------------------------


def _env_defaults() -> Caps:
    """Caps derived purely from environment variables (no tty probing)."""
    env = os.environ
    term = env.get("TERM", "")
    term_program = env.get("TERM_PROGRAM", "")
    colorterm = env.get("COLORTERM", "").lower()
    truecolor = colorterm in ("truecolor", "24bit") or "kitty" in term or term_program in (
        "iTerm.app",
        "WezTerm",
        "ghostty",
        "vscode",
    )
    kitty = bool(env.get("KITTY_WINDOW_ID")) or term == "xterm-kitty" or term_program == "ghostty"
    iterm = term_program == "iTerm.app" or bool(env.get("ITERM_SESSION_ID")) or term_program == "WezTerm"
    sixel = term_program in ("WezTerm", "mlterm") or "foot" in term or env.get("XTERM_VERSION", "") != ""
    try:
        size = os.get_terminal_size()
        cols, rows = size.columns, size.lines
    except OSError:
        cols, rows = 0, 0
    if cols <= 0 or rows <= 0:
        cols, rows = 80, 24
    return Caps(
        truecolor=truecolor,
        kitty=kitty,
        sixel=sixel,
        iterm=iterm,
        tmux=bool(env.get("TMUX")),
        cell_w=8,
        cell_h=16,
        cols=cols,
        rows=rows,
        sync_output=True,
    )


def _read_until_deadline(fd: int, deadline: float, done) -> bytes:
    """Read bytes from ``fd`` until ``done(buf)`` is true or the deadline passes."""
    buf = bytearray()
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            r, _, _ = select.select([fd], [], [], remaining)
        except (OSError, ValueError):
            break
        if not r:
            break
        try:
            chunk = os.read(fd, 4096)
        except OSError:
            break
        if not chunk:
            break
        buf += chunk
        if done(bytes(buf)):
            break
    return bytes(buf)


def _drain(fd: int, timeout: float = 0.02) -> None:
    """Discard any pending input (leftover responses) without blocking."""
    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        try:
            r, _, _ = select.select([fd], [], [], remaining)
            if not r:
                return
            if not os.read(fd, 4096):
                return
        except (OSError, ValueError):
            return


def _query(fd_in: int, fd_out: int, seq: str, done, timeout: float, tmux: bool) -> bytes:
    """Send ``seq`` (tmux-wrapped if needed) and collect the response."""
    payload = wrap_tmux(seq) if tmux else seq
    try:
        os.write(fd_out, payload.encode())
    except OSError:
        return b""
    return _read_until_deadline(fd_in, time.monotonic() + timeout, done)


def _apply_override(caps: Caps) -> Caps:
    mode = os.environ.get("PB_GFX", "").strip().lower()
    if mode in ("half", "kitty", "sixel", "iterm"):
        caps.kitty = mode == "kitty"
        caps.sixel = mode == "sixel"
        caps.iterm = mode == "iterm"
    return caps


def detect(timeout: float = 0.25, fd_in=None, fd_out=None) -> Caps:
    """Probe the terminal and return its :class:`Caps`.

    If stdin is not a tty the environment-derived defaults are returned
    without any probing.  The tty is placed in raw mode only for the
    duration of the queries and is always restored, even on exceptions.
    Each query is bounded by ``timeout`` seconds and the whole call by a
    hard deadline of ``2 * timeout``.

    ``PB_GFX=half|kitty|sixel|iterm`` overrides the protocol flags.
    """
    caps = _env_defaults()
    fd_in = sys.stdin.fileno() if fd_in is None else fd_in
    fd_out = sys.stdout.fileno() if fd_out is None else fd_out
    try:
        if not os.isatty(fd_in):
            return _apply_override(caps)
        saved = termios.tcgetattr(fd_in)
    except (OSError, ValueError, termios.error):
        return _apply_override(caps)

    hard_deadline = time.monotonic() + max(timeout, 0.05) * 2
    tmux = caps.tmux

    def left() -> float:
        return max(0.0, min(timeout, hard_deadline - time.monotonic()))

    try:
        tty.setraw(fd_in, termios.TCSANOW)
        _drain(fd_in)

        # --- kitty graphics query -------------------------------------
        kq = f"{ESC}_Gi=31,s=1,v=1,a=q,t=d,f=24;AAAA{ST}"
        # Also send DA1 after it, so a terminal that ignores APC still answers
        # something and we don't burn the full timeout on a silent query.
        resp = _query(
            fd_in, fd_out, kq + f"{ESC}[c",
            lambda b: b"\x1b[?" in b and b.endswith(b"c"),
            left(), tmux,
        )
        caps.kitty = b"\x1b_Gi=31;OK" in resp
        # DA1: ESC [ ? Ps ; Ps ... c
        da_start = resp.find(b"\x1b[?")
        if da_start >= 0:
            da_end = resp.find(b"c", da_start)
            if da_end > da_start:
                params = resp[da_start + 3 : da_end].decode("ascii", "replace").split(";")
                caps.sixel = "4" in params or caps.sixel

        # --- cell pixel size ------------------------------------------
        got_cell = False
        if left() > 0:
            resp = _query(
                fd_in, fd_out, f"{ESC}[16t",
                lambda b: b"\x1b[6;" in b and b.endswith(b"t"),
                left(), tmux,
            )
            got_cell = _parse_size_reply(caps, resp, 6)
        if not got_cell and left() > 0:
            resp = _query(
                fd_in, fd_out, f"{ESC}[14t",
                lambda b: b"\x1b[4;" in b and b.endswith(b"t"),
                left(), tmux,
            )
            _parse_size_reply(caps, resp, 4)
        _drain(fd_in)
    except Exception:  # noqa: BLE001 - never let probing crash the app
        pass
    finally:
        try:
            termios.tcsetattr(fd_in, termios.TCSADRAIN, saved)
        except termios.error:
            pass
    return _apply_override(caps)


def _parse_size_reply(caps: Caps, resp: bytes, kind: int) -> bool:
    """Parse ``ESC [ kind ; H ; W t``.  kind 6 = cell px, kind 4 = text area px."""
    key = f"\x1b[{kind};".encode()
    i = resp.find(key)
    if i < 0:
        return False
    j = resp.find(b"t", i)
    if j < 0:
        return False
    try:
        h, w = (int(x) for x in resp[i + len(key) : j].split(b";")[:2])
    except ValueError:
        return False
    if kind == 6:
        if w > 0 and h > 0:
            caps.cell_w, caps.cell_h = w, h
            return True
        return False
    if w > 0 and h > 0 and caps.cols > 0 and caps.rows > 0:
        cw, ch = w // caps.cols, h // caps.rows
        if cw > 0 and ch > 0:
            caps.cell_w, caps.cell_h = cw, ch
            return True
    return False


def best_mode(caps: Caps) -> str:
    """Pick the richest available drawing mode: kitty > sixel > iterm > half."""
    if caps.kitty:
        return "kitty"
    if caps.sixel:
        return "sixel"
    if caps.iterm:
        return "iterm"
    return "half"


# --------------------------------------------------------------------------
# Encoders
# --------------------------------------------------------------------------


def _cup(col: int, row: int) -> str:
    """Cursor-position CSI for 0-based ``col``/``row``."""
    return f"{ESC}[{row + 1};{col + 1}H"


def _to_rgb(img: "Image") -> "Image":
    return img if img.mode == "RGB" else img.convert("RGB")


def kitty_image(
    img: "Image",
    col: int,
    row: int,
    cols: int,
    rows: int,
    image_id: int,
    caps: Caps,
    png: bool = False,
) -> str:
    """Escape string placing ``img`` at cell ``(col, row)`` scaled to ``cols x rows``.

    Uses the kitty graphics protocol with direct transmission: ``f=24`` raw
    RGB by default, or ``f=100`` PNG when ``png`` is true.  Data is base64
    encoded and split into 4096-byte chunks (``m=1`` on all but the last,
    ``m=0`` on the last).  ``a=T`` transmits and displays, ``q=2`` suppresses
    responses, ``c``/``r`` let the terminal scale to the cell rectangle.
    """
    if png:
        buf = io.BytesIO()
        _to_rgb(img).save(buf, format="PNG", optimize=False)
        data = buf.getvalue()
        fmt = "f=100"
    else:
        rgb = _to_rgb(img)
        data = rgb.tobytes()
        fmt = f"f=24,s={rgb.width},v={rgb.height}"
    b64 = base64.b64encode(data).decode("ascii")
    chunks = [b64[i : i + KITTY_CHUNK] for i in range(0, len(b64), KITTY_CHUNK)] or [""]
    parts = [_cup(col, row)]
    ctrl = f"a=T,q=2,i={image_id},{fmt},c={cols},r={rows}"
    last = len(chunks) - 1
    for n, chunk in enumerate(chunks):
        m = 0 if n == last else 1
        head = f"{ctrl},m={m}" if n == 0 else f"m={m}"
        parts.append(_maybe_wrap(f"{ESC}_G{head};{chunk}{ST}", caps))
    return "".join(parts)


def kitty_delete(image_id: int, caps: Caps) -> str:
    """Escape string deleting the kitty image with ``image_id`` (``a=d,d=i``)."""
    return _maybe_wrap(f"{ESC}_Ga=d,d=i,i={image_id},q=2{ST}", caps)


def sixel_image(
    img: "Image",
    col: int,
    row: int,
    cols: int,
    rows: int,
    caps: Caps,
    colors: int = 256,
) -> str:
    """Pure-Python sixel encoding of ``img`` placed at ``(col, row)``.

    The image is resized to ``cols*cell_w x rows*cell_h`` pixels, quantised
    to ``colors`` entries with Pillow, and emitted as ``DCS q`` with palette
    definitions (``#i;2;r;g;b`` in percent) followed by 6-row bands using
    run-length encoding (``!n``), ``$`` (carriage return) and ``-`` (newline).
    """
    from PIL import Image

    w, h = max(1, cols * caps.cell_w), max(1, rows * caps.cell_h)
    src = _to_rgb(img).resize((w, h), Image.BOX)
    colors = max(2, min(256, colors))
    q = src.quantize(colors)
    pal = q.getpalette()[: 3 * colors]
    idx = q.tobytes()  # one byte per pixel, row-major
    used = set(idx)

    out = [_cup(col, row), f"{ESC}Pq", f'"1;1;{w};{h}']
    for c in sorted(used):
        r, g, b = pal[3 * c : 3 * c + 3]
        out.append(f"#{c};2;{r * 100 // 255};{g * 100 // 255};{b * 100 // 255}")

    for y0 in range(0, h, 6):
        nrows = min(6, h - y0)
        band = [idx[(y0 + k) * w : (y0 + k + 1) * w] for k in range(nrows)]
        band_used = set().union(*(set(r) for r in band))
        # Precompute per-pixel sixel bits for each colour present in the band.
        bits_per_color: dict[int, bytearray] = {c: bytearray(w) for c in band_used}
        for k, rowbytes in enumerate(band):
            bit = 1 << k
            for x, c in enumerate(rowbytes):
                bits_per_color[c][x] |= bit
        first = True
        for c in sorted(band_used):
            bits = bits_per_color[c]
            if not first:
                out.append("$")
            first = False
            out.append(f"#{c}")
            # RLE over the band. Trailing zeros can be dropped.
            end = w
            while end > 0 and bits[end - 1] == 0:
                end -= 1
            x = 0
            seg: list[str] = []
            while x < end:
                v = bits[x]
                run = x + 1
                while run < end and bits[run] == v:
                    run += 1
                n = run - x
                ch = chr(63 + v)
                seg.append(ch * n if n < 4 else f"!{n}{ch}")
                x = run
            out.append("".join(seg))
        out.append("-")
    out.append(ST)
    return _maybe_wrap("".join(out), caps)


def iterm_image(
    img: "Image", col: int, row: int, cols: int, rows: int, caps: Caps
) -> str:
    """iTerm2 inline image (OSC 1337) placed at ``(col, row)`` sized ``cols x rows``."""
    buf = io.BytesIO()
    _to_rgb(img).save(buf, format="PNG")
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    seq = (
        f"{ESC}]1337;File=inline=1;size={buf.tell()};width={cols};height={rows};"
        f"preserveAspectRatio=0:{b64}\x07"
    )
    return _cup(col, row) + _maybe_wrap(seq, caps)


def halfblock_rows(
    img: "Image", cols: int, rows: int
) -> list[list[tuple[tuple[int, int, int], tuple[int, int, int]]]]:
    """Sample ``img`` into a ``cols x rows`` grid of (top_rgb, bottom_rgb) pairs.

    The image is resized to ``cols x 2*rows`` with a box filter; each cell
    then gets the pixel above and below it, ready for ``▀`` rendering with a
    foreground/background colour pair.  Uses ``tobytes()`` and slicing rather
    than per-pixel access for speed.
    """
    from PIL import Image

    cols, rows = max(1, cols), max(1, rows)
    small = _to_rgb(img).resize((cols, 2 * rows), Image.BOX)
    raw = small.tobytes()
    stride = cols * 3
    out = []
    for r in range(rows):
        top = raw[2 * r * stride : (2 * r + 1) * stride]
        bot = raw[(2 * r + 1) * stride : (2 * r + 2) * stride]
        # Zip triples via slicing; this is the hot path.
        tr, tg, tb = top[0::3], top[1::3], top[2::3]
        br, bg, bb = bot[0::3], bot[1::3], bot[2::3]
        out.append(list(zip(zip(tr, tg, tb), zip(br, bg, bb))))
    return out


# --------------------------------------------------------------------------
# Demo
# --------------------------------------------------------------------------


def _gradient(w: int = 320, h: int = 192) -> "Image":
    from PIL import Image

    data = bytearray(w * h * 3)
    for y in range(h):
        gy = y * 255 // max(1, h - 1)
        for x in range(w):
            i = (y * w + x) * 3
            data[i] = x * 255 // max(1, w - 1)
            data[i + 1] = gy
            data[i + 2] = 255 - ((data[i] + gy) >> 1)
    return Image.frombytes("RGB", (w, h), bytes(data))


def _main(argv: list[str]) -> int:
    from PIL import Image

    caps = detect()
    img = Image.open(argv[1]) if len(argv) > 1 else _gradient()
    mode = best_mode(caps)
    out = sys.stdout
    out.write(f"{ESC}[2J{ESC}[H{caps!r}\nmode={mode}\n")
    cols, rows = 40, 12
    top = 3
    if mode == "kitty":
        out.write(kitty_image(img, 0, top, cols, rows, 1, caps))
    elif mode == "sixel":
        out.write(sixel_image(img, 0, top, cols, rows, caps))
    elif mode == "iterm":
        out.write(iterm_image(img, 0, top, cols, rows, caps))
    else:
        out.write(_cup(0, top) + "(no pixel protocol; half-block only)")
    hb = halfblock_rows(img, cols, rows)
    y = top + rows + 1
    for r, line in enumerate(hb):
        parts = [_cup(0, y + r)]
        for (tr, tg, tb), (br, bg, bb) in line:
            parts.append(f"{ESC}[38;2;{tr};{tg};{tb}m{ESC}[48;2;{br};{bg};{bb}m▀")
        parts.append(f"{ESC}[0m")
        out.write("".join(parts))
    out.write(f"{ESC}[0m\n")
    out.flush()
    return 0


if __name__ == "__main__":
    sys.exit(_main(sys.argv))
