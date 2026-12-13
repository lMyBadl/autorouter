"""Geometry in integer nanometres (KiCad's internal unit).

Shapes are unions of two exact primitives:
- ``Capsule(a, b, r)``: segment a-b dilated by r (a circle when a == b).
- ``RPoly(pts, r)``: simple polygon dilated by r >= 0 (rounded rect, chamfered
  pad, filled custom primitive...).
These cover every pad shape exactly except arcs and curves, which are split
into segments within ``max_error``.

Rotation follows KiCad's ``RotatePoint``: Y points down, positive angles turn
counter-clockwise on screen.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Iterable, Sequence

Pt = tuple[int, int]

NM_PER_MM = 1_000_000


def mm(v) -> int:
    """Millimetres (str/float) -> integer nanometres."""
    return int(round(float(v) * NM_PER_MM))


def to_mm(v: int | float) -> float:
    return v / NM_PER_MM


# ----------------------------------------------------------------- transforms

def rotate(x: float, y: float, deg: float) -> tuple[float, float]:
    """KiCad RotatePoint: x' = x cos + y sin, y' = y cos - x sin."""
    d = deg % 360.0
    if d == 0.0:
        return x, y
    if d == 90.0:
        return y, -x
    if d == 180.0:
        return -x, -y
    if d == 270.0:
        return -y, x
    r = math.radians(d)
    c, s = math.cos(r), math.sin(r)
    return x * c + y * s, y * c - x * s


def place(local: tuple[float, float], origin: Pt, deg: float) -> Pt:
    """Local point -> absolute integer point."""
    x, y = rotate(local[0], local[1], deg)
    return (int(round(origin[0] + x)), int(round(origin[1] + y)))


# ----------------------------------------------------------------- primitives

@dataclass(frozen=True)
class Capsule:
    a: Pt
    b: Pt
    r: int

    def bbox(self) -> tuple[int, int, int, int]:
        return (min(self.a[0], self.b[0]) - self.r, min(self.a[1], self.b[1]) - self.r,
                max(self.a[0], self.b[0]) + self.r, max(self.a[1], self.b[1]) + self.r)


@dataclass(frozen=True)
class RPoly:
    pts: tuple[Pt, ...]
    r: int = 0

    def bbox(self) -> tuple[int, int, int, int]:
        xs = [p[0] for p in self.pts]
        ys = [p[1] for p in self.pts]
        return (min(xs) - self.r, min(ys) - self.r, max(xs) + self.r, max(ys) + self.r)


Prim = Capsule | RPoly
Shape = tuple[Prim, ...]


def shape_bbox(shape: Iterable[Prim]) -> tuple[int, int, int, int]:
    bs = [p.bbox() for p in shape]
    return (min(b[0] for b in bs), min(b[1] for b in bs),
            max(b[2] for b in bs), max(b[3] for b in bs))


# ----------------------------------------------------------------- distances

def dist_point_seg(p, a, b) -> float:
    ax, ay = a
    dx, dy = b[0] - ax, b[1] - ay
    px, py = p[0] - ax, p[1] - ay
    L2 = dx * dx + dy * dy
    if L2 == 0:
        return math.hypot(px, py)
    t = (px * dx + py * dy) / L2
    if t <= 0:
        return math.hypot(px, py)
    if t >= 1:
        return math.hypot(p[0] - b[0], p[1] - b[1])
    return abs(px * dy - py * dx) / math.sqrt(L2)


def _orient(a, b, c) -> int:
    v = (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])
    return (v > 0) - (v < 0)


def _on_seg(a, b, p) -> bool:
    return min(a[0], b[0]) <= p[0] <= max(a[0], b[0]) and min(a[1], b[1]) <= p[1] <= max(a[1], b[1])


def segs_intersect(a, b, c, d) -> bool:
    o1, o2, o3, o4 = _orient(a, b, c), _orient(a, b, d), _orient(c, d, a), _orient(c, d, b)
    if o1 != o2 and o3 != o4:
        return True
    return ((o1 == 0 and _on_seg(a, b, c)) or (o2 == 0 and _on_seg(a, b, d))
            or (o3 == 0 and _on_seg(c, d, a)) or (o4 == 0 and _on_seg(c, d, b)))


def dist_seg_seg(a, b, c, d) -> float:
    if segs_intersect(a, b, c, d):
        return 0.0
    return min(dist_point_seg(a, c, d), dist_point_seg(b, c, d),
               dist_point_seg(c, a, b), dist_point_seg(d, a, b))


def point_in_poly(p, pts: Sequence) -> bool:
    """Even-odd test; points exactly on the boundary may go either way."""
    x, y = p
    inside = False
    n = len(pts)
    j = n - 1
    for i in range(n):
        xi, yi = pts[i]
        xj, yj = pts[j]
        if (yi > y) != (yj > y):
            xc = xi + (y - yi) * (xj - xi) / (yj - yi)
            if x < xc:
                inside = not inside
        j = i
    return inside


def _edges(pts):
    n = len(pts)
    for i in range(n):
        yield pts[i], pts[(i + 1) % n]


def dist_point_poly_boundary(p, pts) -> float:
    return min(dist_point_seg(p, a, b) for a, b in _edges(pts))


def signed_dist_point_prim(p, prim: Prim) -> float:
    """Signed distance to the primitive's boundary: > 0 outside, < 0 inside."""
    if isinstance(prim, Capsule):
        return dist_point_seg(p, prim.a, prim.b) - prim.r
    if len(prim.pts) == 1:
        return math.hypot(p[0] - prim.pts[0][0], p[1] - prim.pts[0][1]) - prim.r
    if len(prim.pts) == 2:
        return dist_point_seg(p, prim.pts[0], prim.pts[1]) - prim.r
    d = dist_point_poly_boundary(p, prim.pts)
    if point_in_poly(p, prim.pts):
        return -d - prim.r
    return d - prim.r


