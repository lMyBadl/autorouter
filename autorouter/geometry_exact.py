"""Exact clearance predicates on integer nanometres.

Every question the router must answer for legality is "is the gap between
these two shapes at least G?". Here each one is answered with integer
arithmetic only (Python ints do not overflow), so a gap of exactly G passes
and a gap 1 nm short fails, with no rounding either way. The float distance
functions in ``geometry`` stay as references and for reporting.

Conventions: points are (int, int); a Capsule is a segment a-b dilated by r;
an RPoly is a simple polygon dilated by r (r = 0 for a sharp polygon).
"""

from __future__ import annotations

from fractions import Fraction

from .geometry import Capsule, RPoly

Pt = tuple[int, int]


def _sub(a: Pt, b: Pt) -> tuple[int, int]:
    return a[0] - b[0], a[1] - b[1]


def _dot(u, v) -> int:
    return u[0] * v[0] + u[1] * v[1]


def _cross(u, v) -> int:
    return u[0] * v[1] - u[1] * v[0]


def orient(a: Pt, b: Pt, c: Pt) -> int:
    """Sign of the turn a -> b -> c: 1 left (counter-clockwise in y-up), -1 right, 0 collinear."""
    x = _cross(_sub(b, a), _sub(c, a))
    return (x > 0) - (x < 0)


def _on_segment(a: Pt, b: Pt, p: Pt) -> bool:
    """p collinear with a-b and within its bounding box."""
    return (min(a[0], b[0]) <= p[0] <= max(a[0], b[0])
            and min(a[1], b[1]) <= p[1] <= max(a[1], b[1]))


def segments_intersect(a: Pt, b: Pt, c: Pt, d: Pt) -> bool:
    """Closed segments a-b and c-d share at least one point."""
    o1, o2, o3, o4 = orient(a, b, c), orient(a, b, d), orient(c, d, a), orient(c, d, b)
    if o1 != o2 and o3 != o4:
        return True
    return ((o1 == 0 and _on_segment(a, b, c)) or (o2 == 0 and _on_segment(a, b, d))
            or (o3 == 0 and _on_segment(c, d, a)) or (o4 == 0 and _on_segment(c, d, b)))


def point_seg_dist_ge(p: Pt, a: Pt, b: Pt, g: int) -> bool:
    """dist(p, segment a-b) >= g, exactly. ``g`` may be 0 or negative."""
    if g <= 0:
        return True
    ab, ap = _sub(b, a), _sub(p, a)
    t = _dot(ap, ab)
    if t <= 0:
        return _dot(ap, ap) >= g * g
    ll = _dot(ab, ab)
    if t >= ll:
        bp = _sub(p, b)
        return _dot(bp, bp) >= g * g
    c = _cross(ab, ap)
    return c * c >= g * g * ll


def seg_seg_dist_ge(a: Pt, b: Pt, c: Pt, d: Pt, g: int) -> bool:
    """dist(segment a-b, segment c-d) >= g, exactly."""
    if g <= 0:
        return True
    if segments_intersect(a, b, c, d):
        return False
    # Disjoint segments: the minimum is at an endpoint of one of them.
    return (point_seg_dist_ge(a, c, d, g) and point_seg_dist_ge(b, c, d, g)
            and point_seg_dist_ge(c, a, b, g) and point_seg_dist_ge(d, a, b, g))


def point_in_polygon(p: Pt, poly) -> int:
    """1 strictly inside, 0 on the boundary, -1 outside (even-odd, exact)."""
    n = len(poly)
    inside = False
    for i in range(n):
        a, b = poly[i], poly[(i + 1) % n]
        if orient(a, b, p) == 0 and _on_segment(a, b, p):
            return 0
        if (a[1] > p[1]) != (b[1] > p[1]):
            # crossing x compared exactly: x_cross > p.x  <=>  sign test
            num = _cross(_sub(b, a), _sub(p, a))
            if (num > 0) == (b[1] > a[1]):
                inside = not inside
    return 1 if inside else -1


def _poly_edges(poly):
    n = len(poly)
    return [(poly[i], poly[(i + 1) % n]) for i in range(n)]


def capsule_capsule_clear(c1: Capsule, c2: Capsule, gap: int) -> bool:
    """Copper of c1 and c2 at least ``gap`` apart."""
    return seg_seg_dist_ge(c1.a, c1.b, c2.a, c2.b, c1.r + c2.r + gap)


