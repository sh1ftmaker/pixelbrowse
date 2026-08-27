# pixelbrowse — a real web browser in your terminal

![pixelbrowse rendering Wikipedia in a terminal](screenshots/hero.png)

Headless Chromium renders the page; the terminal shows it as truecolor half-block
pixels with **every word placed as real, legible terminal text** on top. Vim-style
keys, link hints, tabs, find, reader/dark modes, forms, mouse, video with audio.

    python -m venv .venv && .venv/bin/pip install -r requirements.txt   # needs system chromium; mpv+yt-dlp for audio
    ./pixelbrowse                       # start page (bookmarks + history)
    ./pixelbrowse news.ycombinator.com  # one tab per URL; bare words = DuckDuckGo search
    ./pixelbrowse --restore             # reopen last session

Link hints (`f`):

![hn](screenshots/hn-hints.png)

## Keys
| | |
|---|---|
| `j k ↓ ↑` / `d u` / `space PgUp PgDn` / `gg G` | scroll |
| `f` / `F` | link hints: type the label to follow / open in new tab |
| `o` / `O` / `t` | open URL (with history completion) / edit current URL / new tab |
| `[ ]` / `w` | previous/next tab / close tab |
| `H L` / `r` / `x` | back, forward / reload / stop |
| `/` `n` `N` | find in page (highlighted), next / previous |
| `R` / `D` / `+ - 0` | reader mode / dark mode / zoom |
| `i` / `Esc` | focus first input and type (INSERT mode; Tab/Enter work) / leave |
| `v` / `, .` | play/pause video with audio (mpv) / seek ∓10 s |
| `m` / `M` | bookmark page / open a bookmark |
| `y` / `s` | copy URL to clipboard (OSC 52) / save PNG screenshot |
| `:` / `?` / `q` | command line (`open tab tabs close zoom gfx reader dark session …`) / help / quit |
| mouse | click, wheel scroll, right-click = back |
| `:hl` | toggle stripping of inline text highlights (`<mark>`, coloured spans) — on by default |

A key-hint bar is always shown on the top row (it changes with the mode). Rendered URLs contain a zero-width
space after `://` so the *hosting* terminal doesn't turn them into links that open your other browser — clicks
reach pixelbrowse instead.

## How it works
1. **Grid-locked layout.** The viewport is `cols × cell_w` by `rows × cell_h` px (cell size queried from the
   terminal, default 8×16). Every element in every frame and shadow root is forced to Liberation Mono at a
   size measured in-page with `canvas.measureText` so one glyph = one cell. The browser lays the page out on
   the terminal grid, so text never drifts or fuses.
2. **Pixels.** Page text is kept invisible (`-webkit-text-fill-color: transparent`, so computed colours stay
   readable) and frames come from CDP `Page.startScreencast` → `▀` half-blocks (2 px per cell). Frames only
   arrive when Chromium repaints; after input we nudge it. Idle frame ≈ 20 ms, scroll ≈ 75 ms, video ≈ 25 fps.
3. **Text.** A DOM pass measures each word with `Range.getClientRects`, drops clipped/occluded words via one
   `elementFromPoint` per text line, and writes real characters with the CSS colour (contrast-corrected against the sampled
   background). Links underlined, headings bold, form fields drawn with their values. A MutationObserver
   marks the DOM dirty; on clean DOM the layout pass is cached (one viewport of margin) so scrolling is a
   coordinate shift, and the result crosses CDP as compact arrays + a colour palette.
4. **Terminal.** Differential painter (only changed cells are written, wrapped in synchronized-output
   `CSI ?2026`), SGR mouse, bracketed paste, OSC 52 clipboard, tmux passthrough. Kitty / sixel / iTerm2
   backends exist for terminals that can show real pixels but are **opt-in** (`--gfx kitty`, `:gfx auto`) —
   detection through tmux/web terminals gives false positives, and a wrong answer leaves the page black.
   Half-block is the default everywhere.
5. **Audio.** `v` starts mpv (`--no-video`, JSON IPC) on the page URL and keeps it within ~0.3 s of the
   `<video>` element's `currentTime`. `--no-audio` to disable.

## Layout
    pb/engine.py   Chromium: normalise fonts, extract words/links/fields, reader, dark, find, click/type
    pb/app.py      event loop, modes, keymap, tabs, status bar, commands, video mode, --once snapshots
    pb/tui.py      raw tty, key/mouse parser, prompt editor, differential Painter, Store (history/bookmarks)
    pb/gfx.py      capability detection, kitty/sixel/iTerm encoders, fast half-block encoder
    pb/live.py     CDP screencast + mpv audio sync
    pb/home.py     built-in start page
    docs/research.md   survey of terminal video players / graphics protocols / UX prior art
    ansi2png.py    render a frame to PNG (used for the screenshots)

Deps: playwright + pillow (see requirements.txt); system chromium (`/usr/bin/chromium`, or `--chromium PATH`); mpv + yt-dlp for audio.
Linux only for now (raw tty + termios). Font: Liberation Mono must be installed for the grid-locked layout.
Known limits: no file downloads/uploads, no `<select>` dropdown UI (use keys inside it), CSS-transformed text
lands where its rect says, sixel/kitty paths untested on this machine (web terminal → half-blocks).
