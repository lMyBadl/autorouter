"""Quality metrics that need only the board model (no KiCad).

- ``feasibility_bound``: cut-line demand vs capacity.
- ``wirelength``: routed length vs octilinear references.
- ``via_stats``.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Iterable, Optional

from .geometry import (Capsule, arc_points_ex, chain_segments_ex, line_intervals_in_polys,
                       mst_length, oct_dist, point_in_poly, poly_area)
from .model import Board, Track
from .rules import Rules


# ----------------------------------------------------------------- outline

def board_outline(board: Board) -> list[list[tuple[int, int]]]:
    """Closed loops from Edge.Cuts (board and footprint), even-odd semantics.

    Pieces that do not close into a loop are left out, with a warning on the
    board: KiCad's DRC reports such an outline as malformed too.
    """
    loops, segs = [], []
    for e in board.edges:
        if e.closed:
            if len(e.pts) >= 3:
                loops.append(list(e.pts))
        else:
            segs.extend(zip(e.pts[:-1], e.pts[1:]))
    closed, open_chains = chain_segments_ex(segs, tol=max(board.max_error, 10_000))
    loops.extend(closed)
    for ch in open_chains:
        msg = (f"Edge.Cuts: {len(ch) - 1} segment(s) from ({ch[0][0] / 1e6:.3f}, {ch[0][1] / 1e6:.3f}) mm "
               f"to ({ch[-1][0] / 1e6:.3f}, {ch[-1][1] / 1e6:.3f}) mm do not close a loop; ignored")
        if msg not in board.warnings:
            board.warnings.append(msg)
    return loops


def edge_sag(board: Board) -> int:
    """How far the true board edge may lie outside the polylines (arcs)."""
    return max((e.sag for e in board.edges), default=0)


def outline_area(loops) -> float:
    if not loops:
        return 0.0
    areas = sorted((abs(poly_area(l)) for l in loops), reverse=True)
    return areas[0] - sum(areas[1:])     # largest = outline, others = cutouts (approx.)


# ----------------------------------------------------------------- cross-sections

def _merge(iv):
    iv = sorted(i for i in iv if i[1] > i[0])
    out = []
    for a, b in iv:
        if out and a <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], b))
        else:
            out.append((a, b))
    return out


def _poly_section(pts, axis, c):
    """[lo, hi] of a polygon's cross-section on the line (convex hull of hits)."""
    iv = line_intervals_in_polys([list(pts)], axis, c)
    if not iv:
        return None
    return iv[0][0], iv[-1][1]


def prim_section(prim, axis: int, c: float, samples: int = 24) -> list[tuple[float, float]]:
    """Intervals where the primitive crosses the line {coord[axis] == c}.

    Slightly *under*-estimates dilated shapes (sampling), so capacity is never
    under-estimated and the feasibility bound stays sound.
    """
    o = 1 - axis
    if isinstance(prim, Capsule):
        a, b, r = prim.a, prim.b, prim.r
        lo, hi = math.inf, -math.inf
        for i in range(samples + 1):
            t = i / samples
            p = (a[0] + t * (b[0] - a[0]), a[1] + t * (b[1] - a[1]))
            d = abs(p[axis] - c)
            if d <= r:
                h = math.sqrt(r * r - d * d)
                lo, hi = min(lo, p[o] - h), max(hi, p[o] + h)
        return [(lo, hi)] if lo < hi else []
    pts, r = prim.pts, prim.r
    if r == 0:
        return line_intervals_in_polys([list(pts)], axis, c)
    lo, hi = math.inf, -math.inf
    for i in range(samples + 1):
        x = c - r + 2 * r * i / samples
        sec = _poly_section(pts, axis, x)
        if sec is None:
            continue
        h = math.sqrt(max(0.0, r * r - (x - c) ** 2))
        lo, hi = min(lo, sec[0] - h), max(hi, sec[1] + h)
    return [(lo, hi)] if lo < hi else []


# ----------------------------------------------------------------- feasibility

