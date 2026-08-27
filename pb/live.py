"""Live video + synchronised audio helpers for the terminal web browser.

Two independent pieces:

* :class:`Screencast` -- wraps CDP ``Page.startScreencast`` on a Playwright
  (sync API) page so the app can grab the newest rendered frame at up to
  ~15 fps instead of paying ~300 ms per ``page.screenshot()``.

* :class:`Audio` -- drives an ``mpv --no-video`` process over its JSON IPC
  socket to play the audio track of the page URL (mpv uses yt-dlp for
  YouTube-style URLs) and keeps it in sync with the page's ``<video>``.

Plus small ``page.evaluate`` helpers to control / inspect the first visible
``<video>`` element: :func:`get_video_time`, :func:`video_control`,
:func:`video_rect`.

Threading notes
---------------
The Playwright sync API is *not* thread-safe. CDP event handlers registered
with ``cdp.on(...)`` run on the Playwright dispatcher thread (i.e. inside
whatever sync call the main thread is currently making). The screencast
handler therefore does the minimum: base64-decode -> PIL decode -> store
under a lock -> ack.  Nothing else in this module calls Playwright from a
foreign thread.

Screencast caveat
-----------------
``Page.startScreencast`` only emits a frame when the compositor produces a
new one; a visually static page yields *no* frames.  Use :meth:`Screencast.nudge`
to force one (measured: a ``Page.captureScreenshot`` via the same CDP session
reliably triggers a screencast frame; a JS no-op paint does too but is less
dependable).  Frames are only delivered while the page is considered
visible/focused by Chromium; headless is fine.

Run ``python -m pb.live`` for a smoke test that measures everything.
"""

from __future__ import annotations

import base64
import io
import json
import os
import socket
import subprocess
import tempfile
import threading
import time
from collections import deque
from typing import Any, Optional

from PIL import Image

__all__ = [
    "Screencast",
    "Audio",
    "get_video_time",
    "video_control",
    "video_rect",
    "CHROMIUM_ARGS",
]

#: Extra chromium args recommended when video playback is wanted.
CHROMIUM_ARGS = [
    "--autoplay-policy=no-user-gesture-required",
    "--mute-audio",  # Chromium's own audio is never wanted; mpv does audio
]


