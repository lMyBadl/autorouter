"""Integer-exact clearance predicates: exact at the boundary, and agreeing
with the float reference everywhere the float answer is unambiguous."""

import random
import unittest

from tests import ROOT  # noqa: F401
from autorouter.geometry import Capsule, RPoly, dist_point_seg, dist_prim_prim, dist_seg_seg
from autorouter.geometry_exact import (point_in_polygon, point_seg_dist_ge, prim_clear,
                                       prim_overlap, seg_seg_dist_ge, segments_intersect)

BIG = 10 ** 9      # 1 m in nm


class BoundaryTests(unittest.TestCase):
    def test_point_segment_exact(self):
        # perpendicular foot inside a 1 m segment, 7 nm away
        self.assertTrue(point_seg_dist_ge((BIG // 2, 7), (0, 0), (BIG, 0), 7))
        self.assertFalse(point_seg_dist_ge((BIG // 2, 7), (0, 0), (BIG, 0), 8))
        # 3-4-5 off a diagonal segment, far from the origin
        o = (BIG, -BIG)
        a = o
        b = (o[0] + 4_000_000, o[1] + 3_000_000)
        p = (o[0] + 2 * 4_000 - 3_000 * 1000, o[1] + 2 * 3_000 + 4_000 * 1000)   # 5 mm off the line
        self.assertTrue(point_seg_dist_ge(p, a, b, 5_000_000))
        self.assertFalse(point_seg_dist_ge(p, a, b, 5_000_001))
        # beyond the ends: distance to the end point
        self.assertTrue(point_seg_dist_ge((-3000, -4000), (0, 0), (BIG, 0), 5000))
        self.assertFalse(point_seg_dist_ge((-3000, -4000), (0, 0), (BIG, 0), 5001))
        # degenerate segment
        self.assertTrue(point_seg_dist_ge((3000, 4000), (0, 0), (0, 0), 5000))
        self.assertFalse(point_seg_dist_ge((3000, 4000), (0, 0), (0, 0), 5001))

    def test_tracks_at_exact_minimum_pitch(self):
        # two 0.2 mm tracks with 0.2 mm clearance: centre lines 0.4 mm apart pass,
        # 1 nm closer fails; straight and 45 degrees (3-4-5 scaled diagonal)
        t1 = Capsule((0, 0), (10_000_000, 0), 100_000)
        self.assertTrue(prim_clear(t1, Capsule((0, 400_000), (10_000_000, 400_000), 100_000), 200_000))
        self.assertFalse(prim_clear(t1, Capsule((0, 399_999), (10_000_000, 399_999), 100_000), 200_000))
        d1 = Capsule((0, 0), (4_000_000, 3_000_000), 100_000)
        off = (-240_000, 320_000)       # 0.4 mm along the normal (-3, 4)/5
        d2 = Capsule(off, (4_000_000 + off[0], 3_000_000 + off[1]), 100_000)
        self.assertTrue(prim_clear(d1, d2, 200_000))
        self.assertFalse(prim_clear(d1, d2, 200_001))

    def test_polygon_corner_and_inside(self):
        pad = RPoly(((0, 0), (1_000_000, 0), (1_000_000, 500_000), (0, 500_000)), 0)
        self.assertTrue(prim_clear(pad, Capsule((-3000, -4000), (-3000, -4000), 0), 5000))
        self.assertFalse(prim_clear(pad, Capsule((-3000, -4000), (-3000, -4000), 0), 5001))
        inside = Capsule((100_000, 100_000), (200_000, 100_000), 10_000)
        self.assertFalse(prim_clear(pad, inside, 0))           # wholly inside: not clear
        rounded = RPoly(pad.pts, 50_000)                        # roundrect-style dilation
        self.assertTrue(prim_clear(rounded, Capsule((-30_000, -40_000), (-30_000, -40_000), 0), 0))
        self.assertTrue(prim_clear(rounded, Capsule((-60_000, -80_000), (-60_000, -80_000), 0), 50_000))
        self.assertFalse(prim_clear(rounded, Capsule((-60_000, -80_000), (-60_000, -80_000), 0), 50_001))

    def test_point_in_polygon_boundary(self):
        sq = [(0, 0), (10, 0), (10, 10), (0, 10)]
        self.assertEqual(point_in_polygon((5, 5), sq), 1)
        self.assertEqual(point_in_polygon((10, 5), sq), 0)
        self.assertEqual(point_in_polygon((0, 0), sq), 0)
        self.assertEqual(point_in_polygon((11, 5), sq), -1)
        concave = [(0, 0), (10, 0), (10, 10), (5, 3), (0, 10)]
        self.assertEqual(point_in_polygon((5, 6), concave), -1)
        self.assertEqual(point_in_polygon((5, 2), concave), 1)

    def test_touching_segments_intersect(self):
        self.assertTrue(segments_intersect((0, 0), (10, 0), (10, 0), (20, 5)))
        self.assertTrue(segments_intersect((0, 0), (10, 0), (5, 0), (7, 0)))     # collinear overlap
        self.assertFalse(segments_intersect((0, 0), (10, 0), (11, 0), (20, 0)))  # collinear apart
        self.assertFalse(seg_seg_dist_ge((0, 0), (10, 0), (10, 0), (20, 5), 1))


def _three_point_arc(s, m, e, n=64):
    """Points on the arc KiCad means by (start, mid, end): the circle through
    the three integer points, centre computed exactly."""
    import math
    from fractions import Fraction as F
    (x1, y1), (x2, y2), (x3, y3) = s, m, e
    d = 2 * (x1 * (y2 - y3) + x2 * (y3 - y1) + x3 * (y1 - y2))
    cx = float(F((x1 * x1 + y1 * y1) * (y2 - y3) + (x2 * x2 + y2 * y2) * (y3 - y1)
                 + (x3 * x3 + y3 * y3) * (y1 - y2), d))
    cy = float(F((x1 * x1 + y1 * y1) * (x3 - x2) + (x2 * x2 + y2 * y2) * (x1 - x3)
                 + (x3 * x3 + y3 * y3) * (x2 - x1), d))
    r = math.hypot(x1 - cx, y1 - cy)
    a1, a2, a3 = (math.atan2(p[1] - cy, p[0] - cx) for p in (s, m, e))
    s12, s13 = (a2 - a1) % (2 * math.pi), (a3 - a1) % (2 * math.pi)
    sweep = s13 if s12 <= s13 else s13 - 2 * math.pi
    return [(cx + r * math.cos(a1 + sweep * i / n), cy + r * math.sin(a1 + sweep * i / n))
            for i in range(n + 1)]


class OverlapTests(unittest.TestCase):
    """Strict overlap (KiCad's "connected" test for flashing): touching is not
    overlapping, any shared interior is."""

    def test_round_shapes(self):
        a = Capsule((0, 0), (0, 0), 500)
        self.assertFalse(prim_overlap(a, Capsule((1000, 0), (1000, 0), 500)))     # touch
        self.assertTrue(prim_overlap(a, Capsule((999, 0), (999, 0), 500)))
        self.assertTrue(prim_overlap(a, Capsule((0, 0), (0, 0), 1)))              # inside

    def test_sharp_polygons(self):
        sq = RPoly(((0, 0), (10, 0), (10, 10), (0, 10)))
        self.assertTrue(prim_overlap(sq, sq))                                     # identical
        self.assertFalse(prim_overlap(sq, RPoly(((10, 0), (20, 0), (20, 10), (10, 10)))))  # edge
        self.assertFalse(prim_overlap(sq, RPoly(((10, 10), (20, 10), (20, 20), (10, 20)))))  # corner
        self.assertTrue(prim_overlap(sq, RPoly(((0, 0), (5, 0), (5, 5), (0, 5)))))   # inside, shared edges
        self.assertTrue(prim_overlap(sq, RPoly(((9, 2), (20, 2), (20, 4), (9, 4)))))  # crossing
        self.assertTrue(prim_overlap(sq, RPoly(((-5, 4), (15, 4), (15, 6), (-5, 6)))))  # bar through

    def test_sharp_polygon_and_round_shape(self):
        sq = RPoly(((0, 0), (10, 0), (10, 10), (0, 10)))
        self.assertFalse(prim_overlap(sq, Capsule((13, 5), (13, 5), 3)))
        self.assertTrue(prim_overlap(sq, Capsule((12, 5), (12, 5), 3)))
        self.assertTrue(prim_overlap(sq, Capsule((5, 5), (5, 5), 1)))


class ArcSagTests(unittest.TestCase):
    def test_chords_grown_by_sag_contain_the_true_arc(self):
        import math
        from autorouter.geometry import arc_points_ex, circle_points_ex
        rng = random.Random(3)
        for _ in range(400):
            c = (rng.randint(-10 ** 8, 10 ** 8), rng.randint(-10 ** 8, 10 ** 8))
            r = rng.choice([rng.randint(10_000, 500_000), rng.randint(500_000, 50_000_000)])
            a0 = rng.uniform(0, 2 * math.pi)
            sweep = rng.choice([-1, 1]) * rng.uniform(0.05, 2 * math.pi - 0.05)
            err = rng.choice([1000, 5000, 10000])
            on = lambda t: (int(round(c[0] + r * math.cos(a0 + sweep * t))),
                            int(round(c[1] + r * math.sin(a0 + sweep * t))))
            s, m, e = on(0), on(0.5), on(1)
            pts, sag = arc_points_ex(s, m, e, err)
            self.assertLessEqual(sag, err + 3)
            for q in _three_point_arc(s, m, e):
                d = min(dist_point_seg(q, a, b) for a, b in zip(pts, pts[1:]))
                self.assertLessEqual(d, sag, (s, m, e, err))
            cpts, csag = circle_points_ex(c, r, 0, 2 * math.pi, err)
            for i in range(60):
                t = 2 * math.pi * i / 60
                q = (c[0] + r * math.cos(t), c[1] + r * math.sin(t))
                d = min(dist_point_seg(q, a, b) for a, b in zip(cpts, cpts[1:]))
                self.assertLessEqual(d, csag)


class FloatAgreementTests(unittest.TestCase):
    def test_random_against_float_reference(self):
        rng = random.Random(5)

        def pt(scale):
            return (rng.randint(-scale, scale), rng.randint(-scale, scale))
        n = 0
        for _ in range(20_000):
            scale = rng.choice([1000, 10 ** 6, 10 ** 8])
            a, b, c, d = pt(scale), pt(scale), pt(scale), pt(scale)
            g = rng.randint(0, scale)
            ref = dist_seg_seg(a, b, c, d)
            if abs(ref - g) > 1e-6 * max(1, scale):
                self.assertEqual(seg_seg_dist_ge(a, b, c, d, g), ref >= g, (a, b, c, d, g, ref))
                n += 1
            ref = dist_point_seg(a, c, d)
            if abs(ref - g) > 1e-6 * max(1, scale):
                self.assertEqual(point_seg_dist_ge(a, c, d, g), ref >= g)
        self.assertGreater(n, 19_000)

    def test_random_prims_against_float_reference(self):
        rng = random.Random(9)
        for _ in range(3000):
            s = 10 ** 6
            pts = tuple((rng.randint(-s, s), rng.randint(-s, s)) for _ in range(rng.choice([3, 4, 5])))
            poly = RPoly(pts, rng.choice([0, rng.randint(0, s // 10)]))
            cap = Capsule((rng.randint(-2 * s, 2 * s), rng.randint(-2 * s, 2 * s)),
                          (rng.randint(-2 * s, 2 * s), rng.randint(-2 * s, 2 * s)), rng.randint(0, s // 10))
            g = rng.randint(0, s // 2)
            ref = dist_prim_prim(cap, poly)
            if abs(ref - g) > 1:
                self.assertEqual(prim_clear(cap, poly, g), ref >= g, (cap, poly, g, ref))


if __name__ == "__main__":
    unittest.main()
