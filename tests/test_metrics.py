"""Feasibility bound: capacity per free stretch, demand at minimum width."""

import re
import unittest

from tests import ROOT  # noqa: F401
from autorouter.geometry import Capsule, RPoly, mm, signed_dist_point_shape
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


class ObstacleExcessTests(unittest.TestCase):
    """Capacity must stay an over-estimate: no obstacle may block more of a
    cut line than its true copper grown by its gap."""

    def _blocked(self, obst, axis, c):
        from autorouter.metrics import prim_section
        return sorted((a - g, b + g) for prim, g in obst for a, b in prim_section(prim, axis, c))

    def test_arc_track_blocks_only_where_the_arc_is(self):
        """A locked arc from (0, 0) to (10, 0) mm bulging to y = -3 mm meets
        the line y = 0 at its ends only; its chord would block all of it."""
        from autorouter.metrics import layer_obstacles
        from autorouter.rules import Rules
        b = _board()
        b.tracks.append(Track((0, 0), (10 * MM, 0), 200_000, "F.Cu", "B", locked=True, mid=(5 * MM, -3 * MM)))
        obst = layer_obstacles(b, Rules(b, _proj()), ["F.Cu"], 200_000)["F.Cu"]
        arc = [(p, g) for p, g in obst if isinstance(p, Capsule) and p.r == 100_000]
        self.assertGreater(len(arc), 4)
        blocked = self._blocked(arc, 1, 0)
        self.assertTrue(blocked)
        for a, b_ in blocked:     # near the ends only (the chord would block 0..10 mm)
            self.assertTrue(b_ <= MM or a >= 9 * MM, (a, b_))
        # and the copper is still all there: every point of the arc's band is in a capsule grown by its gap
        import math
        # the circle through (0,0), (5,-3), (10,0): centre (5, 2.6667), radius 5.6667 (mm);
        # the arc runs either side of straight down by asin(5 / 5.6667)
        cx, cy, r = 5 * MM, 8 / 3 * MM, 17 / 3 * MM
        half = math.asin(5 / (17 / 3))
        for k in range(51):
            ang = -math.pi / 2 + (2 * k / 50 - 1) * half
            for rr in (r - 100_000, r + 100_000):
                q = (cx + rr * math.cos(ang), cy + rr * math.sin(ang))
                self.assertTrue(any(signed_dist_point_shape(q, (p,)) <= g for p, g in arc), q)

    def test_text_and_curves(self):
        """Text (an estimate) is left out; a curve's chords block with their
        gap reduced by how far they may reach past the curve."""
        from autorouter.io.kicad_pcb import read_board
        from autorouter.metrics import layer_obstacles
        from autorouter.rules import Rules
        b, _ = read_board("""(kicad_pcb (version 20260206) (generator "pcbnew")
(layers (0 "F.Cu" signal) (2 "B.Cu" signal))
(gr_arc (start 0 0) (mid 5 -3) (end 10 0) (stroke (width 0.2) (type solid)) (layer "F.Cu") (uuid "a1"))
(gr_text "TEXT" (at 20 0 0) (layer "F.Cu") (uuid "t1") (effects (font (size 1 1) (thickness 0.15))))
(gr_line (start 30 0) (end 35 0) (stroke (width 0.2) (type solid)) (layer "F.Cu") (uuid "l1"))
)""")
        kinds = {g.kind: g for g in b.graphics}
        self.assertEqual((kinds["text"].excess, kinds["line"].excess), (None, 0))
        self.assertTrue(0 < kinds["arc"].excess <= 2 * (b.max_error + 2))
        obst = layer_obstacles(b, Rules(b, _proj()), ["F.Cu"], 200_000)["F.Cu"]
        gaps = {}
        for prim, g in obst:
            x = prim.bbox()[0]
            gaps.setdefault("line" if x >= 29 * MM else "text" if x >= 15 * MM else "arc", set()).add(g)
        self.assertNotIn("text", gaps)
        self.assertEqual(gaps["line"], {200_000 - 2})
        self.assertEqual(gaps["arc"], {200_000 - kinds["arc"].excess - 2})

    def test_no_obstacle_blocks_more_than_kicad_checks(self):
        """Each obstacle's gap is at most what KiCad's DRC keeps every new
        track and via from it (Rules.checked_clearance for copper,
        barrel_clearance for a plated hole where its item has no copper,
        hole_clearance for an NPTH hole), on a board whose rules go below
        its minimums; copper KiCad checks against no track or via blocks
        nothing, and the hole under it still blocks."""
        from autorouter.io.kicad_dru import parse_dru
        from autorouter.metrics import layer_obstacles
        from autorouter.model import Drill, Via
        from autorouter.rules import Rules
        names = ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"]
        dru = parse_dru("""(version 1)
(rule "c" (constraint clearance (min 0.09mm)) (condition "A.NetName == 'LOW'"))
(rule "h" (constraint hole_clearance (min 0.12mm)) (condition "A.NetName == 'LOW'"))
(rule "e" (constraint edge_clearance (min 0.3mm)) (condition "A.NetName == 'LOW'"))
(rule "vt" (constraint clearance (min 0.33mm)) (condition "A.Type == 'Via' && B.Type == 'Track'"))
(rule "hx" (constraint hole_clearance (min 0.4mm)) (condition "A.NetName == 'HX'"))
""")
        proj = parse_project({
            "net_settings": {"classes": [{"name": "Default", "priority": 2147483647, "clearance": 0.2,
                                          "track_width": 0.25, "via_diameter": 0.6, "via_drill": 0.3}]},
            "board": {"design_settings": {"rules": {"min_clearance": 0.15, "min_hole_clearance": 0.25,
                                                    "min_copper_edge_clearance": 0.5}}}})

        def pad(kind, layers, copper_item=True, own=None, drill=MM, size=1_200_000, ru=False):
            shp = (Capsule((0, 0), (0, 0), size // 2),)
            return Pad("U1", "1" if kind != "np_thru_hole" else "", kind, None, (0, 0), 0, layers,
                       {l: shp for l in names}, drill=None if kind == "smd" else Drill(drill, drill, kind != "np_thru_hole"),
                       local_clearance=own, pad_clearance=own, copper_item=copper_item, remove_unused_layers=ru)
        items = {
            "smd": pad("smd", ["F.Cu"]),
            "smd low override": pad("smd", ["F.Cu"], own=100_000),
            "pth": pad("thru_hole", list(names)),
            "pth, unused layers removed": pad("thru_hole", [], ru=True),
            "pth, ends kept": pad("thru_hole", ["F.Cu", "B.Cu"], ru=True),
            "npth bare": pad("np_thru_hole", [], copper_item=False, size=MM),
            "npth ring": pad("np_thru_hole", list(names)),
            "npth no copper item": pad("np_thru_hole", list(names), copper_item=False),
            "npth no copper item, override": pad("np_thru_hole", list(names), copper_item=False, own=350_000),
            "npth no copper item, low override": pad("np_thru_hole", list(names), copper_item=False, own=100_000),
            "via": Via((0, 0), 600_000, 300_000, ("F.Cu", "B.Cu"), "N", locked=True),
            "via, inner removed": Via((0, 0), 600_000, 300_000, ("F.Cu", "B.Cu"), "N", locked=True,
                                      remove_unused_layers=True, flashed=["F.Cu", "B.Cu"]),
        }
        nets = ["N", "LOW", "HX", "D"]
        for name, item in items.items():
            b = Board("x", 20260206, [CopperLayer(i, n, "signal", k)
                                      for k, (i, n) in enumerate(zip((0, 4, 6, 2), names))])
            b.nets = nets
            (b.vias if isinstance(item, Via) else b.pads).append(item)
            r = Rules(b, proj, dru)
            cmin = r.lowest_clearance()
            self.assertEqual(cmin, 90_000)
            obst = layer_obstacles(b, r, names, cmin)
            if isinstance(item, Via):
                hole = Capsule(item.pos, item.pos, item.drill // 2)
                copper_on = item.flashed if item.flashed is not None else names
                plated = True
            else:
                hole = item.hole_shape()
                copper_on = item.layers
                plated = item.kind != "np_thru_hole"
            for l in names:
                new = [Track((0, 0), (1, 0), 200_000, l, n) for n in nets] + \
                      [Via((0, 0), 600_000, 300_000, ("F.Cu", "B.Cu"), n) for n in nets]
                kinds = set()
                for prim, gap in obst[l]:
                    if prim == hole:
                        kinds.add("hole")
                        need = [r.barrel_clearance(t, item, l) if plated else r.hole_clearance(t, item, l)
                                for t in new]
                    else:
                        kinds.add("copper")
                        need = [r.checked_clearance(t, item, l) for t in new]
                        self.assertNotIn(None, need, (name, l))
                    self.assertLessEqual(gap, min(need), (name, l))
                if hole is not None and (l not in copper_on or not getattr(item, "copper_item", True)):
                    self.assertIn("hole", kinds, (name, l, "a hole KiCad checks must block"))
                checked = getattr(item, "copper_item", True) or r.npth_copper_clearance(item) is not None
                self.assertEqual("copper" in kinds, l in copper_on and checked, (name, l))
        # The tightest sound gaps, with cmin 0.3 mm above the hole clearance (0.25):
        # a plated hole where its item has no copper at the larger of the two, an
        # NPTH hole at the hole clearance alone (less 2 nm of rounding).
        for name, want in (("pth, unused layers removed", 300_000), ("via, inner removed", 300_000),
                           ("npth bare", 250_000), ("npth no copper item", 250_000)):
            b = Board("x", 20260206, [CopperLayer(i, n, "signal", k)
                                      for k, (i, n) in enumerate(zip((0, 4, 6, 2), names))])
            item = items[name]
            (b.vias if isinstance(item, Via) else b.pads).append(item)
            obst = layer_obstacles(b, Rules(b, proj, parse_dru("(version 1)\n")), names, 300_000)["In1.Cu"]
            self.assertEqual({g for prim, g in obst}, {want - 2}, name)

    def test_edge_gap_follows_a_rule_below_the_board_minimum(self):
        from autorouter.io.kicad_dru import parse_dru
        from autorouter.rules import Rules
        b = _board()
        plain = feasibility_bound(b, Rules(b, _proj()))
        low = feasibility_bound(b, Rules(b, _proj(), parse_dru(
            '(version 1)\n(rule "e" (constraint edge_clearance (min 0.3mm)) (condition "A.NetName == \'Z\'"))\n')))
        cut = lambda f: next(c for c in f.cuts if c.axis == "y" and abs(c.pos_mm - 5) < 1e-9)  # noqa: E731
        # each layer's stretch gains 0.2 mm at each of its two edges
        self.assertAlmostEqual(cut(low).capacity_mm - cut(plain).capacity_mm, 2 * 2 * 0.2)

    def test_custom_pad_curves(self):
        from autorouter.io.kicad_pcb import read_board
        b, _ = read_board("""(kicad_pcb (version 20260206) (generator "pcbnew")
(layers (0 "F.Cu" signal) (2 "B.Cu" signal))
(footprint "x:c" (layer "F.Cu") (at 10 10) (property "Reference" "J1" (at 0 0) (layer "F.SilkS"))
  (pad "1" smd custom (at 0 0) (size 1 1) (layers "F.Cu") (uuid "p1")
    (options (clearance outline) (anchor rect))
    (primitives (gr_arc (start 0 0) (mid 2 -1) (end 4 0) (width 0.3))))
  (pad "2" smd rect (at 5 0) (size 1 1) (layers "F.Cu") (uuid "p2")))
)""")
        custom, plain = b.pads
        self.assertTrue(0 < custom.excess <= 2 * (b.max_error + 2))
        self.assertEqual(plain.excess, 0)

class PadIdentityTests(unittest.TestCase):
    """References are not unique (KiCad's tinytapeout demo has 130 footprints
    named STITCH1), so pads are told apart by footprint position, number and
    occurrence, and a net's pads are counted that way."""

    BOARD = """(kicad_pcb (version 20260206) (generator "pcbnew")
(layers (0 "F.Cu" signal) (2 "B.Cu" signal))
(footprint "x:stitch" (layer "F.Cu") (at 10 10) (property "Reference" "STITCH1" (at 0 0) (layer "F.SilkS"))
  (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net "N") (uuid "u1"))
  (pad "1" smd rect (at 3 0) (size 1 1) (layers "F.Cu") (net "M") (uuid "u2")))
(footprint "x:stitch" (layer "F.Cu") (at 20 10) (property "Reference" "STITCH1" (at 0 0) (layer "F.SilkS"))
  (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net "N") (uuid "u3")))
)
"""

    def test_repeated_references(self):
        from autorouter.io.kicad_pcb import read_board
        from autorouter.metrics import demand_nets
        from autorouter.rules import Rules
        b, _ = read_board(self.BOARD)
        self.assertEqual([p.key for p in b.pads], [(0, "1", 0), (0, "1", 1), (1, "1", 0)])
        self.assertEqual([p.ident for p in b.pads], ["STITCH1 pad 1 at (10.00, 10.00) mm",
                                                     "STITCH1 pad 1 at (13.00, 10.00) mm",
                                                     "STITCH1 pad 1 at (20.00, 10.00) mm"])
        # N joins pad 1 of two footprints that share a reference: it needs routing
        self.assertEqual(demand_nets(b, Rules(b, parse_project({}))), ["N"])

    def test_tinytapeout_demo(self):
        try:
            from autorouter import kicad_cli
            kicad_cli.find_kicad_cli()
        except Exception:  # noqa: BLE001
            self.skipTest("needs kicad-cli")
        import os
        import shutil
        import tempfile
        from autorouter import kicad_cli
        from autorouter.io.kicad_pcb import load_board
        src = os.path.join(os.path.dirname(os.path.dirname(kicad_cli.find_kicad_cli())),
                           "share", "kicad", "demos", "tiny_tapeout", "tinytapeout-demo.kicad_pcb")
        if not os.path.exists(src):
            self.skipTest("KiCad's tinytapeout demo is not installed")
        with tempfile.TemporaryDirectory() as d:
            copy = os.path.join(d, "t.kicad_pcb")
            shutil.copyfile(src, copy)
            kicad_cli.upgrade(copy)
            b = load_board(copy)
        stitch = [p for p in b.pads if p.footprint == "STITCH1"]
        self.assertGreaterEqual(len(stitch), 130)
        self.assertEqual(len({p.key for p in b.pads}), len(b.pads))
        # messages name a pad by reference, number and position, which a user can find
        self.assertTrue(all(re.fullmatch(r"\S+ pad \S+ at \(-?\d+\.\d\d, -?\d+\.\d\d\) mm", p.ident)
                            for p in stitch), stitch[0].ident)


if __name__ == "__main__":
    unittest.main()
