import dataclasses
import os
import unittest

from tests import TARGETS, board_path
from autorouter.io.kicad_pcb import (BoardFormatError, add_routing, load_board, read_board,
                                     strip_routing)
from autorouter.io.sexpr import parse
from autorouter.model import Track, Via


def _text(name):
    with open(board_path(name), encoding="utf-8") as f:
        return f.read()


def _fields(item) -> str:
    d = dataclasses.asdict(item)
    d.pop("uuid")
    return repr(sorted(d.items()))


def assert_roundtrip(test, text, path):
    """Strip the routing, write the unlocked items back (locked ones stay),
    and read every field of every track and via back unchanged."""
    b, _ = read_board(text, path)
    out = add_routing(strip_routing(text), [t for t in b.tracks if not t.locked],
                      [v for v in b.vias if not v.locked], seed=0)
    b2, _ = read_board(out, path)
    test.assertEqual(sorted(map(_fields, b.tracks)), sorted(map(_fields, b2.tracks)))
    test.assertEqual(sorted(map(_fields, b.vias)), sorted(map(_fields, b2.vias)))
    return b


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

    def test_roundtrip_reemits_identical_items(self):
        """Stripping and re-writing the routing gives back every field of every
        track and via (uuids aside), the unused-layer mode and everything the
        model does not interpret included: arcs (stickhub), teardrop settings
        and free vias (Feather)."""
        for name in ("stickhub", "feather"):
            with self.subTest(name):
                assert_roundtrip(self, _text(name), board_path(name))

    def test_deterministic_output(self):
        text = strip_routing(_text("ecc83_pp"))
        tracks = [Track((100_000_000, 100_000_000), (110_000_000, 100_000_000), 250_000, "F.Cu", "GND")]
        vias = [Via((110_000_000, 100_000_000), 600_000, 300_000, ("F.Cu", "B.Cu"), "GND")]
        a = add_routing(text, tracks, vias, seed=0)
        self.assertEqual(a, add_routing(text, tracks, vias, seed=0))
        self.assertNotEqual(a, add_routing(text, tracks, vias, seed=1))   # uuids follow the seed


if __name__ == "__main__":
    unittest.main()


