"""Feasibility bound: capacity per free stretch, demand at minimum width."""

import unittest

from tests import ROOT  # noqa: F401
from autorouter.geometry import Capsule, RPoly, mm
from autorouter.io.kicad_pro import parse_project
from autorouter.metrics import feasibility_bound, line_capacity
from autorouter.model import Board, CopperLayer, EdgeShape, Pad, Track

MM = 1_000_000


def rect(x0, y0, x1, y1):
    return [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]


def max_tracks(stretch_raw: int, gap_l: int, gap_r: int, w: int, c: int) -> int:
    """Most tracks of width w, spaced >= c, that fit between two boundaries
    stretch_raw apart needing gaps gap_l and gap_r (brute force)."""
    k = 0
    while (k + 1) * w + k * c + gap_l + gap_r <= stretch_raw:
        k += 1
    return k


class LineCapacityTests(unittest.TestCase):
    def test_two_free_stretches(self):
        # Board 0..9 mm, edge gap 0.5 mm; a 1 mm pad at x 4..5 on the line y=5,
        # gap 0.2 mm. Stretches 0.5..3.8 and 5.2..8.5: each 3.3 + 0.2 = 3.5 mm.
        loops = [rect(0, 0, 9 * MM, 10 * MM)]
        pad = RPoly(tuple(rect(4 * MM, 4 * MM, 5 * MM, 6 * MM)))
        cap = line_capacity(1, 5 * MM, loops, [(pad, 200_000)], [], 500_000, 200_000)
        self.assertAlmostEqual(cap / MM, 7.0, places=6)

    def test_capacity_matches_brute_force_packing(self):
        # The stretch formula must agree with packing tracks one by one.
        loops = [rect(0, 0, 9 * MM, 10 * MM)]
        pad = RPoly(tuple(rect(4 * MM, 4 * MM, 5 * MM, 6 * MM)))
        c = 200_000
        for w in (100_000, 150_000, 250_000, 400_000):
            per = line_capacity(1, 5 * MM, loops, [(pad, c)], [], 500_000, c) / 2
            fit_formula = int(per // (w + c))
            fit_brute = max_tracks(4 * MM, 500_000, c, w, c)     # edge at 0, pad at 4 mm
            self.assertEqual(fit_formula, fit_brute, w)

    def test_dip_row_gap(self):
        # 2.54 mm pitch, 1.6 mm round pads, cmin 0.2: 0.94 - 2*0.2 + 0.2 = 0.74 mm.
        pads = [(Capsule((x, 5 * MM), (x, 5 * MM), 800_000), 200_000)
                for x in (5 * MM, 7_540_000)]
        loops = [rect(5 * MM, 0, 7_540_000, 10 * MM)]
        cap = line_capacity(1, 5 * MM, loops, pads, [], 0, 200_000)
        self.assertAlmostEqual(cap / MM, 0.74, places=6)
        # Two 0.15 mm tracks (0.7 mm of demand) do fit in 0.94 mm: 0.3 + 3*0.2 = 0.9.
        self.assertEqual(max_tracks(940_000, 200_000, 200_000, 150_000, 200_000), 2)

    def test_dip_row_total(self):
        xs = [5 * MM + i * 2_540_000 for i in range(4)]
        pads = [(Capsule((x, 5 * MM), (x, 5 * MM), 800_000), 200_000) for x in xs]
        loops = [rect(0, 0, 20 * MM, 10 * MM)]
        cap = line_capacity(1, 5 * MM, loops, pads, [], 500_000, 200_000)
        # 0.5..4.0 -> 3.7, three gaps of 0.74, 13.62..19.5 -> 6.08
        self.assertAlmostEqual(cap / MM, 3.7 + 3 * 0.74 + 6.08, places=6)

    def test_keepout_blocks_without_gap(self):
        loops = [rect(0, 0, 10 * MM, 10 * MM)]
        keep = [[rect(4 * MM, 0, 6 * MM, 10 * MM)]]
        cap = line_capacity(1, 5 * MM, loops, [], keep, 0, 200_000)
        self.assertAlmostEqual(cap / MM, 4.2 + 4.2, places=6)


def _board(locked=False):
    b = Board("x", 20260206, [CopperLayer(0, "F.Cu", "signal", 0), CopperLayer(2, "B.Cu", "signal", 1)])
    b.edges = [EdgeShape("rect", rect(0, 0, 9 * MM, 10 * MM), 100_000, closed=True)]
    for y, num in ((2 * MM, "1"), (8 * MM, "2")):
        shp = (Capsule((2 * MM, y), (2 * MM, y), 300_000),)
        b.pads.append(Pad("U1", num, "smd", "A", (2 * MM, y), 0, ["F.Cu"], {"F.Cu": shp}))
    if locked:
        b.tracks.append(Track((2 * MM, 2 * MM), (2 * MM, 8 * MM), 250_000, "F.Cu", "A", locked=True))
    b.nets = ["A"]
    return b


def _proj():
    return parse_project({
        "net_settings": {"classes": [{"name": "Default", "priority": 2147483647, "clearance": 0.2,
                                      "track_width": 0.25, "via_diameter": 0.6, "via_drill": 0.3}]},
        "board": {"design_settings": {"rules": {"min_clearance": 0.2, "min_track_width": 0.15,
                                                "min_copper_edge_clearance": 0.5}}},
    })


class FeasibilityBoundTests(unittest.TestCase):
    def test_demand_uses_minimum_width(self):
        from autorouter.rules import Rules
        b = _board()
        f = feasibility_bound(b, Rules(b, _proj()))
        cut = next(c for c in f.cuts if c.axis == "y" and abs(c.pos_mm - 5) < 1e-9)
        self.assertAlmostEqual(cut.demand_mm, 0.15 + 0.2)          # board min width, not 0.25
        self.assertAlmostEqual(cut.capacity_mm, 2 * (8.0 + 0.2))   # two layers, one stretch each

    def test_net_with_locked_copper_across_line_is_not_demand(self):
        from autorouter.rules import Rules
        b = _board(locked=True)
        f = feasibility_bound(b, Rules(b, _proj()))
        self.assertFalse([c for c in f.cuts if c.axis == "y" and abs(c.pos_mm - 5) < 1e-9])


    def test_rule_area_keepout_through_the_whole_pipeline(self):
        """A track keepout removes its stretch of the cut line on its layer only."""
        from autorouter.model import KeepoutFlags, Zone
        from autorouter.rules import Rules
        b = _board()
        b.zones.append(Zone(None, ["F.Cu"], [rect(3 * MM, 0, 5 * MM, 10 * MM)],
                            keepout=KeepoutFlags(tracks=True)))
        f = feasibility_bound(b, Rules(b, _proj()))
        cut = next(c for c in f.cuts if c.axis == "y" and abs(c.pos_mm - 5) < 1e-9)
        # F.Cu: 0.5..3 and 5..8.5 (gap 0 at the keepout) -> 2.5 + 0.2 + 3.5 + 0.2; B.Cu: 8.0 + 0.2
        self.assertAlmostEqual(cut.capacity_mm, (2.5 + 0.2) + (3.5 + 0.2) + (8.0 + 0.2))

if __name__ == "__main__":
    unittest.main()
