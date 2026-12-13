import os
import unittest

from tests import TARGETS, board_path
from autorouter.io.kicad_pcb import (BoardFormatError, add_routing, load_board, read_board,
                                     strip_routing)
from autorouter.io.sexpr import parse
from autorouter.model import Track, Via
from autorouter.geometry import poly_area


def _text(name):
    with open(board_path(name), encoding="utf-8") as f:
        return f.read()


@unittest.skipUnless(os.path.exists(board_path("ecc83_pp")), "run `bench.py prepare` first")
class BoardIOTests(unittest.TestCase):
    def test_all_targets_load(self):
        for name in TARGETS:
            b = load_board(board_path(name))
            self.assertTrue(b.pads and b.copper and b.edges, name)
            self.assertEqual(b.warnings, [], name)
            for p in b.pads:
                for ln in p.layers:
                    self.assertIn(ln, p.shapes)

    def test_known_counts(self):
        b = load_board(board_path("video"))
        self.assertEqual(b.copper_names, ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"])
        self.assertEqual((len(b.footprints), len(b.pads), len(b.vias)), (189, 2118, 808))
        s = load_board(board_path("stickhub"))
        self.assertEqual(sum(1 for f in s.footprints if f.layer == "B.Cu"), 57)
        self.assertEqual(sum(1 for t in s.tracks if t.mid is not None), 180)
        m = load_board(board_path("multichannel_mixer_unrouted"))
        self.assertEqual(sum(z.is_rule_area for z in m.zones), 4)

    def test_old_format_rejected(self):
        with self.assertRaises(BoardFormatError):
            read_board('(kicad_pcb (version 20241229) (layers (0 "F.Cu" signal)))')

    def test_newer_format_warns(self):
        b, _ = read_board('(kicad_pcb (version 20270101) (layers (0 "F.Cu" signal)))')
        self.assertTrue(any("newer" in w for w in b.warnings))

    def test_strip_keeps_everything_else(self):
        text = _text("pic_programmer")
        stripped = strip_routing(text)
        root = parse(stripped)
        self.assertEqual(sum(1 for n in root.nodes() if n.head in ("segment", "via", "arc")), 0)
        heads = lambda t: [n.head for n in parse(t).nodes() if n.head not in ("segment", "via", "arc")]
        self.assertEqual(heads(text), heads(stripped))
        self.assertEqual(strip_routing(stripped), stripped)       # idempotent

    def test_roundtrip_reemits_identical_geometry(self):
        text = _text("stickhub")
        b, _ = read_board(text)
        out = add_routing(strip_routing(text), b.tracks, b.vias, seed=0)
        b2, _ = read_board(out)
        key_t = lambda t: (t.start, t.end, t.mid, t.width, t.layer, t.net)
        key_v = lambda v: (v.pos, v.size, v.drill, v.layers, v.net)
        self.assertEqual(sorted(map(key_t, b.tracks), key=str), sorted(map(key_t, b2.tracks), key=str))
        self.assertEqual(sorted(map(key_v, b.vias), key=str), sorted(map(key_v, b2.vias), key=str))

    def test_deterministic_output(self):
        text = strip_routing(_text("ecc83_pp"))
        tracks = [Track((100_000_000, 100_000_000), (110_000_000, 100_000_000), 250_000, "F.Cu", "GND")]
        vias = [Via((110_000_000, 100_000_000), 600_000, 300_000, ("F.Cu", "B.Cu"), "GND")]
        a = add_routing(text, tracks, vias, seed=0)
        self.assertEqual(a, add_routing(text, tracks, vias, seed=0))
        self.assertNotEqual(a, add_routing(text, tracks, vias, seed=1))   # uuids follow the seed


if __name__ == "__main__":
    unittest.main()


class ChamferTests(unittest.TestCase):
    """KiCad cuts chamfered corners sharp and rounds only the other corners."""

    def test_chamfer_vertices_sharp_other_corners_round(self):
        import math
        from autorouter.geometry import Capsule as Cap, RPoly as RP, signed_dist_point_shape
        from autorouter.io.kicad_pcb import _local_prims
        from autorouter.io.sexpr import parse
        node = parse('(pad "1" smd roundrect (at 0 0) (size 1.2 0.8) (layers "F.Cu") '
                     '(roundrect_rratio 0.25) (chamfer_ratio 0.25) (chamfer top_left bottom_right))')
        prims = _local_prims(node, "roundrect", 5000, lambda m: self.fail(m))
        shape = tuple(Cap(tuple(map(round, p[1])), tuple(map(round, p[2])), round(p[3])) if p[0] == "cap"
                      else RP(tuple(tuple(map(round, q)) for q in p[1]), round(p[2])) for p in prims)
        c, r = 200_000, 200_000                               # 0.25 x 0.8 mm both
        # chamfer vertices are on the outline, sharp
        for q in ((-600_000, -400_000 + c), (-600_000 + c, -400_000), (600_000, 400_000 - c)):
            self.assertAlmostEqual(signed_dist_point_shape(q, shape), 0, delta=1)
        # a rounded corner: the rectangle corner is outside by r(sqrt2 - 1)
        self.assertAlmostEqual(signed_dist_point_shape((600_000, -400_000), shape),
                               r * (math.sqrt(2) - 1), delta=2)
        # the edges between are straight and complete
        self.assertAlmostEqual(signed_dist_point_shape((0, -400_000), shape), 0, delta=1)
        self.assertAlmostEqual(signed_dist_point_shape((600_000, 0), shape), 0, delta=1)


class StripTidyTests(unittest.TestCase):
    """Stripping routing also tidies groups and tuning patterns that refer to it."""

    def test_groups_and_tuning_patterns(self):
        from tests.test_pcbnew_crosscheck import SYNTHETIC
        from autorouter.io.kicad_pcb import strip_routing
        from autorouter.io.sexpr import parse
        if not os.path.exists(SYNTHETIC):
            self.skipTest("run tests/fixtures/make_synthetic.py first")
        text = _text_of(SYNTHETIC)
        root = parse(text)
        t1, t2, t3 = [str(n.value("uuid")) for n in root.nodes("segment")][:3]
        fp = str(next(root.nodes("footprint")).value("uuid"))
        extra = f"""
\t(group "mixed" (uuid "aaaaaaaa-0000-0000-0000-000000000001") (members "{fp}" "{t1}"))
\t(group "tracks" (uuid "aaaaaaaa-0000-0000-0000-000000000002") (members "{t2}"))
\t(group "outer" (uuid "aaaaaaaa-0000-0000-0000-000000000003") (members "aaaaaaaa-0000-0000-0000-000000000002"))
\t(generated (uuid "aaaaaaaa-0000-0000-0000-000000000004") (type tuning_pattern) (name "tp")
\t\t(layer "F.Cu") (members "{t3}"))
"""
        text = text.rstrip()[:-1] + extra + ")\n"
        out = parse(strip_routing(text))
        self.assertEqual(list(out.nodes("segment")), [])
        groups = {str(g[1]): [str(a) for a in g.get("members").atoms()] for g in out.nodes("group")}
        self.assertEqual(groups, {"mixed": [fp]})            # tracks/outer emptied and removed
        self.assertEqual(list(out.nodes("generated")), [])
        try:
            import warnings
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                import pcbnew  # type: ignore
        except ImportError:
            return
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "s.kicad_pcb")
            with open(p, "w", encoding="utf-8", newline="") as f:
                f.write(strip_routing(text))
            kb = pcbnew.LoadBoard(p)
            self.assertIsNotNone(kb)
            self.assertEqual([len(g.GetItems()) for g in kb.Groups()], [1])


