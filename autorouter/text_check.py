"""Copper text checked against KiCad's own drawing of it on this computer.

KiCad's DRC draws outline-font (TrueType) text from the font it finds on the
computer that runs it: one embedded in the board, else one installed there.
Where the font is missing it substitutes another and says so ("Font 'X' not
found; substituting 'Y'", in KiCad's language). The outlines saved in the
file (render_cache) show the font of the computer that saved it, and DRC
never uses them. So the copper an outline-font text puts on the board depends
on the computer that checks it.

The reader's obstacle for text is an estimate (``text_bounds``). This module
has kicad-cli draw the text and checks every outline against the obstacles.

Which text (``CopperGraphic.needs_drawing``): text KiCad draws as filled
outlines, whose extent depends on the fonts here (outline-font text and
knocked-out text), and text whose string the reader could not work out (a
variable it does not know, such as another footprint's field or a pad's
netclass, a value that holds a variable, or a text expression). Other
stroke-font text is drawn as lines from KiCad's own font; its estimate is
checked against pcbnew in the tests, and a board with only such copper text
needs no kicad-cli. Text that draws nothing is read as such
(``Board.blank_texts``). Copper text the reader made no item for (none is
expected: a safety net) is drawn too.

How: kicad-cli plots, as Gerber, copies of the board that hold the texts
being drawn and nothing else on copper but the footprints' pads, shrunk to
dots (``run_copy``). KiCad shows a pad's data (``${NET_NAME(1)}``) from the
first pad with that number, and it clears the number of an NPTH pad and of
a pad written without copper (``kicad_pcb.pad_number``), so the pads stay,
keeping what decides their number: an NPTH pad stays NPTH, a dot the size of
its drill, and a pad written without copper keeps its layers: neither draws
on copper. Every other pad (even one written with an empty number) becomes
a dot on F.Cu, a flash, which text never is: the flashes of each drawing
are counted against those dots and left out. Each copy is saved in a
temporary folder under the board's name with a copy of its project, and
with the values the reader took for ${FILEPATH} and the stand-ins for
values that change while the board does not written out
(``pin_variables``), so that every variable reads as on the board.

Every outline is grown by _SLACK before it is compared or added: DRC's own
shape of a text (pcbnew's GetEffectiveShape) lies within kicad-cli's drawing
of it to 1 nm (measured: stroke, outline-font, knocked-out text and text
boxes, rotated and on flipped footprints). Nothing else is tolerated: an
outline fits an obstacle when every primitive of it lies in one convex part.

Each outline must fit its own text's obstacle, not just some text's: a rule
may match one text and not another, and the router takes a text's obstacle
as that text's copper. Per copper layer (``_LayerCheck``):

1. The layer's texts are drawn in place, together: the drawing DRC sees.
   With one text on the layer, or nothing drawn, every outline is that
   text's.
2. With more, they are drawn again in one run, each moved along x by its
   own multiple of a step s (about 1 um; away from the y axis; footprint
   text by a copy of its footprint that shows only it, holding only the
   pads it can read, ``run_copy``). KiCad draws
   text moved within its quadrant exactly as in place, moved (measured with
   kicad-cli 10.0.8 on every kind of copper text, to the nanometre; across
   an axis corners move by 1 to 8 nm), so each outline of this drawing is
   an outline of the first moved by its text's move. s is chosen after the
   first run so that no two outlines of one shape at one height there lie
   a multiple of s apart within the moves' reach: then a moved outline is
   the move of at most one outline in place by one text's move, which names
   its text. The pairing must be complete: every moved outline the move of
   an outline in place, each outline in place paired as often as it is
   drawn (``owners_by_move``); else none of it counts.
3. If it is not (KiCad drew some moved text otherwise: across an axis), the
   layer's texts are numbered and drawn in place in one run per bit of the
   largest number, run j holding those whose number has bit j: an outline
   drawn once at its place in step 1 is the text's whose number the runs
   that drew it spell. The numbers follow where the texts' obstacles lie, as
   a Gray code (``run_numbers``), so texts at one place get numbers that
   differ in few bits. Identical outlines that several texts drew at one
   place (a label pasted twice on itself, texts sharing a first letter) are
   told apart bit by bit, low bits first, with a further run wherever the
   counts leave a choice (``RunOwners``). An outline whose counts no texts'
   numbers fit, and any outline if a run drew what step 1 does not have, is
   no text's.
4. A text whose outlines do not fit its obstacle gets their convex hull
   added to it, with a warning naming the text. Outlines no text was found
   for (none expected: KiCad draws each text on its own, the same in every
   run, and steps 2 and 3 tell apart texts that drew one outline at one
   place) become obstacles of their own, with a warning, and the layer's
   texts keep the reader's caveats.

Copper text the reader made no item for is drawn after the layer's other
runs, in place, each outline an obstacle of its own, with a warning.

Runs (``Board.text_runs``): none if no copper text needs drawing and the
reader made an item for all of it; else the most any layer takes: one for
its texts in place, one more if it has two or more and they draw anything,
plus one per bit of their count if the pairing fails, plus one if the reader
made no item for some of its text. They do not depend on how close texts
are, nor, unless a pairing fails, on how many. Where it fails and texts drew
one outline at one place, the layer takes further runs, each a kicad-cli
run (``RunOwners``): a place's copies take, at each bit where their numbers
differ, at most one fewer than the classes their lower bits put them in.
That is at most one per bit where two texts' numbers differ, less one (none
for a label pasted once on itself, whose copies ``run_numbers`` gives
neighbouring numbers), and at most (c - 1)(b - 1) for c copies and b bits.
Each further run settles something at one place at least, so a layer takes
at most the sum of its places'; places share runs where they can. Layers
whose places hold random texts (up to six at a place, of up to 900) took up
to 49.

Fonts: a substituted font for copper text is a warning (KiCad's message is
recognised in every language KiCad ships a translation for; any other line
kicad-cli writes about such a font is passed on as a warning too), and
outline fonts the board does not embed are a note, since another computer
may draw them differently.
"""

from __future__ import annotations

import functools
import gettext
import glob
import hashlib
import json
import math
import os
import re
import tempfile
from bisect import bisect_left, bisect_right
from collections import Counter, deque
from fractions import Fraction
from dataclasses import dataclass, field
from typing import Iterable, Optional

from . import kicad_cli
from .geometry import Capsule, Pt, RPoly, mm, shape_bbox, signed_dist_point_prim
from .io.kicad_pcb import (BOARD_TEXT_HEADS, FP_TEXT_HEADS, copper_order_key, pad_number,
                           pinned_variables, splice, text_hidden, text_nodes, written_without_copper)
from .io.sexpr import Node, fmt_mm, parse, quote
from .model import Board, CopperGraphic

# What a copy keeps. Everything else (tracks, vias, zones, shapes, dimensions,
# tables, groups, ...) is removed; pads become dots (_pad_dot).
_KEEP_TOP = frozenset(("version", "generator", "generator_version", "general", "paper",
                       "title_block", "layers", "setup", "property", "net", "embedded_fonts",
                       "embedded_files", "footprint", "gr_text", "gr_text_box"))
_KEEP_FP = frozenset(("at", "layer", "uuid", "property", "fp_text", "fp_text_box", "attr",
                      "path", "sheetname", "sheetfile", "descr", "tags", "embedded_fonts",
                      "embedded_files", "locked", "placed"))
