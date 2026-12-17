""".kicad_pcb reader and splice writer for KiCad 10 files (format >= 20260206).

Coordinates in the file:
- footprint ``(at x y a)``: absolute position and rotation.
- pad ``(at x y a)``: x, y relative to the footprint in its *unrotated* frame;
  ``a`` is the pad's absolute orientation (it already includes the footprint's).
- fp_* graphics: relative and unrotated, like pad positions.
- B.Cu footprints are stored already flipped, so no extra mirroring is needed.

The writer never reprints the file: it removes top-level nodes by their source
span and inserts new text before the closing parenthesis, so everything it does
not touch stays byte-identical.
"""

from __future__ import annotations

import hashlib
import math
import os
import re
import uuid as uuidlib
from typing import Iterable, Optional

from ..geometry import (Capsule, Pt, RPoly, arc_points_ex, circle_points_ex,
                        dist_point_poly_boundary, dist_seg_seg, mm, place, point_in_poly,
                        rotate, signed_dist_point_shape)
from ..model import (Board, CopperGraphic, CopperLayer, Drill, EdgeShape, Footprint,
                     KeepoutFlags, Pad, Track, Via, Zone)
from .sexpr import Node, Sym, fmt_mm, parse, quote
from .text_bounds import _VAR, expand_vars, literal, pen_width, text_box, unbounded_reason

MIN_VERSION = 20260206


class BoardFormatError(ValueError):
    def __init__(self, msg: str, version: Optional[int] = None):
        super().__init__(msg)
        self.version = version


_HEADER = re.compile(r"\(\s*kicad_pcb\s+\(\s*version\s+(\d+)\s*\)")


def board_version(path: str) -> Optional[int]:
    """The format version in a board file's header, or None if there is none."""
    with open(path, encoding="utf-8", errors="replace") as f:
        m = _HEADER.search(f.read(4096))
    return int(m.group(1)) if m else None


# ----------------------------------------------------------------- helpers

def _xy(n: Optional[Node]) -> tuple[float, float]:
    a = n.atoms()
    return float(a[0]), float(a[1])


def _xy_nm(n: Optional[Node]) -> Pt:
    a = n.atoms()
    return mm(a[0]), mm(a[1])


def _net(n: Node) -> Optional[str]:
    """The item's net: ``(net "NAME")`` as KiCad 10 writes it, or the older
    ``(net 3 "NAME")`` and ``(net 3) (net_name "NAME")`` that it still reads
    (its name, as KiCad shows it). A bare code stays as written."""
    c = n.get("net")
    if c is None:
        return None
    a = c.atoms()
    if len(a) >= 2:
        name = a[1]
    elif n.get("net_name") is not None:
        name = n.value("net_name")
    else:
        name = a[0] if a else ""
    return str(name) or None


def _width(n: Node) -> int:
    s = n.get("stroke")
    if s is not None and s.value("width") is not None:
        return mm(s.value("width"))
    w = n.value("width")
    return mm(w) if w is not None else 0


def _filled(n: Node) -> bool:
    """Filled for copper purposes: anything but an explicit no/none fill.

    A missing fill node, solid fill and hatched fills (KiCad 10) all count as
    filled, which can only over-state the copper.
    """
    f = n.get("fill")
    if f is None:
        return True
    a = f.atoms()
    return not (a and a[0] in ("no", "none", "false"))


def _pts(n: Node, max_error: int, conv) -> list:
    """Points of a (pts ...) node; ``conv`` maps a file (x, y) to output coords."""
    return _pts_ex(n, max_error, conv)[0]


def _pts_ex(n: Node, max_error: int, conv) -> tuple[list, int]:
    """Points of a (pts ...) node, plus the largest sag of its arc pieces."""
    out, sag = [], 0
    pts = n.get("pts")
    if pts is None:
        return out, sag
    for c in pts.nodes():
        if c.head == "xy":
            out.append(conv(_xy(c)))
        elif c.head == "arc":
            s, m, e = (conv(_xy(c.get(k))) for k in ("start", "mid", "end"))
            seg, sg = arc_points_ex(_ip(s), _ip(m), _ip(e), max_error)
            sag = max(sag, sg)
            if out and out[-1] == seg[0]:
                seg = seg[1:]
            out.extend(seg)
    return out, sag


def _ip(p) -> Pt:
    return (int(round(p[0])), int(round(p[1])))


def _bezier(p0, p1, p2, p3, n=16):
    pts = []
    for i in range(n + 1):
        t = i / n
        u = 1 - t
        pts.append((u ** 3 * p0[0] + 3 * u * u * t * p1[0] + 3 * u * t * t * p2[0] + t ** 3 * p3[0],
                    u ** 3 * p0[1] + 3 * u * u * t * p1[1] + 3 * u * t * t * p2[1] + t ** 3 * p3[1]))
    return pts


def _bezier_sag(p0, p1, p2, p3, n=16) -> int:
    """Bound on the distance between a cubic Bezier and its n-chord polyline:
    max|B''| / 8 / n^2, with |B''| <= 6 max(|P0-2P1+P2|, |P1-2P2+P3|)."""
    d1 = math.hypot(p0[0] - 2 * p1[0] + p2[0], p0[1] - 2 * p1[1] + p2[1])
    d2 = math.hypot(p1[0] - 2 * p2[0] + p3[0], p1[1] - 2 * p2[1] + p3[1])
    return int(math.ceil(6 * max(d1, d2) / 8 / (n * n))) + 1


class _Layers:
    def __init__(self, copper: list[CopperLayer]):
        self.copper = copper
        self.names = [c.name for c in copper]
        self.inner = [c.name for c in copper if c.name not in ("F.Cu", "B.Cu")]
        self.labels = {c.name: c.label or c.name for c in copper}

    def expand(self, names: Iterable[str]) -> list[str]:
        return self.expand_names(self.names, names)

    @staticmethod
    def expand_names(board: list[str], names: Iterable[str]) -> list[str]:
        """The copper layers of ``board`` that ``names`` (a ``(layers ...)``
        list: ``*.Cu``, ``F&B.Cu``, single names) cover, in board order."""
        out = set()
        for n in map(str, names):
            if n == "*.Cu":
                out.update(board)
            elif n == "F&B.Cu":
                out.update(("F.Cu", "B.Cu"))
            else:
                out.add(n)
        return [x for x in board if x in out]


# ----------------------------------------------------------------- pad shapes

def _rect_pts(w, h):
    return [(-w / 2, -h / 2), (w / 2, -h / 2), (w / 2, h / 2), (-w / 2, h / 2)]


def _chamfer_prims(w, h, c, r, corners) -> Optional[list]:
    """A chamfered (and possibly rounded) rectangle, as KiCad builds it.

    KiCad cuts each chamfered corner ``c`` along both edges and rounds only the
    other corners with radius ``r``; the chamfer vertices stay sharp. Here that
    is a sharp polygon with the rounded corners cut at their tangent points,
    plus one disk per rounded corner. None if the cuts overlap on an edge.
    """
    tl, tr, br, bl = ("top_left" in corners, "top_right" in corners,
                      "bottom_right" in corners, "bottom_left" in corners)
    cut = {True: c, False: r}
    if (cut[tl] + cut[tr] > w or cut[bl] + cut[br] > w
            or cut[tl] + cut[bl] > h or cut[tr] + cut[br] > h):
        return None
    x0, y0, x1, y1 = -w / 2, -h / 2, w / 2, h / 2
    pts, disks = [], []
    for ch, (cx, cy), (sx, sy), first_vertical in (
            (tl, (x0, y0), (1, 1), True), (tr, (x1, y0), (-1, 1), False),
            (br, (x1, y1), (-1, -1), True), (bl, (x0, y1), (1, -1), False)):
        d = c if ch else r
        a = (cx, cy + sy * d)          # on the vertical edge
        b = (cx + sx * d, cy)          # on the horizontal edge
        pts += [a, b] if first_vertical else [b, a]
        if not ch and r > 0:
            disks.append((cx + sx * r, cy + sy * r))
    clean = []
    for q in pts:
        if not clean or q != clean[-1]:
            clean.append(q)
    if len(clean) > 1 and clean[0] == clean[-1]:
        clean.pop()
    return [("poly", clean, 0)] + [("cap", q, q, r) for q in disks]


def _local_prims(spec: Node, shape: str, max_error: int, warn, excess: Optional[list] = None) -> list:
    """Pad-local primitives as ('cap', a, b, r) / ('poly', pts, r), floats in
    nm. They hold the pad's copper; how far they may reach beyond it is
    appended to ``excess`` (None: not known) where it is not 0."""
    excess = [] if excess is None else excess
    w, h = (mm(v) for v in spec.get("size").atoms()[:2])
    if shape == "circle":
        return [("cap", (0, 0), (0, 0), w / 2)]
    if shape == "oval":
        if w == h:
            return [("cap", (0, 0), (0, 0), w / 2)]
        if w > h:
            d = (w - h) / 2
            return [("cap", (-d, 0), (d, 0), h / 2)]
        d = (h - w) / 2
        return [("cap", (0, -d), (0, d), w / 2)]
    if shape == "rect":
        return [("poly", _rect_pts(w, h), 0)]
    if shape == "trapezoid":
        dx, dy = 0.0, 0.0
        rd = spec.get("rect_delta")
        if rd is not None:
            dx, dy = (mm(v) / 2 for v in rd.atoms()[:2])
        hx, hy = w / 2, h / 2
        return [("poly", [(-hx - dy, hy + dx), (hx + dy, hy - dx),
                          (hx - dy, -hy + dx), (-hx + dy, -hy - dx)], 0)]
    if shape in ("roundrect", "chamfered_rect"):
        rr = float(spec.value("roundrect_rratio", 0) or 0)
        cr = float(spec.value("chamfer_ratio", 0) or 0)
        corners = spec.get("chamfer").atoms() if spec.get("chamfer") is not None else []
        r = rr * min(w, h)
        if cr > 0 and corners:
            c = float(round(cr * min(w, h)))          # KiCad rounds the chamfer to 1 nm
            prims = _chamfer_prims(w, h, c, r, corners)
            if prims is None:
                warn(f"chamfer {cr} with corner ratio {rr} overlaps on an edge; "
                     "using the sharp chamfered outline (a little larger)")
                prims = _chamfer_prims(w, h, c, 0, corners)
                excess.append(int(math.ceil(r * (math.sqrt(2) - 1))) + 1 if prims else None)
                prims = prims or [("poly", _rect_pts(w, h), 0)]
            return prims
        iw, ih = w - 2 * r, h - 2 * r
        if iw <= 0 and ih <= 0:
            return [("cap", (0, 0), (0, 0), min(w, h) / 2)]
        if iw <= 0:
            return [("cap", (0, -ih / 2), (0, ih / 2), w / 2)]
        if ih <= 0:
            return [("cap", (-iw / 2, 0), (iw / 2, 0), h / 2)]
        return [("poly", _rect_pts(iw, ih), r)]
    if shape == "custom":
        opts = spec.get("options")
        anchor = opts.value("anchor", "rect") if opts is not None else "rect"
        prims = ([("cap", (0, 0), (0, 0), w / 2)] if anchor == "circle"
                 else [("poly", _rect_pts(w, h), 0)])
        pr = spec.get("primitives")
        if pr is not None:
            for g in pr.nodes():
                prims.extend(_graphic_prims(g, max_error, warn, excess))
        return prims
    warn(f"unsupported pad shape {shape!r}; treated as its bounding rectangle")
    excess.append(None)
    return [("poly", _rect_pts(w, h), 0)]