class ViaRoundtripTests(unittest.TestCase):
    """The writer keeps each via's unused-layer mode, zone-layer list and the
    children the model does not interpret: without them a via removing its
    unused layers came back with copper on every layer (vme-wren: 4,370 vias,
    15 new clearance errors and 2 shorts)."""

    def test_synthetic_vias(self):
        from tests.test_pcbnew_crosscheck import SYNTHETIC
        if not os.path.exists(SYNTHETIC):
            self.skipTest("synthetic board missing")
        b = assert_roundtrip(self, _text_of(SYNTHETIC), SYNTHETIC)
        modes = {(v.remove_unused_layers, v.keep_end_layers) for v in b.vias}
        self.assertTrue({(True, True), (True, False), (False, False)} <= modes, modes)
        self.assertTrue(any(v.sizes for v in b.vias) and any(v.via_type != "through" for v in b.vias))

    def test_start_end_only_free_and_locked(self):
        text = """(kicad_pcb (version 20260206) (generator "pcbnew")
(layers (0 "F.Cu" signal) (4 "In1.Cu" signal) (6 "In2.Cu" signal) (2 "B.Cu" signal))
(net "N")
	(via
		(at 1 0)
		(size 0.6)
		(drill 0.3)
		(layers "F.Cu" "B.Cu")
		(start_end_only yes)
		(free yes)
		(zone_layer_connections "In1.Cu")
		(net "N")
		(uuid "e88c3ef4-25f4-454d-86b4-ab30a1aaa447")
	)
)
"""
        b = assert_roundtrip(self, text, "<string>")
        v = b.vias[0]
        self.assertTrue(v.start_end_only)
        self.assertEqual(v.zone_layers, ("In1.Cu",))
        self.assertEqual(v.extra, ("(free yes)",))

    PADSTACK = """(kicad_pcb (version 20260206) (generator "pcbnew")
(layers (0 "F.Cu" signal) (4 "In1.Cu" signal) (6 "In2.Cu" signal) (2 "B.Cu" signal))
	(via
		(at 1 0)
		(size 0.6)
		(drill 0.3)
		(layers "F.Cu" "B.Cu")
		(padstack
			(mode front_inner_back)
			(layer "Inner" (size 0.45))
			(layer "B.Cu" (size 0.5))
		)
		(net "N")
		(uuid "e88c3ef4-25f4-454d-86b4-ab30a1aaa447")
	)
	(segment
		(start 0 1)
		(end 5 1)
		(width 0.25)
		(layer "F.Cu")
		(future_field 0.05)
		(net "N")
		(uuid "c770b529-8d68-42d1-b41a-78e44e16d934")
	)
	(arc
		(start 0 2)
		(mid 2.5 3)
		(end 5 2)
		(width 0.25)
		(layer "B.Cu")
		(another_field yes)
		(net "N")
		(uuid "bcb9ee37-9f78-4dc5-91c2-3eaea305e710")
	)
)
"""

    def test_tracks_keep_fields_the_model_does_not_read(self):
        b = assert_roundtrip(self, self.PADSTACK, "<string>")
        self.assertEqual(sorted(t.extra for t in b.tracks),
                         [("(another_field yes)",), ("(future_field 0.05)",)])
        self.assertEqual(b.vias[0].sizes, {"In1.Cu": 450_000, "In2.Cu": 450_000, "B.Cu": 500_000})

    def test_changed_items_with_unread_fields_are_refused(self):
        """A via's padstack repeats its sizes, so copying it onto a resized via
        would contradict the new size; the writer refuses instead. The same
        holds for any changed item with fields the model does not read."""
        b, _ = read_board(self.PADSTACK, "<string>")
        v, t = b.vias[0], b.tracks[0]
        for changed in (dataclasses.replace(v, size=800_000), dataclasses.replace(v, pos=(2_000_000, 0)),
                        dataclasses.replace(v, layers=("F.Cu", "In2.Cu"))):
            with self.assertRaisesRegex(ValueError, "changed since it was read.*padstack"):
                add_routing(self.PADSTACK, [], [changed])
        with self.assertRaisesRegex(ValueError, "changed since it was read.*future_field"):
            add_routing(self.PADSTACK, [dataclasses.replace(t, width=300_000)], [])
        # unchanged items, and changed ones without unread fields, are written
        add_routing(self.PADSTACK, [t], [v])
        fresh = dataclasses.replace(v, size=800_000, sizes={}, extra=())
        out, _ = read_board(add_routing(strip_routing(self.PADSTACK), [], [fresh]), "<string>")
        self.assertEqual((out.vias[0].size, out.vias[0].sizes), (800_000, {}))

    @unittest.skipUnless(os.environ.get("AUTOROUTER_SLOW") and os.path.exists(board_path("vme_wren")),
                         "set AUTOROUTER_SLOW=1 and run `bench.py prepare --boards vme_wren`")
    def test_vme_wren(self):
        assert_roundtrip(self, _text("vme_wren"), board_path("vme_wren"))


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
            from tests.kicad_python import import_pcbnew
            pcbnew = import_pcbnew()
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


_PAD_BOARD = """(kicad_pcb (version 20260206) (layers (0 "F.Cu" signal) (2 "B.Cu" signal))
\t(net 0 "")
\t(net 7 "OLD")
\t(gr_text "${NET_NAME(1)}" (at 0 10 0) (layer "F.Cu") (effects (font (size 1 1) (thickness 0.15))))
\t(footprint "a:b" (layer "F.Cu") (at 10 10)
\t\t(property "Reference" "U1" (at 0 -3 0) (layer "F.Fab") (effects (font (size 1 1) (thickness 0.15))))
\t\t(pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net "/top/SIG") (pinfunction "IN"))
\t\t(pad "1" smd rect (at 2 0) (size 1 1) (layers "F.Cu") (net "LATER"))
\t\t(pad "2" smd rect (at 4 0) (size 1 1) (layers "F.Cu") (net 7 "OLD"))
\t\t(pad "3" smd rect (at 6 0) (size 1 1) (layers "F.Cu") (net 8) (net_name "OLDER"))
\t\t(pad "4" smd rect (at 8 0) (size 1 1) (layers "F.Cu"))
\t\t(fp_text user "${NET_NAME(1)}|${SHORT_NET_NAME(1)}|${PIN_NAME(1)}|${NET_NAME(2)}|${NET_NAME(3)}|${PIN_NAME(2)}"
\t\t\t(at 0 3 0) (layer "F.Cu") (effects (font (size 1 1) (thickness 0.15))))
\t\t(fp_text user "${NET_NAME(4)}${PIN_NAME(4)}" (at 0 5 0) (layer "F.Cu") (effects (font (size 1 1) (thickness 0.15))))
\t\t(fp_text user "${NET_CLASS(1)}" (at 0 7 0) (layer "F.Cu") (effects (font (size 1 1) (thickness 0.15))))
\t)
)
"""