def signed_dist_point_shape(p, shape: Iterable[Prim]) -> float:
    return min(signed_dist_point_prim(p, c) for c in shape)


def dist_seg_prim(a, b, prim: Prim) -> float:
    """Gap between segment a-b (zero width) and the primitive; 0 if touching."""
    if isinstance(prim, Capsule):
        return max(0.0, dist_seg_seg(a, b, prim.a, prim.b) - prim.r)
    pts = prim.pts
    if len(pts) == 1:
        return max(0.0, dist_point_seg(pts[0], a, b) - prim.r)
    if len(pts) == 2:
        return max(0.0, dist_seg_seg(a, b, pts[0], pts[1]) - prim.r)
    if point_in_poly(a, pts) or point_in_poly(b, pts):
        return 0.0
    return max(0.0, min(dist_seg_seg(a, b, c, d) for c, d in _edges(pts)) - prim.r)


def dist_prim_prim(p: Prim, q: Prim) -> float:
    """Gap between two primitives (0 if they touch or overlap)."""
    if isinstance(p, Capsule):
        return max(0.0, dist_seg_prim(p.a, p.b, q) - p.r)
    if isinstance(q, Capsule):
        return max(0.0, dist_seg_prim(q.a, q.b, p) - q.r)
    # polygon vs polygon
    if len(p.pts) <= 2:
        a, b = p.pts[0], p.pts[-1]
        return max(0.0, dist_seg_prim(a, b, q) - p.r)
    if any(point_in_poly(v, q.pts) for v in p.pts) or any(point_in_poly(v, p.pts) for v in q.pts):
        return 0.0
    d = min(dist_seg_seg(a, b, c, e) for a, b in _edges(p.pts) for c, e in _edges(q.pts))
    return max(0.0, d - p.r - q.r)


def dist_shape_shape(s: Iterable[Prim], t: Iterable[Prim]) -> float:
    t = list(t)
    return min(dist_prim_prim(p, q) for p in s for q in t)


# ----------------------------------------------------------------- polygons

def poly_area(pts) -> float:
    s = 0
    for (x1, y1), (x2, y2) in _edges(pts):
        s += x1 * y2 - x2 * y1
    return s / 2


def inset_convex(pts: Sequence[Pt], d: float) -> list[Pt]:
    """Move every edge of a convex polygon inward by d (d may be 0)."""
    if d == 0:
        return list(pts)
    pts = list(pts)
    if poly_area(pts) < 0:      # make CCW in math sense (Y up) for the normals below
        pts.reverse()
    lines = []
    for a, b in _edges(pts):
        dx, dy = b[0] - a[0], b[1] - a[1]
        L = math.hypot(dx, dy)
        if L == 0:
            continue
        nx, ny = -dy / L, dx / L         # inward normal for CCW polygon
        lines.append(((a[0] + nx * d, a[1] + ny * d), (dx, dy)))
    out = []
    for i in range(len(lines)):
        (p1, d1), (p2, d2) = lines[i - 1], lines[i]
        den = d1[0] * d2[1] - d1[1] * d2[0]
        if abs(den) < 1e-12:
            out.append((int(round(p2[0])), int(round(p2[1]))))
            continue
        t = ((p2[0] - p1[0]) * d2[1] - (p2[1] - p1[1]) * d2[0]) / den
        out.append((int(round(p1[0] + d1[0] * t)), int(round(p1[1] + d1[1] * t))))
    return out


def arc_points(start: Pt, mid: Pt, end: Pt, max_error: int) -> list[Pt]:
    """Points along a 3-point arc (inclusive) with chord error <= max_error."""
    return arc_points_ex(start, mid, end, max_error)[0]