def capsule_poly_clear(c: Capsule, poly: RPoly, gap: int) -> bool:
    """Copper of a capsule and a (dilated) polygon at least ``gap`` apart."""
    g = c.r + poly.r + gap
    pts = poly.pts
    if len(pts) == 1:
        return point_seg_dist_ge(pts[0], c.a, c.b, g)
    if len(pts) == 2:
        return seg_seg_dist_ge(c.a, c.b, pts[0], pts[1], g)
    if g > 0 and point_in_polygon(c.a, pts) >= 0:
        return False                      # segment starts inside or on the polygon
    if g <= 0:
        return True
    return all(seg_seg_dist_ge(c.a, c.b, e0, e1, g) for e0, e1 in _poly_edges(pts))


def poly_poly_clear(p: RPoly, q: RPoly, gap: int) -> bool:
    g = p.r + q.r + gap
    if g <= 0:
        return True
    if len(p.pts) <= 2:
        a = p.pts[0]
        b = p.pts[-1]
        return capsule_poly_clear(Capsule(a, b, p.r), q, gap)
    if len(q.pts) <= 2:
        return poly_poly_clear(q, p, gap)
    if point_in_polygon(p.pts[0], q.pts) >= 0 or point_in_polygon(q.pts[0], p.pts) >= 0:
        return False
    return all(seg_seg_dist_ge(a0, a1, b0, b1, g)
               for a0, a1 in _poly_edges(p.pts) for b0, b1 in _poly_edges(q.pts))


def prim_clear(p, q, gap: int) -> bool:
    """Two primitives' copper at least ``gap`` apart, exactly."""
    if isinstance(p, Capsule) and isinstance(q, Capsule):
        return capsule_capsule_clear(p, q, gap)
    if isinstance(p, Capsule):
        return capsule_poly_clear(p, q, gap)
    if isinstance(q, Capsule):
        return capsule_poly_clear(q, p, gap)
    return poly_poly_clear(p, q, gap)


def shape_clear(s1, s2, gap: int) -> bool:
    """Every primitive of shape s1 at least ``gap`` from every primitive of s2."""
    return all(prim_clear(p, q, gap) for p in s1 for q in s2)


def _strictly_inside_both(pt, p: RPoly, q: RPoly) -> bool:
    return point_in_polygon(pt, p.pts) == 1 and point_in_polygon(pt, q.pts) == 1


def prim_overlap(p, q) -> bool:
    """Interiors of two primitives intersect (touching is not overlap), exactly.

    With rounded or round copper this is "closer than the radius sum"; two sharp
    polygons overlap when an edge crosses properly or a vertex, edge midpoint
    or centroid of one lies strictly inside both."""
    rp = p.r
    rq = q.r
    if rp + rq > 0:
        return not prim_clear(p, q, 0)
    if isinstance(p, Capsule) or isinstance(q, Capsule) or len(p.pts) < 3 or len(q.pts) < 3:
        return False                      # zero-width copper has no interior
    for a0, a1 in _poly_edges(p.pts):
        for b0, b1 in _poly_edges(q.pts):
            o1, o2 = orient(a0, a1, b0), orient(a0, a1, b1)
            o3, o4 = orient(b0, b1, a0), orient(b0, b1, a1)
            if o1 * o2 < 0 and o3 * o4 < 0:
                return True
    for poly in (p, q):
        pts = poly.pts
        n = len(pts)
        cands = list(pts) + [(Fraction(pts[i][0] + pts[(i + 1) % n][0], 2),
                              Fraction(pts[i][1] + pts[(i + 1) % n][1], 2)) for i in range(n)]
        cands.append((Fraction(sum(x for x, _ in pts), n), Fraction(sum(y for _, y in pts), n)))
        if any(_strictly_inside_both(c, p, q) for c in cands):
            return True
    return False


def shapes_overlap(s1, s2) -> bool:
    """Some primitive of s1 overlaps some primitive of s2 (strictly)."""
    return any(prim_overlap(p, q) for p in s1 for q in s2)


def point_dist2(a: Pt, b: Pt) -> int:
    d = _sub(a, b)
    return _dot(d, d)
