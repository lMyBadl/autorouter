"""Enclosing boxes for KiCad text on copper.

The router needs text copper only as an obstacle, so an enclosing rectangle is
enough, provided it really encloses every glyph. The numbers below were measured
from KiCad 10.0.8's stroke font through pcbnew, and boxes are checked against
pcbnew's own text polygons (tests/test_pcbnew_crosscheck.py, random text of
every justification, angle, mirror, bold, italic and knockout).

Model, in the text's local frame (x along the line, y down):
- a line's width is the sum of its glyph advances times the font width; KiCad
  justifies each line by that advance sum (left: starts at the anchor, centre:
  shifted by half, right: by all of it);
- the first line's cap top and the last line's baseline are ``h`` apart, plus
  ``1.62 h`` per extra line (KiCad: 1.61 h);
- margins cover ink outside that block: accents, overbars and superscripts
  above (measured up to 0.53 h), descenders and subscripts below (0.43 h),
  glyphs that overhang their advance (up to 0.21 of the font size), italic
  slant (0.18 h), knockout margins (h/9 plus the pen), and half the pen.

Tabs (measured): a tab moves to the next stop, every 4 font widths, past both
the character count and the ink so far (in font widths); centre and right
justification use the full width, tabs included.

Outline (TrueType) fonts: the width is estimated at TTF_ADV font widths per
character, measured as an upper bound over 20 installed fonts (regular, bold,
italic): the widest glyph, the (c) of Segoe UI Emoji, is 1.90 w; Verdana
Bold's % is 1.77 w. KiCad's DRC renders the text from the font each time and
never uses the outlines saved in the file (render_cache; measured), so the
estimate is always the obstacle; the reader only checks it against the saved
outlines, and warns when there are none, or when they do not fit.

Pen: the file's thickness, or KiCad's default w/8 when it is 0; bold text is
drawn with w/5 whatever the file says. KiCad clamps the drawn pen to a quarter
of the font size but lays text out with the unclamped value, so the margin uses
the larger of the two.

Not bounded: ``${VAR}`` references that cannot be expanded and ``@{...}`` text
expressions (KiCad 9+), whose rendered text can be longer than the source.
``unbounded_reason`` says when a box cannot be trusted.
"""

from __future__ import annotations

import re
from typing import Optional

from ..geometry import Pt, RPoly, place

# Stroke-font advances of ASCII 32..126 in 1/21 em of the font width
# (measured from KiCad 10.0.8; each is an exact multiple of 1/21).
_ADV21 = [16, 10, 16, 21, 20, 24, 26, 10, 14, 14, 16, 26, 10, 26, 10, 22,      # ' '..'/'
          20, 20, 20, 20, 20, 20, 20, 20, 20, 20, 10, 10, 26, 26, 26, 18,      # '0'..'?'
          27, 18, 21, 21, 21, 19, 18, 21, 22, 10, 16, 21, 17, 24, 22, 22,      # '@'..'O'
          21, 22, 21, 20, 16, 22, 18, 24, 20, 18, 20, 14, 14, 14, 12, 16,      # 'P'..'_'
          8, 19, 19, 18, 19, 18, 12, 19, 19, 10, 10, 17, 11, 28, 19, 19,       # '`'..'o'
          19, 19, 13, 17, 12, 19, 16, 22, 17, 16, 17, 14, 20, 14, 15]          # 'p'..'~'
_ADV_OTHER = 42           # any other glyph: 2 em (widest measured, (c) and (R), is 36/21)

LINE_PITCH = 1.62         # x h, per extra line
CAP = 1.0                 # x h, first cap top to last baseline (one line)
M_TOP = 0.70              # x h, above the block (measured 0.53)
M_BOT = 0.55              # x h, below the block (measured 0.43)
M_X = 0.30                # x max(w, h), each side (measured 0.21)
ITALIC = 0.25             # x h, each side (measured 0.18)
TTF_ADV = 2.0             # x w per character for outline fonts without a render cache
TAB_STOP = 4              # columns (and font widths) between tab stops