_SLACK = 10          # nm: KiCad's drawing is grown by this (see the module docstring)
_STEPS = (1009, 1013, 1019, 1021, 1031, 1033, 1039, 1049)     # nm: steps of the moves, primes
_MSGID = "Font '%s' not found; substituting '%s'."       # common/font/fontconfig.cpp
_PAD_DATA = re.compile(r"(?:SHORT_NET_NAME|NET_NAME|NET_CLASS|PIN_NAME|PIN_TYPE)\((.*)\)")


Outline = tuple      # of primitives: (RPoly(contour),) for a region, Capsules for a stroke
Key = tuple          # an outline as KiCad wrote it: (its shape from its first point, that point's x, y)


@dataclass
class TextPlot:
    """What kicad-cli drew, per copper layer, in board nanometres: each
    outline as primitives that hold its copper (a region's contour as a
    polygon; a draw as capsules of its pen), pads left out. Plus the fonts
    KiCad substituted (missing, used instead) and its other output lines."""
    outlines: dict[str, list[Outline]] = field(default_factory=dict)
    substitutions: list[tuple[str, str]] = field(default_factory=list)
    other_lines: list[str] = field(default_factory=list)
    keys: dict[str, list[Key]] = field(default_factory=dict)      # per outline (parse_gerber)


# ----------------------------------------------------------------- the copy KiCad draws

def _cut(text: str, n: Node) -> tuple[int, int, str]:
    """An edit removing node n, with its line if it is alone on it."""
    s, e = n.span
    ls = text.rfind("\n", 0, s)
    return (s if ls < 0 or text[ls + 1:s].strip() else ls), e, ""


def _apply(text: str, span: tuple[int, int], edits: list[tuple[int, int, str]]) -> str:
    """text[span] with edits (absolute offsets inside it) made."""
    out, pos = [], span[0]
    for s, e, t in sorted(edits):
        if s < pos:
            raise ValueError("overlapping edits")
        out += [text[pos:s], t]
        pos = e
    out.append(text[pos:span[1]])
    return "".join(out)


def _moved_points(text: str, n: Node, shift: Pt, heads=("at", "start", "end", "xy")) -> list:
    """Edits moving every point of n (the node itself or any node in it
    headed ``heads``) by shift (nm): exact, as both are whole nanometres."""
    edits = []

    def walk(c: Node):
        if c.head in heads:
            a = c.atoms()
            rest = "".join(" " + str(x) for x in a[2:])
            edits.append((c.span[0], c.span[1], f"({c.head} {fmt_mm((mm(a[0]) + shift[0]) / 1e6)} "
                                                 f"{fmt_mm((mm(a[1]) + shift[1]) / 1e6)}{rest})"))
            return
        for k in c.nodes():
            walk(k)
    walk(n)
    return edits


def _pad_dot(text: str, pad: Node) -> tuple[str, bool]:
    """A pad as a 10 um dot that keeps what text can show of it (number,
    net, pin function and type), where it is, and what decides whether
    KiCad numbers it (``kicad_pcb.pad_number``); and whether the dot is on
    copper. An NPTH pad stays NPTH with its layers, the dot the size of its
    drill (KiCad then draws no copper for it: measured); a pad written
    without copper keeps its layers, as SMD (a thru-hole pad would be put
    on every copper layer); KiCad numbers neither. Every other pad is a dot
    on F.Cu with its number as written (KiCad keeps it, even an empty one:
    such a pad is on copper all the same)."""
    keep = "".join(" " + text[c.span[0]:c.span[1]] for c in pad.nodes()
                   if c.head in ("at", "net", "pinfunction", "pintype", "uuid"))
    num = quote(str(pad.atoms()[0]))
    layers = pad.get("layers")
    written = "" if layers is None else " " + text[layers.span[0]:layers.span[1]]
    if str(pad.atoms()[1]) == "np_thru_hole":
        return f'(pad {num} np_thru_hole circle (size 0.01 0.01) (drill 0.01){written}{keep})', False
    if written_without_copper(pad):
        return f'(pad {num} smd circle (size 0.01 0.01){written}{keep})', False
    return f'(pad {num} smd circle (size 0.01 0.01) (layers "F.Cu"){keep})', True


def pad_numbers_read(node: Node) -> Optional[frozenset[str]]:
    """The numbers of the pads a footprint text can read, if all it shows of
    them is literal: every ``${...}`` in it is a pad's data with a written
    number (``${NET_NAME(3)}``; the number is the text between the first '('
    and the last ')', as in ``text_bounds.pad_value``). None (it may read
    any pad) for any other variable, a cross-reference or a nested one."""
    s = " ".join(str(a) for a in node.atoms())
    tokens = re.findall(r"\$\{([^}]*)\}", s)
    if s.count("${") != len(tokens) or any("{" in t for t in tokens):
        return None
    found = [_PAD_DATA.fullmatch(t) for t in tokens]
    return None if not all(found) else frozenset(m.group(1) for m in found)


def _footprint(text: str, fp: Node, visible: Optional[set[int]], shift: Optional[Pt] = None,
               numbers: Optional[frozenset[str]] = None) -> tuple[str, int]:
    """The footprint as a copy holds it, and how many of its pads are dots
    on F.Cu: only what KiCad needs to draw its text, its pads as dots
    (``_pad_dot``; with ``numbers``, only those KiCad numbers so: in file
    order, so the first of each number is still the one text reads), and of
    its text only the nodes
    at ``visible`` (None: all). Other text is removed, but a field is hidden
    instead, on its layer, since other text may show its value
    (``${REFERENCE}``), and a variable in the value is expanded on the
    field's layer (``${LAYER}``; a hidden field still has its value: measured
    with pcbnew 10.0.8). With ``shift``, the footprint moves (and the
    outlines saved with its text, which are in board coordinates)."""
    edits: list[tuple[int, int, str]] = []
    pads = 0
    for c in fp.nodes():
        if c.head == "pad" and numbers is not None and pad_number(c) not in numbers:
            edits.append(_cut(text, c))
        elif c.head == "pad":
            dot, on_copper = _pad_dot(text, c)
            edits.append((c.span[0], c.span[1], dot))
            pads += on_copper
        elif c.head not in _KEEP_FP:
            edits.append(_cut(text, c))
        elif c.head in FP_TEXT_HEADS and visible is not None and c.span[0] not in visible:
            if c.head != "property":
                edits.append(_cut(text, c))
            elif text_hidden(c):
                pass
            elif c.get("hide") is not None:                      # (hide no)
                h = c.get("hide")
                edits.append((h.span[0], h.span[1], "(hide yes)"))
            elif c.get("layer") is not None:      # without a layer a field is on F.Fab
                lay = c.get("layer")
                edits.append((lay.span[0], lay.span[1], text[lay.span[0]:lay.span[1]] + " (hide yes)"))
        elif shift is not None and c.head == "at":
            edits += _moved_points(text, c, shift)
        elif shift is not None and c.head in FP_TEXT_HEADS and c.get("render_cache") is not None:
            edits += _moved_points(text, c.get("render_cache"), shift)
    return _apply(text, fp.span, edits), pads