def _graphic_prims(g: Node, max_error: int, warn, excess: list) -> list:
    """Primitives of a gr_* item inside a custom pad (pad-local coords);
    twice the sag of curved pieces goes to ``excess``."""
    wd = _width(g)
    hw = wd / 2
    conv = lambda p: (mm(p[0]), mm(p[1]))
    filled = _filled(g)
    out = []

    def outline(pts, closed=True, sag=0):
        n = len(pts)
        for i in range(n if closed else n - 1):
            out.append(("cap", pts[i], pts[(i + 1) % n], hw + sag))
        if sag:
            excess.append(2 * sag)

    k = g.head
    if k == "gr_line":
        out.append(("cap", conv(_xy(g.get("start"))), conv(_xy(g.get("end"))), hw))
    elif k == "gr_poly":
        pts, sag = _pts_ex(g, max_error, conv)
        if filled:
            out.append(("poly", pts, hw + sag))
            if sag:
                excess.append(2 * sag)
        else:
            outline(pts, sag=sag)
    elif k == "gr_rect":
        (x0, y0), (x1, y1) = conv(_xy(g.get("start"))), conv(_xy(g.get("end")))
        pts = [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]
        if filled:
            out.append(("poly", pts, hw))
        else:
            outline(pts)
    elif k == "gr_circle":
        c, e = conv(_xy(g.get("center"))), conv(_xy(g.get("end")))
        r = math.hypot(e[0] - c[0], e[1] - c[1])
        if filled:
            out.append(("cap", c, c, r + hw))
        else:
            pts, sag = circle_points_ex(c, r, 0, 2 * math.pi, max_error)
            outline(pts[:-1], sag=sag)
    elif k == "gr_arc":
        s, m, e = (_ip(conv(_xy(g.get(n)))) for n in ("start", "mid", "end"))
        pts, sag = arc_points_ex(s, m, e, max_error)
        outline(pts, closed=False, sag=sag)
    elif k == "gr_curve":
        pts = _pts(g, max_error, conv)
        if len(pts) == 4:
            outline(_bezier(*pts), closed=False, sag=_bezier_sag(*pts))
    elif k in ("gr_bbox", "gr_vector"):
        pass
    else:
        warn(f"unsupported custom-pad primitive {k!r} ignored")
    return out


def _place_prims(prims, origin: Pt, angle: float, offset=(0, 0)):
    out = []
    for p in prims:
        if p[0] == "cap":
            a = place((p[1][0] + offset[0], p[1][1] + offset[1]), origin, angle)
            b = place((p[2][0] + offset[0], p[2][1] + offset[1]), origin, angle)
            out.append(Capsule(a, b, int(round(p[3]))))
        else:
            pts = tuple(place((q[0] + offset[0], q[1] + offset[1]), origin, angle) for q in p[1])
            if len(pts) >= 3:
                out.append(RPoly(pts, int(round(p[2]))))
            elif len(pts) == 2:
                out.append(Capsule(pts[0], pts[1], int(round(p[2]))))
    return tuple(out)


# ----------------------------------------------------------------- reader

def load_board(path: str, max_error: Optional[int] = None) -> Board:
    """Read a board: the raw reader. ``max_error`` (arc approximation, nm)
    defaults to the project's board setting, as KiCad uses it, else 5 um.

    The obstacle for copper text KiCad draws from fonts on this computer, or
    whose string the reader cannot work out, is an estimate here;
    ``autorouter.load.load_checked`` checks it against KiCad's drawing. Code
    that routes takes boards from there."""
    return read_board_file(path, max_error)[0]


def read_board_file(path: str, max_error: Optional[int] = None,
                    shown_path: Optional[str] = None) -> tuple[Board, Node, str]:
    """load_board, also returning the file's parse and text. ``shown_path``:
    see read_board. The project file beside the board gives the arc error
    (unless ``max_error``) and the text variables."""
    from .kicad_pro import load_project
    with open(path, encoding="utf-8") as f:
        text = f.read()
    project = load_project(path)
    if max_error is None:
        max_error = project.rules.max_error
    board, root = read_board(text, path, max_error, shown_path, project.text_variables)
    return board, root, text


def read_board(text: str, path: str = "<string>", max_error: int = 5000,
               shown_path: Optional[str] = None,
               project_vars: Optional[dict[str, str]] = None) -> tuple[Board, Node]:
    """Read board text. ``shown_path``: where the board is (or will be) for
    KiCad, if not ``path`` (a temporary copy of it): text showing the file's
    name or path (${FILENAME}, ${FILEPATH}, ${PROJECTNAME}) is read for it.
    ``project_vars``: the project's text variables ({} for a board without a
    project); None if not read, and then text using a name the board itself
    does not give (project variables, the board's own properties, which a
    project variable would override) is drawn by KiCad (text_check)."""
    root = parse(text)
    if root.head != "kicad_pcb":
        raise BoardFormatError("not a kicad_pcb file")
    version = int(root.value("version", 0))
    warnings: list[str] = []
    if version < MIN_VERSION:
        raise BoardFormatError(
            f"board format {version} is older than {MIN_VERSION}; run `kicad-cli pcb upgrade` on a copy first",
            version)
    if version > MIN_VERSION:
        warnings.append(f"board format {version} is newer than {MIN_VERSION}; parsing anyway")

    copper = []
    for ln in root.get("layers").nodes():
        a = ln.atoms() if ln.atoms() else []
        idx, name, kind = int(ln.head), ln[1], ln[2]
        if name.endswith(".Cu"):
            copper.append(CopperLayer(idx, name, str(kind), label=str(a[2]) if len(a) > 2 else ""))

    copper.sort(key=lambda c: copper_order_key(c.name))
    for i, c in enumerate(copper):
        c.order = i
    L = _Layers(copper)

    gen = root.get("general")
    thickness = mm(gen.value("thickness", 1.6)) if gen is not None else 1_600_000
    board = Board(path=path, version=version, copper=copper, max_error=max_error,
                  thickness=thickness, warnings=warnings,
                  source_sha1=hashlib.sha1(text.encode("utf-8")).hexdigest(),
                  shown_path=shown_path or path)

    def warn(msg):
        if msg not in warnings:
            warnings.append(msg)

    variables = _board_variables(root, shown_path or path, project_vars)
    for fp in root.nodes("footprint"):
        _read_footprint(fp, board, L, max_error, warn, variables)

    for n in root.nodes():
        h = n.head
        if h == "segment" or h == "arc":
            t = Track(
                start=_xy_nm(n.get("start")), end=_xy_nm(n.get("end")),
                width=mm(n.value("width")), layer=n.value("layer"), net=_net(n),
                locked=n.flag("locked"), uuid=n.value("uuid", ""),
                mid=_xy_nm(n.get("mid")) if h == "arc" else None,
                extra=_extra(n, text, _TRACK_MODELED))
            t.read_as = t.modeled()
            board.tracks.append(t)
        elif h == "via":
            board.vias.append(_read_via(n, L, text))
        elif h == "zone":
            board.zones.append(_read_zone(n, L, max_error, None))
        elif h.startswith("gr_") and n.value("layer") == "Edge.Cuts":
            e = _read_edge(n, lambda p: (mm(p[0]), mm(p[1])), max_error, None)
            if e:
                board.edges.append(e)
        elif h.startswith("gr_") and _copper_layer(n, L):
            _add_graphic(board, _read_copper_graphic(
                n, lambda p: (mm(p[0]), mm(p[1])), max_error, warn, None,
                dict(variables, LAYER=L.labels[_copper_layer(n, L)]), frozenset(MOVING)))
        elif h not in _BOARD_KNOWN and _copper_layer(n, L):
            warn(f"({h} ...) on copper layer {_copper_layer(n, L)} is not read; "
                 f"its copper is not an obstacle")

    nets = set()
    for p in board.pads:
        if p.net:
            nets.add(p.net)
    for t in board.tracks:
        if t.net:
            nets.add(t.net)
    for v in board.vias:
        if v.net:
            nets.add(v.net)
    for z in board.zones:
        if z.net:
            nets.add(z.net)
    for g in board.graphics:
        if g.net:
            nets.add(g.net)
    board.nets = sorted(nets)
    _resolve_flashing(board)
    mv = [v for v in board.vias if v.machined]
    mp = [p for p in board.pads if p.machined]
    if mv or mp:
        board.warnings.append(
            f"{len(mv)} vias and {len(mp)} pads are backdrilled or post-machined (KiCad 10: "
            + ", ".join(sorted({k for it in mv + mp for k in it.machined}))
            + "); KiCad changes their copper and holes on the machined layers, which the "
              "router does not model yet")
    return board, root