def _teardrop(uid, net, layer, pts):
    xy = " ".join(f"(xy {x} {y})" for x, y in pts)
    return (f'\t(zone (net "{net}") (layer "{layer}") (uuid "{uid}") (name "$teardrop_padvia$")\n'
            f'\t\t(hatch full 0.1) (priority 30000) (attr (teardrop (type padvia)))\n'
            f'\t\t(connect_pads yes (clearance 0)) (min_thickness 0.0254) (filled_areas_thickness no)\n'
            f'\t\t(fill yes (thermal_gap 0.5) (thermal_bridge_width 0.5))\n'
            f'\t\t(polygon (pts {xy}))\n\t)\n')


class TeardropTests(unittest.TestCase):
    """KiCad 8+ stores teardrops as zones marked (attr (teardrop ...)). They
    are copper, not pours, and stripping takes them with their tracks."""

    def _board_text(self):
        from tests.test_pcbnew_crosscheck import SYNTHETIC
        if not os.path.exists(SYNTHETIC):
            self.skipTest("run tests/fixtures/make_synthetic.py first")
        seg = ('\t(segment (start {} 200) (end {} 200) (width 0.2) (layer "F.Cu") {}(net "{}") '
               '(uuid "{}"))\n')
        extra = (
            seg.format(200, 205, "", "TD1", "bbbbbbbb-0000-0000-0000-000000000001")
            + _teardrop("cccccccc-0000-0000-0000-000000000001", "TD1", "F.Cu",
                        [(199.6, 199.7), (200.6, 199.9), (200.6, 200.1), (199.6, 200.3)])
            + seg.format(210, 215, "(locked yes) ", "TD2", "bbbbbbbb-0000-0000-0000-000000000002")
            + _teardrop("cccccccc-0000-0000-0000-000000000002", "TD2", "F.Cu",
                        [(209.6, 199.7), (210.6, 199.9), (210.6, 200.1), (209.6, 200.3)])
            + _teardrop("cccccccc-0000-0000-0000-000000000005", "TD2", "B.Cu",
                        [(209.6, 199.7), (210.6, 199.9), (210.6, 200.1), (209.6, 200.3)])
            + '\t(via (at 220 200) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (locked yes) '
              '(net "TD3") (uuid "bbbbbbbb-0000-0000-0000-000000000003"))\n'
            + seg.format(220, 225, "", "TD3", "bbbbbbbb-0000-0000-0000-000000000004")
            + _teardrop("cccccccc-0000-0000-0000-000000000003", "TD3", "F.Cu",
                        [(220.25, 199.7), (221, 199.9), (221, 200.1), (220.25, 200.3)])
            + _teardrop("cccccccc-0000-0000-0000-000000000004", "TD4", "F.Cu",
                        [(230, 199.7), (231, 199.9), (231, 200.1), (230, 200.3)])
        )
        text = _text_of(SYNTHETIC)
        return text.rstrip()[:-1] + extra + ")\n"

    def test_teardrops_are_not_pours(self):
        b, _ = read_board(self._board_text(), "x.kicad_pcb")
        td = [z for z in b.zones if z.teardrop]
        self.assertEqual(len(td), 5)
        self.assertTrue(all(z.teardrop == "padvia" and not z.is_pour for z in td))
        self.assertFalse({"TD1", "TD2", "TD3", "TD4"} & b.zone_nets())

    def test_strip_takes_teardrops_with_their_tracks(self):
        from autorouter.io.kicad_pcb import strip_routing
        out = parse(strip_routing(self._board_text()))
        left = sorted(str(z.value("uuid")) for z in out.nodes("zone")
                      if z.get("attr") is not None and z.get("attr").get("teardrop") is not None)
        # kept: only the teardrop on the locked track. Gone: one on a removed track,
        # one between a locked via and a removed track, one touching nothing, one
        # on another layer than the locked track.
        self.assertEqual(left, ["cccccccc-0000-0000-0000-000000000002"])
        out = parse(strip_routing(self._board_text(), keep_locked=False))
        self.assertFalse(any(z.get("attr") is not None for z in out.nodes("zone")))