def run_copy(pcb_text: str, root: Node, show: Optional[dict[int, Pt]] = None,
             cache: Optional[dict] = None) -> tuple[str, int]:
    """The board one kicad-cli run draws, and how many pad dots it holds on F.Cu.
    ``show``: the text nodes to draw (offsets in ``pcb_text``, as
    ``CopperGraphic.src``) and how far each moves (nm); None draws every text
    in place. Board text moves by its coordinates; footprint text by a copy
    of its footprint that shows only it and holds only the pads it can read
    (``pad_numbers_read``; all if that cannot be told): a text per pad would
    otherwise put each label's copy of all the pads in the run. ``root`` is
    ``parse(pcb_text)``.
    ``cache``: a dict kept between runs of one board, for footprints whose
    copy is the same."""
    remove, add, replace = [], [], []
    pads = 0
    here = None if show is None else {o for o, s in show.items() if s == (0, 0)}
    for n in root.nodes():
        if n.head not in _KEEP_TOP:
            remove.append(n)
        elif n.head in BOARD_TEXT_HEADS:
            s = (0, 0) if show is None else show.get(n.span[0])
            if s is None:
                remove.append(n)
            elif s != (0, 0):
                replace.append((n, _apply(pcb_text, n.span, _moved_points(pcb_text, n, s))))
        elif n.head == "footprint":
            key = (n.span[0], None if here is None else frozenset(c.span[0] for c in n.nodes() if c.span[0] in here))
            t, k = cache.get(key) if cache is not None and key in cache else _footprint(pcb_text, n, here)
            if cache is not None:
                cache[key] = (t, k)
            replace.append((n, t))
            pads += k
            for c in n.nodes() if show is not None else ():
                s = show.get(c.span[0])
                if c.head in FP_TEXT_HEADS and s is not None and s != (0, 0):
                    t, k = _footprint(pcb_text, n, {c.span[0]}, s, pad_numbers_read(c))
                    add.append("\t" + t)
                    pads += k
    return splice(pcb_text, root, remove, add, replace), pads


def pin_variables(pcb_text: str, values: dict[str, str]) -> str:
    """The board with each ``${NAME}`` of ``values`` written out as its value
    in text, fields, the title block and the board's properties, but not in
    a footprint with a field of that name (the field is what KiCad shows
    there). The copy KiCad draws is in another folder, so without this it
    would show another ${FILEPATH}; and it shows the stand-ins the reader
    took for values that change while the board does not
    (``kicad_pcb.pinned_variables``)."""
    tokens = {name: "${%s}" % name for name in values}
    if not any(t in pcb_text for t in tokens.values()):
        return pcb_text
    root = parse(pcb_text)
    replace = []

    def sub(n: Node, shadowed=frozenset()):
        src = new = pcb_text[n.span[0]:n.span[1]]
        for name, t in tokens.items():
            if name not in shadowed:
                new = new.replace(t, quote(values[name])[1:-1])      # inside a quoted string
        if new != src:
            replace.append((n, new))
    for n in root.nodes():
        if n.head in BOARD_TEXT_HEADS or n.head in ("title_block", "property"):
            sub(n)
        elif n.head == "footprint":
            fields = frozenset(str(c.atoms()[0]) for c in n.nodes("property") if c.atoms())
            for c in n.nodes():
                if c.head in FP_TEXT_HEADS:
                    sub(c, fields)
    return splice(pcb_text, root, [], [], replace)


# ----------------------------------------------------------------- Gerber

_RING = 16                                      # points around a disc, for hulls


def ring(c: Pt, r: float) -> list[Pt]:
    """Points whose convex hull holds the disc of radius r about c: a
    circumscribed polygon, rounded outwards."""
    R = r / math.cos(math.pi / _RING) + 1
    return [(int(round(c[0] + R * math.cos(2 * math.pi * k / _RING))),
             int(round(c[1] + R * math.sin(2 * math.pi * k / _RING)))) for k in range(_RING)]


def outline_points(outline: Outline) -> list[Pt]:
    """Points whose convex hull holds the outline."""
    out: list[Pt] = []
    for p in outline:
        if isinstance(p, Capsule):
            out += [q for c in {p.a, p.b} for q in ring(c, p.r)]
        elif p.r:
            out += [q for c in p.pts for q in ring(c, p.r)]
        else:
            out += list(p.pts)
    return out


def grown(outline: Outline, d: int) -> Outline:
    """The outline grown by d nm all round."""
    return tuple(Capsule(p.a, p.b, p.r + d) if isinstance(p, Capsule) else RPoly(p.pts, p.r + d)
                 for p in outline)


def _arc(s: tuple, e: tuple, c: tuple, clockwise: bool) -> tuple[list[tuple[float, float]], float]:
    """(points from s to e, sag): the corners of a polyline circumscribed
    about the circular arc s -> e about c (y up, as in Gerber), which lies
    between the arc and ``sag`` outside it. s == e is a full circle
    (multi-quadrant mode)."""
    r = math.hypot(s[0] - c[0], s[1] - c[1])
    a0 = math.atan2(s[1] - c[1], s[0] - c[0])
    a1 = math.atan2(e[1] - c[1], e[0] - c[0])
    sweep = (a1 - a0) % (2 * math.pi)
    if clockwise:
        sweep = sweep - 2 * math.pi if sweep else -2 * math.pi
    elif sweep == 0:
        sweep = 2 * math.pi
    n = max(1, math.ceil(abs(sweep) / (math.pi / 8)))
    d = sweep / n
    R = r / math.cos(d / 2) + 1                 # +1 nm: the corners are rounded to whole nm
    mids = [(c[0] + R * math.cos(a0 + (k + 0.5) * d), c[1] + R * math.sin(a0 + (k + 0.5) * d))
            for k in range(n)]
    return [s, *mids, e], R - r