# ---------------------------------------------------------------------------
# Screencast
# ---------------------------------------------------------------------------
class Screencast:
    """Continuous page frames via CDP ``Page.startScreencast``.

    Parameters
    ----------
    page:
        A Playwright sync ``Page``.
    max_width, max_height:
        Chromium scales frames down to fit this box (aspect preserved).
    fps_cap:
        Only informational / used by :meth:`wait` polling granularity; Chromium
        decides the actual rate (~ compositor rate, typically <= 15-30 fps).
    fmt, quality:
        ``"jpeg"`` or ``"png"``; JPEG quality 0-100.
    """

    def __init__(
        self,
        page: Any,
        max_width: int,
        max_height: int,
        fps_cap: int = 15,
        fmt: str = "jpeg",
        quality: int = 70,
    ) -> None:
        self.page = page
        self.max_width = int(max_width)
        self.max_height = int(max_height)
        self.fps_cap = max(1, int(fps_cap))
        self.fmt = fmt
        self.quality = int(quality)

        self._cdp: Any = None
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._frame: Optional[Image.Image] = None
        self._meta: dict = {}
        self._seq = 0          # incremented per stored frame
        self._last_returned = 0
        self._times: deque[float] = deque(maxlen=60)
        self._running = False
        self.dropped = 0       # frames that failed to decode
        self.received = 0

    # -- lifecycle -----------------------------------------------------
    def start(self) -> None:
        """Open a CDP session and begin streaming frames."""
        if self._running:
            return
        self._cdp = self.page.context.new_cdp_session(self.page)
        self._cdp.on("Page.screencastFrame", self._on_frame)
        self._cdp.send(
            "Page.startScreencast",
            {
                "format": self.fmt,
                "quality": self.quality,
                "maxWidth": self.max_width,
                "maxHeight": self.max_height,
                "everyNthFrame": 1,
            },
        )
        self._running = True

    def stop(self) -> None:
        if not self._running:
            return
        self._running = False
        try:
            self._cdp.send("Page.stopScreencast")
        except Exception:
            pass
        try:
            self._cdp.detach()
        except Exception:
            pass
        self._cdp = None

    # -- handler (runs on playwright dispatcher thread; keep tiny) -------
    def _on_frame(self, params: dict) -> None:
        sid = params.get("sessionId")
        try:
            raw = base64.b64decode(params["data"])
            img = Image.open(io.BytesIO(raw))
            img.load()
            if img.mode != "RGB":
                img = img.convert("RGB")
            md = params.get("metadata", {}) or {}
            meta = {
                "deviceWidth": md.get("deviceWidth"),
                "deviceHeight": md.get("deviceHeight"),
                "scrollOffsetX": md.get("scrollOffsetX"),
                "scrollOffsetY": md.get("scrollOffsetY"),
                "pageScaleFactor": md.get("pageScaleFactor"),
                "timestamp": md.get("timestamp"),
                "received": time.monotonic(),
                "bytes": len(raw),
            }
            with self._cond:
                self._frame = img          # older frame is simply dropped
                self._meta = meta
                self._seq += 1
                self.received += 1
                self._times.append(meta["received"])
                self._cond.notify_all()
        except Exception:
            self.dropped += 1
        finally:
            if sid is not None and self._cdp is not None:
                try:
                    self._cdp.send("Page.screencastFrameAck", {"sessionId": sid})
                except Exception:
                    pass

    # -- consumers -------------------------------------------------------
    def latest(self) -> Optional[tuple[Image.Image, dict]]:
        """Newest frame (non-blocking); ``None`` if nothing received yet."""
        with self._lock:
            if self._frame is None:
                return None
            self._last_returned = self._seq
            return self._frame, dict(self._meta)

    def wait(self, timeout: float) -> Optional[tuple[Image.Image, dict]]:
        """Block up to ``timeout`` s for a frame newer than the last returned.

        **Call from the Playwright thread.**  The sync API runs its event loop
        on the calling thread and only dispatches CDP events while a
        Playwright call is in flight, so plain ``time.sleep``/``Condition.wait``
        would starve the screencast.  This method pumps the loop with short
        ``page.wait_for_timeout`` slices (granularity ``1/fps_cap``).
        """
        deadline = time.monotonic() + max(0.0, timeout)
        slice_ms = max(5.0, 1000.0 / self.fps_cap / 2)
        while True:
            with self._lock:
                if self._seq > self._last_returned:
                    self._last_returned = self._seq
                    return self._frame, dict(self._meta)  # type: ignore[return-value]
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            try:
                self.page.wait_for_timeout(min(slice_ms, remaining * 1000.0))
            except Exception:
                return None

    def pump(self, seconds: float) -> None:
        """Let Playwright dispatch events for ``seconds`` (see :meth:`wait`)."""
        self.page.wait_for_timeout(seconds * 1000.0)

    def nudge(self) -> None:
        """Force Chromium to emit a screencast frame for a static page.

        Measured on this machine: ``Page.captureScreenshot`` over the same CDP
        session reliably causes a fresh ``Page.screencastFrame`` (the capture
        forces a compositor frame).  Cost is a small-clip screenshot (~20 ms).
        Call it from the main (Playwright) thread only.
        """
        if not self._running or self._cdp is None:
            return
        try:
            self._cdp.send(
                "Page.captureScreenshot",
                {"format": "jpeg", "quality": 10,
                 "clip": {"x": 0, "y": 0, "width": 8, "height": 8, "scale": 1}},
            )
        except Exception:
            # fallback: a JS no-op paint
            try:
                self.page.evaluate(
                    "() => new Promise(r => {document.documentElement.style.outline='0px solid transparent';"
                    "requestAnimationFrame(() => {document.documentElement.style.outline='';"
                    "requestAnimationFrame(r)})})"
                )
            except Exception:
                pass

    @property
    def fps(self) -> float:
        """Rolling incoming frame rate over the last <=60 frames (0 if idle)."""
        with self._lock:
            ts = list(self._times)
        if len(ts) < 2:
            return 0.0
        span = ts[-1] - ts[0]
        # decay when no frames recently
        if time.monotonic() - ts[-1] > 2.0:
            return 0.0
        return (len(ts) - 1) / span if span > 0 else 0.0