_TH = "thru_hole circle (size 1.2 1.2) (drill 0.6)"
_RING = "np_thru_hole circle (size 1.2 1.2) (drill 0.6)"
_BARE = "np_thru_hole circle (size 0.6 0.6) (drill 0.6)"
_ALL = ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"]
_PAD_COPPER = [      # (footprint side, pad, written layers or None, copper, copper item)
    ("F.Cu", _TH, '"F.Cu" "F.Mask"', _ALL, True), ("F.Cu", _TH, '"In7.Cu"', _ALL, True),
    ("F.Cu", _TH, '"*.Mask"', _ALL, True), ("F.Cu", _TH, "", _ALL, True), ("F.Cu", _TH, None, _ALL, True),
    ("B.Cu", _TH, '"B.Cu"', _ALL, True),
    ("F.Cu", "smd rect (size 1 1)", None, ["B.Cu"], True), ("B.Cu", "smd rect (size 1 1)", None, ["B.Cu"], True),
    ("F.Cu", "connect rect (size 1 1)", None, ["B.Cu"], True),
    ("F.Cu", "smd rect (size 1 1)", '"In7.Cu"', [], True),
    ("F.Cu", "smd rect (size 1 1)", '"In1.Cu" "F.Mask"', ["In1.Cu"], True),
    ("F.Cu", "smd rect (size 1 1)", '"F&B.Cu"', ["F.Cu", "B.Cu"], True),
    ("F.Cu", "smd rect (size 1 1)", "", [], False), ("F.Cu", "smd rect (size 1 1)", '"*.Mask"', [], False),
    ("F.Cu", _RING, None, _ALL, True), ("F.Cu", _RING, '"F.Cu"', ["F.Cu"], True),
    ("F.Cu", _RING, '"*.Mask"', [], False),
    ("F.Cu", _BARE, None, [], False), ("F.Cu", _BARE, '"*.Cu"', [], False),
]


_NPTH_COPPER = [     # (pad after "np_thru_hole", written layers or None, copper, copper item)
    ("circle (size 0.8 0.8) (drill 1)", None, [], False),
    ("circle (size 0.8 0.8) (drill 1 (offset 0.1 0))", None, _ALL, True),
    ("circle (size 1 1) (drill 1 (offset 0.1 0))", None, _ALL, True),
    ("rect (size 1 1) (drill 1)", None, _ALL, True),
    ("rect (size 0.8 0.8) (drill 1)", None, _ALL, True),
    ("roundrect (size 1 1) (drill 1) (roundrect_rratio 0.5)", None, _ALL, True),
    ("trapezoid (size 1 1) (drill 1) (rect_delta 0 0.1)", None, _ALL, True),
    ("custom (size 0.8 0.8) (drill 1) (options (clearance outline) (anchor circle)) (primitives)", None, _ALL, True),
    ("oval (size 0.8 0.8) (drill 1)", None, _ALL, False),
    ("oval (size 2 1) (drill oval 2 1)", None, [], False),
    ("oval (size 2 1.2) (drill oval 2 1)", None, _ALL, True),
    ("oval (size 1 2) (drill oval 2 1)", None, _ALL, True),
    ("circle (size 1 1) (drill oval 2 1)", None, _ALL, False),
    ("circle (size 2.2 2.2) (drill oval 2 1)", None, _ALL, True),
    ("oval (size 1 1.5) (drill 1 1.5)", None, _ALL, False),
    ("oval (size 1 1.5) (drill 1)", None, _ALL, True),
    ("circle (size 1 1) (drill 1 1.5)", None, [], False),
    ("circle (size 0.8 0.8) (drill 1)", '"F.Cu"', [], False),
    ("rect (size 1 1) (drill 1)", '"In1.Cu"', ["In1.Cu"], True),
    ("circle (size 1.2 1.2) (drill 1)", '"*.Mask"', [], False),
    ("oval (size 2 1) (drill oval 2 1 (offset 0.1 0))", '"F.Cu" "F.Mask"', ["F.Cu"], True),
    ("circle (size 1 1) (drill 1) (padstack (mode front_inner_back) (layer \"Inner\" (shape circle) "
     "(size 1.4 1.4)) (layer \"B.Cu\" (shape circle) (size 1 1)))", None, ["In1.Cu", "In2.Cu"], False),
    ("circle (size 1.4 1.4) (drill 1) (padstack (mode front_inner_back) (layer \"Inner\" (shape circle) "
     "(size 1 1)) (layer \"B.Cu\" (shape circle) (size 1.4 1.4)))", None, ["F.Cu", "B.Cu"], False),
    ("circle (size 1.4 1.4) (drill 1) (padstack (mode front_inner_back) (layer \"Inner\" (shape rect) "
     "(size 1 1)) (layer \"B.Cu\" (shape circle) (size 1.4 1.4)))", None, _ALL, True),
]