def arc_points_ex(start: Pt, mid: Pt, end: Pt, max_error: int) -> tuple[list[Pt], int]:
    """Arc points plus ``sag``: the largest distance between the true arc and
    the chords (rounded up, +2 nm for vertex rounding). Growing an obstacle by
    ``sag`` makes the chord approximation contain the true shape."""
    (x1, y1), (x2, y2), (x3, y3) = start, mid, end
    d = 2 * (x1 * (y2 - y3) + x2 * (y3 - y1) + x3 * (y1 - y2))
    if d == 0:
        return [start, end], 0
    ux = ((x1 * x1 + y1 * y1) * (y2 - y3) + (x2 * x2 + y2 * y2) * (y3 - y1) + (x3 * x3 + y3 * y3) * (y1 - y2)) / d
    uy = ((x1 * x1 + y1 * y1) * (x3 - x2) + (x2 * x2 + y2 * y2) * (x1 - x3) + (x3 * x3 + y3 * y3) * (x2 - x1)) / d
    r = math.hypot(x1 - ux, y1 - uy)
    a1 = math.atan2(y1 - uy, x1 - ux)
    a2 = math.atan2(y2 - uy, x2 - ux)
    a3 = math.atan2(y3 - uy, x3 - ux)
    # sweep from a1 to a3 through a2
    def norm(a):
        return a % (2 * math.pi)
    s12 = norm(a2 - a1)
    s13 = norm(a3 - a1)
    sweep = s13 if s12 <= s13 else s13 - 2 * math.pi
    return circle_points_ex((ux, uy), r, a1, sweep, max_error, endpoints=(start, end))


def circle_points(c, r, a0, sweep, max_error, endpoints=None) -> list[Pt]:
    return circle_points_ex(c, r, a0, sweep, max_error, endpoints)[0]


def circle_points_ex(c, r, a0, sweep, max_error, endpoints=None) -> tuple[list[Pt], int]:
    if r <= max_error:
        n = max(1, int(math.ceil(abs(sweep) / (math.pi / 2))))
    else:
        step = 2 * math.acos(max(-1.0, 1 - max_error / r))
        n = max(1, int(math.ceil(abs(sweep) / step)))
    pts = [(int(round(c[0] + r * math.cos(a0 + sweep * i / n))),
            int(round(c[1] + r * math.sin(a0 + sweep * i / n)))) for i in range(n + 1)]
    if endpoints:
        pts[0], pts[-1] = endpoints
    sag = int(math.ceil(r * (1 - math.cos(abs(sweep) / n / 2)))) + 2   # + vertex rounding
    return pts, sag


def oct_dist(a: Pt, b: Pt) -> float:
    """Octilinear (0/45/90 degree) distance."""
    dx, dy = abs(a[0] - b[0]), abs(a[1] - b[1])
    return max(dx, dy) + (math.sqrt(2) - 1) * min(dx, dy)


def mst_length(points: Sequence[Pt], metric=oct_dist) -> float:
    """Prim's MST length (O(n^2), fine for net pin counts)."""
    n = len(points)
    if n < 2:
        return 0.0
    best = [math.inf] * n
    used = [False] * n
    best[0] = 0.0
    total = 0.0
    for _ in range(n):
        i = min((k for k in range(n) if not used[k]), key=lambda k: best[k])
        used[i] = True
        total += best[i]
        for k in range(n):
            if not used[k]:
                d = metric(points[i], points[k])
                if d < best[k]:
                    best[k] = d
    return total


# ----------------------------------------------------------------- outline

def chain_segments(segs: list[tuple[Pt, Pt]], tol: int) -> list[list[Pt]]:
    """Join loose segments into closed loops (endpoints matched within tol)."""
    return chain_segments_ex(segs, tol)[0]


def chain_segments_ex(segs: list[tuple[Pt, Pt]], tol: int) -> tuple[list[list[Pt]], list[list[Pt]]]:
    """Closed loops, plus the chains that could not be closed."""
    remaining = list(segs)
    loops, open_chains = [], []

    def close(p, q):
        return abs(p[0] - q[0]) <= tol and abs(p[1] - q[1]) <= tol

    while remaining:
        a, b = remaining.pop(0)
        loop = [a, b]
        progressed = True
        while progressed and not close(loop[0], loop[-1]):
            progressed = False
            for i, (c, d) in enumerate(remaining):
                if close(loop[-1], c):
                    loop.append(d)
                elif close(loop[-1], d):
                    loop.append(c)
                else:
                    continue
                remaining.pop(i)
                progressed = True
                break
        if close(loop[0], loop[-1]) and len(loop) > 3:
            loops.append(loop[:-1])
        else:
            open_chains.append(loop)
    return loops, open_chains


def line_intervals_in_polys(polys: list[list[Pt]], axis: int, c: float) -> list[tuple[float, float]]:
    """Intervals of the line {axis-coordinate == c} lying inside the polygons
    (even-odd over all loops, so cutouts are excluded)."""
    hits = []
    o = 1 - axis
    for pts in polys:
        for a, b in _edges(pts):
            if (a[axis] > c) != (b[axis] > c):
                t = (c - a[axis]) / (b[axis] - a[axis])
                hits.append(a[o] + t * (b[o] - a[o]))
    hits.sort()
    return [(hits[i], hits[i + 1]) for i in range(0, len(hits) - 1, 2)]