# ---------------------------------------------------------------------------
# <video> helpers (page.evaluate; call from the Playwright thread)
# ---------------------------------------------------------------------------
_JS_FIND_VIDEO = """
() => {
  const vids = [...document.querySelectorAll('video')];
  const vis = v => { const r = v.getBoundingClientRect();
    return r.width > 0 && r.height > 0 && r.bottom > 0 && r.right > 0 &&
           r.top < innerHeight && r.left < innerWidth; };
  return vids.find(v => !v.paused && vis(v)) || vids.find(vis) || vids[0] || null;
}
"""


def get_video_time(page: Any) -> Optional[float]:
    """``currentTime`` of the first playing/visible ``<video>``; None if none."""
    try:
        return page.evaluate(
            f"() => {{ const v = ({_JS_FIND_VIDEO})(); return v ? v.currentTime : null; }}"
        )
    except Exception:
        return None


def video_rect(page: Any) -> Optional[dict]:
    """Bounding client rect of the visible ``<video>`` plus ``paused``/``duration``."""
    try:
        return page.evaluate(
            f"""() => {{ const v = ({_JS_FIND_VIDEO})(); if (!v) return null;
                const r = v.getBoundingClientRect();
                return {{x:r.x, y:r.y, width:r.width, height:r.height,
                         paused:v.paused, duration:v.duration, muted:v.muted,
                         readyState:v.readyState, videoWidth:v.videoWidth,
                         videoHeight:v.videoHeight}}; }}"""
        )
    except Exception:
        return None