class PadCopperTests(unittest.TestCase):
    def test_copper_as_kicad_gives_it(self):
        """A pad's copper as KiCad 10.0.8 gives it (measured with pcbnew;
        PadCopperCrossCheck holds the reader against pcbnew and kicad-cli's
        Gerbers on 216 pads): a thru-hole pad on every copper layer whatever
        is written; with no (layers ...), an SMD pad on B.Cu (on either
        side) and an NPTH ring on every layer; a bare NPTH hole on none;
        else the written copper layers the board has. A copper item (KiCad's
        IsOnCopperLayer): a thru-hole pad always, another pad when its
        (layers ...) names copper or is missing, an NPTH pad only if it has a
        ring too."""
        pads = "".join(
            f'\t(footprint "m:p" (layer "{side}") (at {5 * k} 0)\n'
            f'\t\t(pad "1" {pad.split(" (", 1)[0]} (at 0 0) ({pad.split(" (", 1)[1]}'
            + ("" if lay is None else f" (layers {lay})") + f' (uuid "00000000-0000-0000-0000-{k:012d}")))\n'
            for k, (side, pad, lay, _, _) in enumerate(_PAD_COPPER))
        text = ('(kicad_pcb (version 20260206) (generator "pcbnew") (generator_version "10.0")\n'
                '\t(layers (0 "F.Cu" signal) (4 "In1.Cu" signal) (6 "In2.Cu" signal) (2 "B.Cu" signal)\n'
                '\t\t(1 "F.Mask" user) (3 "B.Mask" user) (25 "Edge.Cuts" user))\n' + pads + ")\n")
        b, _ = read_board(text, "pads.kicad_pcb")
        got = {int(p.uuid[-12:]): p for p in b.pads}
        for k, (side, pad, lay, want, item) in enumerate(_PAD_COPPER):
            p = got[k]
            self.assertEqual((p.layers, sorted(p.shapes), p.span_layers, p.copper_item),
                             (want, sorted(want), want, item), (side, pad, lay))

    def test_npth_copper_as_kicad_gives_it(self):
        """An NPTH pad's copper and whether it is a copper item, as KiCad
        10.0.8 gives them (each row measured with pcbnew; PadCopperCrossCheck
        holds the reader to pcbnew on 1,050 NPTH pads): a bare hole only
        where a circle over a round drill, or an oval over an oblong one,
        sits on the hole and is no larger; and no copper item when any of
        its shapes is a ringless circle or oval, whatever the drill."""
        pads = "".join(
            f'\t(footprint "m:p" (layer "F.Cu") (at {5 * k} 0)\n'
            f'\t\t(pad "" np_thru_hole {pad.split(" (", 1)[0]} (at 0 0) ({pad.split(" (", 1)[1]}'
            + ("" if lay is None else f" (layers {lay})") + f' (uuid "00000000-0000-0000-0000-{k:012d}")))\n'
            for k, (pad, lay, _, _) in enumerate(_NPTH_COPPER))
        text = ('(kicad_pcb (version 20260206) (generator "pcbnew") (generator_version "10.0")\n'
                '\t(layers (0 "F.Cu" signal) (4 "In1.Cu" signal) (6 "In2.Cu" signal) (2 "B.Cu" signal)\n'
                '\t\t(1 "F.Mask" user) (3 "B.Mask" user) (25 "Edge.Cuts" user))\n' + pads + ")\n")
        b, _ = read_board(text, "npth.kicad_pcb")
        got = {int(p.uuid[-12:]): p for p in b.pads}
        self.assertEqual(len(got), len(_NPTH_COPPER))
        for k, (pad, lay, want, item) in enumerate(_NPTH_COPPER):
            p = got[k]
            self.assertEqual((p.layers, sorted(p.shapes), p.copper_item), (want, sorted(want), item), (pad, lay))