@dataclass
class CutResult:
    axis: str                # "x" (vertical line x=c) or "y"
    pos_mm: float
    demand_mm: float
    capacity_mm: float

    @property
    def ratio(self) -> float:
        return self.demand_mm / self.capacity_mm if self.capacity_mm > 0 else (math.inf if self.demand_mm else 0)


@dataclass
class Feasibility:
    cuts: list[CutResult]
    plane_layers: list[str]
    demand_nets: int

    @property
    def worst(self) -> Optional[CutResult]:
        return max(self.cuts, key=lambda c: c.ratio, default=None)

    @property
    def overflow(self) -> int:
        return sum(1 for c in self.cuts if c.ratio > 1)


def plane_layers(board: Board, loops, frac: float = 0.8) -> list[str]:
    """Plane layers: typed 'power', or an inner layer mostly covered by one zone.

    Outer layers with a pour stay routable (a 2-layer board's GND pour on B.Cu
    is not a plane: signals still route there and the pour flows around them).
    """
    area = outline_area(loops)
    out = [c.name for c in board.copper if c.kind == "power"]
    for z in board.zones:
        if not z.is_pour or not z.net or not z.outlines:
            continue
        za = sum(abs(poly_area(o)) for o in z.outlines if len(o) >= 3)
        if area > 0 and za >= frac * area:
            out.extend(l for l in z.layers if l not in out and l not in ("F.Cu", "B.Cu"))
    return [l for l in board.copper_names if l in out]


def demand_nets(board: Board, rules: Rules, skip_netclasses: Iterable[str] = ()) -> list[str]:
    skip = set(skip_netclasses)
    zn = board.zone_nets()
    out = []
    for net, pads in board.pads_by_net().items():
        if len({p.key for p in pads}) < 2 or net in zn:
            continue
        nc = rules.netclass(net)
        if skip & set(nc.members or (nc.name,)):
            continue
        out.append(net)
    return out


def line_capacity(axis: int, c: float, loops, obstacles, keepouts, edge_gap: int, cmin: int) -> float:
    """Track capacity of the line {coord[axis] == c} on one layer, in the same
    units as demand (sum of width + cmin over crossing tracks).

    A free stretch of length F between boundaries needing gaps g_l and g_r holds
    tracks of widths w_i iff  sum(w_i) + (k-1)*c_between + g_l + g_r <= F,
    i.e.  sum(w_i + cmin) <= F - g_l - g_r + cmin  when c_between >= cmin.
    So each stretch contributes F - g_l - g_r + cmin. Obstacles are grown by
    their own gap, edges shrunk by the edge gap, then cmin is added back once
    per free stretch.

    ``obstacles``: list of (primitive, gap); ``keepouts``: one list of outlines
    per rule area (gap 0).
    """
    inside = line_intervals_in_polys(loops, axis, c)
    inside = [(a + edge_gap, b - edge_gap) for a, b in inside if b - a > 2 * edge_gap]
    blocked = []
    for prim, gap in obstacles:
        bb = prim.bbox()
        if bb[axis] - gap <= c <= bb[axis + 2] + gap:
            for a, b in prim_section(prim, axis, c):
                blocked.append((a - gap, b + gap))
    for outl in keepouts:
        blocked.extend(line_intervals_in_polys(outl, axis, c))
    blocked = _merge(blocked)
    cap = 0.0
    for a, b in inside:
        cur = a
        for x0, x1 in blocked:
            if x1 <= cur or x0 >= b:
                continue
            if x0 > cur:
                cap += (x0 - cur) + cmin
            cur = max(cur, x1)
        if cur < b:
            cap += (b - cur) + cmin
    return cap


_ROUND = 2       # nm: coordinates and radii are rounded to whole nanometres