def parse_gerber(text: str, flashes: Optional[list] = None, keys: Optional[list] = None) -> list[Outline]:
    """The dark copper of a Gerber file as KiCad writes it, in board
    nanometres (Gerber's y axis points up, KiCad's down), as outlines that
    hold it: a polygon per region contour (G36 ... G37; arcs by a
    circumscribed polyline), capsules of the pen per draw (exact for a line;
    an arc's grown by their sag and a nanometre), a disc per flash. With ``flashes`` (a list), flashes are
    appended there (as positions) instead of drawn. Clear (LPC) objects are
    left out, which only keeps more copper. Raises ValueError for what it
    cannot bound: an aperture macro used to draw, or to flash without
    ``flashes``, inch units, single-quadrant arcs. With ``keys`` (a list),
    each outline's Key is appended there: what KiCad wrote for it, exactly
    (its aperture as defined, each segment's mode and end and an arc's
    centre offset, all from its first point), and where its first point is
    (board nm). An outline moved by whole nanometres has the same shape and
    its point moved."""
    if "%MOIN*%" in text:
        raise ValueError("Gerber in inches: not what kicad-cli writes")
    scale = 1
    m = re.search(r"%FSLAX(\d)(\d)Y\d(\d)\*%", text)
    if m:
        scale = 10 ** (6 - int(m.group(2)))     # mm with that many decimals -> nm
    radius: dict[int, Optional[float]] = {}     # aperture -> radius of a circle holding it (nm)
    apdef: dict[int, tuple[str, str]] = {}      # aperture -> its definition, as written
    for code, kind, mods in re.findall(r"%ADD(\d+)([A-Za-z_.$][\w.$]*),?([^*%]*)\*%", text):
        apdef[int(code)] = (kind, mods)
        vals = [Fraction(v) * 1_000_000 for v in mods.split("X") if v] if mods else []   # exact nm
        if kind == "C" and vals:
            radius[int(code)] = vals[0] / 2
        elif kind in ("R", "O") and len(vals) >= 2:
            radius[int(code)] = math.hypot(vals[0], vals[1]) / 2
        elif kind == "P" and vals:
            radius[int(code)] = vals[0] / 2
        else:
            radius[int(code)] = None            # a macro: its size is not read
    out: list[Outline] = []
    dark, in_region, multi = True, False, True
    mode, ap = 1, None
    cur: list[tuple[float, float]] = []
    raw: list = []                              # the contour as written: its first point, then each D01
    x = y = 0

    def nm(px, py) -> Pt:
        return int(round(px)), int(round(-py))

    def keep(shape: tuple, px: int, py: int):
        if keys is not None:
            keys.append((shape, px, -py))

    def close():
        if dark and len(cur) >= 3:
            out.append((RPoly(tuple(nm(px, py) for px, py in cur)),))
            (sx, sy), segs = raw[0], raw[1:]
            keep(("region",) + tuple((m, px - sx, py - sy, i, j) for m, px, py, i, j in segs), sx, sy)

    def pen() -> float:
        if ap is None or radius.get(ap) is None:
            raise ValueError(f"Gerber draws with aperture D{ap}, whose size is not read")
        return radius[ap]
    for cmd in text.replace("\n", "").replace("\r", "").split("*"):
        cmd = cmd.strip("%")
        if not cmd:
            continue
        if cmd.startswith("LPD"):
            dark = True
        elif cmd.startswith("LPC"):
            dark = False
        elif cmd == "G36":
            in_region, cur, raw = True, [], []
        elif cmd == "G37":
            close()
            in_region, cur, raw = False, [], []
        elif cmd == "G74":
            multi = False
        elif cmd == "G75":
            multi = True
        elif re.fullmatch(r"G0?[123]", cmd):
            mode = int(cmd[-1])
        elif re.fullmatch(r"(?:G54)?D(\d\d+)", cmd):     # select an aperture (D10 and up)
            ap = int(cmd.split("D")[-1])
        else:
            mc = re.fullmatch(r"(?:G0?([123]))?(?:X(-?\d+))?(?:Y(-?\d+))?(?:I(-?\d+))?(?:J(-?\d+))?D0?([123])",
                              cmd)
            if not mc:
                continue
            if mc.group(1):
                mode = int(mc.group(1))
            x0, y0 = x, y
            if mc.group(2) is not None:
                x = int(mc.group(2)) * scale
            if mc.group(3) is not None:
                y = int(mc.group(3)) * scale
            op = mc.group(6)
            if op == "2":
                if in_region:
                    close()
                    cur, raw = [(x, y)], [(x, y)]
                continue
            if op == "3":
                if flashes is not None:
                    flashes.append(nm(x, y))
                elif dark:
                    r = math.ceil(pen())
                    out.append((Capsule(nm(x, y), nm(x, y), r),))
                    keep(("flash", apdef.get(ap)), x, y)
                continue
            sag = 0.0
            i = j = 0
            if mode == 1:
                path = [(x0, y0), (x, y)]
            else:
                if not multi:
                    raise ValueError("Gerber single-quadrant arc (G74): not what kicad-cli writes")
                i = int(mc.group(4) or 0) * scale
                j = int(mc.group(5) or 0) * scale
                path, sag = _arc((x0, y0), (x, y), (x0 + i, y0 + j), clockwise=(mode == 2))
            if in_region:
                if not cur:
                    cur, raw = [(x0, y0)], [(x0, y0)]
                cur.extend(path[1:])
                raw.append((mode, x, y, i, j))
            elif dark:
                # a line's ends are whole nm; an arc's corners were rounded to them
                r = math.ceil(pen()) if mode == 1 else math.ceil(pen() + sag) + 1
                out.append(tuple(Capsule(nm(*a), nm(*b), r) for a, b in zip(path, path[1:])))
                keep(("draw", apdef.get(ap), mode, x - x0, y - y0, i, j), x0, y0)
    return out


# ----------------------------------------------------------------- kicad-cli's messages

def _catalog_dirs() -> list[str]:
    """Where KiCad keeps its translations, relative to kicad-cli (Windows,
    macOS bundle, Linux packages)."""
    try:
        bindir = os.path.dirname(kicad_cli.find_kicad_cli())
    except kicad_cli.KicadCliError:
        return []
    return [os.path.normpath(os.path.join(bindir, *p)) for p in (
        ("..", "share", "kicad", "internat"), ("..", "SharedSupport", "internat"),
        ("..", "share", "locale"), ("..", "..", "share", "locale"))]


def _pattern(message: str) -> tuple[re.Pattern, tuple[int, int]]:
    """A regex for a printf-style message with two %s (or %1$s, %2$s), and
    which group holds argument 1 and 2."""
    parts = re.split(r"%(?:(\d)\$)?s", message)
    rx, order = "", []
    for k, piece in enumerate(parts):
        if k % 2 == 0:
            rx += re.escape(piece)
        else:
            order.append(int(piece) if piece else len(order) + 1)
            rx += "(.+?)"
    if sorted(order) != [1, 2]:
        raise ValueError(f"not a two-argument message: {message!r}")
    return re.compile(rx), (order.index(1) + 1, order.index(2) + 1)


@functools.lru_cache(maxsize=None)
def substitution_patterns(dirs: Optional[tuple[str, ...]] = None) -> tuple:
    """KiCad's font-substitution message in English and in every translation
    found (``<lang>/kicad.mo`` or ``<lang>/LC_MESSAGES/kicad.mo``), as
    (regex, (group of the missing font, group of the one used))."""
    found = {_MSGID}
    for d in (tuple(_catalog_dirs()) if dirs is None else dirs):
        for mo in sorted(glob.glob(os.path.join(d, "*", "kicad.mo"))
                         + glob.glob(os.path.join(d, "*", "LC_MESSAGES", "kicad.mo"))):
            try:
                with open(mo, "rb") as f:
                    found.add(gettext.GNUTranslations(f).gettext(_MSGID))
            except (OSError, ValueError, LookupError, UnicodeDecodeError):
                continue                        # a catalog Python cannot read
    out = []
    for msg in sorted(found):
        try:
            out.append(_pattern(msg))
        except ValueError:
            continue
    return tuple(out)


def find_substitutions(log: str) -> tuple[list[tuple[str, str]], list[str]]:
    """(substitutions as (missing, used), the log's other non-empty lines)."""
    subs, other = [], []
    pats = substitution_patterns()
    for line in log.splitlines():
        for rx, (gm, gu) in pats:
            m = rx.search(line)
            if m:
                subs.append((m.group(gm), m.group(gu)))
                break
        else:
            if line.strip():
                other.append(line.strip())
    return sorted(set(subs)), other


# ----------------------------------------------------------------- drawing

def _project_copy(pro: str, values: dict[str, str]) -> str:
    """The project file's text, with each ``${NAME}`` of ``values`` written
    out in its text variables (see ``pin_variables``)."""
    with open(pro, encoding="utf-8") as f:
        text = f.read()
    if not any("${%s}" % k in text for k in values):
        return text
    data = json.loads(text)
    tv = data.get("text_variables")
    if isinstance(tv, dict):
        for k, v in tv.items():
            if isinstance(v, str):
                for name, value in values.items():
                    v = v.replace("${%s}" % name, value)
                tv[k] = v
    return json.dumps(data, indent=2)