def _read_footprint(fp: Node, board: Board, L: _Layers, max_error: int, warn,
                    board_vars: Optional[dict] = None):
    at = fp.get("at").atoms()
    pos = (mm(at[0]), mm(at[1]))
    angle = float(at[2]) if len(at) > 2 else 0.0
    ref = ""
    for p in fp.nodes("property"):
        a = p.atoms()
        if a and a[0] == "Reference":
            ref = a[1]
    fp_clear = fp.value("clearance")
    f = Footprint(ref=ref, lib_id=fp.atoms()[0] if fp.atoms() else "", layer=fp.value("layer"),
                  pos=pos, angle=angle, locked=fp.flag("locked"),
                  local_clearance=mm(fp_clear) if fp_clear is not None else None,
                  uuid=fp.value("uuid", ""))
    board.footprints.append(f)
    fp_zone_connect = fp.value("zone_connect")

    def to_abs(p):
        return place((mm(p[0]), mm(p[1])), pos, angle)

    # text variables, in KiCad's order (see "text variables" below): the
    # footprint's own names, then its fields, then the board's
    fields: dict[str, Optional[str]] = {}
    value = ""
    for p in fp.nodes("property"):
        a = p.atoms()
        if len(a) >= 2:
            fields[str(a[0])] = literal(str(a[1]))
            if a[0] == "Value":
                value = str(a[1])
    lib = f.lib_id.split(":", 1)
    own = dict(MARKERS, REFERENCE=literal(ref), VALUE=literal(value),
               FOOTPRINT_LIBRARY=lib[0] if len(lib) > 1 else "", FOOTPRINT_NAME=lib[-1])
    variables = {**(board_vars or {}), **fields, **own}
    moving = frozenset(MOVING) - fields.keys()

    seen: dict[str, int] = {}
    pad_data: dict[str, tuple[str, str]] = {}       # ${NET_NAME(n)} ...: the first pad KiCad numbers n
    for p in fp.nodes("pad"):
        pad = _read_pad(p, f, L, max_error, warn, fp_zone_connect)
        pad.fp_index = len(board.footprints) - 1
        pad.occurrence = seen.get(pad.number, 0)
        seen[pad.number] = pad.occurrence + 1
        board.pads.append(pad)
        pad_data.setdefault(pad.number, (pad.net or "", str(p.value("pinfunction") or "")))
    for g in fp.nodes():
        if g.head.startswith("fp_") and g.value("layer") == "Edge.Cuts":
            e = _read_edge(g, to_abs, max_error, ref)
            if e:
                board.edges.append(e)
        elif g.head == "zone":
            board.zones.append(_read_zone(g, L, max_error, ref))
        elif g.head in _FP_COPPER_HEADS and _copper_layer(g, L):
            _add_graphic(board, _read_copper_graphic(
                g, to_abs, max_error, warn, ref, dict(variables, LAYER=L.labels[_copper_layer(g, L)]),
                moving, pad_data))
        elif g.head not in _FP_KNOWN and _copper_layer(g, L):
            warn(f"({g.head} ...) in footprint {ref} on copper layer {_copper_layer(g, L)} "
                 f"is not read; its copper is not an obstacle")


def written_without_copper(p: Node) -> bool:
    """The pad's ``(layers ...)`` names no copper layer (a pad with none
    written gets KiCad's default set, which has copper)."""
    layers = p.get("layers")
    return layers is not None and not any(str(x).endswith(".Cu") for x in layers.atoms())


def pad_number(p: Node) -> str:
    """The pad's number as KiCad 10.0.8 loads it (measured with pcbnew):
    as written, except that it clears the number of an NPTH pad and of a pad
    whose ``(layers ...)`` names no copper layer (a paste-only segment
    numbered like the exposed pad it belongs to, a mask opening). Any copper
    name counts, even one the board lacks (``In7.Cu`` on a 4-layer board).
    A pad with no ``(layers ...)`` at all keeps its number. The number goes
    by the written layers only: where the pad's copper is can differ
    (``pad_copper``; a thru-hole pad written on ``F.Mask`` alone has no
    number and copper on every layer). A pad's data in text
    (``${NET_NAME(n)}``) comes from the first pad with that number, so
    ``${NET_NAME()}`` shows a cleared pad's net, as it does a pad written
    with an empty number."""
    a = p.atoms()
    if (len(a) > 1 and str(a[1]) == "np_thru_hole") or written_without_copper(p):
        return ""
    return str(a[0])


def pad_copper(kind: str, written: Optional[Iterable[str]], names: list[str],
               bare: Iterable[str] = ()) -> list[str]:
    """The copper layers KiCad 10.0.8 gives a pad, in board order (measured
    with pcbnew's ``IsOnLayer and FlashLayer`` on every kind against 17
    ``(layers ...)`` specs on both footprint sides, and on 4,096 NPTH pads
    of every shape, drill, offset and padstack; confirmed with kicad-cli's
    Gerbers). ``written`` is the pad's ``(layers ...)``, None when it has
    none; ``names`` the board's copper layers; ``bare`` the layers where an
    NPTH pad is a bare hole (``npth_bare``).

    - thru_hole: every copper layer, whatever is written (``F.Cu`` alone,
      ``In7.Cu`` on a 4-layer board, ``F.Mask``, an empty list, nothing).
    - np_thru_hole: every copper layer with nothing written, else the
      written ones the board has; less the layers where it is a bare hole.
    - smd, connect: ``B.Cu`` with nothing written (KiCad's default set is
      F.Mask, B.Cu, B.Mask, on a footprint on either side), else the
      written copper layers the board has (``In7.Cu`` alone gives none).

    ``remove_unused_layers`` is applied later (``_resolve_flashing``)."""
    if kind == "thru_hole":
        return list(names)
    if written is None:
        on = list(names) if kind == "np_thru_hole" else [n for n in names if n == "B.Cu"]
    else:
        on = _Layers.expand_names(names, written)
    if kind == "np_thru_hole":
        bare = set(bare)
        on = [n for n in on if n not in bare]
    return on


def npth_bare(shape: str, size: tuple[int, int], offset: tuple[int, int], drill: Drill) -> bool:
    """An NPTH pad is a bare hole on a layer, with no copper there, exactly
    when (KiCad 10.0.8's ``PAD::FlashLayer``, measured on 4,096 NPTH pads:
    8 shapes, round and oblong drills, sizes below, at and above the drill
    in each direction, offsets, rotations, padstacks) its shape there has no
    offset from the hole and is

    - a circle over a round drill at most as wide as the drill (KiCad
      compares the first size number with the drill's first), or
    - an oval over an oblong drill (``(drill oval ...)``), at most the
      drill's size in each direction.

    Every other shape flashes, even one inside the hole: a square or a
    rounded rectangle the size of a round hole has copper corners, and so
    does a circle over a slot or an oval over a round hole."""
    if offset != (0, 0):
        return False
    if shape == "circle" and not drill.oblong:
        return size[0] <= drill.w
    if shape == "oval" and drill.oblong:
        return size[0] <= drill.w and size[1] <= drill.h
    return False


def npth_copper_item(entries: Iterable[tuple[str, tuple[int, int], tuple[int, int]]], drill: Drill) -> bool:
    """KiCad 10.0.8's ``PAD::IsOnCopperLayer`` for an NPTH pad whose
    ``(layers ...)`` names copper (measured with pcbnew on the same pads):
    False when any of its padstack's own entries (the pad's shape, and each
    padstack layer it writes) has no ring: a circle with no offset at most
    as wide as the drill, or an oval with no offset at most the drill's size
    in each direction, whatever the drill's shape. Unlike ``npth_bare`` it
    does not look at the drill's shape, and one ringless entry makes the
    whole pad no copper item, even where it has copper: a circle over a
    slot, an oval over a round hole, a padstack bare on one layer only.
    Rules.clearance shows what that changes."""
    for shape, size, offset in entries:
        if offset != (0, 0):
            continue
        if shape == "circle" and size[0] <= drill.w:
            return False
        if shape == "oval" and size[0] <= drill.w and size[1] <= drill.h:
            return False
    return True


def npth_hole_is_edge(kind: str, hole: Drill) -> bool:
    """KiCad 10.0.8's DRC takes an NPTH pad's hole as a board edge, kept the
    edge clearance from copper (copper_edge_clearance; an edge_clearance
    rule applies), when the drill KiCad stores (``hole``) is not as wide as
    high: a slot, and a round hole written (drill 1 1.5), whose edge is the
    round hole. Not a thru-hole pad's slot, nor (drill oval 1 1) (measured
    with kicad-cli: tests/drc_probe.py's npth suite)."""
    return kind == "np_thru_hole" and hole.w > 0 and hole.w != hole.h


