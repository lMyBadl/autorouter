import math
import unittest

from tests import ROOT  # noqa: F401  (sets sys.path)
from autorouter.geometry import (Capsule, RPoly, arc_points, chain_segments, dist_point_seg,
                                 dist_prim_prim, dist_seg_seg, inset_convex, mm, mst_length,
                                 oct_dist, place, rotate, signed_dist_point_shape)
from autorouter.io.sexpr import Node, Sym, dumps, parse


class SExprTests(unittest.TestCase):
    def test_parse_atoms_strings_and_spans(self):
        text = '(a (b 1 "two words") (c "esc\\"aped"))'
        n = parse(text)
        self.assertEqual(n.head, "a")
        b = n.get("b")
        self.assertIsInstance(b[1], Sym)
        self.assertNotIsInstance(b[2], Sym)
        self.assertEqual(b[2], "two words")
        self.assertEqual(n.get("c")[1], 'esc"aped')
        self.assertEqual(text[slice(*b.span)], '(b 1 "two words")')

    def test_value_and_flag(self):
        n = parse("(seg (locked yes) (width 0.2) (hide))")
        self.assertTrue(n.flag("locked"))
        self.assertTrue(n.flag("hide"))
        self.assertFalse(n.flag("missing"))
        self.assertEqual(n.value("width"), "0.2")

    def test_dumps_roundtrip(self):
        n = parse('(segment (start 1 2) (end 3 4) (net "VCC"))')
        again = parse(dumps(n))
        self.assertEqual(again, n)

    def test_unbalanced(self):
        with self.assertRaises(ValueError):
            parse("(a (b)")

    def test_trailing_content_is_an_error(self):
        # An early ')' must not silently end the file and drop what follows.
        with self.assertRaises(ValueError):
            parse("(a (b)) (c)")
        with self.assertRaises(ValueError):
            parse("(a (b))) (c)")
        self.assertEqual(parse("  (a (b))  \n\t").head, "a")


class GeometryTests(unittest.TestCase):
    def test_rotation_matches_kicad(self):
        # KiCad: +90 deg turns (1, 0) to (0, -1) (Y down, counter-clockwise on screen)
        self.assertEqual(rotate(1, 0, 90), (0, -1))
        self.assertEqual(rotate(1, 0, -90), (0, 1))
        x, y = rotate(1, 0, 45)
        self.assertAlmostEqual(x, math.sqrt(0.5))
        self.assertAlmostEqual(y, -math.sqrt(0.5))
        self.assertEqual(place((1000, 0), (5000, 5000), 180), (4000, 5000))

    def test_distances(self):
        self.assertEqual(dist_point_seg((0, 5), (-10, 0), (10, 0)), 5)
        self.assertEqual(dist_point_seg((13, 4), (0, 0), (10, 0)), 5)
        self.assertEqual(dist_seg_seg((0, 0), (10, 10), (0, 10), (10, 0)), 0)
        self.assertEqual(dist_seg_seg((0, 0), (10, 0), (0, 3), (10, 3)), 3)
        a = Capsule((0, 0), (10, 0), 1)
        b = Capsule((0, 5), (10, 5), 1)
        self.assertEqual(dist_prim_prim(a, b), 3)
        sq = RPoly(((0, 0), (10, 0), (10, 10), (0, 10)), 2)
        self.assertAlmostEqual(signed_dist_point_shape((15, 5), [sq]), 3)
        self.assertAlmostEqual(signed_dist_point_shape((5, 5), [sq]), -7)

    def test_inset_convex(self):
        pts = inset_convex([(0, 0), (100, 0), (100, 100), (0, 100)], 10)
        self.assertEqual(sorted(pts), sorted([(10, 10), (90, 10), (90, 90), (10, 90)]))

    def test_arc_points_error(self):
        r = 1_000_000
        pts = arc_points((r, 0), (0, r), (-r, 0), 5000)
        self.assertEqual(pts[0], (r, 0))
        self.assertEqual(pts[-1], (-r, 0))
        for a, b in zip(pts, pts[1:]):
            mx, my = (a[0] + b[0]) / 2, (a[1] + b[1]) / 2
            self.assertLessEqual(r - math.hypot(mx, my), 5000 + 2)

    def test_chain_and_metrics(self):
        segs = [((0, 0), (10, 0)), ((10, 10), (10, 0)), ((10, 10), (0, 10)), ((0, 10), (0, 0))]
        loops = chain_segments(segs, 0)
        self.assertEqual(len(loops), 1)
        self.assertEqual(len(loops[0]), 4)
        self.assertAlmostEqual(oct_dist((0, 0), (10, 10)), 10 * math.sqrt(2))
        self.assertAlmostEqual(oct_dist((0, 0), (10, 0)), 10)
        self.assertAlmostEqual(mst_length([(0, 0), (10, 0), (20, 0)]), 20)
        self.assertEqual(mm("110.49"), 110_490_000)


if __name__ == "__main__":
    unittest.main()