def _export(pcb_path: str, board_text: str, layers: list[str], stack: list[str],
            timeout: Optional[float], shown_path: Optional[str] = None) -> tuple[dict[str, str], str]:
    """kicad-cli's Gerber of ``board_text`` (saved with a copy of the board's
    project, under the name of ``shown_path``, default ``pcb_path``:
    ${FILENAME}, ${PROJECTNAME}), per layer, and its output (lines naming the
    temporary folder left out). ``stack``: the board's copper layers, top to
    bottom; kicad-cli names its files after the layers' user names, so they
    are found by the job file's copper position (Copper,L1 is the top)."""
    stem = os.path.splitext(os.path.basename(shown_path or pcb_path))[0]
    with tempfile.TemporaryDirectory(prefix="autorouter-text-") as tmp:
        copy = os.path.join(tmp, stem + ".kicad_pcb")
        with open(copy, "w", encoding="utf-8", newline="\n") as f:
            f.write(board_text)
        pro = os.path.splitext(pcb_path)[0] + ".kicad_pro"
        if os.path.exists(pro):                 # text variables live in the project
            with open(os.path.join(tmp, stem + ".kicad_pro"), "w", encoding="utf-8", newline="\n") as f:
                f.write(_project_copy(pro, pinned_variables(shown_path or pcb_path)))
        out = os.path.join(tmp, "plot") + os.sep
        cp = kicad_cli._run([kicad_cli.find_kicad_cli(), "pcb", "export", "gerbers",
                             "--layers", ",".join(layers), "--no-x2", "--no-netlist",
                             "--no-protel-ext", "--precision", "6", "-o", out, copy],
                            timeout=timeout)
        files = {}
        for job in glob.glob(os.path.join(out, "*.gbrjob")):
            with open(job, encoding="utf-8") as f:
                for a in json.load(f).get("FilesAttributes", []):
                    m = re.match(r"Copper,L(\d+),", a.get("FileFunction", ""))
                    if m and 1 <= int(m.group(1)) <= len(stack):
                        files[stack[int(m.group(1)) - 1]] = os.path.join(out, a.get("Path", ""))
        gerbers = {}
        for ln in layers:
            p = files.get(ln)
            if p is None or not os.path.isfile(p):
                raise kicad_cli.KicadCliError(f"kicad-cli wrote no plot for {ln}")
            with open(p, encoding="utf-8") as f:
                gerbers[ln] = f.read()
        log = "\n".join(line for line in (cp.stderr + "\n" + cp.stdout).splitlines()
                        if tmp not in line and os.path.basename(tmp) not in line)
    return gerbers, log


def copper_stack(root: Node) -> list[str]:
    """The board's copper layers, top to bottom."""
    names = [str(n[1]) for n in root.get("layers").nodes() if len(n) > 1 and str(n[1]).endswith(".Cu")]
    return sorted(names, key=copper_order_key)


def _read_plot(gerber: str, layer: str, pads: int) -> tuple[list[Outline], list[Key]]:
    """The text KiCad drew on a layer of a copy holding ``pads`` dots on
    F.Cu, as outlines and their keys: its flashes must be exactly those dots
    (text is never flashed)."""
    flashes: list = []
    keys: list = []
    try:
        outlines = parse_gerber(gerber, flashes, keys)
    except ValueError as e:
        raise kicad_cli.KicadCliError(f"cannot read kicad-cli's drawing of the copper text on "
                                      f"{layer}: {e}") from e
    want = pads if layer == "F.Cu" else 0
    if len(flashes) != want:
        raise kicad_cli.KicadCliError(f"kicad-cli's drawing of the copper text on {layer} has "
                                      f"{len(flashes)} flashes where the copy has {want} pads there")
    return outlines, keys


def plot_copper_text(pcb_path: str, layers: list[str], show: Optional[dict[int, Pt]] = None,
                     timeout: Optional[float] = 300, pcb_text: Optional[str] = None,
                     root: Optional[Node] = None, shown_path: Optional[str] = None) -> TextPlot:
    """Have kicad-cli draw a copy of the board (``run_copy``: the text nodes
    in ``show``, moved as it says, or every text in place) on these copper
    layers, pads left out. ``pcb_text`` is the file's text, if the caller
    has it, and ``root`` its parse. ``shown_path``: the path the text
    variables show, if not ``pcb_path`` (Board.shown_path).

    Raises KicadCliError if kicad-cli is missing or fails, or draws what
    cannot be read."""
    if pcb_text is None:
        with open(pcb_path, encoding="utf-8") as f:
            pcb_text = f.read()
    root = parse(pcb_text) if root is None else root
    copy, pads = run_copy(pcb_text, root, show)
    gerbers, log = _export(pcb_path, pin_variables(copy, pinned_variables(shown_path or pcb_path)),
                           layers, copper_stack(root), timeout, shown_path)
    subs, other = find_substitutions(log)
    read = {ln: _read_plot(gerbers[ln], ln, pads) for ln in layers}
    return TextPlot({ln: o for ln, (o, _) in read.items()}, subs, other, {ln: k for ln, (_, k) in read.items()})


# ----------------------------------------------------------------- which outline is whose

@dataclass
class Draw:
    """A text in a run: its node's offset in the file, its layer, its item
    (None: text the reader made no item for), and how far it moves."""
    src: int
    layer: str
    g: Optional[CopperGraphic]
    shift: Pt = (0, 0)


@dataclass
class Group:
    """What a run draws on one layer: "place" (the layer's texts, in place),
    "moved" (the same, each moved by its own amount), "numbered" (some of
    them by their numbers, in place: ``RunOwners``) or "unread" (text with
    no item, in place)."""
    kind: str
    draws: list[Draw]


def move_step(keys: list[Key], n: int) -> int:
    """The step s (nm) for moving n texts by (k + 1) * s along x, either way:
    the first of _STEPS such that no two outlines in ``keys`` (the drawing
    in place) of one shape at one height lie a multiple of s apart, up to
    2 n s (the most two moves differ by). Then an outline of the moved
    drawing is the move of at most one outline in place by one text's move.
    If every step fails, the first (the pairing then fails, and the texts
    are told apart by runs)."""
    rows: dict = {}
    for shape, x, y in keys:
        rows.setdefault((shape, y), set()).add(x)
    lines = [sorted(xs) for xs in rows.values() if len(xs) > 1]

    def apart(xs: list[int], s: int) -> bool:
        reach = 2 * n * s
        for k, a in enumerate(xs):
            for b in xs[k + 1:]:
                if b - a > reach:
                    break
                if (b - a) % s == 0:
                    return True
        return False
    return next((s for s in _STEPS if not any(apart(xs, s) for xs in lines)), _STEPS[0])


def owners_by_move(here: list[Key], there: list[Key], moves: list[int]) -> Optional[list[int]]:
    """Which text drew each outline of ``here`` (the drawing in place), from
    ``there``, the same texts drawn with text k moved by moves[k] (distinct)
    along x: each outline there must be the move of exactly one outline
    position here by one text's move, and each position here must be paired
    exactly as often as it is drawn. Returns the text of each outline of
    here, in order (identical outlines at one place shared out among their
    texts), or None if the pairing is not exact and complete."""
    by_dx = {dx: k for k, dx in enumerate(moves)}
    lo, hi = min(moves), max(moves)
    drawn = Counter(here)
    rows: dict = {}
    for shape, x, y in drawn:
        rows.setdefault((shape, y), []).append(x)
    for xs in rows.values():
        xs.sort()
    paired: dict[Key, Counter] = {}
    for (shape, x, y), n in Counter(there).items():
        xs = rows.get((shape, y), [])
        found = [(x0, by_dx[x - x0]) for x0 in xs[bisect_left(xs, x - hi):bisect_right(xs, x - lo)]
                 if x - x0 in by_dx]
        if len(found) != 1:
            return None
        x0, k = found[0]
        paired.setdefault((shape, x0, y), Counter())[k] += n
    if any(sum(paired.get(p, Counter()).values()) != n for p, n in drawn.items()):
        return None
    left = {p: sorted(c.elements()) for p, c in paired.items()}
    return [left[p].pop() for p in here]