def video_control(page: Any, action: str) -> Optional[dict]:
    """Control the first visible ``<video>``.

    ``action`` is one of ``play``, ``pause``, ``toggle``, ``seek+10``,
    ``seek-10`` (any ``seek<+/-N>`` works), ``mute`` (toggles muted).
    Returns the post-action state dict (``paused``, ``currentTime``, ``muted``)
    or None when no video exists.
    """
    act = action.strip().lower()
    delta = 0.0
    if act.startswith("seek"):
        try:
            delta = float(act[4:].replace("+", "") or 0)
        except ValueError:
            delta = 0.0
        act = "seek"
    if act not in ("play", "pause", "toggle", "seek", "mute"):
        raise ValueError(f"unknown video action {action!r}")
    try:
        return page.evaluate(
            f"""([act, delta]) => {{ const v = ({_JS_FIND_VIDEO})(); if (!v) return null;
              if (act === 'play') v.play().catch(()=>{{}});
              else if (act === 'pause') v.pause();
              else if (act === 'toggle') {{ v.paused ? v.play().catch(()=>{{}}) : v.pause(); }}
              else if (act === 'seek') v.currentTime = Math.max(0, v.currentTime + delta);
              else if (act === 'mute') v.muted = !v.muted;
              return {{paused: v.paused, currentTime: v.currentTime, muted: v.muted}}; }}""",
            [act, delta],
        )
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Audio via mpv JSON IPC
# ---------------------------------------------------------------------------
class Audio:
    """Audio-only mpv player controlled via ``--input-ipc-server``.

    Parameters
    ----------
    url:
        Page URL (YouTube etc. -- mpv resolves it with yt-dlp) or a direct
        media URL.
    sock_path:
        Unix socket path; a temp path is generated when None.
    volume:
        Initial volume 0-100.
    ao:
        mpv ``--ao`` override; pass ``"null"`` for silent tests.
    """

    def __init__(
        self,
        url: str,
        sock_path: Optional[str] = None,
        volume: int = 80,
        ao: Optional[str] = None,
        mpv_path: str = "/usr/bin/mpv",
    ) -> None:
        self.url = url
        self.sock_path = sock_path or os.path.join(
            tempfile.gettempdir(), f"pb-mpv-{os.getpid()}-{id(self)}.sock")
        self._volume = int(volume)
        self.ao = ao
        self.mpv_path = mpv_path
        self.proc: Optional[subprocess.Popen] = None
        self._sock: Optional[socket.socket] = None
        self._buf = b""
        self._rid = 0
        self._lock = threading.Lock()

    # -- lifecycle -------------------------------------------------------
    def start(self, connect_timeout: float = 15.0) -> None:
        if self.proc is not None:
            return
        try:
            os.unlink(self.sock_path)
        except FileNotFoundError:
            pass
        cmd = [
            self.mpv_path, "--no-video", "--no-terminal", "--really-quiet",
            f"--input-ipc-server={self.sock_path}",
            "--ytdl=yes", "--ytdl-format=bestaudio/best",
            # /etc/mpv/scripts/mpris.so blocks mpv at "Waiting for scripts..."
            # when no session D-Bus exists (headless); built-in ytdl_hook is
            # unaffected by --load-scripts=no.
            "--load-scripts=no", "--no-osc", "--load-stats-overlay=no",
            f"--volume={self._volume}", "--idle=yes", "--keep-open=yes",
        ]
        if self.ao:
            cmd.append(f"--ao={self.ao}")
        cmd.append(self.url)
        self.proc = subprocess.Popen(
            cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL)
        deadline = time.monotonic() + connect_timeout
        last_err: Optional[Exception] = None
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError(f"mpv exited early (rc={self.proc.returncode})")
            try:
                s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                s.settimeout(2.0)
                s.connect(self.sock_path)
                self._sock = s
                return
            except OSError as e:
                last_err = e
                time.sleep(0.1)
        self.stop()
        raise RuntimeError(f"could not connect to mpv IPC: {last_err}")

    def stop(self) -> None:
        if self._sock is not None:
            try:
                self._cmd(["quit"], wait=False)
            except Exception:
                pass
            try:
                self._sock.close()
            except Exception:
                pass
            self._sock = None
        if self.proc is not None:
            try:
                self.proc.wait(timeout=3)
            except Exception:
                self.proc.kill()
                try:
                    self.proc.wait(timeout=3)
                except Exception:
                    pass
            self.proc = None
        try:
            os.unlink(self.sock_path)
        except OSError:
            pass

    # -- IPC ---------------------------------------------------------------
    def _cmd(self, command: list, wait: bool = True, timeout: float = 5.0) -> Any:
        """Send one JSON IPC command; return its ``data`` (or None)."""
        if self._sock is None:
            raise RuntimeError("Audio not started")
        with self._lock:
            self._rid += 1
            rid = self._rid
            msg = json.dumps({"command": command, "request_id": rid}) + "\n"
            self._sock.sendall(msg.encode())
            if not wait:
                return None
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                nl = self._buf.find(b"\n")
                if nl < 0:
                    self._sock.settimeout(max(0.05, deadline - time.monotonic()))
                    try:
                        chunk = self._sock.recv(65536)
                    except socket.timeout:
                        continue
                    if not chunk:
                        raise RuntimeError("mpv IPC closed")
                    self._buf += chunk
                    continue
                line, self._buf = self._buf[:nl], self._buf[nl + 1:]
                if not line.strip():
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if obj.get("request_id") == rid:
                    if obj.get("error") not in (None, "success"):
                        raise RuntimeError(f"mpv: {obj['error']} for {command}")
                    return obj.get("data")
                # else: event or stale reply -> drop
            raise TimeoutError(f"mpv IPC timeout for {command}")

    def get_property(self, name: str) -> Any:
        try:
            return self._cmd(["get_property", name])
        except RuntimeError:
            return None

    # -- controls ----------------------------------------------------------
    def pause(self, flag: bool) -> None:
        self._cmd(["set_property", "pause", bool(flag)])

    def paused(self) -> bool:
        return bool(self.get_property("pause"))

    def seek(self, seconds: float, absolute: bool = True) -> None:
        self._cmd(["seek", float(seconds), "absolute" if absolute else "relative"])

    def time_pos(self) -> Optional[float]:
        v = self.get_property("time-pos")
        return float(v) if isinstance(v, (int, float)) else None

    def volume(self, v: int) -> None:
        self._volume = max(0, min(100, int(v)))
        self._cmd(["set_property", "volume", self._volume])

    def ready(self) -> bool:
        """True once mpv has loaded the stream (time-pos available)."""
        return self.time_pos() is not None

    def sync_to(self, video_time: float, tolerance: float = 0.35) -> float:
        """Seek audio to ``video_time`` if drift exceeds ``tolerance``.

        Returns the measured drift (audio - video) before correction, or 0
        when no position is available yet.
        """
        pos = self.time_pos()
        if pos is None:
            return 0.0
        drift = pos - float(video_time)
        if abs(drift) > tolerance:
            self.seek(float(video_time), absolute=True)
        return drift