_HOLE_EDGES = [      # (pad after its number, KiCad's DRC takes its hole as a board edge)
    ("np_thru_hole oval (size 2 1) (drill oval 2 1)", True),
    ("np_thru_hole oval (size 1 2) (drill oval 1 2)", True),
    ("np_thru_hole circle (size 1.2 1.2) (drill oval 2 1)", True),
    ("np_thru_hole circle (size 1 1) (drill 1 1.5)", True),
    ("np_thru_hole oval (size 1 1) (drill oval 1 1)", False),
    ("np_thru_hole oval (size 1 1) (drill oval 1)", False),
    ("np_thru_hole circle (size 1 1) (drill 1)", False),
    ("np_thru_hole circle (size 1 1) (drill 1 1)", False),
    ("thru_hole oval (size 2.4 1.4) (drill oval 2 1)", False),
    ("thru_hole circle (size 1.4 1.4) (drill 1 1.5)", False),
    ("smd rect (size 1 1)", False),
]


class HoleEdgeTests(unittest.TestCase):
    def test_npth_holes_kicad_takes_as_edges(self):
        """KiCad 10.0.8's DRC keeps copper the edge clearance from an NPTH
        pad's hole, as from Edge.Cuts, when the drill it stores is not as
        wide as high: a slot, or a round hole written (drill 1 1.5); not a
        thru-hole pad's slot, nor (drill oval 1 1) (each row's drill checked
        with pcbnew; tests/drc_probe.py's npth suite has KiCad's DRC)."""
        pads = "".join(
            f'\t(footprint "m:p" (layer "F.Cu") (at {5 * k} 0)\n'
            f'\t\t(pad "1" {pad.split(" (", 1)[0]} (at 0 0) ({pad.split(" (", 1)[1]}'
            f' (layers "*.Cu" "*.Mask") (uuid "00000000-0000-0000-0000-{k:012d}")))\n'
            for k, (pad, _) in enumerate(_HOLE_EDGES))
        text = ('(kicad_pcb (version 20260206) (generator "pcbnew") (generator_version "10.0")\n'
                '\t(layers (0 "F.Cu" signal) (2 "B.Cu" signal) (1 "F.Mask" user) (3 "B.Mask" user)\n'
                '\t\t(25 "Edge.Cuts" user))\n' + pads + ")\n")
        b, _ = read_board(text, "edges.kicad_pcb")
        got = {int(p.uuid[-12:]): p for p in b.pads}
        self.assertEqual([got[k].hole_is_edge for k in range(len(_HOLE_EDGES))], [e for _, e in _HOLE_EDGES])
        slot = got[2].hole_shape()                   # the edge is the hole, not the copper
        self.assertEqual((slot.a, slot.b, slot.r), ((10_000_000 - 500_000, 0), (10_000_000 + 500_000, 0), 500_000))
        self.assertEqual(got[3].hole_shape().r, 500_000)