def _gray(k: int) -> int:
    return k ^ k >> 1


def run_numbers(boxes: list[tuple[int, int, int, int]]) -> list[int]:
    """The numbers of texts whose obstacles have these boxes, for the
    numbered runs (``RunOwners``): distinct, from 1 to below twice their
    count, so as many bits as numbering them 1 to n. Texts are taken in
    order of their boxes (a text's index breaks ties) and given the Gray
    code of their place in it, from 1: texts with one box (a label pasted on
    itself) or one left end (labels sharing their first letters there) come
    next to each other in it, and next numbers differ in one bit, so their
    copies at a place take no further run. Some number lacks each bit (1 and
    2 are given), so no run draws every text: an outline KiCad draws only
    for texts drawn together is no text's. Two texts get just 1 and 2
    (their copies at a place take no further run either: 3 is no number).
    Only the runs' cost depends on the order: they tell any numbers apart."""
    order = sorted(range(len(boxes)), key=lambda k: (boxes[k], k))
    out = [0] * len(boxes)
    for i, k in enumerate(order):
        out[k] = i + 1 if len(boxes) == 2 else _gray(i + 1)
    return out


class RunOwners:
    """Which texts drew each outline of ``here`` (the drawing in place of
    them all, as keys), told from drawings in place of some of them (step 3
    of the module docstring). The texts have distinct numbers from 1 to n (a
    number no text has draws nothing). ``next_run`` gives the numbers of the
    texts to draw next (None: no more), ``take`` that drawing's keys; then
    ``owners`` gives each outline's text's number less one, or None where
    none could be told.

    The first runs draw, for each bit j of n, the texts whose number has bit
    j. The c copies drawn at one place (an outline, or identical outlines of
    several texts) are then told apart bit by bit, low bits first: at bit j
    they fall into classes by their numbers' bits below j, each class's count
    known, and run j's count there is how many of them have bit j. That
    settles each class's share when one class is left unsettled, or when the
    count leaves no choice (none or all of the rest have the bit, or no
    text's number fits a class with or without it, given the bits every or
    no copy has). Where a place has two or more classes left, a further run
    draws the texts whose number has bit j and whose lower bits are those of
    chosen classes, at most one unsettled class of any place: its count
    there, less the settled classes' shares, is that class's. Each further
    run settles a class of at least one place (the first open place always
    has one drawn), so a bit where a place's copies' numbers differ takes at
    most one fewer runs for it than it has classes, and a bit where they do
    not, none: two texts' copies at a place take at most one for each bit
    where their numbers differ, less one. A place whose counts no texts'
    numbers fit, and every outline if a run drew what the drawing in place
    does not have, is no text's."""

    def __init__(self, here: list[Key], n: int):
        self.here, self.n = here, n
        self.bits = n.bit_length()
        self.drawn = Counter(here)
        self.sums: dict[Key, list[int]] = {p: [] for p in self.drawn}     # run j's count, per place
        self.taken = 0                      # bit runs taken
        self.level = 0                      # the bit being settled
        self.classes = {p: {0: c} for p, c in self.drawn.items()}         # lower bits -> copies
        self.share: dict[Key, dict[int, int]] = {p: {} for p in self.drawn}  # class -> copies with the bit
        self.bad: set = set()
        self.failed = False
        self.asked: set[int] = set()        # the classes the pending further run draws
        self.further = 0

    def next_run(self) -> Optional[frozenset[int]]:
        if self.failed:
            return None
        if self.taken < self.bits:
            return frozenset(x for x in range(1, self.n + 1) if x >> self.taken & 1)
        if self.level >= self.bits:
            return None
        unsettled = {p: {v for v in self.classes[p] if v not in self.share[p]}
                     for p in self.drawn if p not in self.bad}
        open_ = [p for p, u in unsettled.items() if len(u) > 1]
        having: dict[int, list[Key]] = {}
        for p in open_:
            for v in unsettled[p]:
                having.setdefault(v, []).append(p)
        asked: set[int] = set()
        for p in open_:
            if asked & unsettled[p]:
                continue
            for v in sorted(unsettled[p]):
                if all(not (asked & unsettled[q]) for q in having[v]):
                    asked.add(v)
                    break
        self.asked = asked
        self.further += 1
        j = self.level
        want = {v | 1 << j for v in asked}
        return frozenset(x for x in range(1, self.n + 1) if x & ((2 << j) - 1) in want)

    def take(self, keys: list[Key]) -> None:
        got = Counter(keys)
        if any(c > self.drawn.get(p, 0) for p, c in got.items()):
            self.failed = True              # texts drawn apart drew other copper
            return
        if self.taken < self.bits:
            for p in self.drawn:
                self.sums[p].append(got[p])
            self.taken += 1
            if self.taken == self.bits:
                self._settle()
            return
        for p in self.drawn:
            if p in self.bad:
                continue
            cls, share = self.classes[p], self.share[p]
            hit = [v for v in self.asked if v in cls]
            left = [v for v in hit if v not in share]
            rest = got[p] - sum(share[v] for v in hit if v in share)
            if len(left) == 1 and 0 <= rest <= cls[left[0]]:
                share[left[0]] = rest
            elif left or rest:
                self.bad.add(p)
        self.asked = set()
        self._settle()

    def _fits(self, p: Key, low: int, b: int) -> bool:
        """Some number from 1 to n has the b low bits ``low`` and the bits
        that every copy at p has, and none that no copy has."""
        s, c = self.sums[p], self.drawn[p]
        x = low | sum(1 << k for k in range(b, self.bits) if s[k] == c)
        if x == 0:
            free = [k for k in range(b, self.bits) if s[k] != 0]
            if not free:
                return False
            x = 1 << free[0]
        return x <= self.n

    def _decide(self, p: Key, j: int) -> bool:
        """Settle what p's counts decide at bit j; False if p is left open."""
        cls, share = self.classes[p], self.share[p]
        for v in cls:
            if v not in share:
                one, zero = self._fits(p, v | 1 << j, j + 1), self._fits(p, v, j + 1)
                if not (one or zero):
                    self.bad.add(p)
                    return True
                if not (one and zero):
                    share[v] = cls[v] if one else 0
        left = [v for v in cls if v not in share]
        rest = self.sums[p][j] - sum(share.values())
        room = sum(cls[v] for v in left)
        if not 0 <= rest <= room:
            self.bad.add(p)
        elif rest == 0 or rest == room:
            share.update((v, cls[v] if rest else 0) for v in left)
        elif len(left) == 1:
            share[left[0]] = rest
        else:
            return False
        return True

    def _settle(self) -> None:
        """Settle what the counts decide; go on to the next bit while every
        place is settled."""
        while self.level < self.bits:
            j = self.level
            done = [self._decide(p, j) for p in self.drawn if p not in self.bad]
            if not all(done):
                return
            for p in self.drawn:
                if p in self.bad:
                    continue
                nxt: dict[int, int] = {}
                for v, c in self.classes[p].items():
                    w = self.share[p][v]
                    if c - w:
                        nxt[v] = c - w
                    if w:
                        nxt[v | 1 << j] = w
                self.classes[p], self.share[p] = nxt, {}
            self.level += 1

    def owners(self) -> list[Optional[int]]:
        """Each outline's text's number less one, None where none could be
        told. Once every bit is settled each class of a place is a
        number from 1 to n: a class goes on only into a choice that some
        such number fits (``_decide``), and at the last bit that is the
        number itself."""
        if self.failed or self.level < self.bits:
            return [None] * len(self.here)
        left = {p: sorted((x - 1 for x, c in self.classes[p].items() for _ in range(c)), reverse=True)
                for p in self.drawn if p not in self.bad}
        return [left[p].pop() if p in left else None for p in self.here]


