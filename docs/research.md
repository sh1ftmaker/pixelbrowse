# Terminal video + browsing UX research (for pixelbrowse.py)

Compiled 2026-08-27. Bullet-dense; URLs inline. Target: Playwright screenshot -> half-block layer + DOM text overlay, now with first-class video and a polished UX.

## 1. Prior art: how terminal players get frames on screen

| Tool | Technique | Frame path / fps | Audio | tmux | Clever bits |
|---|---|---|---|---|---|
| **mpv `--vo=tct`** | truecolor half-blocks (`--vo-tct-algo=half-blocks|plain`), 256-colour fallback (`--vo-tct-256`) | Full-frame rewrite each frame; `--vo-tct-buffering=pixel|line|frame` batches writes; needs `--profile=sw-fast`, `--really-quiet`/`--terminal=no` or output tears | mpv's own audio, in-process | Works (plain text) | Nothing incremental; docs admit "not synchronized with other terminal output". https://github.com/mpv-player/mpv/blob/master/DOCS/man/vo.rst |
| **mpv `--vo=sixel`** | DCS sixel, `--vo-sixel-dither=auto|none|atkinson|fs|jajuni|stucki|burkes`, `--vo-sixel-fixedpalette=yes` (xterm256) or `--vo-sixel-reqcolors=N` dynamic palette, `--vo-sixel-threshold` (re-quantise palette only when frame changes > N%) | CPU-bound; "high frame drops for 720p+"; `--vo-sixel-buffered` builds whole sequence before one write; `--vo-sixel-{left,top,cols,rows}` for embedding | in-process | tmux>=3.4 built with `--enable-sixel` | Palette-change threshold is a nice trick: keep palette stable across frames, requantise lazily |
| **mpv `--vo=kitty`** | kitty graphics APC, PNG/RGB transfer, `--vo-kitty-use-shm` (local shm, fastest) | `--vo-kitty-auto-multiplexer-passthrough` auto-wraps in tmux/screen DCS; `--vo-kitty-alt-screen`, `--vo-kitty-{left,top,cols,rows}` for embedding in TUIs | in-process | yes via passthrough | Kitty itself is 60fps-capable (https://github.com/kovidgoyal/kitty/discussions/3673) |
| **mplayer/mpv `--vo=caca`** | libcaca: ASCII/blocks + dithering, 16 colours | Slow; glitches (https://github.com/mpv-player/mpv/issues/8004) | in-process | yes | Historical only |
| **timg** (hzeller) | `-ph` half-block (2 px/cell), `-pq` quarter-blocks (8 glyphs, 2x2 px/cell, less colour fidelity), `-ps` sixel, `-pk` kitty, `-pi` iTerm2 | libav decode; `--frames`, `--frame-offset`, `-t`, `TIMG_ALLOW_FRAME_SKIP=1` drops frames to stay on clock; `--compress` for kitty/iTerm | none | kitty only, tmux>=3.3, must force `-pk` | Auto-detects protocol; frame-skip-to-wallclock. https://github.com/hzeller/timg |
| **chafa** (>=1.14) | `--symbols` classes: block, half, quad, sextant (2x3 Teletext/PETSCII), braille (2x4), wide, border; `--format sixels|kitty|iterm|symbols`; `--fg-only`, `--dither`, `--color-space din99d`; animations + `--fps`/`--duration` | Per-cell error minimisation: picks the glyph+fg+bg minimising colour error; block symbols "pretty much always come out on top"; `--work` 1-9 quality/speed | none | `--passthrough tmux|screen` for both sixel and kitty (only toolkit doing all 4 combos) | Symbol selection = candidate glyph bitmap vs cell pixels, choose best 2-colour split. libchafa is a C lib with Python bindings (chafa.py). https://hpjansson.org/chafa/man/ https://hpjansson.org/blag/2024/01/18/chafa-1-14-all-singing-all-dancing/ |
| **tplay** (Rust) | ASCII/character LUT, custom `--char-map`, grayscale or colour | `--fps`, `--allow-frame-skip`; YouTube via yt-dlp; webcam | libmpv for audio+subs (mpv in `--no-video`) | yes | Simplest working "mpv for audio, our own frames" split. https://github.com/maxcurzi/tplay |
| **ascii-image-converter** (Go) | ASCII/braille (`-b`), colour; static images/gifs only | n/a | none | yes | Braille = 2x4 dots/cell = highest mono resolution |
| **viu** (Rust) | half-block, kitty, iTerm2 auto-detect; gif animation | one frame per redraw | none | half-block only | Small; good reference for detection order |
| **kitty `icat`** | kitty protocol; `--transfer-mode=file/memory/stream`; `--place WxH@XxY`; `--clear` | Images; not designed for video | none | passthrough via `--passthrough`/unicode placeholders | Unicode placeholders (`U=1`, U+10EEEE + diacritics) let images live in cells so tmux/screen can move them. https://sw.kovidgoyal.net/kitty/graphics-protocol/ |
| **Carbonyl** (Chromium fork, Rust + C++) | Hooks Skia bitmap+text devices; DPI forced to 1/7 so each cell = 1x2 "pixels" drawn as `▄`/`▀` half-blocks; text glyphs are captured before rasterisation and emitted as real characters over the block layer | 60 fps, 0% CPU idle (only repaints damaged regions Chromium reports) | Chromium audio stack plays through the host normally | plain text: yes | The "text as text, pixels as half-blocks, damage-driven" model is exactly ours, done inside the compositor. https://github.com/fathyb/carbonyl https://dev.to/mrpunkdasilva/carbonyl-forking-chromium-to-render-live-in-a-terminal-2j9o |
| **Browsh** (Go + Firefox webextension) | Screenshot of page with text hidden -> scaled to terminal cells -> `▄` half-blocks; DOM text overlaid | Realtime but "Atari-like"; whole-frame over websocket; no fps control | Firefox plays audio itself | yes | Two-pass render (hide text, screenshot, overlay text) is what pixelbrowse does. https://www.brow.sh/docs/introduction/ |
| **Brow6el** (CEF + libsixel) | Full-page sixel (or kitty) raster; auto-detects protocol; re-renders periodically | Periodic re-render, not fps-driven | via CEF | sixel: tmux>=3.4 | Vim-style modes, MOUSE mode with element inspector, JS console, user scripts. https://www.brow6el.dev/ https://github.com/codingismy11to7/brow6el |

Takeaways for pixelbrowse:
- Nobody in the half-block camp does true diff rendering except Carbonyl (compositor damage). Do it: it is the single biggest win.
- Use chafa's sextant/quadrant idea only in "video region" cells: 2x3 sextants triple vertical resolution vs half-blocks at the same colour budget (2 colours/cell). Need a font with U+1FB00-1FB3B (Symbols for Legacy Computing); fall back to `▀`.
- Sixel/kitty give real pixels for the video rectangle while text stays text: hybrid = block layer for page, graphics protocol for `<video>` element bounding box (mpv already does this embedding with `--vo-kitty-left/top/cols/rows`).
- mpv's sixel "palette threshold" and timg's frame-skip-to-wallclock are both cheap to copy.

## 2. Detecting terminal graphics capability

Order: env hints -> active queries with timeout (~100 ms) -> fallback to half-blocks.

- **Kitty graphics**: send `ESC _ G i=31,s=1,v=1,a=q,t=d,f=24 ; AAAA ESC \` (1x1 RGB pixel, action=query). Supporting terminal replies `ESC _ G i=31 ; OK ESC \`; others ignore. Always send a DA1 (`ESC [ c`) right after so you get *some* reply and can stop waiting. https://sw.kovidgoyal.net/kitty/graphics-protocol/ (section "Querying support"). Supported: kitty, WezTerm, Konsole, Ghostty, wayst, st-patches, herdr?—verify live.
- **Sixel**: DA1 `ESC [ c` -> `ESC [ ? 62 ; ... ; 4 ; ... c`; attribute `4` = sixel. Also XTSMGRAPHICS `ESC [ ? 1 ; 1 ; 0 S` for colour-register count and `? 2 ; 1 ; 0 S` for max geometry. Caveat: zellij advertises 4 even when outer terminal cannot (https://github.com/zellij-org/zellij/issues/3158); xterm needs `-ti vt340`. https://vt100.net/docs/vt510-rm/DA1.html
- **iTerm2 inline images**: `TERM_PROGRAM=iTerm.app` (also WezTerm, mintty, Konsole>=22.04 accept OSC 1337). Format: `ESC ] 1337 ; File=inline=1;width=Wpx;height=Hpx;preserveAspectRatio=0 : <base64 PNG> BEL`.
- **Cell pixel size**: `ESC [ 16 t` -> `ESC [ 6 ; h ; w t` (cell px); `ESC [ 14 t` -> `ESC [ 4 ; h ; w t` (text area px); combine with `ESC [ 18 t` / `ioctl(TIOCGWINSZ)` (`ws_xpixel`/`ws_ypixel`, often 0 over ssh). Needed to size sixel/kitty images to the `<video>` cell rect exactly.
- **Truecolor**: `COLORTERM=truecolor|24bit`, else assume 256 and quantise.
- **Sync output support**: `ESC [ ? 2026 $ p` -> `ESC [ ? 2026 ; 1|2 $ y` (1/2 = supported). https://gist.github.com/christianparpart/d8a62cc1ab659194337d73e399004036
- **tmux**:
  - `TMUX` env set. Queries above are answered by tmux, not the outer terminal, unless wrapped.
  - Passthrough: `set -g allow-passthrough on` (tmux>=3.3; `all` to also pass from invisible panes). Wrap: `ESC P tmux ; <payload with every ESC doubled to ESC ESC> ESC \`. Kitty images sent this way are not tracked by tmux (they vanish on scroll/redraw) unless you use kitty unicode placeholders. https://github.com/tmux/tmux/wiki/FAQ (allow-passthrough) https://github.com/tmux/tmux/issues/4902
  - Sixel native in tmux>=3.4 only when built `--enable-sixel` (Arch/Debian builds vary; check `tmux -V` + `strings $(which tmux) | grep -i sixel`). https://github.com/tmux/tmux/issues/4177
  - Pixel cell size: tmux answers `CSI 14 t`/`16 t` itself (3.3+ forwards outer pixel size when known).
- **xterm.js** (this user's terminal.sels.tech): `@xterm/addon-image` gives SIXEL + iTerm2 IIP only, **no kitty protocol** (discussion https://github.com/xtermjs/xterm.js/discussions/5683); palette default 256 (max 4096) registers; storage FIFO 100 MB; only VT340 cursor-placement mode; a 6.0 regression left sixels parsed-but-not-rendered (https://github.com/xtermjs/xterm.js/issues/5644). It does not answer the kitty APC query; DA1 includes 4 only if the addon is loaded. Synchronized output (2026) landed via PR https://github.com/xtermjs/xterm.js/pull/5453 (`synchronizedOutputTimeout`, default 5 s cap). https://github.com/jerch/xterm-addon-image
- Practical decision tree: kitty reply -> kitty; DA1 has 4 and not zellij -> sixel; `TERM_PROGRAM` in {iTerm.app, WezTerm} -> iTerm; else half-blocks (+ sextants if `TERM` font check passes, e.g. try printing U+1FB00 and read cursor position with `CSI 6 n` to see it advanced by 1 cell).

## 3. High-fps frame updates in text mode

- **Damage/diff rendering**: keep the previous cell grid (fg, bg, glyph). Per frame compute changed cells; emit runs: `CSI row;col H` once per run, then glyphs, changing SGR only when fg/bg differ from the last emitted. Typical video area at 30 fps changes ~all cells, but page chrome/text does not, so diff still cuts bytes 2-5x; on pause/idle it drops to zero like Carbonyl.
- **Colour delta**: compare in quantised space (e.g. drop the 2-3 LSBs per channel) so noise doesn't force rewrites; optionally temporal dither threshold like mpv's `--vo-sixel-threshold`.
- **Synchronized output**: wrap every frame in `CSI ? 2026 h` ... `CSI ? 2026 l`; terminal renders atomically, removes tearing/flicker; harmless where unsupported. Also useful to hold cursor: `CSI ? 25 l` at start, `CSI ? 25 h` on exit. https://gist.github.com/christianparpart/d8a62cc1ab659194337d73e399004036
- **Batch writes**: build one `bytes` buffer per frame, single `os.write` to fd (not `print`), ensure raw mode + `TCSANOW`; avoid `sys.stdout` line buffering.
- **Throttle**: render loop at min(video fps, terminal budget). Measure bytes/frame; over ssh/xterm.js budget ~1-2 MB/s. If a frame's write takes longer than the frame interval, skip to the newest frame (timg `TIMG_ALLOW_FRAME_SKIP`). Never queue frames.
- **Cheap frames from Playwright**: instead of `page.screenshot()` per frame (slow: PNG encode, ~50-100 ms), use CDP `Page.startScreencast({format:'jpeg', quality:60, maxWidth, maxHeight, everyNthFrame:1})` and `Page.screencastFrameAck`; frames arrive only when compositor repaints (natural damage signal, 0 CPU when static). Alternatively `HeadlessExperimental.beginFrame` for deterministic fps. Decode JPEG with Pillow-SIMD/`cv2.imdecode`, downscale with `cv2.INTER_AREA` to (cols, 2*rows) in one call, then numpy-vectorise the half-block conversion.
- **Vectorised half-block pass**: top=img[0::2], bot=img[1::2]; changed = any(|prev-cur|>thr); emit with precomputed SGR strings table for 24-bit colour; for 256-colour terminals build a 6x6x6 cube LUT via numpy.
- **Sextant/quadrant chooser (chafa-style) cheaply**: for each cell take the 2x3 pixel block, k-means with k=2 (or split on luminance mean), pick the sextant glyph whose bitmap matches the "bright" mask, fg=mean(bright), bg=mean(dark). 64 sextant bitmaps -> lookup by 6-bit mask, no search. Only enable in video rect to bound cost.
- **Flicker avoidance**: never clear screen between frames; overwrite in place; keep the text layer in the same buffer so text never "blinks" between raster and glyphs.
- **Mouse + keys during playback**: keep stdin non-blocking (`selectors`), parse SGR mouse `CSI < b ; x ; y M/m`; render loop in a thread, input in main thread.

## 4. Audio synchronised with visual frames

- Preferred: **mpv as audio clock**. `mpv --no-video --input-ipc-server=/tmp/pb-mpv.sock --ytdl-format=bestaudio --really-quiet --idle=yes --keep-open=yes URL`. Video frames come from Chromium (the `<video>` element) or from a second decode; slave everything to mpv's `time-pos`.
  - JSON IPC: `{"command":["observe_property",1,"time-pos"]}`, `["set_property","pause",true]`, `["seek",10,"relative"]`, `["get_property","duration"]`, `["loadfile",url]`; events `property-change`, `playback-restart`, `end-file`. https://github.com/mpv-player/mpv/blob/master/DOCS/man/ipc.rst; Python: `python-mpv-jsonipc` (https://pypi.org/project/python-mpv-jsonipc/) or raw `socket.AF_UNIX` newline-delimited JSON.
  - `--audio-buffer`, `--cache=yes --demuxer-max-bytes` for streaming; `--ytdl-raw-options=cookies-from-browser=...` if age-gated.
- **Syncing Chromium's own video**: mute the page (`page.context.new_cdp_session` -> `Emulation`/`page.evaluate('v.muted=true')`) and on each mpv `time-pos` event correct drift: if `|video.currentTime - t| > 0.15` set `video.currentTime = t`; also mirror pause/seek both ways. Keep the correction loop at ~1 Hz to avoid stutter. Latency: mpv audio pipeline ~50-150 ms (`--audio-device`, `--ao=pipewire`), terminal frame latency 30-100 ms; a fixed offset knob (`--a/v offset`) is enough.
- Alternative: play audio **inside Chromium** (`--autoplay-policy=no-user-gesture-required`, no `--mute-audio`, headless with `--use-fake-ui-for-media-stream` not needed) so page audio and video are already in sync; just needs a PulseAudio/PipeWire socket accessible to the headless process. Simplest if the browser runs on the same host as speakers; useless over ssh.
- `ffplay -nodisp -autoexit URL` works but has no IPC; `ffplay -nodisp` + reading its stderr clock is hacky. mpv IPC is the right tool.
- YouTube direct: `yt-dlp -f bestaudio -g URL` gives a media URL you can hand to mpv or ffplay; for a page-embedded player, keep Chromium as the video source (it already does ABR/DRM-free streams).
- Over ssh with no local audio: run mpv on the *client* machine and only sync time via the IPC socket forwarded with `ssh -R`.

## 5. UX ideas worth stealing

- **Link hints (Vimium/qutebrowser/Brow6el)**: `f` overlays 1-2 letter labels on every clickable element in the viewport (Playwright: query `a, button, [role=button], input, [onclick]`, `elementFromPoint` to drop occluded ones), `F` opens in new tab, `;` hint mode for copying URL. Labels from home-row alphabet, prefix-free, sized by count. https://github.com/philc/vimium https://qutebrowser.org/doc/help/commands.html
- **Modal keys**: normal/insert/hint/command (`:`) like qutebrowser; `i` focuses an input and passes keys through; `Esc` exits. Show mode in status bar.
- **Command line** (`:open`, `:tab-new`, `:bookmark-add`, `:set`, `:reader`), with completion from history/bookmarks (qutebrowser style; elinks has similar "goto URL" dialog with history completion).
- **Tabs**: `t` new, `J/K` or `gt/gT` switch, `d` close, `u` undo close; render tab bar as a single line; Playwright `context.pages` maps 1:1. Brow6el keeps tabs + a session file.
- **Find-in-page**: `/`, `n`, `N`; use `window.find` or CDP `DOM.performSearch`; highlight via the text layer (invert cells), scroll match into view.
- **Reader mode**: inject Mozilla Readability (https://github.com/mozilla/readability) via `page.add_script_tag`, render the returned HTML in a plain text layout using the text layer only (Browsh's "text mode" / w3m feel); toggle `r`.
- **Mouse (SGR 1006)**: `CSI ? 1000;1002;1006 h` -> clicks, drag, wheel; map cell -> page px using cell pixel size and half-block y*2; wheel -> `page.mouse.wheel`. Browsh/Brow6el support click+scroll; Brow6el adds an inspector on hover (show tag/id/href in status bar).
- **Bookmarks/history**: qutebrowser uses `quickmarks` (name -> URL) + `bookmarks`; w3m/lynx keep bookmark HTML; store as JSON/sqlite; `b` opens fuzzy picker with history.
- **Status/URL bar**: lynx/elinks bottom line shows link target on hover/selection; show load progress from Playwright `request`/`response` events; show current scroll % (w3m).
- **Scrolling**: `j/k/d/u/gg/G`, space/PgDn; scroll by whole rows so the text layer stays cell-aligned; w3m's `Shift-arrow` half-page.
- **Yank/copy**: `yy` URL, `yt` title; OSC 52 to set clipboard through ssh/tmux (`set -s set-clipboard on`).
- **Images/video controls**: `p`/space play-pause, `<`/`>` seek, `m` mute, `v` toggles "video quality mode" (sextant/sixel) only for the video rect; Browsh has `Ctrl-Alt-M` to toggle monochrome for bandwidth.
- **Zoom/text scale**: Carbonyl and Browsh let you trade resolution for readability; expose `+/-` = Chromium zoom, and `z` = block density (half/quad/sextant).
- **Sessions & restore**: qutebrowser `:session-save`; Brow6el saves tabs on exit.
- **JS console / devtools-lite** (Brow6el): `:js expr`, evaluated through Playwright; useful for power users.
- **Feature detection banner**: on first run print what was detected (truecolor, sextants, sixel/kitty, tmux passthrough, sync output) like chafa `--version`/timg `--version` do; let users override with flags.

## Sources (primary)
- mpv VOs: https://github.com/mpv-player/mpv/blob/master/DOCS/man/vo.rst ; IPC: https://github.com/mpv-player/mpv/blob/master/DOCS/man/ipc.rst
- kitty graphics: https://sw.kovidgoyal.net/kitty/graphics-protocol/
- chafa: https://hpjansson.org/chafa/man/ ; sextants/passthrough: https://hpjansson.org/blag/2024/01/18/chafa-1-14-all-singing-all-dancing/
- timg: https://github.com/hzeller/timg ; tplay: https://github.com/maxcurzi/tplay ; viu: https://github.com/atanunq/viu ; ascii-image-converter: https://github.com/TheZoraiz/ascii-image-converter
- Carbonyl: https://github.com/fathyb/carbonyl ; Browsh: https://www.brow.sh/docs/introduction/ ; Brow6el: https://www.brow6el.dev/
- Sync output spec: https://gist.github.com/christianparpart/d8a62cc1ab659194337d73e399004036 ; xterm.js PR: https://github.com/xtermjs/xterm.js/pull/5453
- xterm.js image addon: https://github.com/jerch/xterm-addon-image ; kitty in xterm.js: https://github.com/xtermjs/xterm.js/discussions/5683
- tmux passthrough/sixel: https://github.com/tmux/tmux/wiki/FAQ , https://github.com/tmux/tmux/issues/4902 , https://github.com/tmux/tmux/issues/4177
- DA1: https://vt100.net/docs/vt510-rm/DA1.html ; zellij false sixel: https://github.com/zellij-org/zellij/issues/3158
- Readability: https://github.com/mozilla/readability ; Vimium: https://github.com/philc/vimium ; qutebrowser: https://qutebrowser.org/doc/help/commands.html