def advance(ch: str) -> float:
    o = ord(ch)
    return (_ADV21[o - 32] if 32 <= o <= 126 else _ADV_OTHER) / 21.0


def line_width(line: str, w: float, ttf: bool = False) -> float:
    """Advance width of one line. A tab jumps to the next stop past both the
    column count and the ink so far (KiCad 10.0.8, measured: seven I's then a
    tab stop at column 8, seven W's at column 12); the stop is taken a little
    wide (KiCad lands 5/21 w short of it)."""
    x = 0.0          # in font widths
    col = 0
    ext = 0.0
    for c in line:
        if c == "\t":
            # ink exactly on a stop counts as past it (seven W's are 8 w); the
            # epsilon keeps float sums like 7.999... from landing a stop short
            col = max(col // TAB_STOP + 1, int((x + 1e-9) // TAB_STOP) + 1) * TAB_STOP
            x = float(col)
        else:
            x += TTF_ADV if ttf else advance(c)
            col += 1
        ext = max(ext, x)
    return ext * w


_VAR = re.compile(r"\$\{([^}]*)\}")


def expand_vars(text: str, variables: dict[str, str]) -> tuple[str, list[str]]:
    """Replace ${NAME} with known values; returns (text, unknown names).

    Unknown variables stay as written. Their expansion may be longer than the
    raw text, so a box built from it is not guaranteed to enclose the copper.
    """
    unknown: list[str] = []

    def sub(m):
        k = m.group(1)
        if k in variables:
            return variables[k]
        if k.upper() in variables:          # KiCad matches field names case-insensitively
            return variables[k.upper()]
        unknown.append(k)
        return m.group(0)
    for _ in range(4):      # nested references
        new = _VAR.sub(sub, text)
        if new == text:
            break
        text = new
    return text, sorted(set(unknown))


def unbounded_reason(text: str) -> Optional[str]:
    """Why a box for this (already expanded) text may not enclose its copper."""
    if "@{" in text:
        return "text expression @{...}"
    m = _VAR.search(text)
    if m:
        return f"unknown variable ${{{m.group(1)}}}"
    return None


def pen_width(w: int, thickness: int, bold: bool) -> float:
    if bold:
        return max(thickness, w / 5)
    return thickness if thickness > 0 else w / 8


def text_box(text: str, pos: Pt, angle: float, w: int, h: int, thickness: int,
             hjust: str = "center", vjust: str = "center", mirror: bool = False,
             italic: bool = False, bold: bool = False, knockout: bool = False,
             line_spacing: float = 1.0, ttf: bool = False) -> Optional[RPoly]:
    """Rotated rectangle enclosing the copper of a text item, or None if the
    text draws nothing. ``w``, ``h``: font width and height (nm)."""
    lines = text.split("\n")
    if not knockout and not any(ln.strip() for ln in lines):
        return None
    pen = pen_width(w, thickness, bold)
    width = max(line_width(ln, w, ttf) for ln in lines)
    block = CAP * h + (len(lines) - 1) * LINE_PITCH * max(line_spacing, 1.0) * h

    if hjust == "left":
        x0, x1 = 0.0, width
    elif hjust == "right":
        x0, x1 = -width, 0.0
    else:
        x0, x1 = -width / 2, width / 2
    if vjust == "top":
        y0, y1 = 0.0, block
    elif vjust == "bottom":
        y0, y1 = -block, 0.0
    else:
        y0, y1 = -block / 2, block / 2

    size = max(w, h)
    mx = M_X * size + pen / 2 + (ITALIC * h if italic else 0)
    top = M_TOP * h + pen / 2
    bot = M_BOT * h + pen / 2
    if ttf:
        mx += 0.25 * size
        top += 0.25 * h
        bot += 0.25 * h
    if knockout:
        k = max(pen / 2, h / 9) + pen
        mx += k
        top += k
        bot += k
    x0, x1, y0, y1 = x0 - mx, x1 + mx, y0 - top, y1 + bot
    if mirror:
        x0, x1 = -x1, -x0
    corners = [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]
    return RPoly(tuple((int(round(q[0])), int(round(q[1])))
                       for q in (place(c, pos, angle) for c in corners)), 0)