def _inside(a, b) -> bool:
    """Box a lies within box b."""
    return b[0] <= a[0] and b[1] <= a[1] and a[2] <= b[2] and a[3] <= b[3]


# ----------------------------------------------------------------- settling a text

def convex_hull(pts: list[Pt]) -> list[Pt]:
    pts = sorted(set(pts))
    if len(pts) <= 2:
        return pts

    def cross(o, a, b):
        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])
    lo: list[Pt] = []
    for p in pts:
        while len(lo) >= 2 and cross(lo[-2], lo[-1], p) <= 0:
            lo.pop()
        lo.append(p)
    hi: list[Pt] = []
    for p in reversed(pts):
        while len(hi) >= 2 and cross(hi[-2], hi[-1], p) <= 0:
            hi.pop()
        hi.append(p)
    return lo[:-1] + hi[:-1]


def _convex(prim) -> bool:
    if isinstance(prim, Capsule) or len(prim.pts) <= 3:
        return True
    pts = prim.pts
    sign = 0
    for k in range(len(pts)):
        (ax, ay), (bx, by), (cx, cy) = pts[k], pts[(k + 1) % len(pts)], pts[(k + 2) % len(pts)]
        cr = (bx - ax) * (cy - by) - (by - ay) * (cx - bx)
        if cr:
            if sign and (cr > 0) != (sign > 0):
                return False
            sign = cr
    return True


def _fits(prim, part) -> bool:
    """The primitive lies in the convex part: a convex part holds a polygon
    whose corners, grown by its rounding, it holds, and a capsule whose end
    discs it holds."""
    ends = (prim.a, prim.b) if isinstance(prim, Capsule) else prim.pts
    return all(signed_dist_point_prim(q, part) + prim.r <= 0 for q in ends)


def _is_box(part) -> bool:
    """An unrounded rectangle with sides along the axes: it holds exactly
    what its box holds."""
    return (isinstance(part, RPoly) and not part.r and len(part.pts) == 4 and len(set(part.pts)) == 4
            and len({x for x, _ in part.pts}) == 2 and len({y for _, y in part.pts}) == 2)