def _read_pad(p: Node, f: Footprint, L: _Layers, max_error: int, warn, fp_zone_connect) -> Pad:
    a = p.atoms()
    number, kind, shape = pad_number(p), str(a[1]), str(a[2])
    at = p.get("at").atoms()
    rel = (mm(at[0]), mm(at[1]))
    pad_angle = float(at[2]) if len(at) > 2 else 0.0
    pos = place(rel, f.pos, f.angle)

    drill = None
    offset = (0, 0)
    hole = Drill(0, 0, plated=(kind != "np_thru_hole"))    # as KiCad holds it, even when 0
    d = p.get("drill")
    if d is not None:
        da = [x for x in d.atoms()]
        if da and da[0] == "oval":
            dw = mm(da[1])
            dh = mm(da[2]) if len(da) > 2 else dw
        elif da:
            dw = dh = mm(da[0])     # the hole is round, as wide as the first number (measured) ...
        else:
            dw = dh = 0
        if d.get("offset") is not None:
            offset = _xy_nm(d.get("offset"))
        sizes = [mm(x) for x in da if x != "oval"]
        stored = sizes[1] if da and da[0] != "oval" and len(sizes) > 1 else dh
        # ... but KiCad keeps a second number, and npth_copper_item compares with it
        hole = Drill(dw, stored, plated=(kind != "np_thru_hole"), oblong=bool(da) and da[0] == "oval")
        if dw > 0:
            drill = Drill(dw, dh, plated=hole.plated, oblong=hole.oblong)

    # Each copper layer's (shape, node with its size, offset): the pad's own,
    # or what its padstack writes for that layer ("Inner": every inner layer).
    main = (shape, p, offset)
    entries, per = [main], {ln: main for ln in L.names}
    ps = p.get("padstack")
    if ps is not None:
        for spec in ps.nodes("layer"):
            if spec.get("size") is None:
                continue
            lname = spec.atoms()[0]
            off = _xy_nm(spec.get("offset")) if spec.get("offset") is not None else offset
            e = (str(spec.value("shape", shape)), spec, off)
            entries.append(e)
            for t in L.inner if lname == "Inner" else ([lname] if lname in L.names else []):
                per[t] = e

    def size_of(e):
        return tuple(mm(v) for v in e[1].get("size").atoms()[:2])

    written = p.get("layers")
    bare = ()
    copper_item = not written_without_copper(p)
    if kind == "np_thru_hole":
        bare = [ln for ln, e in per.items() if npth_bare(e[0], size_of(e), e[2], hole)]
        copper_item = copper_item and npth_copper_item(((e[0], size_of(e), e[2]) for e in entries), hole)
    elif kind == "thru_hole":
        copper_item = True
    cu = pad_copper(kind, [str(x) for x in written.atoms()] if written is not None else None,
                    L.names, bare)          # every copper layer the pad has copper on

    excess: list = []
    prims = {id(main): _place_prims(_local_prims(p, shape, max_error, warn, excess), pos, pad_angle, offset)}
    if cu:
        for e in entries[1:]:
            prims[id(e)] = _place_prims(_local_prims(e[1], e[0], max_error, warn, excess), pos, pad_angle, e[2])
    shapes = {ln: prims[id(per[ln])] for ln in cu}

    clear = p.value("clearance")
    zc = p.value("zone_connect", fp_zone_connect)
    zl = p.get("zone_layer_connections")
    return Pad(footprint=f.ref, number=number, kind=kind, net=_net(p),
               pos=pos, angle=pad_angle, layers=list(cu), shapes=shapes, drill=drill,
               local_clearance=mm(clear) if clear is not None else f.local_clearance,
               pad_clearance=mm(clear) if clear is not None else None,
               die_length=mm(p.value("die_length")) if p.value("die_length") is not None else 0,
               zone_connect=int(zc) if zc is not None else None,
               uuid=p.value("uuid", ""), shape_name=shape, span_layers=list(cu),
               remove_unused_layers=p.flag("remove_unused_layers"),
               keep_end_layers=p.flag("keep_end_layers"),
               zone_layers=tuple(str(a) for a in zl.atoms()) if zl is not None else (),
               heatsink=p.value("property") == "pad_prop_heatsink",
               start_end_only=p.flag("start_end_only"),
               machined=_machining(p),
               excess=None if None in excess else max(excess, default=0),
               copper_item=copper_item, hole_is_edge=npth_hole_is_edge(kind, hole))


def _read_edge(g: Node, conv, max_error: int, fp_ref) -> Optional[EdgeShape]:
    k = g.head[3:]
    w = _width(g)
    if k == "line":
        return EdgeShape("line", [conv(_xy(g.get("start"))), conv(_xy(g.get("end")))], w, False, fp_ref)
    if k == "arc":
        s, m, e = (_ip(conv(_xy(g.get(n)))) for n in ("start", "mid", "end"))
        pts, sag = arc_points_ex(s, m, e, max_error)
        return EdgeShape("arc", pts, w, False, fp_ref, sag)
    if k == "circle":
        c, e = conv(_xy(g.get("center"))), conv(_xy(g.get("end")))
        r = math.hypot(e[0] - c[0], e[1] - c[1])
        pts, sag = circle_points_ex(c, r, 0, 2 * math.pi, max_error)
        return EdgeShape("circle", pts[:-1], w, True, fp_ref, sag)
    if k == "rect":
        s, e = _xy(g.get("start")), _xy(g.get("end"))
        corners = [(s[0], s[1]), (e[0], s[1]), (e[0], e[1]), (s[0], e[1])]
        return EdgeShape("rect", [conv(c) for c in corners], w, True, fp_ref)
    if k == "poly":
        pts, sag = _pts_ex(g, max_error, conv)
        return EdgeShape("poly", pts, w, True, fp_ref, sag)
    if k == "curve":
        raw = [conv(_xy(c)) for c in g.get("pts").nodes("xy")]
        if len(raw) == 4:
            return EdgeShape("curve", _bezier(*raw), w, False, fp_ref, _bezier_sag(*raw))
        return EdgeShape("curve", raw, w, False, fp_ref)
    return None


def _read_zone(z: Node, L: _Layers, max_error: int, fp_ref) -> Zone:
    if z.get("layers") is not None:
        layers = L.expand(z.get("layers").atoms())
    else:
        layers = L.expand([z.value("layer")])
    conv = lambda p: (mm(p[0]), mm(p[1]))
    outlines, outline_sag = [], 0
    for poly in z.nodes("polygon"):
        pts, sag = _pts_ex(poly, max_error, conv)
        outlines.append(pts)
        outline_sag = max(outline_sag, sag)
    filled: dict[str, list] = {}
    for fpoly in z.nodes("filled_polygon"):
        ln = fpoly.value("layer")
        filled.setdefault(ln, []).append(_pts(fpoly, max_error, conv))
    keep = None
    ko = z.get("keepout")
    if ko is not None:
        keep = KeepoutFlags(**{k: ko.value(k) == "not_allowed"
                               for k in ("tracks", "vias", "pads", "copperpour", "footprints")})
    cp = z.get("connect_pads")
    mode = "thermal"
    clearance = 0
    if cp is not None:
        if cp.atoms():
            mode = str(cp.atoms()[0])
        if cp.value("clearance") is not None:
            clearance = mm(cp.value("clearance"))
    attr = z.get("attr")
    td = attr.get("teardrop") if attr is not None else None
    teardrop = str(td.value("type") or "padvia") if td is not None else ""
    fill = z.get("fill")
    tg = mm(fill.value("thermal_gap")) if fill is not None and fill.value("thermal_gap") is not None else 0
    tb = (mm(fill.value("thermal_bridge_width"))
          if fill is not None and fill.value("thermal_bridge_width") is not None else 0)
    return Zone(net=_net(z), layers=layers, outlines=outlines, filled=filled,
                name=z.value("name", "") or "", priority=int(z.value("priority", 0)),
                keepout=keep, connect_pads=mode, clearance=clearance,
                min_thickness=mm(z.value("min_thickness", 0)), thermal_gap=tg,
                thermal_bridge_width=tb, footprint=fp_ref, uuid=z.value("uuid", ""),
                outline_sag=outline_sag, teardrop=teardrop)


# ----------------------------------------------------------------- vias

_MACHINING = ("secondary_drill", "tertiary_drill", "front_post_machining", "back_post_machining")


def _machining(n: Node) -> tuple[str, ...]:
    """KiCad 10 backdrill / post-machining nodes on a pad or via."""
    return tuple(h for h in _MACHINING if n.get(h) is not None)


# Children the writer writes from the model (track_text, via_text); every other
# child is kept as source text in .extra and copied back verbatim.
_VIA_MODELED = frozenset(("at", "size", "drill", "layers", "locked", "net", "uuid", "type",
                          "remove_unused_layers", "keep_end_layers", "start_end_only",
                          "zone_layer_connections"))
_TRACK_MODELED = frozenset(("start", "mid", "end", "width", "layer", "locked", "net", "uuid"))


def _extra(n: Node, text: str, modeled: frozenset) -> tuple[str, ...]:
    """Source text of n's children whose head is not in ``modeled``."""
    if not text:
        return ()
    return tuple(text[c.span[0]:c.span[1]] for c in n.nodes()
                 if c.head not in modeled and c.span is not None)


def _read_via(n: Node, L: _Layers, text: str = "") -> Via:
    lay = n.get("layers").atoms()
    vt = "through"
    for a in n.atoms():
        if a in ("blind", "micro", "buried", "through"):
            vt = str(a)
    if n.get("type") is not None:
        vt = str(n.value("type"))
    sizes: dict[str, int] = {}
    ps = n.get("padstack")
    if ps is not None:
        for spec in ps.nodes("layer"):
            if not spec.atoms() or spec.value("size") is None:
                continue
            lname = str(spec.atoms()[0])
            targets = L.inner if lname == "Inner" else ([lname] if lname in L.names else [])
            for t in targets:
                sizes[t] = mm(spec.value("size"))
    zl = n.get("zone_layer_connections")
    v = Via(pos=_xy_nm(n.get("at")), size=mm(n.value("size")), drill=mm(n.value("drill")),
               layers=(lay[0], lay[-1]), net=_net(n), locked=n.flag("locked"),
               via_type=vt, uuid=n.value("uuid", ""), sizes=sizes,
               remove_unused_layers=n.flag("remove_unused_layers"),
               keep_end_layers=n.flag("keep_end_layers"),
               zone_layers=tuple(str(a) for a in zl.atoms()) if zl is not None else (),
               start_end_only=n.flag("start_end_only"),
               machined=_machining(n),
               extra=_extra(n, text, _VIA_MODELED))
    v.read_as = v.modeled()
    return v


