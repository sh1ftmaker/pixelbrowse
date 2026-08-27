#!/usr/bin/env python3
"""Render a truecolor-ANSI text frame (as produced by pixelbrowse --once) to a
PNG, simulating a terminal with an 8x16 cell grid.  Useful for screenshots.

    pixelbrowse.py URL --once --size 120x40 | ansi2png.py out.png [--scale 2]
"""
import re, sys
from PIL import Image, ImageDraw, ImageFont

FONTS = ["/usr/share/fonts/TTF/JetBrainsMonoNerdFont-Regular.ttf",
         "/usr/share/fonts/liberation/LiberationMono-Regular.ttf",
         "/usr/share/fonts/TTF/DejaVuSansMono.ttf"]
BOLD = ["/usr/share/fonts/TTF/JetBrainsMonoNerdFont-Bold.ttf",
        "/usr/share/fonts/liberation/LiberationMono-Bold.ttf"]

def load_font(cands, size):
    for f in cands:
        try: return ImageFont.truetype(f, size)
        except OSError: pass
    import glob
    for f in glob.glob("/usr/share/fonts/**/*Mono*.ttf", recursive=True):
        try: return ImageFont.truetype(f, size)
        except OSError: pass
    return ImageFont.load_default()

SGR = re.compile(r"\x1b\[([0-9;]*)m")

def main():
    out = sys.argv[1]; scale = int(sys.argv[sys.argv.index("--scale") + 1]) if "--scale" in sys.argv else 2
    text = sys.stdin.read()
    lines = [l for l in text.split("\n") if l != ""]
    render_lines(lines, out, scale)

def render_lines(lines, out, scale=2):
    lines = [l.replace("\u200b", "") for l in lines]   # zero-width in real terminals
    CW, CH = 8 * scale, 16 * scale
    cols = max(len(SGR.sub("", l)) for l in lines); rows = len(lines)
    img = Image.new("RGB", (cols * CW, rows * CH), (0, 0, 0)); d = ImageDraw.Draw(img)
    font = load_font(FONTS, int(CH * 0.8)); bfont = load_font(BOLD, int(CH * 0.8))
    for r, line in enumerate(lines):
        fg, bg, bold, under, inv = (200, 200, 200), (0, 0, 0), False, False, False
        c = 0; pos = 0
        for m in SGR.finditer(line):
            seg = line[pos:m.start()]
            for ch in seg:
                x, y = c * CW, r * CH
                f_, b_ = (bg, fg) if inv else (fg, bg)
                d.rectangle([x, y, x + CW - 1, y + CH - 1], fill=b_)
                if ch == "▀":
                    d.rectangle([x, y, x + CW - 1, y + CH // 2 - 1], fill=f_)
                elif ch != " ":
                    d.text((x, y), ch, fill=f_, font=bfont if bold else font)
                    if under: d.line([x, y + CH - 2, x + CW, y + CH - 2], fill=f_)
                c += 1
            pos = m.end()
            codes = [int(v) if v else 0 for v in m.group(1).split(";")]
            i = 0
            while i < len(codes):
                k = codes[i]
                if k == 0: fg, bg, bold, under, inv = (200, 200, 200), (0, 0, 0), False, False, False
                elif k == 1: bold = True
                elif k == 4: under = True
                elif k == 7: inv = True
                elif k == 38 and codes[i + 1] == 2: fg = tuple(codes[i + 2:i + 5]); i += 4
                elif k == 48 and codes[i + 1] == 2: bg = tuple(codes[i + 2:i + 5]); i += 4
                i += 1
        for ch in line[pos:]:
            x, y = c * CW, r * CH
            f_, b_ = (bg, fg) if inv else (fg, bg)
            d.rectangle([x, y, x + CW - 1, y + CH - 1], fill=b_)
            if ch == "▀": d.rectangle([x, y, x + CW - 1, y + CH // 2 - 1], fill=f_)
            elif ch != " ": d.text((x, y), ch, fill=f_, font=bfont if bold else font)
            c += 1
    img.save(out); print(out, img.size)

if __name__ == "__main__":
    main()