class TextTests(unittest.TestCase):
    def test_pad_data_as_measured(self):
        """A pad's data in text, as KiCad 10.0.8 shows it (measured with
        pcbnew): the pad number is the text between the first '(' and the
        last ')', exact; the net as written; the part after its last '/';
        the pin function; "" for a pad with no net. What the reader cannot
        say stays as written."""
        from autorouter.io.text_bounds import expand_vars, pad_value
        pads = {"1": ("A{slash}B", "IN"), "2": ("/a/b/", ""), "3": ("Net-(U1-/A)", "OUT"), "4": ("", "NC")}
        for token, want in [("NET_NAME(1)", "A{slash}B"), ("NET_NAME(1)x", "A{slash}B"), ("NET_NAME( 1 )", None),
                            ("NET_NAME((1))", None), ("NET_NAME(1", None), ("NET_NAME(9)", None),
                            ("SHORT_NET_NAME(2)", ""), ("SHORT_NET_NAME(3)", "A)"), ("SHORT_NET_NAME(1)", "A{slash}B"),
                            ("PIN_NAME(3)", "OUT"), ("PIN_NAME(2)", ""), ("NET_NAME(4)", ""), ("NET_CLASS(1)", None)]:
            self.assertEqual(pad_value(token, pads), want, token)
        self.assertIsNone(pad_value("NET_NAME(1)", None))          # outside a footprint
        self.assertEqual(expand_vars("${PIN_TYPE(1)} ${NET_NAME(1)} ${NET_NAME(9)}", {"PIN_TYPE(1)": None}, pads),
                         ("${PIN_TYPE(1)} A{slash}B ${NET_NAME(9)}", ["NET_NAME(9)", "PIN_TYPE(1)"]))

    def test_pad_data_in_footprint_text(self):
        """Footprint text shows its own pads' data (the first pad of a number;
        nets in KiCad 10's form and the older ones it still reads); board
        text does not (KiCad leaves the token as written); a text showing
        nothing (a pad with no net and no pin function) is blank."""
        b, root = read_board(_PAD_BOARD)
        self.assertEqual([p.net for p in b.pads], ["/top/SIG", "LATER", "OLD", "OLDER", None])
        texts = {g.text: g for g in b.graphics if g.kind == "text"}
        self.assertEqual(sorted(texts), ["${NET_CLASS(1)}", "${NET_NAME(1)}", "/top/SIG|SIG|IN|OLD|OLDER|"])
        self.assertFalse(texts["/top/SIG|SIG|IN|OLD|OLDER|"].needs_drawing)
        self.assertTrue(texts["${NET_NAME(1)}"].needs_drawing and texts["${NET_CLASS(1)}"].needs_drawing)
        self.assertEqual(len(b.blank_texts), 1)

    def test_project_and_board_variables(self):
        """With the project read, a project variable is shown, and wins over
        a board property of the same name (both checked against pcbnew in
        TextVariableCrossCheck); the title block wins over both; a value that
        holds a variable is left to KiCad. Without the project, neither is
        taken: the project could give any name."""
        text = """(kicad_pcb (version 20260206) (layers (0 "F.Cu" signal) (2 "B.Cu" signal))
\t(title_block (title "T"))
\t(property "BPROP" "board") (property "SHARED" "board")
\t(gr_text "${BPROP}|${PROJVAR}|${SHARED}|${TITLE}" (at 0 0 0) (layer "F.Cu") (effects (font (size 1 1) (thickness 0.15))))
\t(gr_text "${HOLDS}" (at 0 5 0) (layer "F.Cu") (effects (font (size 1 1) (thickness 0.15))))
)
"""
        project = {"PROJVAR": "proj", "SHARED": "proj", "TITLE": "proj", "HOLDS": "${PROJVAR}"}
        b, _ = read_board(text, project_vars=project)
        self.assertEqual(sorted(g.text for g in b.graphics), ["${HOLDS}", "board|proj|proj|T"])
        b, _ = read_board(text, project_vars={})
        self.assertEqual(sorted(g.text for g in b.graphics), ["${HOLDS}", "board|${PROJVAR}|board|T"])
        b, _ = read_board(text)
        self.assertEqual(sorted(g.text for g in b.graphics), ["${BPROP}|${PROJVAR}|${SHARED}|T", "${HOLDS}"])

    def test_what_draws_nothing(self):
        """Measured with pcbnew 10.0.8 (TextVariableCrossCheck checks the
        set): the stroke font draws nothing for spaces of many kinds, tabs,
        newlines, NUL and BOM, but draws a glyph for a carriage return and
        other characters Python calls whitespace; outline fonts may draw any
        of them but tabs and newlines; knocked-out text draws its box."""
        from autorouter.io.text_bounds import draws_nothing
        for t in ("", " ", "\t\n", "\x00", "\xa0\u3000\u2003\u200b\ufeff\u2028\u2029\u202f\u205f"):
            self.assertTrue(draws_nothing(t), repr(t))
        for t in ("\r", "\x0b", "\x0c", "\x1c", "\x85", "\u1680", " a", "~{}"):
            self.assertFalse(draws_nothing(t), repr(t))
        self.assertTrue(draws_nothing("\t\n", ttf=True))
        self.assertTrue(draws_nothing("", ttf=True))
        self.assertFalse(draws_nothing(" ", ttf=True))
        self.assertFalse(draws_nothing("\xa0", ttf=True))
        self.assertFalse(draws_nothing("", knockout=True))

    def test_tab_stops_as_measured(self):
        """KiCad 10.0.8 (w = 1 mm): the glyph after a tab starts 5/21 mm before
        a multiple of 4 mm; we take the multiple itself."""
        from autorouter.io.text_bounds import line_width
        mm_ = 1_000_000
        for s, stop in [("\tI", 4), ("III\tI", 4), ("IIII\tI", 8), ("IIIIIII\tI", 8),
                        ("IIIIIIII\tI", 12), ("WWWW\tI", 8), ("WWWWWWW\tI", 12),
                        ("W" * 12 + "\tI", 16), ("\t\tI", 8), ("I\t\t\tI", 12)]:
            self.assertAlmostEqual(line_width(s, mm_), (stop + 10 / 21) * mm_, places=3, msg=s)

    def test_render_cache_only_checks_the_estimate(self):
        """kicad-cli's DRC re-renders outline text from the font and never uses
        the saved outlines (measured), so the obstacle is the estimate for the
        text as it is now; the saved outlines only check it."""
        from tests.test_pcbnew_crosscheck import SYNTHETIC
        from autorouter.geometry import signed_dist_point_shape
        if not os.path.exists(SYNTHETIC):
            self.skipTest("run tests/fixtures/make_synthetic.py first")
        text = _text_of(SYNTHETIC)
        b, _ = read_board(text, SYNTHETIC)
        self.assertFalse([w for w in b.warnings if "outline" in w], b.warnings)
        node = next(n for n in parse(text).nodes("gr_text") if n.atoms()[0] == "Wide TTF")
        uid = str(node.value("uuid"))
        ax, ay = node.get("at").atoms()[:2]
        x, y = float(ax), float(ay)
        wide = next(g for g in b.graphics if g.uuid == uid)
        self.assertEqual(len(wide.shape), 1)
        # cache made for other text: ignored, with a warning; same box
        stale = text.replace('(render_cache "Wide TTF" 20', '(render_cache "Wide TTF!" 20')
        b2, _ = read_board(stale, SYNTHETIC)
        self.assertEqual(len([w for w in b2.warnings if "no render cache" in w]), 1, b2.warnings)
        self.assertEqual(next(g for g in b2.graphics if g.uuid == uid).shape, wide.shape)
        # text moved 20 mm by another tool, cache left behind: KiCad checks the
        # text where it now is, so the obstacle must cover that; it covers the
        # old outlines too, with a warning
        old_at = f"(at {ax} {ay} "
        self.assertEqual(text.count(old_at), 1)
        b3, _ = read_board(text.replace(old_at, f"(at {x + 20:g} {ay} "), SYNTHETIC)
        self.assertEqual(len([w for w in b3.warnings if "do not fit" in w]), 1, b3.warnings)
        g3 = next(g for g in b3.graphics if g.uuid == uid)
        self.assertEqual(len(g3.shape), 2)
        inside = lambda p, shp: signed_dist_point_shape((int(p[0] * 1e6), int(p[1] * 1e6)), shp) <= 0
        self.assertTrue(inside((x + 20, y), g3.shape[:1]))      # the text as it is now
        self.assertTrue(inside((x, y), g3.shape[1:]))           # the saved outlines