# ---------------------------------------------------------------------------
# smoke test
# ---------------------------------------------------------------------------
def _mean_diff(a: Image.Image, b: Image.Image) -> float:
    from PIL import ImageChops, ImageStat
    if a.size != b.size:
        b = b.resize(a.size)
    return sum(ImageStat.Stat(ImageChops.difference(a, b)).mean) / 3.0


def _launch(pw: Any) -> Any:
    kw = dict(headless=True, args=CHROMIUM_ARGS)
    try:
        return pw.chromium.launch(**kw)
    except Exception as e:  # playwright's chromium missing -> system one
        print(f"[launch] default chromium failed ({e.__class__.__name__}); using /usr/bin/chromium")
        return pw.chromium.launch(executable_path="/usr/bin/chromium", **kw)


def _main() -> None:  # noqa: C901 - it's a smoke test
    from playwright.sync_api import sync_playwright

    url = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    with sync_playwright() as pw:
        br = _launch(pw)
        ctx = br.new_context(viewport={"width": 1280, "height": 800},
                             locale="en-US")
        page = ctx.new_page()

        # ---- static page: does the screencast idle? does nudge work? ----
        page.goto("https://example.com", wait_until="load")
        sc = Screencast(page, 640, 400)
        sc.start()
        first = sc.wait(3.0)
        print(f"[static] initial frame: {'yes' if first else 'NO'} "
              f"{first[0].size if first else ''}")
        n0 = sc.received
        sc.pump(2.0)
        print(f"[static] frames in 2s idle: {sc.received - n0}  fps={sc.fps:.1f}")

        # nudge methods, each measured
        def try_nudge(name, fn):
            before = sc.received
            fn()
            got = sc.wait(1.0) is not None
            print(f"[nudge] {name}: {'frame' if got else 'no frame'} "
                  f"(+{sc.received - before})")
            return got
        try_nudge("Page.captureScreenshot(clip 8x8)", sc.nudge)
        try_nudge("page.evaluate rAF no-op paint", lambda: page.evaluate(
            "() => new Promise(r => {document.documentElement.style.outline='0px solid transparent';"
            "requestAnimationFrame(()=>{document.documentElement.style.outline='';requestAnimationFrame(r)})})"))
        try_nudge("Emulation.setFocusEmulationEnabled", lambda: sc._cdp.send(
            "Emulation.setFocusEmulationEnabled", {"enabled": True}))
        # scroll then nudge (the real use case)
        b = sc.received; page.mouse.wheel(0, 300); sc.pump(0.3)
        print(f"[nudge] scroll alone: +{sc.received - b} frames")
        try_nudge("scroll+nudge", sc.nudge)
        sc.stop()

        # ---- YouTube: do frames advance while playing? ----
        page.goto(url, wait_until="domcontentloaded")
        time.sleep(3)
        for sel in ("button:has-text('Accept all')", "button:has-text('Reject all')",
                    "[aria-label='Accept all']", "[aria-label='Reject all']"):
            try:
                if page.locator(sel).first.is_visible(timeout=500):
                    page.locator(sel).first.click()
                    print(f"[yt] consent dialog dismissed via {sel}")
                    time.sleep(2)
                    break
            except Exception:
                pass
        print(f"[yt] title: {page.title()[:60]!r}")
        try:
            page.click(".ytp-large-play-button", timeout=3000)
            print("[yt] clicked .ytp-large-play-button")
        except Exception:
            page.keyboard.press("k")
            print("[yt] pressed k")
        time.sleep(1)
        video_control(page, "play")
        r = video_rect(page)
        print(f"[yt] video_rect: {r}")
        sc = Screencast(page, 640, 400)
        sc.start()
        t0 = time.monotonic()
        frames: list[Image.Image] = []
        n0 = sc.received
        while time.monotonic() - t0 < 6.0:
            f = sc.wait(1.0)
            if f:
                frames.append(f[0])
        el = time.monotonic() - t0
        vt = get_video_time(page)
        print(f"[yt] frames in {el:.1f}s: {sc.received - n0} -> {(sc.received - n0)/el:.1f} fps "
              f"(rolling fps={sc.fps:.1f}); video currentTime={vt}")
        if len(frames) >= 2:
            diffs = [_mean_diff(frames[i], frames[i + 1]) for i in range(len(frames) - 1)]
            print(f"[yt] mean pixel diff between consecutive frames: "
                  f"avg={sum(diffs)/len(diffs):.2f} max={max(diffs):.2f} "
                  f"-> video {'ADVANCES' if max(diffs) > 1.0 else 'looks STATIC'}")
        # crop to video rect and diff there specifically
        if r and len(frames) >= 2 and r["width"] > 0:
            sx = frames[0].width / 1280
            box = (int(r["x"] * sx), int(r["y"] * sx),
                   int((r["x"] + r["width"]) * sx), int((r["y"] + r["height"]) * sx))
            try:
                d = _mean_diff(frames[0].crop(box), frames[-1].crop(box))
                print(f"[yt] first-vs-last diff inside video rect: {d:.2f}")
            except Exception as e:
                print(f"[yt] crop diff failed: {e}")
        print(f"[yt] video_control toggle -> {video_control(page, 'toggle')}")
        print(f"[yt] video_control seek+10 -> {video_control(page, 'seek+10')}")
        print(f"[yt] video_control mute -> {video_control(page, 'mute')}")
        video_control(page, "play")
        sc.stop()

        # ---- Audio (silent) ----
        au = Audio(url, ao="null", volume=50)
        try:
            t0 = time.monotonic()
            au.start()
            print(f"[audio] mpv IPC connected in {time.monotonic()-t0:.2f}s")
            while not au.ready() and time.monotonic() - t0 < 40:
                time.sleep(0.25)
            p1 = au.time_pos()
            print(f"[audio] stream ready after {time.monotonic()-t0:.1f}s, time_pos={p1}")
            time.sleep(2.0)
            p2 = au.time_pos()
            print(f"[audio] +2s -> time_pos={p2}  advances={p2 is not None and p1 is not None and p2 > p1}")
            au.pause(True)
            time.sleep(0.3)
            p3 = au.time_pos(); time.sleep(1.0); p4 = au.time_pos()
            print(f"[audio] paused={au.paused()} pos {p3} -> {p4} held={p3 is not None and p4 is not None and abs(p4-p3) < 0.05}")
            au.seek(30.0)
            time.sleep(0.5)
            p5 = au.time_pos()
            print(f"[audio] seek(30) -> time_pos={p5} ok={p5 is not None and abs(p5-30) < 1.5}")
            au.pause(False)
            vt = get_video_time(page) or 0.0
            drift = au.sync_to(vt)
            time.sleep(0.5)
            print(f"[audio] sync_to(video={vt:.2f}): drift was {drift:+.2f}s, now time_pos={au.time_pos()}")
            au.volume(30)
            print(f"[audio] volume -> {au.get_property('volume')}")
        except Exception as e:
            print(f"[audio] FAILED: {e!r}")
        finally:
            au.stop()
            print("[audio] stopped")

        br.close()


if __name__ == "__main__":
    _main()