def _resolve_flashing(board: Board) -> None:
    """Which span layers a pad or via has copper on now (KiCad's FlashLayer).

    Measured with pcbnew on KiCad 10.0.8; tests/fixtures/make_synthetic.py
    builds a case for each rule and vme-wren checks them at scale.

    * Keep-all items flash everywhere; "start and end only" vias flash on their
      two end layers. With "remove unused layers" a plated hole keeps its end
      layers if "keep end layers" is set (F.Cu/B.Cu for pads). On any other span
      layer L it keeps copper only if L is in KiCad's zone-connection cache or a
      connected item of the same net counts on L.
    * Connected: the two items overlap strictly (touching is not enough) on a
      layer both are on. A pad or via there is its copper where it always
      flashes, and only its drilled hole where it may lose copper. So two
      "remove all" vias connect only through their holes, and a track reaches
      such a via on an inner layer only through the hole.
    * Counts on L: a track on L; a via spanning L; for a via, a pad flashed on
      L; for a pad, another pad on L only if that pad never removes layers.
    * The heatsink property changes nothing. Items without a net form one net
      of their own (KiCad's net 0): they connect to each other.
    """
    from ..geometry import arc_points
    from ..geometry_exact import shapes_overlap
    OUTER = ("F.Cu", "B.Cu")
    cell = 2_000_000
    span = {id(v): board.span(*v.layers) for v in board.vias}

    def via_cond(v, ln):
        sp = span[id(v)]
        if v.start_end_only:
            return ln not in (sp[0], sp[-1])
        return v.remove_unused_layers and not (v.keep_end_layers and ln in (sp[0], sp[-1]))

    def pad_cond(p, ln):
        return (p.kind == "thru_hole" and p.remove_unused_layers
                and not (p.keep_end_layers and ln in OUTER))

    # every shape at twice the scale, so half-widths are whole nanometres
    def x2(q):
        return (2 * q[0], 2 * q[1])

    def disk(c, d):
        return (Capsule(x2(c), x2(c), d),)

    def pad_hole(p):
        if p.drill is None:
            return ()
        w, h, c = p.drill.w, p.drill.h, x2(p.pos)
        if w == h:
            return (Capsule(c, c, w),)
        if w > h:
            return (Capsule(place((h - w, 0), c, p.angle), place((w - h, 0), c, p.angle), h),)
        return (Capsule(place((0, w - h), c, p.angle), place((0, h - w), c, p.angle), w),)

    cache: dict = {}

    def shape(it, ln):
        key = (id(it), ln)
        if key not in cache:
            if isinstance(it, Track):
                pts = [it.start, it.end] if it.mid is None else arc_points(it.start, it.mid, it.end, 500)
                sh = tuple(Capsule(x2(a), x2(b), it.width) for a, b in zip(pts, pts[1:]))
            elif isinstance(it, Via):
                sh = disk(it.pos, it.drill if via_cond(it, ln) else it.size_on(ln))
            else:
                sh = pad_hole(it) if pad_cond(it, ln) else tuple(
                    Capsule(x2(q.a), x2(q.b), 2 * q.r) if isinstance(q, Capsule)
                    else RPoly(tuple(x2(t) for t in q.pts), 2 * q.r) for q in it.shapes[ln])
            cache[key] = sh
        return cache[key]

    def layers_of(it):
        if isinstance(it, Track):
            return (it.layer,)
        if isinstance(it, Via):
            return span[id(it)]
        return it.span_layers

    def bbox(it):
        if isinstance(it, Track):
            pts = [it.start, it.end] + ([it.mid] if it.mid is not None else [])
            r = it.width // 2 + 1
            if it.mid is not None:          # an arc bulges past its three points
                r += math.dist(it.start, it.end)
            return (min(q[0] for q in pts) - r, min(q[1] for q in pts) - r,
                    max(q[0] for q in pts) + r, max(q[1] for q in pts) + r)
        if isinstance(it, Via):
            r = it.max_size // 2 + 1
            return (it.pos[0] - r, it.pos[1] - r, it.pos[0] + r, it.pos[1] + r)
        bbs = [q.bbox() for sh in it.shapes.values() for q in sh]
        if it.drill is not None:
            r = max(it.drill.w, it.drill.h) // 2 + 1
            bbs.append((it.pos[0] - r, it.pos[1] - r, it.pos[0] + r, it.pos[1] + r))
        return (min(b[0] for b in bbs), min(b[1] for b in bbs),
                max(b[2] for b in bbs), max(b[3] for b in bbs))

    items = list(board.tracks) + list(board.vias) + [p for p in board.pads if p.shapes]
    boxes = {id(it): bbox(it) for it in items}
    grid: dict[tuple, list] = {}
    for it in items:
        b = boxes[id(it)]
        for gx in range(int(b[0]) // cell, int(b[2]) // cell + 1):
            for gy in range(int(b[1]) // cell, int(b[3]) // cell + 1):
                grid.setdefault((it.net, gx, gy), []).append(it)

    def neighbours(x):
        b = boxes[id(x)]
        seen = {id(x)}
        for gx in range(int(b[0]) // cell, int(b[2]) // cell + 1):
            for gy in range(int(b[1]) // cell, int(b[3]) // cell + 1):
                for y in grid.get((x.net, gx, gy), ()):
                    if id(y) in seen:
                        continue
                    seen.add(id(y))
                    c = boxes[id(y)]
                    if c[0] <= b[2] and b[0] <= c[2] and c[1] <= b[3] and b[1] <= c[3]:
                        yield y

    def connected(x, y):
        common = [ln for ln in layers_of(x) if ln in layers_of(y)]
        return any(shapes_overlap(shape(x, ln), shape(y, ln)) for ln in common)

    def resolve(x, cond, zone_layers, counts_on):
        sp = layers_of(x)
        need = {ln for ln in sp if cond(x, ln) and ln not in zone_layers}
        if need and id(x) in boxes:
            for y in neighbours(x):
                on = need.intersection(counts_on(y))
                if on and connected(x, y):
                    need -= on
                    if not need:
                        break
        return [ln for ln in sp if ln not in need]

    def pad_counts(y):          # what a neighbour counts on, for a pad
        if isinstance(y, Pad):
            return () if y.remove_unused_layers else y.span_layers
        return layers_of(y)

    def via_counts(y):          # what a neighbour counts on, for a via
        return y.layers if isinstance(y, Pad) else layers_of(y)

    for p in board.pads:
        if p.start_end_only:
            board.warnings.append(f"{p.ident}: start_end_only on a pad (KiCad 10.0.8 refuses "
                                  "to load such a file); read as remove-unused")
        if p.kind == "thru_hole" and p.remove_unused_layers:
            p.layers = resolve(p, pad_cond, p.zone_layers, pad_counts)
    for v in board.vias:
        sp = span[id(v)]
        if v.start_end_only:
            v.flashed = [sp[0], sp[-1]] if len(sp) > 1 else list(sp)
        elif v.remove_unused_layers:
            v.flashed = resolve(v, via_cond, v.zone_layers, via_counts)


# ----------------------------------------------------------------- copper graphics

_BOARD_KNOWN = {"segment", "arc", "via", "zone", "footprint", "group", "generated",
                "gr_line", "gr_arc", "gr_circle", "gr_rect", "gr_poly", "gr_curve",
                "gr_text", "gr_text_box", "gr_bbox"}
_FP_COPPER_HEADS = {"fp_line", "fp_arc", "fp_circle", "fp_rect", "fp_poly", "fp_curve",
                    "fp_text", "fp_text_box", "property"}
_FP_KNOWN = _FP_COPPER_HEADS | {"pad", "zone", "group", "model", "attr"}


def _copper_layer(n: Node, L: _Layers) -> Optional[str]:
    """The copper layer an item is on, if any (first one for multi-layer items)."""
    ln = n.value("layer")
    if ln is not None and str(ln) in L.names:
        return str(ln)
    lays = n.get("layers")
    if lays is not None:
        cu = L.expand(lays.atoms())
        if cu:
            return cu[0]
    return None


# ----------------------------------------------------------------- text variables
#
# ${NAME} in text, as KiCad 10.0.8 resolves it (measured with pcbnew and
# kicad-cli; docs/design.md, "Text variables"). Names match exactly, case
# included, and the first source that has the name gives its value:
#   1. the text's own LAYER (its layer's user name);
#   2. in a footprint, the footprint's own: REFERENCE, VALUE, FOOTPRINT_LIBRARY,
#      FOOTPRINT_NAME, the DRC/ERC markers, a pad's data (${NET_NAME(1)}, ...);
#   3. in a footprint, its fields, by exact name;
#   4. the board's own: FILENAME, FILEPATH, PROJECTNAME, CURRENT_DATE,
#      CURRENT_TIME_*, VCSHASH, VCSSHORTHASH, VARIANT, VARIANT_DESC, the DRC/ERC
#      markers, and the title block's names (empty when it does not set them);
#   5. the project's text variables (kicad-cli's -D overrides them);
#   6. the board's own (property "NAME" "value") entries.
# A value that holds a variable is expanded again in its own context (a
# field's ${LAYER} is the field's layer), at most 6 levels deep.
# The reader takes all six but NET_CLASS(n) (KiCad's merged netclass name),
# VARIANT*, CURRENT_TIME_LOCALE, references to another footprint (${U1:VALUE})
# and any value that holds a variable; text using those, or a name no source
# gives, is left for KiCad to draw (autorouter.text_check). It takes 5 and 6
# only when it has read the project (read_board's project_vars). A pad's data
# is text_bounds.pad_value. Values that change while the board
# does not take a stand-in at least as wide in KiCad's stroke font as any
# value they take (STANDINS; the digits are its widest hex characters), and
# text_check gives the copy KiCad draws the same; the file's name and path are
# taken as they are now, with a warning (MOVING).

TITLE_BLOCK_VARS = ("TITLE", "ISSUE_DATE", "REVISION", "COMPANY") + tuple(f"COMMENT{i}" for i in range(1, 10))
MARKERS = {"DRC_ERROR": "", "DRC_WARNING": "", "ERC_ERROR": "", "ERC_WARNING": ""}
STANDINS = {"CURRENT_DATE": "0000-00-00", "CURRENT_TIME_HH_MM_SS": "00h00m00s",
            "VCSHASH": "0" * 40, "VCSSHORTHASH": "0" * 8}       # git: 40 and 8 hex digits, or "no hash"
MOVING = {"FILENAME": "the file's name, which changes when the board is saved under another name",
          "FILEPATH": "the file's path, which changes when the board is saved elsewhere (kicad-cli "
                      "shows the path it is given)",
          "PROJECTNAME": "the project's name, which changes when the board is saved under another name",
          "CURRENT_TIME_LOCALE": "the time as the computer's locale writes it, which changes on every run"}


def pinned_variables(path: str) -> dict[str, str]:
    """The board's own variables whose value KiCad takes from outside the
    file (its folder, git, the clock), as the reader takes them; text_check
    gives the copy KiCad draws the same values."""
    return dict(STANDINS, FILEPATH=os.path.abspath(path))


def copper_order_key(name: str):
    """Sort key putting copper layers top (F.Cu) to bottom (B.Cu)."""
    if name == "F.Cu":
        return -1
    if name == "B.Cu":
        return 10_000
    return int(name[2:-3]) if name.startswith("In") else 5_000


def _board_variables(root: Node, path: str,
                     project_vars: Optional[dict[str, str]] = None) -> dict[str, Optional[str]]:
    """The board's variables (sources 4 to 6), None where the value holds a
    variable. Without the project (None), its variables and the board's
    properties are left out: the project could give any name."""
    v: dict[str, Optional[str]] = {}
    if project_vars is not None:
        for p in root.nodes("property"):                   # 6: the board's properties
            a = p.atoms()
            if len(a) >= 2:
                v[str(a[0])] = literal(str(a[1]))
        v.update({k: literal(val) for k, val in project_vars.items()})        # 5
    v.update({name: "" for name in TITLE_BLOCK_VARS})
    tb = root.get("title_block")
    if tb is not None:
        for k, name in (("title", "TITLE"), ("date", "ISSUE_DATE"), ("rev", "REVISION"),
                        ("company", "COMPANY")):
            if tb.value(k) is not None:
                v[name] = literal(str(tb.value(k)))
        for c in tb.nodes("comment"):
            a = c.atoms()
            if len(a) >= 2 and f"COMMENT{a[0]}" in v:
                v[f"COMMENT{a[0]}"] = literal(str(a[1]))
    base = os.path.basename(path)
    v.update(MARKERS)
    v.update(pinned_variables(path))
    v.update(FILENAME=base, PROJECTNAME=os.path.splitext(base)[0])
    return v


BOARD_TEXT_HEADS = ("gr_text", "gr_text_box")
FP_TEXT_HEADS = ("fp_text", "fp_text_box", "property")


def text_hidden(g: Node) -> bool:
    """A text item KiCad does not draw: ``(hide yes)`` on the item (KiCad 10)
    or in its effects (older files)."""
    eff = g.get("effects")
    return g.flag("hide") or (eff is not None and eff.flag("hide"))


def text_nodes(root: Node, layers: Iterable[str]) -> list[Node]:
    """The text items on these layers, as the reader looks for them: board
    gr_text and gr_text_box, and footprint fp_text, fp_text_box and fields
    (a field with no layer is on F.Fab, measured with pcbnew 10.0.8)."""
    layers = set(layers)
    out = []
    for n in root.nodes():
        if n.head in BOARD_TEXT_HEADS and n.value("layer") in layers:
            out.append(n)
        elif n.head == "footprint":
            out.extend(c for c in n.nodes() if c.head in FP_TEXT_HEADS and c.value("layer") in layers)
    return out


def _add_graphic(board: Board, g: Optional[CopperGraphic]) -> None:
    """Text that draws nothing is recorded as read (Board.blank_texts), not
    as an obstacle."""
    if g is None:
        return
    if g.shape:
        board.graphics.append(g)
    else:
        board.blank_texts.append(g.src)


def _read_copper_graphic(g: Node, conv, max_error: int, warn, fp_ref: Optional[str],
                         variables: dict[str, Optional[str]],
                         moving: frozenset = frozenset(),
                         pads: Optional[dict[str, tuple[str, str]]] = None) -> Optional[CopperGraphic]:
    """The item's copper; for text that draws nothing, an item with no shape
    (``_add_graphic``); None for a hidden text or a shape with no copper."""
    layer = str(g.value("layer"))
    net = _net(g)
    uid = g.value("uuid", "") or ""
    k = g.head.split("_", 1)[1] if "_" in g.head else g.head
    if k in ("text", "text_box") or g.head == "property":
        if text_hidden(g):
            return None
        if g.head == "property":
            a = g.atoms()
            text = str(a[1]) if len(a) > 1 else ""
            if g.flag("show_name"):
                text = f"{a[0]}: {text}"
        else:
            a = [x for x in g.atoms() if not isinstance(x, Sym)]
            text = str(a[0]) if a else ""
        unchecked: list[str] = []
        shapes, text = (_textbox_shape if k == "text_box" else _text_shape)(
            g, text, conv, variables, warn, fp_ref, unchecked.append, moving, pads)
        if not shapes and k == "text_box":
            return None                 # a text box with no frame: not read (text_check draws it)
        for m in unchecked:
            warn(m)
        eff = g.get("effects")
        font = eff.get("font") if eff is not None else None
        face = str(font.value("face")) if font is not None and font.value("face") is not None else ""
        return CopperGraphic("textbox" if k == "text_box" else "text", layer, shapes, net,
                             fp_ref, False, uid, face, knockout=_knockout(g), text=text,
                             src=g.span[0] if g.span else -1, unchecked=tuple(unchecked))
    prims, excess = _shape_prims(g, conv, max_error)
    if not prims:
        return None
    return CopperGraphic(k, layer, prims, net, fp_ref, excess == 0, uid, excess=excess)


def _shape_prims(g: Node, conv, max_error: int) -> tuple[tuple, int]:
    """Copper of a gr_*/fp_* shape in board coordinates, and how far it may
    reach beyond the true copper. Arcs, circles and curves are chords grown
    by their sag, so the result contains the true shape and exceeds it by at
    most twice the sag (a chord lies up to one sag inside the curve)."""
    k = g.head.split("_", 1)[1]
    w = max(_width(g), 0)
    r = (w + 1) // 2
    filled = _filled(g)
    out = []

    def ring(pts, rad, closed):
        pts = [_ip(q) for q in pts]
        segs = list(zip(pts, pts[1:] + pts[:1])) if closed else list(zip(pts, pts[1:]))
        out.extend(Capsule(a, b, rad) for a, b in segs)

    excess = 0
    if k == "line":
        out.append(Capsule(_ip(conv(_xy(g.get("start")))), _ip(conv(_xy(g.get("end")))), r))
    elif k == "arc":
        s, m, e = (_ip(conv(_xy(g.get(n)))) for n in ("start", "mid", "end"))
        pts, sag = arc_points_ex(s, m, e, max_error)
        ring(pts, r + sag, False)
        excess = 2 * sag
    elif k == "circle":
        c, e = conv(_xy(g.get("center"))), conv(_xy(g.get("end")))
        rad = math.hypot(e[0] - c[0], e[1] - c[1])
        if filled:
            out.append(Capsule(_ip(c), _ip(c), int(math.ceil(rad)) + r))
            excess = 2                                   # rounding up
        else:
            pts, sag = circle_points_ex(c, rad, 0, 2 * math.pi, max_error)
            ring(pts[:-1], r + sag, True)
            excess = 2 * sag
    elif k == "rect":
        (x0, y0), (x1, y1) = _xy(g.get("start")), _xy(g.get("end"))
        pts = [_ip(conv(q)) for q in ((x0, y0), (x1, y0), (x1, y1), (x0, y1))]
        if filled:
            out.append(RPoly(tuple(pts), r))
        else:
            ring(pts, r, True)
    elif k == "poly":
        pts, sag = _pts_ex(g, max_error, conv)
        pts = [_ip(q) for q in pts]
        excess = 2 * sag
        if len(pts) >= 3 and filled:
            out.append(RPoly(tuple(pts), r + sag))
        elif len(pts) >= 2:
            ring(pts, r + sag, len(pts) >= 3)
    elif k == "curve":
        raw = [conv(_xy(c)) for c in g.get("pts").nodes("xy")]
        if len(raw) == 4:
            sag = _bezier_sag(*raw)
            ring(_bezier(*raw), r + sag, False)
            excess = 2 * sag
    return tuple(out), excess


def _knockout(g: Node) -> bool:
    """Knocked-out text: KiCad 10 writes ``(layer "F.Cu" knockout)`` for text
    and a ``(knockout yes)`` child for text boxes."""
    lay = g.get("layer")
    return (lay is not None and any(isinstance(x, Sym) and x == "knockout" for x in lay.atoms())) \
        or g.flag("knockout")


def _effects(g: Node):
    eff = g.get("effects")
    font = eff.get("font") if eff is not None else None
    if font is not None and font.get("size") is not None:
        a = font.get("size").atoms()
        h, w = mm(a[0]), mm(a[1] if len(a) > 1 else a[0])        # (size HEIGHT WIDTH)
    else:
        h = w = 1_000_000                                         # KiCad's default text size
    thick = mm(font.value("thickness")) if font is not None and font.value("thickness") is not None else 0
    just = [str(x) for x in eff.get("justify").atoms()] if eff is not None and eff.get("justify") is not None else []
    return dict(
        w=w, h=h, thickness=thick,
        bold=font is not None and font.flag("bold"),
        italic=font is not None and font.flag("italic"),
        ttf=font is not None and font.value("face") is not None,
        line_spacing=float(font.value("line_spacing", 1) if font is not None else 1),
        hjust="left" if "left" in just else "right" if "right" in just else "center",
        vjust="top" if "top" in just else "bottom" if "bottom" in just else "center",
        mirror="mirror" in just)


def _expand(text, variables, unchecked, warn, where, moving=frozenset(), pads=None):
    """The text with the variables the reader knows expanded. Text it cannot
    bound is a caveat for ``unchecked``; text whose copper changes while the
    board does not (MOVING) is a warning."""
    for name in sorted({m.group(1) for m in _VAR.finditer(text)} & moving):
        warn(f"copper text {where} shows ${{{name}}}, {MOVING[name]}; its obstacle holds the "
             "copper for the value now")
    text, unknown = expand_vars(text, variables, pads)
    reason = unbounded_reason(text)
    if reason:
        unchecked(f"copper text {where} uses {reason}; its box may not enclose the copper")
    return text


# Outline (TrueType) text and KiCad's render_cache. Measured with kicad-cli 10.0.8
# DRC: the saved glyph outlines are never what DRC checks. Text moved in the file
# without its cache is checked where the text now is; a cache moved by 20 mm is
# ignored, with the font installed or not (KiCad then substitutes another font).
# So the obstacle starts as the estimate for the text as it is now
# (text_bounds.TTF_ADV). The cache only checks it: if the saved outlines, placed
# as saved, poke out of the estimate, the font is wider than we measured or the
# item was changed by another tool, so the obstacle covers both, with a warning.
# The cache shows the font of the computer that saved the board; the font DRC
# uses here is checked by autorouter.text_check, with kicad-cli.

def _check_against_cache(est: tuple, cache_shape, where: str, warn, check_pts=None,
                         unchecked=None) -> tuple:
    """est, or est plus the cache's shape if the cache (check_pts, default the
    corners of cache_shape) does not fit inside est. Without a cache the
    caveat goes to ``unchecked`` (text_check's drawing settles it)."""
    if cache_shape is None:
        (unchecked or warn)(f"copper {where} uses an outline font and has no render cache to check "
                            "its box against; its box is an estimate")
        return est
    if all(signed_dist_point_shape(q, est) <= 0 for q in (check_pts or cache_shape.pts)):
        return est
    warn(f"copper {where}: the outlines KiCad saved with it do not fit the estimate for the "
         "text as it is now (moved or resized by another tool, or a font wider than measured); "
         "the obstacle covers both")
    return est + (cache_shape,)


def _text_shape(g: Node, text: str, conv, variables, warn, fp_ref, unchecked=None,
                moving=frozenset(), pads=None) -> tuple[tuple, str]:
    """(obstacle shapes, the text with its variables expanded); no shapes
    for text that draws nothing (text_bounds.draws_nothing)."""
    e = _effects(g)
    at = g.get("at").atoms()
    pos = _ip(conv(_xy(g.get("at"))))
    angle = float(at[2]) if len(at) > 2 else 0.0          # absolute, also in footprints
    knockout = _knockout(g)
    where = f"{text!r}" + (f" in {fp_ref}" if fp_ref else "")
    text = _expand(text, variables, unchecked or warn, warn, where, moving, pads)
    box = text_box(text, pos, angle, e["w"], e["h"], e["thickness"], e["hjust"], e["vjust"],
                   e["mirror"], e["italic"], e["bold"], knockout, e["line_spacing"], e["ttf"])
    if box is None:                 # draws nothing (blank, or its variables expand to nothing)
        return (), text
    est = (box,)
    if not e["ttf"]:
        return est, text
    cached = _render_cache_points(g, text, angle)
    cache_shape = None
    if cached is not None:
        pen = pen_width(e["w"], e["thickness"], e["bold"])
        margin = (max(pen / 2, e["h"] / 9) + pen) if knockout else 0.0
        cache_shape = _frame_box(cached, pos, angle, margin)
    return _check_against_cache(est, cache_shape, f"text {where}", warn, None, unchecked), text


def _render_cache_points(g: Node, text: str, angle: float) -> Optional[list]:
    """Glyph outline points KiCad saved with outline-font text, in board
    coordinates (nm), if the cache was made from this text (whitespace aside:
    text boxes wrap) at this angle; else None."""
    rc = g.get("render_cache")
    if rc is None:
        return None
    a = rc.atoms()
    if not a or " ".join(str(a[0]).split()) != " ".join(text.split()):
        return None
    if len(a) > 1 and abs((float(a[1]) - angle + 180.0) % 360.0 - 180.0) > 1e-6:
        return None
    pts = [(mm(x.atoms()[0]), mm(x.atoms()[1]))
           for poly in rc.nodes("polygon") for pl in poly.nodes("pts") for x in pl.nodes("xy")]
    return pts or None


def _frame_box(pts, pos: Pt, angle: float, margin: float) -> RPoly:
    """Rectangle in the text's frame (rotated by angle about pos) enclosing
    the points, grown by margin."""
    loc = [rotate(x - pos[0], y - pos[1], -angle) for x, y in pts]
    x0 = min(q[0] for q in loc) - margin
    x1 = max(q[0] for q in loc) + margin
    y0 = min(q[1] for q in loc) - margin
    y1 = max(q[1] for q in loc) + margin
    corners = [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]
    return RPoly(tuple(place(c, pos, angle) for c in corners), 1)    # 1 nm: rounding


def _textbox_shape(g: Node, text: str, conv, variables, warn, fp_ref, unchecked=None,
                   moving=frozenset(), pads=None) -> tuple[tuple, str]:
    """Text box on copper: its frame, grown enough to hold the wrapped text
    even if it overflows (every word on its own line, longest word unbroken).
    Returns (obstacle shapes, the text with its variables expanded)."""
    from .text_bounds import CAP, LINE_PITCH, M_BOT, M_TOP, M_X, line_width
    e = _effects(g)
    if g.get("pts") is not None:
        corners = [conv(_xy(c)) for c in g.get("pts").nodes("xy")]
    else:
        (x0, y0), (x1, y1) = _xy(g.get("start")), _xy(g.get("end"))
        corners = [conv(q) for q in ((x0, y0), (x1, y0), (x1, y1), (x0, y1))]
    if len(corners) < 3:
        return (), text
    where = f"text box {text[:20]!r}" + (f" in {fp_ref}" if fp_ref else "")
    text = _expand(text, variables, unchecked or warn, warn, where, moving, pads)
    frame = RPoly(tuple(_ip(c) for c in corners), 0)
    bw = math.hypot(corners[1][0] - corners[0][0], corners[1][1] - corners[0][1])
    bh = math.hypot(corners[3][0] - corners[0][0], corners[3][1] - corners[0][1]) if len(corners) > 3 else 0
    words = text.split() or [""]
    longest = max(line_width(wd, e["w"], e["ttf"]) for wd in words)
    if "\t" in text:                  # tab stops can make a line wider than its words
        longest = max([longest] + [line_width(ln, e["w"], e["ttf"]) for ln in text.split("\n")])
    nlines = len(words) + text.count("\n")
    need_h = CAP * e["h"] + (nlines - 1) * LINE_PITCH * max(e["line_spacing"], 1.0) * e["h"]
    pen = pen_width(e["w"], e["thickness"], e["bold"])
    over = max(0.0, longest - bw, need_h - bh)
    grow = over + max(M_X * max(e["w"], e["h"]), M_TOP * e["h"], M_BOT * e["h"]) + pen + _width(g)
    est = (RPoly(frame.pts, int(math.ceil(grow))),)
    if not e["ttf"]:
        return est, text
    cached = _render_cache_points(g, text, float(g.value("angle", 0) or 0))
    cache_shape = None
    if cached is not None:
        x0, y0 = min(q[0] for q in cached), min(q[1] for q in cached)
        x1, y1 = max(q[0] for q in cached), max(q[1] for q in cached)
        cache_shape = RPoly(tuple(_ip(q) for q in ((x0, y0), (x1, y0), (x1, y1), (x0, y1))), 1)
    return _check_against_cache(est, cache_shape, where, warn, cached, unchecked), text


# ----------------------------------------------------------------- writer

ROUTING_HEADS = ("segment", "arc", "via")


def uuid_factory(text: str, seed: int):
    """Deterministic UUIDs: uuid5(namespace(board, seed), index)."""
    ns = uuidlib.uuid5(uuidlib.NAMESPACE_OID, hashlib.sha1(text.encode("utf-8")).hexdigest() + f":{seed}")
    counter = iter(range(1 << 62))
    return lambda: str(uuidlib.uuid5(ns, str(next(counter))))


def _check_extra(item) -> None:
    """Refuse to copy unmodeled fields onto an item that changed since it
    was read: some of them restate what changed (a via's padstack repeats its
    size per layer), so the result could contradict itself."""
    if not item.extra or item.modeled() == item.read_as:
        return
    kind = type(item).__name__.lower()
    heads = sorted({x.lstrip("(").split(None, 1)[0].rstrip(")") for x in item.extra})
    raise ValueError(f"{kind} {item.uuid or '(no uuid)'} changed since it was read, and it has "
                     f"fields the writer cannot update ({', '.join(heads)}); write a new "
                     f"{kind} without them (extra=()) instead")


# KiCad keeps coordinates in 32-bit integers of nanometres and does most of
# its arithmetic on them unchecked. Measured on KiCad 10.0.9 (reviews 14 and
# 15: pcbnew under tests/kicad_python.py's guard, and kicad-cli, both
# on tests/hidden_desktop.py's desktop; tests/test_kicad_limits.py checks
# each against the KiCad installed):
# - Loading reads a value past +-COORD_LIMIT (2**31 - 11) as that value.
# - A track or via whose copper crosses 2**31 loads with no assertion, but its
#   bounding box wraps around (a 0.25 mm track ending at 2**31 - 11: a box
#   from -2147358658 to 2143358637), and kicad-cli's DRC then misses a via
#   shorted to a track on each side of each axis, and on +x and +y reports a
#   clearance error between two pads about 1.4 mm apart, with no sign of
#   trouble.
# - An arc whose copper crosses 2**31, or that spans more than 2**31 - 1,
#   asserts in pcbnew ("Overflow converting ... to int", "Overflow in
#   rescale"). kicad-cli loads it with no window, no output and exit status 0,
#   and its DRC found 4 copper slivers on a half circle of radius 1,074 mm
#   (none at 1,073 mm). An arc whose centre, as KiCad works it out in floating
#   point, is past about +-(2**31 - 100) is read as a segment, as is one whose
#   points are on a line.
# kicad-cli's answers on such a board are wrong and say nothing of it, so the
# writer keeps every item's copper within +-COPPER_LIMIT (2**30 - 1 nm, about
# 1.07 m): then the sum or difference of two such values (a box's size, a
# coordinate grown by a clearance up to the limit) fits 32 bits. Measured: at
# the limit, on each side of each axis, kicad-cli's DRC reports what it
# reports at the origin. An item's copper here is a segment's ends, a via's
# centre or an arc's whole circle (which holds the arc), grown by half its
# width, or half the larger of a via's size and drill, rounded up as KiCad
# does.
COORD_LIMIT = 2_147_483_637         # KiCad's, measured
COPPER_LIMIT = 2 ** 30 - 1          # the writer's


def _half(size: int, what: str) -> int:
    """Half a width or size in nm, rounded up; a negative one is refused."""
    if size < 0:
        raise ValueError(f"{what} is {size} nm")
    return (size + 1) // 2


def _within(p: Pt, half: int, what: str) -> None:
    """Refuse copper that reaches ``half`` around ``p`` past +-COPPER_LIMIT."""
    for v, axis in zip(p, "xy"):
        if abs(v) + half > COPPER_LIMIT:
            raise ValueError(f"{what}: its copper reaches {abs(v) + half} nm from the origin in {axis}, past "
                             f"the writer's limit of +-{COPPER_LIMIT} nm (kicad_pcb.COPPER_LIMIT)")


def _xy_text(p: Pt) -> str:
    return f"{fmt_mm(p[0] / 1e6)} {fmt_mm(p[1] / 1e6)}"


def arc_fits(a: Pt, m: Pt, b: Pt, width: int) -> bool:
    """Whether the writer takes the arc from a through m to b, ``width`` wide
    (integer nm): its points not on a line, and its whole circle's copper
    (radius plus half the width, rounded up) within +-COPPER_LIMIT on both
    axes. Exact: integer arithmetic on the centre (ux / d, uy / d)."""
    (ax, ay), (mx, my), (bx, by) = a, m, b
    d = 2 * (ax * (my - by) + mx * (by - ay) + bx * (ay - my))
    lim = COPPER_LIMIT - (width + 1) // 2               # the circle's furthest reach
    if d == 0 or width < 0 or lim < 0:
        return False                    # on a line, or two of its points the same
    sa, sm, sb = ax * ax + ay * ay, mx * mx + my * my, bx * bx + by * by
    ux = sa * (my - by) + sm * (by - ay) + sb * (ay - my)
    uy = sa * (bx - mx) + sm * (ax - bx) + sb * (mx - ax)
    D = abs(d)
    n = (ax * d - ux) ** 2 + (ay * d - uy) ** 2           # (radius * D) ** 2
    for u in (ux, uy):
        room = lim * D - abs(u)                           # D (lim - |centre|)
        if room < 0 or n > room * room:                   # radius > lim - |centre|
            return False
    return True


def track_text(t: Track, uid: str) -> str:
    _check_extra(t)
    what = f"track {t.uuid or uid}"
    half = _half(t.width, what + " width")
    if t.mid is None:
        _within(t.start, half, what + " start")
        _within(t.end, half, what + " end")
    elif not arc_fits(t.start, t.mid, t.end, t.width):
        raise ValueError(f"{what}: an arc the writer refuses: its points on a line, or its circle's copper "
                         f"past +-{COPPER_LIMIT} nm (kicad_pcb.arc_fits)")
    lines = ["\t(segment" if t.mid is None else "\t(arc", f"\t\t(start {_xy_text(t.start)})"]
    if t.mid is not None:
        lines.append(f"\t\t(mid {_xy_text(t.mid)})")
    lines += [f"\t\t(end {_xy_text(t.end)})", f"\t\t(width {fmt_mm(t.width / 1e6)})"]
    if t.locked:
        lines.append("\t\t(locked yes)")
    lines.append(f"\t\t(layer {quote(t.layer)})")
    lines += ["\t\t" + x for x in t.extra]
    if t.net:
        lines.append(f"\t\t(net {quote(t.net)})")
    lines += [f"\t\t(uuid {quote(uid)})", "\t)"]
    return "\n".join(lines)


def via_text(v: Via, uid: str) -> str:
    """A via as KiCad 10 writes it: the modelled fields, including the
    unused-layer mode (whether a via has copper on a layer depends on it), then
    the children the model does not interpret, verbatim (Via.extra), if the
    via has not changed since it was read."""
    _check_extra(v)
    head = "\t(via" if v.via_type == "through" else f"\t(via {v.via_type}"
    what = f"via {v.uuid or uid}"
    _half(v.drill, what + " drill")
    _within(v.pos, max(_half(v.size, what + " size"), (v.drill + 1) // 2), what)
    lines = [head, f"\t\t(at {_xy_text(v.pos)})",
             f"\t\t(size {fmt_mm(v.size / 1e6)})", f"\t\t(drill {fmt_mm(v.drill / 1e6)})",
             f"\t\t(layers {quote(v.layers[0])} {quote(v.layers[1])})"]
    if v.locked:
        lines.append("\t\t(locked yes)")
    if v.start_end_only:
        lines.append("\t\t(start_end_only yes)")
    elif v.remove_unused_layers:
        lines += ["\t\t(remove_unused_layers yes)",
                  f"\t\t(keep_end_layers {'yes' if v.keep_end_layers else 'no'})"]
    if v.start_end_only or v.remove_unused_layers:
        lines.append("\t\t(zone_layer_connections" + "".join(f" {quote(z)}" for z in v.zone_layers) + ")")
    lines += ["\t\t" + x for x in v.extra]
    if v.net:
        lines.append(f"\t\t(net {quote(v.net)})")
    lines += [f"\t\t(uuid {quote(uid)})", "\t)"]
    return "\n".join(lines)


def splice(text: str, root: Node, remove: Iterable[Node], add: Iterable[str],
           replace: Iterable[tuple[Node, str]] = ()) -> str:
    """Remove top-level nodes (with their line), replace nodes' text in place,
    and append new item text. Everything else is kept byte for byte."""
    edits = []
    for n in remove:
        s, e = n.span
        ls = text.rfind("\n", 0, s)
        ls = s if ls < 0 or text[ls + 1:s].strip() else ls
        edits.append((ls, e, ""))
    edits += [(n.span[0], n.span[1], t) for n, t in replace]
    edits.sort()
    out = []
    pos = 0
    for s, e, t in edits:
        if s < pos:
            raise ValueError("overlapping edits")
        out.append(text[pos:s])
        out.append(t)
        pos = e
    end = root.span[1] - 1          # index of the final ')'
    out.append(text[pos:end].rstrip())
    added = list(add)
    if added:
        out.append("\n" + "\n".join(added))
    out.append("\n)" + text[root.span[1]:])
    return "".join(out)


def _child_xy_mm(n: Node, head: str) -> tuple[float, float]:
    a = n.get(head).atoms()
    return float(a[0]), float(a[1])


def _teardrop_touches(item: Node, zone: Node, outline: list) -> bool:
    """A track, arc or via (same net as the teardrop) reaches the teardrop's
    outline, in mm with a 1 um tolerance."""
    tol = 0.001
    if item.head == "via":
        c = _child_xy_mm(item, "at")
        r = float(item.value("size", 0)) / 2
        return point_in_poly(c, outline) or dist_point_poly_boundary(c, outline) <= r + tol
    if str(item.value("layer")) != str(zone.value("layer")):
        return False
    heads = ("start", "mid", "end") if item.head == "arc" else ("start", "end")
    pts = [_child_xy_mm(item, h) for h in heads]
    half = float(item.value("width", 0)) / 2
    edges = list(zip(outline, outline[1:] + outline[:1]))
    for a, b in zip(pts, pts[1:]):
        if point_in_poly(a, outline) or point_in_poly(b, outline):
            return True
        if any(dist_seg_seg(a, b, e0, e1) <= half + tol for e0, e1 in edges):
            return True
    return False


def _stranded_teardrops(root: Node, removed: list) -> list:
    """Teardrop zones (KiCad 8+, "(attr (teardrop ...))") that touch a removed
    track or via, or no routing at all. KiCad rebuilds teardrops on demand."""
    out = []
    gone = {id(n) for n in removed}
    by_net: dict[str, list] = {}
    for n in root.nodes():
        if n.head in ROUTING_HEADS:
            by_net.setdefault(str(_net(n)), []).append(n)
    for z in root.nodes("zone"):
        attr = z.get("attr")
        if attr is None or attr.get("teardrop") is None:
            continue
        poly = z.get("polygon")
        pts = poly.get("pts") if poly is not None else None
        outline = [(float(x.atoms()[0]), float(x.atoms()[1])) for x in pts.nodes("xy")] if pts else []
        touching = [id(n) in gone for n in by_net.get(str(_net(z)), ())
                    if len(outline) >= 3 and _teardrop_touches(n, z, outline)]
        if not touching or any(touching):
            out.append(z)
    return out


def strip_routing(text: str, keep_locked: bool = True) -> str:
    """Remove tracks, arcs and vias (locked ones kept unless keep_locked is
    False), then tidy what referred to them: a teardrop touching a removed
    track or via (or no routing) goes too, as does a tuning pattern
    ("generated") with a removed member; groups lose the removed members (a
    group left empty is removed, which may empty its parent group in turn)."""
    root = parse(text)
    rm = [n for n in root.nodes() if n.head in ROUTING_HEADS and not (keep_locked and n.flag("locked"))]
    rm += _stranded_teardrops(root, rm)
    gone = {str(n.value("uuid")) for n in rm}

    def members(n):
        m = n.get("members")
        return [str(a) for a in m.atoms()] if m is not None else []

    for g in root.nodes("generated"):
        if any(u in gone for u in members(g)):
            rm.append(g)
            gone.add(str(g.value("uuid")))
    groups = list(root.nodes("group"))
    changed = True
    while changed:                    # nested groups: an emptied group empties its parent
        changed = False
        for g in groups:
            if g in rm:
                continue
            ids = members(g)
            if ids and all(u in gone for u in ids):
                rm.append(g)
                gone.add(str(g.value("uuid")))
                changed = True
    replace = []
    for g in groups:
        if g in rm:
            continue
        ids = members(g)
        keep = [u for u in ids if u not in gone]
        if len(keep) != len(ids):
            replace.append((g.get("members"), "(members " + " ".join(quote(u) for u in keep) + ")"))
    return splice(text, root, rm, [], replace)


def add_routing(text: str, tracks: Iterable[Track], vias: Iterable[Via], seed: int = 0) -> str:
    root = parse(text)
    new_uuid = uuid_factory(text, seed)
    items = [track_text(t, new_uuid()) for t in tracks] + [via_text(v, new_uuid()) for v in vias]
    return splice(text, root, [], items)