class _Holder:
    """The convex parts of some shapes, by grid cell: does one of them hold
    a primitive? A part that holds it holds its box's corner, so only the
    parts listed in that corner's cell are tried."""
    CELL = 2_000_000

    def __init__(self, shapes: Iterable):
        self.parts = []
        self.cells: dict[tuple[int, int], list[int]] = {}
        C = self.CELL
        for s in shapes:
            for p in s:
                if not _convex(p):
                    continue
                b = p.bbox()
                k = len(self.parts)
                self.parts.append((p, b, _is_box(p)))
                for cx in range(b[0] // C, b[2] // C + 1):
                    for cy in range(b[1] // C, b[3] // C + 1):
                        self.cells.setdefault((cx, cy), []).append(k)

    def holds(self, prim) -> bool:
        b = prim.bbox()
        for k in self.cells.get((b[0] // self.CELL, b[1] // self.CELL), ()):
            part, pb, box = self.parts[k]
            if _inside(b, pb) and (box or _fits(prim, part)):
                return True
        return False


def covered(outline: Outline, shape) -> bool:
    """Every primitive of the outline lies in one convex part of the shape."""
    h = _Holder([shape])
    return all(h.holds(p) for p in outline)


def describe(g: CopperGraphic) -> str:
    """How messages name a text: what it says, its font, its layer and footprint."""
    said = g.text if len(g.text) <= 40 else g.text[:37] + "..."
    style = ", ".join(x for x in (g.font, "knocked out" if g.knockout else "") if x)
    return (f"{'text box' if g.kind == 'textbox' else 'text'} {said!r}" + (f" ({style})" if style else "")
            + f" on {g.layer}" + (f" in {g.footprint}" if g.footprint else ""))


def _where(outlines: list[Outline]) -> str:
    centres = sorted({(round((b[0] + b[2]) / 2e6, 2), round((b[1] + b[3]) / 2e6, 2))
                      for b in map(shape_bbox, outlines)})
    shown = ", ".join(f"({x:.2f}, {y:.2f})" for x, y in centres[:3])
    return shown + (f" and {len(centres) - 3} more" if len(centres) > 3 else "") + " mm"


def settle(board: Board, g: CopperGraphic, outlines: list[Outline]) -> Optional[str]:
    """KiCad's outlines of text g (in place, grown by _SLACK): if any does not
    fit g's obstacle, the obstacle gets their convex hull, with a warning
    (returned)."""
    if all(covered(c, g.shape) for c in outlines):
        return None
    hull = convex_hull([q for c in outlines for q in outline_points(c)])
    g.shape = tuple(g.shape) + (RPoly(tuple(hull)),)
    msg = (f"copper {describe(g)}: KiCad on this computer draws it beyond the router's estimate; "
           "the obstacle now covers KiCad's outline")
    board.warnings.append(msg)
    return msg


def _as_obstacles(board: Board, layer: str, outlines: list[Outline], why: str) -> None:
    """Each outline becomes an obstacle of its own, with one warning: a
    stroke its capsules, a region its convex hull."""
    board.graphics.extend(
        CopperGraphic("text", layer, c if all(isinstance(p, Capsule) for p in c)
                      else (RPoly(tuple(convex_hull(outline_points(c)))),),
                      None, None, False, text="(as KiCad draws it)") for c in outlines)
    board.warnings.append(f"KiCad draws copper text on {layer} near {_where(outlines)} {why}; "
                          f"{'each outline is' if len(outlines) > 1 else 'it is'} an obstacle as drawn")


class _LayerCheck:
    """One copper layer's texts through the check (see the module
    docstring): the next group to draw, and what each drawing settles."""

    def __init__(self, board: Board, layer: str, texts: list[CopperGraphic], unread: list[int]):
        self.board, self.layer = board, layer
        self.texts = sorted(texts, key=lambda g: g.src)
        self.queue: deque = deque([Group("place", [Draw(g.src, layer, g) for g in self.texts])]
                                  if self.texts else [])
        self.unread = Group("unread", [Draw(s, layer, None) for s in unread]) if unread else None
        self.placed: list[Outline] = []
        self.keys: list[Key] = []
        self.runs: Optional[RunOwners] = None
        self.numbers: list[int] = []        # each text's number in the numbered runs
        self.strays = False

    def next_group(self) -> Optional[Group]:
        if self.queue:
            return self.queue.popleft()
        g, self.unread = self.unread, None
        return g

    def take(self, group: Group, outlines: list[Outline], keys: list[Key]) -> None:
        """Settle what the group's drawing (outlines grown by _SLACK, and
        their keys) shows."""
        if group.kind == "unread":
            if outlines:
                _as_obstacles(self.board, self.layer, outlines, "from text the reader made no item for")
        elif group.kind == "place":
            self.placed, self.keys = outlines, keys
            if len(self.texts) == 1 or not outlines:
                self._credit([0] * len(outlines))
            else:
                self.queue.append(self._moved())
        elif group.kind == "moved":
            owners = owners_by_move(self.keys, keys, [d.shift[0] for d in group.draws])
            if owners is not None:
                self._credit(owners)
            else:
                self.numbers = run_numbers([shape_bbox(g.shape) for g in self.texts])
                self.runs = RunOwners(self.keys, max(self.numbers))
                self._numbered()
        else:
            self.runs.take(keys)
            self._numbered()

    def _numbered(self) -> None:
        """Queue the next numbered run, or credit what the runs tell."""
        numbers = self.runs.next_run()
        if numbers is None:
            text = {x: k for k, x in enumerate(self.numbers)}
            self._credit([None if o is None else text.get(o + 1) for o in self.runs.owners()])
        else:
            self.queue.append(Group("numbered", [Draw(g.src, self.layer, g)
                                                 for g, x in zip(self.texts, self.numbers) if x in numbers]))

    def _moved(self) -> Group:
        """The layer's texts, text k moved by (k + 1) steps along x, away
        from the y axis (by its obstacle's middle)."""
        s = move_step(self.keys, len(self.texts))
        draws = []
        for k, g in enumerate(self.texts):
            x0, _, x1, _ = shape_bbox(g.shape)
            draws.append(Draw(g.src, self.layer, g, ((-1 if x0 + x1 < 0 else 1) * (k + 1) * s, 0)))
        return Group("moved", draws)

    def _credit(self, owners: list[Optional[int]]) -> None:
        """Each text gets the outlines in place that are its; the others
        become obstacles of their own."""
        mine: dict[int, list[Outline]] = {}
        stray = []
        for c, k in zip(self.placed, owners):
            (stray if k is None else mine.setdefault(k, [])).append(c)
        for k, g in enumerate(self.texts):
            if k in mine:
                settle(self.board, g, mine[k])
        if stray:
            _as_obstacles(self.board, self.layer, stray, "that no text could be found for")
            self.strays = True


# ----------------------------------------------------------------- the check

def check_board_text(board: Board, pcb_path: str, pcb_text: Optional[str] = None,
                     root: Optional[Node] = None, timeout: Optional[float] = 300) -> None:
    """Check the board's copper text against kicad-cli's drawing of it (see
    the module docstring) and mark the board checked. ``pcb_path`` is the
    file the board was read from (``pcb_text`` its text and ``root`` its
    parse, if the caller has them). Runs kicad-cli only if some copper text
    needs drawing (``CopperGraphic.needs_drawing``: it plots as regions, or
    the reader could not work out its string) or the reader made no item
    for some copper text (text it found to draw nothing is read).
    Raises ValueError if the file is not the one the board was read from,
    KicadCliError if kicad-cli is needed and missing or fails."""
    if board.text_checked:
        return
    if pcb_text is None:
        with open(pcb_path, encoding="utf-8") as f:
            pcb_text = f.read()
    if hashlib.sha1(pcb_text.encode("utf-8")).hexdigest() != board.source_sha1:
        raise ValueError(f"{pcb_path} is not the file this board was read from (changed since?); "
                         "read it again")
    root = parse(pcb_text) if root is None else root
    texts = [g for g in board.graphics if g.kind in ("text", "textbox")]
    plotted = [g for g in texts if g.needs_drawing]
    read = {g.src for g in texts} | set(board.blank_texts)
    unread = [n for n in text_nodes(root, board.copper_names)
              if not text_hidden(n) and n.span[0] not in read]
    checks = {ln: _LayerCheck(board, ln, [g for g in plotted if g.layer == ln],
                              [n.span[0] for n in unread if n.value("layer") == ln])
              for ln in board.copper_names}
    values = pinned_variables(board.shown_path or pcb_path)
    stack = copper_stack(root)
    subs, other = [], []
    cache: dict = {}
    while True:
        run = {ln: grp for ln, c in checks.items() for grp in [c.next_group()] if grp is not None}
        if not run:
            break
        show = {d.src: d.shift for grp in run.values() for d in grp.draws}
        copy, pads = run_copy(pcb_text, root, show, cache)
        layers = sorted(run, key=board.copper_names.index)
        gerbers, log = _export(pcb_path, pin_variables(copy, values), layers, stack, timeout,
                               board.shown_path)
        board.text_runs += 1
        s, o = find_substitutions(log)
        subs += s
        other += o
        for ln in layers:
            outlines, keys = _read_plot(gerbers[ln], ln, pads)
            checks[ln].take(run[ln], [grown(c, _SLACK) for c in outlines], keys)
    settled = {m for c in checks.values() if not c.strays for g in c.texts for m in g.unchecked}
    board.warnings[:] = [w for w in board.warnings if w not in settled]
    faces = {g.font for g in plotted if g.font} | {_face(n) for n in unread if _face(n)}
    warnings, notes = font_warnings(faces, subs, other, embedded_font_files(root))
    board.warnings.extend(warnings)
    board.notes.extend(notes)
    board.text_checked = True


def _face(n: Node) -> str:
    eff = n.get("effects")
    font = eff.get("font") if eff is not None else None
    return str(font.value("face")) if font is not None and font.value("face") is not None else ""


# ----------------------------------------------------------------- fonts

def embedded_font_files(root: Node) -> int:
    """How many font files the board itself embeds (footprints aside)."""
    ef = root.get("embedded_files")
    if ef is None:
        return 0
    return sum(1 for f in ef.nodes("file") if f.value("type") == "font")


def font_warnings(faces: Iterable[str], substitutions, other_lines, embedded_fonts: int
                  ) -> tuple[list[str], list[str]]:
    """(warnings, notes) about the outline fonts of the copper text drawn.
    A font KiCad substitutes here is a warning: the board's designer sees
    other copper; so is any other line kicad-cli wrote that names one of
    these fonts. Outline fonts the board does not embed are a note: the result
    holds where DRC draws them as here."""
    faces = sorted(set(faces))
    out, notes = [], []
    for missing, used in sorted(set(substitutions)):
        if missing in faces:
            out.append(f"font {missing!r} is not on this computer: KiCad draws its copper text in "
                       f"{used!r}, and the router checked the text as drawn here. On a computer that "
                       f"has {missing!r}, DRC draws that text differently: embed the font in the "
                       "board or route where DRC will run")
    for line in sorted(set(other_lines)):
        named = [f for f in faces if f in line]
        if named:
            out.append(f"kicad-cli wrote, while drawing copper text in {', '.join(map(repr, named))}: "
                       f"{line!r}; the router checked the text as KiCad drew it here")
    if faces and not embedded_fonts:
        notes.append("copper text uses outline fonts the board does not embed (" + ", ".join(faces)
                     + "): DRC draws it with the fonts of the computer it runs on; the router "
                       "checked it as KiCad draws it on this computer")
    return out, notes