def _text_of(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


class MachiningTests(unittest.TestCase):
    def test_backdrill_and_post_machining_warn(self):
        from tests.test_pcbnew_crosscheck import SYNTHETIC
        if not os.path.exists(SYNTHETIC):
            self.skipTest("run tests/fixtures/make_synthetic.py first")
        text = _text_of(SYNTHETIC)
        i = text.index("\n\t(via\n")
        j = text.index("(drill", i)
        k = text.index("\n", j)
        text = (text[:k] + '\n\t\t(tertiary_drill (size 0.6) (layers "B.Cu" "In2.Cu"))'
                '\n\t\t(front_post_machining countersink (size 1) (angle 90))' + text[k:])
        b, _ = read_board(text, SYNTHETIC)
        msg = [w for w in b.warnings if "backdrilled" in w]
        self.assertEqual(len(msg), 1, b.warnings)
        self.assertIn("1 vias and 0 pads", msg[0])
        self.assertIn("tertiary_drill", msg[0])


class TextTests(unittest.TestCase):
    def test_tab_stops_as_measured(self):
        """KiCad 10.0.8 (w = 1 mm): the glyph after a tab starts 5/21 mm before
        a multiple of 4 mm; we take the multiple itself."""
        from autorouter.io.text_bounds import line_width
        mm_ = 1_000_000
        for s, stop in [("\tI", 4), ("III\tI", 4), ("IIII\tI", 8), ("IIIIIII\tI", 8),
                        ("IIIIIIII\tI", 12), ("WWWW\tI", 8), ("WWWWWWW\tI", 12),
                        ("W" * 12 + "\tI", 16), ("\t\tI", 8), ("I\t\t\tI", 12)]:
            self.assertAlmostEqual(line_width(s, mm_), (stop + 10 / 21) * mm_, places=3, msg=s)

    def test_stale_render_cache_falls_back_with_a_warning(self):
        from tests.test_pcbnew_crosscheck import SYNTHETIC
        if not os.path.exists(SYNTHETIC):
            self.skipTest("run tests/fixtures/make_synthetic.py first")
        text = _text_of(SYNTHETIC)
        b, _ = read_board(text, SYNTHETIC)
        self.assertFalse([w for w in b.warnings if "outline font" in w], b.warnings)
        uid = next(str(n.value("uuid")) for n in parse(text).nodes("gr_text") if n.atoms()[0] == "Wide TTF")
        wide = next(g for g in b.graphics if g.uuid == uid)
        stale = text.replace('(render_cache "Wide TTF" 20', '(render_cache "Wide TTF!" 20')
        b2, _ = read_board(stale, SYNTHETIC)
        self.assertEqual(len([w for w in b2.warnings if "outline font" in w]), 1, b2.warnings)
        wide2 = next(g for g in b2.graphics if g.uuid == wide.uuid)
        area = lambda g: abs(poly_area(g.shape[0].pts))
        self.assertGreater(area(wide2), area(wide))        # the estimate is looser than the cache

