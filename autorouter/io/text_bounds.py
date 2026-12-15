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
character, an upper bound over the 20 fonts installed where it was measured
(regular, bold, italic): the widest glyph, the (c) of Segoe UI Emoji, is
1.90 w; Verdana Bold's % is 1.77 w. Nothing makes it hold for any other font,
so it is only a start: KiCad's DRC draws the text from the font on the
computer that runs it and never uses the outlines saved in the file
(render_cache; measured). The reader widens the estimate to the saved outlines
when they poke out, and autorouter.text_check widens it to kicad-cli's drawing
on this computer.

Pen: the file's thickness, or KiCad's default w/8 when it is 0; bold text is
drawn with w/5 whatever the file says. KiCad clamps the drawn pen to a quarter
of the font size but lays text out with the unclamped value, so the margin uses
the larger of the two.

Not bounded: ``${VAR}`` references that cannot be expanded and ``@{...}`` text
expressions (KiCad 9+), whose rendered text can be longer than the source.
``unbounded_reason`` says when a box cannot be trusted.

Text that draws nothing (``draws_nothing``; KiCad 10.0.8's DRC shape,
GetEffectiveShape, measured per character): in the stroke font, text made only
of STROKE_BLANK. Python's whitespace is not the measure: KiCad's stroke font
draws a glyph for CR, VT, FF, the separators U+001C-U+001F, NEL and U+1680. In
outline fonts only tabs and line breaks are blank everywhere (a space draws in
Marlett, and U+00A0 also in Wingdings and Webdings, of 48 fonts tried).
Knocked-out text always draws its box, even empty.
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

# characters KiCad 10.0.8's stroke font draws nothing for (measured; see above)
STROKE_BLANK = frozenset(" \t\n\x00\xa0\u2028\u2029\u202f\u205f\u3000\ufeff"
                         + "".join(chr(c) for c in range(0x2000, 0x200C)))
OUTLINE_BLANK = frozenset("\t\n")      # ... and any outline font


def draws_nothing(text: str, ttf: bool = False, knockout: bool = False) -> bool:
    """KiCad draws no copper for this (expanded) text."""
    return not knockout and all(c in (OUTLINE_BLANK if ttf else STROKE_BLANK) for c in text)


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


PAD_FUNCTIONS = ("SHORT_NET_NAME(", "NET_NAME(", "NET_CLASS(", "PIN_NAME(")


def pad_value(token: str, pads: Optional[dict[str, tuple[str, str]]]) -> Optional[str]:
    """A footprint's pad data, ``${NET_NAME(1)}`` and the like, as KiCad
    10.0.8 shows it (measured with pcbnew): the pad number is the text between
    the first '(' and the last ')', matched exactly against the numbers as
    KiCad loads them (``kicad_pcb.pad_number``: an NPTH pad and a pad
    written without copper have none); the first pad with it gives its net
    as written in the file (escapes such as {slash} kept), the part after
    the net's last '/' (SHORT_NET_NAME), or its pin function (PIN_NAME); a
    pad with no net shows "". None where the reader cannot say: no such pad
    (KiCad then looks further), no ')', or NET_CLASS (KiCad's merged
    netclass name). ``pads``: number -> (net, pin function), first pad of
    each number; None outside a footprint (KiCad leaves the token as written
    there)."""
    rest = token[token.index("(") + 1:]
    if pads is None or ")" not in rest or token.startswith("NET_CLASS("):
        return None
    pad = pads.get(rest[:rest.rindex(")")])
    if pad is None:
        return None
    net, pin = pad
    if token.startswith("NET_NAME("):
        return net
    if token.startswith("SHORT_NET_NAME("):
        return net.rsplit("/", 1)[-1]
    return pin


def expand_vars(text: str, variables: dict[str, Optional[str]],
                pads: Optional[dict[str, tuple[str, str]]] = None) -> tuple[str, list[str]]:
    """Replace each ${NAME} whose value is known; returns (text, unknown names).

    Names match exactly, case included (KiCad 10.0.8, measured). A name whose
    value is None is known to KiCad but not to the reader, so it stays, like
    any name not in ``variables``. Values are taken as literal text: the
    caller gives None for a value that itself holds a variable (KiCad expands
    it in its own context: a field's ${LAYER} is the field's layer). Unknown
    variables stay as written; their expansion may be longer than the raw
    text, so a box built from it is not guaranteed to enclose the copper.
    A pad's data (``pad_value``) comes before every name, as in KiCad (a
    footprint's own names come first, and pad data is one of them).
    """
    unknown: list[str] = []

    def sub(m):
        k = m.group(1)
        v = pad_value(k, pads) if k.startswith(PAD_FUNCTIONS) else variables.get(k)
        if v is None:
            unknown.append(k)
            return m.group(0)
        return v
    return _VAR.sub(sub, text), sorted(set(unknown))


def literal(value: str) -> Optional[str]:
    """The value if it holds no variable or text expression, else None."""
    return None if ("${" in value or "@{" in value) else value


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
    if draws_nothing(text, ttf, knockout):
        return None
    lines = text.split("\n")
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