def track_prims(t: Track, max_error: int) -> tuple[list[Capsule], int]:
    """A track's copper as capsules, and how far they may reach beyond it:
    a segment is exact; an arc is its chords, which lie up to one sag inside
    the arc, at the track's half width."""
    if t.mid is None:
        return [Capsule(t.start, t.end, t.width // 2)], 0
    pts, sag = arc_points_ex(t.start, t.mid, t.end, max_error)
    return [Capsule(a, b, t.width // 2) for a, b in zip(pts, pts[1:])], sag


def layer_obstacles(board: Board, rules: Rules, layers: list[str], cmin: int) -> dict[str, list]:
    """Fixed obstacles per layer as (primitive, gap) for the feasibility
    bound, each gap at most what KiCad's DRC keeps any new track from it:

    - copper of pads, copper graphics, locked tracks and vias: cmin, the
      lowest clearance between copper items (``Rules.lowest_clearance``);
    - copper of an NPTH pad that is no copper item: only with an override of
      its own, at that (``Rules.npth_copper_clearance``); KiCad checks it
      against no track or via otherwise;
    - holes where their pad or via has no copper: an NPTH hole at the lowest
      hole clearance; a plated one at the larger of that and cmin, as KiCad
      checks it both as a hole and as copper (``Rules.barrel_clearance``);
      the hole of an NPTH pad that is no copper item on every layer.

    The bound needs capacity over-estimated, so no obstacle may block more of
    a line than its true copper grown by its gap. A shape that may reach
    ``excess`` beyond its copper (curves as chords; see Pad.excess and
    CopperGraphic.excess) blocks with its gap reduced by that much, and is
    left out when the gap is smaller; copper whose excess is not known (text,
    whose obstacle is an estimate) is left out. Leaving copper out only
    raises capacity: so are a hole under its pad's copper and an NPTH hole
    that KiCad also takes as a board edge (``Pad.hole_is_edge``)."""
    hole_gap = rules.lowest_hole_clearance()
    barrel_gap = max(cmin, hole_gap)
    obst: dict[str, list] = {l: [] for l in layers}

    def add(l: str, prims, gap: int, excess: Optional[int]):
        if excess is None or l not in obst:
            return
        g = gap - excess - _ROUND
        if g >= 0:
            obst[l].extend((prim, g) for prim in prims)
    for p in board.pads:
        gap = cmin if p.copper_item else rules.npth_copper_clearance(p)
        if gap is not None:
            for l in p.layers:
                add(l, p.shapes[l], gap, p.excess)
        if p.drill is not None:
            hole = p.hole_shape()
            plated = p.kind != "np_thru_hole"
            for l in layers:
                if l not in p.layers or not p.copper_item:
                    add(l, [hole], barrel_gap if plated else hole_gap, 0)
    for g in board.graphics:
        add(g.layer, g.shape, cmin, g.excess)
    for t in board.tracks:
        if t.locked:
            prims, sag = track_prims(t, board.max_error)
            add(t.layer, prims, cmin, sag)
    for v in board.vias:
        if v.locked:
            for l in board.span(*v.layers):
                if v.flashed is None or l in v.flashed:
                    add(l, [Capsule(v.pos, v.pos, v.size_on(l) // 2)], cmin, 0)
                else:
                    add(l, [Capsule(v.pos, v.pos, v.drill // 2)], barrel_gap, 0)
    return obst


def fixed_copper_bboxes(board: Board) -> dict[str, list[tuple]]:
    """Per net, boxes holding the copper that stays put during routing."""
    out: dict[str, list[tuple]] = {}
    for p in board.pads:
        if p.net:
            out.setdefault(p.net, []).extend(prim.bbox() for sh in p.shapes.values() for prim in sh)
    for g in board.graphics:
        if g.net:
            out.setdefault(g.net, []).extend(prim.bbox() for prim in g.shape)
    for t in board.tracks:
        if t.locked and t.net:
            prims, sag = track_prims(t, board.max_error)
            out.setdefault(t.net, []).extend(Capsule(c.a, c.b, c.r + sag + 1).bbox() for c in prims)
    for v in board.vias:
        if v.locked and v.net:
            out.setdefault(v.net, []).append(Capsule(v.pos, v.pos, v.max_size // 2 + 1).bbox())
    return out


def feasibility_bound(board: Board, rules: Rules, step: int = 1_000_000,
                      skip_netclasses: Iterable[str] = (), planes: Optional[list[str]] = None
                      ) -> Feasibility:
    """Cut-line lower bound on routing demand vs an upper bound on capacity.

    Claim, when a cut reports demand > capacity: no legal routing completes the
    demand nets on the counted layers. Demand uses each net's narrowest
    DRC-legal width and the lowest clearance between two copper items, such
    as two tracks (``Rules.lowest_clearance``); capacity is
    over-estimated (relaxation; no obstacle blocks more than its copper does,
    see layer_obstacles), so the claim holds for every router. Layers in
    ``planes`` are not counted, so the claim is "with the plane layers kept free
    of signal tracks". Nets with a zone (fanned out to planes) and skipped
    netclasses are not demand.
    """
    loops = board_outline(board)
    if not loops:
        return Feasibility([], [], 0)
    planes = plane_layers(board, loops) if planes is None else planes
    layers = [l for l in board.copper_names if l not in planes]
    nets = demand_nets(board, rules, skip_netclasses)
    pads_by_net = board.pads_by_net()
    cmin = rules.lowest_clearance()
    demand = {n: rules.min_legal_width(n) + cmin for n in nets}
    # The edge polyline may sit up to one sag inside an outward arc; shrinking by
    # less keeps capacity an over-estimate. A rule may let some copper nearer
    # the edge than the board minimum.
    edge_gap = max(0, rules.lowest_edge_clearance() - edge_sag(board))
    obst = layer_obstacles(board, rules, layers, cmin)
    # one entry per rule area: its outlines (line_capacity takes a list of these)
    keepouts = {l: [z.outlines for z in board.zones if z.is_rule_area and z.keepout.tracks
                    and l in z.layers] for l in layers}

    # Fixed copper of a net (its pads, copper graphics, locked tracks and vias)
    # that lies across a line lets that net cross there without new copper, and
    # the same copper is already counted as an obstacle: such a net is not demand.
    own = fixed_copper_bboxes(board)

    xs = [p[0] for l in loops for p in l]
    ys = [p[1] for l in loops for p in l]
    cuts = []
    for axis, lo, hi in ((0, min(xs), max(xs)), (1, min(ys), max(ys))):
        c = (lo // step + 1) * step
        while c < hi:
            d = 0
            for n in nets:
                coords = [p.pos[axis] for p in pads_by_net[n]]
                if not (min(coords) < c < max(coords)):
                    continue
                if any(bb[axis] <= c <= bb[axis + 2] for bb in own.get(n, ())):
                    continue
                d += demand[n]
            if d:
                cap = sum(line_capacity(axis, c, loops, obst[l], keepouts[l], edge_gap, cmin)
                          for l in layers)
                cuts.append(CutResult("x" if axis == 0 else "y", c / 1e6, d / 1e6, cap / 1e6))
            c += step
    return Feasibility(cuts, planes, len(nets))


# ----------------------------------------------------------------- wirelength

def track_length(t: Track) -> float:
    if t.mid is None:
        return math.hypot(t.end[0] - t.start[0], t.end[1] - t.start[1])
    from .geometry import arc_points
    pts = arc_points(t.start, t.mid, t.end, 1000)
    return sum(math.hypot(b[0] - a[0], b[1] - a[1]) for a, b in zip(pts, pts[1:]))


@dataclass
class Wirelength:
    total_routed: float
    total_reference: float
    per_net: list[tuple[str, float, float]] = field(default_factory=list)  # net, routed, ref

    @property
    def ratio(self) -> float:
        return self.total_routed / self.total_reference if self.total_reference else math.nan

    def worst(self, n: int = 10):
        return sorted(self.per_net, key=lambda x: -(x[1] / x[2] if x[2] else 0))[:n]


def wirelength(board: Board, nets: Iterable[str], exclude: Iterable[str] = ()) -> Wirelength:
    """Routed length ÷ reference for the given (completely routed) nets.

    Reference: octilinear distance between pad centres for 2-pin nets (a true
    lower bound), octilinear MST over pad centres otherwise (a reference only).
    """
    ex = set(exclude)
    pads = board.pads_by_net()
    lengths: dict[str, float] = {}
    for t in board.tracks:
        if t.net:
            lengths[t.net] = lengths.get(t.net, 0.0) + track_length(t)
    wl = Wirelength(0.0, 0.0)
    for n in sorted(set(nets) - ex):
        pts = sorted({p.pos for p in pads.get(n, [])})
        if len(pts) < 2 or n not in lengths:
            continue
        ref = oct_dist(pts[0], pts[1]) if len(pts) == 2 else mst_length(pts)
        if ref <= 0:
            continue
        wl.per_net.append((n, lengths[n], ref))
        wl.total_routed += lengths[n]
        wl.total_reference += ref
    return wl


def via_stats(board: Board) -> dict:
    per: dict[str, int] = {}
    for v in board.vias:
        per[v.net or ""] = per.get(v.net or "", 0) + 1
    return {"total": len(board.vias), "max_per_net": max(per.values(), default=0),
            "nets_with_vias": len(per)}


# ----------------------------------------------------------------- flashing (M2 design input)

def _prim_area(q) -> float:
    if isinstance(q, Capsule):
        return math.pi * q.r * q.r + 2 * q.r * math.dist(q.a, q.b)
    pts = list(q.pts)
    per = sum(math.dist(a, b) for a, b in zip(pts, pts[1:] + pts[:1]))
    return abs(poly_area(pts)) + per * q.r + math.pi * q.r * q.r


def flashing_cost(board: Board) -> dict:
    """What "remove unused layers" pads and vias save, and what M2's rules
    for them would give back. See docs/design.md, "Flashing".

    Per (pad or via, span layer) pair where the item has copper only if
    something connects there (``conditional``): how many have no copper now
    (``unflashed``), and the copper area those pairs would add (mm², pad or via
    minus its hole) under two rules for routing other nets past them:
    ``blanket``: full copper on every layer where its net could connect (the
    review-2 proposal: every unflashed pair, for a routable net); ``pour``:
    full copper only where a same-net pour on that layer covers it (the rule
    adopted; the rest is tracked exactly while routing).
    """
    pours = [z for z in board.zones if z.is_pour and z.net]
    out = {"conditional": 0, "unflashed": 0, "blanket": 0, "blanket_mm2": 0.0,
           "pour": 0, "pour_mm2": 0.0}

    def covered(net, ln, pos):
        return any(z.net == net and ln in z.layers and any(point_in_poly(pos, o) for o in z.outlines)
                   for z in pours)

    def add(net, ln, pos, now, area):
        out["conditional"] += 1
        if now:
            return
        out["unflashed"] += 1
        if net:
            out["blanket"] += 1
            out["blanket_mm2"] += area / 1e12
            if covered(net, ln, pos):
                out["pour"] += 1
                out["pour_mm2"] += area / 1e12

    for v in board.vias:
        if not v.remove_unused_layers or v.start_end_only:
            continue                            # copper everywhere, or fixed to the end layers
        sp = board.span(*v.layers)
        for ln in sp:
            if v.keep_end_layers and ln in (sp[0], sp[-1]):
                continue
            now = v.flashed is None or ln in v.flashed
            add(v.net, ln, v.pos, now, math.pi / 4 * (v.size_on(ln) ** 2 - v.drill ** 2))
    for p in board.pads:
        if p.kind != "thru_hole" or not p.remove_unused_layers:
            continue
        hole = p.hole_shape()
        hole_a = _prim_area(hole) if hole is not None else 0.0
        for ln in p.span_layers:
            if p.keep_end_layers and ln in ("F.Cu", "B.Cu"):
                continue
            area = sum(_prim_area(q) for q in p.shapes.get(ln, ())) - hole_a
            add(p.net, ln, p.pos, ln in p.layers, max(area, 0.0))
    out["blanket_mm2"] = round(out["blanket_mm2"], 2)
    out["pour_mm2"] = round(out["pour_mm2"], 2)
    return out
