"""The writer keeps every item's copper within +-COPPER_LIMIT
(kicad_pcb.COPPER_LIMIT, arc_fits), and KiCad still does what that limit is
built on: pcbnew (with KiCad's Python) and kicad-cli's DRC."""

import json
import os
import tempfile
import unittest

from autorouter import kicad_cli
from autorouter.io.kicad_pcb import COORD_LIMIT, COPPER_LIMIT, add_routing, arc_fits, track_text, via_text
from autorouter.model import Track, Via
from tests import hidden_desktop

try:
    from tests.kicad_python import import_pcbnew, no_problems
    pcbnew = import_pcbnew()
except ImportError:
    pcbnew = None

try:
    KICAD_CLI = kicad_cli.find_kicad_cli()
except kicad_cli.KicadCliError:
    KICAD_CLI = None

LIMIT = 2 ** 30 - 1    # the writer's, pinned here rather than read from the module
INT32_MAX = 2 ** 31 - 1
K = 100_000_000        # 3-4-5 arcs: radius 5K, centre exactly on a lattice point
W = 250_000            # 0.25 mm
VIA = dict(size=600_000, drill=300_000, layers=("F.Cu", "B.Cu"), net="N")
SIDES = [(axis, sign) for axis in (0, 1) for sign in (1, -1)]


def arc345(cx: int, cy: int, k: int = K, toward: int = -1):
    """An arc of radius 5k centred at (cx, cy), bulging away from the centre
    on its -y side (toward=-1) or +y side."""
    return ((cx - 3 * k, cy + toward * 4 * k), (cx, cy + toward * 5 * k), (cx + 3 * k, cy + toward * 4 * k))


def arc345x(cx: int, cy: int, k: int = K, toward: int = -1):
    """The same, on the centre's -x or +x side."""
    return ((cx + toward * 4 * k, cy - 3 * k), (cx + toward * 5 * k, cy), (cx + toward * 4 * k, cy + 3 * k))


def half_circle(r: int):
    return ((-r, 0), (0, -r), (r, 0))


def on(axis: int, c: int):
    """The point c along the x (0) or y (1) axis."""
    return (c, 0) if axis == 0 else (0, c)


def seg(start, end, w=W, net="N", **kw) -> Track:
    return Track(start=start, end=end, width=w, layer="F.Cu", net=net, **kw)


def arc_track(pts, w=W, net="N") -> Track:
    return Track(start=pts[0], mid=pts[1], end=pts[2], width=w, layer="F.Cu", net=net)


class WriterLimitTests(unittest.TestCase):
    def test_a_segments_copper(self):
        """Its ends grown by half its width, rounded up: to the limit and 1 nm
        past it, at each end, on each side of each axis."""
        for w in (W, W + 1, 0):
            h = (w + 1) // 2
            for axis, sign in SIDES:
                p, q = on(axis, sign * (LIMIT - h)), on(axis, sign * (LIMIT - h + 1))
                track_text(seg(p, (5, 5), w), "u")
                track_text(seg((5, 5), p, w), "u")
                for end, t in (("start", seg(q, (5, 5), w)), ("end", seg((5, 5), q, w))):
                    with self.assertRaisesRegex(ValueError, rf"^track u {end}: its copper reaches {LIMIT + 1} nm "
                                                rf"from the origin in {'xy'[axis]}, past the writer's limit of "
                                                rf"\+-{LIMIT} nm"):
                        track_text(t, "u")
        self.assertIn("(start 1073.741823 -1073.741823)", track_text(seg((LIMIT, -LIMIT), (0, 0), 0), "u"))
        with self.assertRaisesRegex(ValueError, "^track u width is -1 nm"):
            track_text(seg((0, 0), (1, 1), -1), "u")

    def test_a_vias_copper(self):
        """Its centre grown by half the larger of its size and drill, rounded up."""
        for size, drill in ((600_000, 300_000), (600_001, 300_000), (300_000, 700_001)):
            h = (max(size, drill) + 1) // 2
            v = dict(VIA, size=size, drill=drill)
            for axis, sign in SIDES:
                via_text(Via(pos=on(axis, sign * (LIMIT - h)), **v), "u")
                with self.assertRaisesRegex(ValueError, rf"^via u: its copper reaches {LIMIT + 1} nm from the "
                                            rf"origin in {'xy'[axis]}"):
                    via_text(Via(pos=on(axis, sign * (LIMIT - h + 1)), **v), "u")
        for what in ("size", "drill"):
            with self.assertRaisesRegex(ValueError, rf"^via u {what} is -1 nm"):
                via_text(Via(pos=(0, 0), **dict(VIA, **{what: -1})), "u")

    def test_degenerate_arcs(self):
        p = (100_000_000, 100_000_000)
        q = (p[0] + 10_000_000, p[1])
        for a, m, b in [(p, (p[0] + 5, p[1]), (p[0] + 10, p[1])),        # on a line
                        (p, (p[0] + 20, p[1]), (p[0] + 10, p[1])),       # on a line, mid outside
                        (p, p, q), (p, q, q), (p, q, p), (p, p, p)]:
            self.assertFalse(arc_fits(a, m, b, W), (a, m, b))
        self.assertTrue(arc_fits(*half_circle(5), 2))                    # a tiny arc is fine
        self.assertFalse(arc_fits(*half_circle(5), -1))

    def test_an_arcs_whole_circle(self):
        """The largest whole centre with centre + radius + half the width
        (rounded up) within the limit, and 1 nm past it, on each side of each
        axis; an odd width too."""
        for w in (W, W + 1, 2):
            h = (w + 1) // 2
            for k in (K, 1000, 1):
                c = LIMIT - 5 * k - h
                for make in (arc345, arc345x):
                    for sign in (1, -1):
                        at = (0, sign * c) if make is arc345 else (sign * c, 0)
                        past = (0, sign * (c + 1)) if make is arc345 else (sign * (c + 1), 0)
                        self.assertTrue(arc_fits(*make(*at, k=k, toward=-sign), w), (w, k, sign, make))
                        self.assertFalse(arc_fits(*make(*past, k=k, toward=-sign), w), (w, k, sign, make))

    def test_the_widest_half_circle(self):
        for w in (W, W + 1):
            r = LIMIT - (w + 1) // 2
            self.assertTrue(arc_fits(*half_circle(r), w))
            self.assertFalse(arc_fits(*half_circle(r + 1), w))

    def test_what_kicad_mishandled_is_refused(self):
        """The items measured on 10.0.9 (the comment at kicad_pcb.COORD_LIMIT)."""
        self.assertFalse(arc_fits(*half_circle(1_074_000_000), W))      # pcbnew asserted; kicad-cli: slivers
        self.assertTrue(arc_fits(*half_circle(1_073_000_000), W))       # clean
        self.assertFalse(arc_fits(*arc345(0, 2_147_483_548), W))        # became a segment
        near = ((-525243053, 2147380164), (-525214558, 2147380621), (-525201171, 2147383724))
        self.assertFalse(arc_fits(*near, W))                            # radius 0.1 mm: copper past 2**31
        across = ((-2111312190, 1750858984), (1353170191, -1325415175), (2134893365, 1051333810))
        self.assertFalse(arc_fits(*across, W))                          # "Overflow in rescale"
        for sx in (1, -1):                                              # boxes that wrapped
            with self.assertRaisesRegex(ValueError, "past the writer's limit"):
                track_text(seg((sx * (COORD_LIMIT - 4_000_000), 0), (sx * COORD_LIMIT, 0)), "u")
            with self.assertRaisesRegex(ValueError, "past the writer's limit"):
                via_text(Via(pos=(sx * COORD_LIMIT, 0), **VIA), "u")

    def test_add_routing_refuses_and_names_the_item(self):
        board = '(kicad_pcb (version 20260206) (layers (0 "F.Cu" signal)))\n'
        a, m, b = half_circle(1_074_000_000)
        with self.assertRaisesRegex(ValueError, "^track abc: an arc the writer refuses"):
            add_routing(board, [Track(start=a, mid=m, end=b, width=W, layer="F.Cu", net="N", uuid="abc")], [])
        with self.assertRaisesRegex(ValueError, "^track def end: its copper reaches"):
            add_routing(board, [seg((0, 0), (LIMIT, 0), uuid="def")], [])
        out = add_routing(board, [Track(start=(0, 0), mid=(5, -5), end=(10, 0), width=W, layer="F.Cu", net="N")], [])
        self.assertIn("(arc", out)


HEAD = ('(kicad_pcb (version 20260206) (generator "pcbnew") (generator_version "10.0")\n'
        '(layers (0 "F.Cu" signal) (2 "B.Cu" signal) (25 "Edge.Cuts" user))\n')


def _mm(v: int) -> str:
    return f"{v / 1e6:.6f}"


def _uid(i: int) -> str:
    return f"00000000-0000-0000-0000-{i:012x}"


def raw_seg(a, b, w=W, net=None):
    n = f' (net "{net}")' if net else ""
    return (f'(segment (start {_mm(a[0])} {_mm(a[1])}) (end {_mm(b[0])} {_mm(b[1])}) (width {_mm(w)}) '
            f'(layer "F.Cu"){n} (uuid "{{uuid}}"))')


def raw_via(p, net=None, size=600_000, drill=300_000):
    n = f' (net "{net}")' if net else ""
    return (f'(via (at {_mm(p[0])} {_mm(p[1])}) (size {_mm(size)}) (drill {_mm(drill)}) (layers "F.Cu" "B.Cu")'
            f'{n} (uuid "{{uuid}}"))')


def raw_arc(a, m, b, w=W):
    return (f'(arc (start {_mm(a[0])} {_mm(a[1])}) (mid {_mm(m[0])} {_mm(m[1])}) (end {_mm(b[0])} {_mm(b[1])}) '
            f'(width {_mm(w)}) (layer "F.Cu") (uuid "{{uuid}}"))')


def raw_pad(p, net):
    """A footprint with one SMD pad: a pad's net is fixed, so KiCad cannot
    give the copper touching it another net (padless copper that touches
    takes one net when the board loads)."""
    return (f'(footprint "probe:pad" (layer "F.Cu") (uuid "{{uuid}}") (at {_mm(p[0])} {_mm(p[1])})\n'
            f'  (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net "{net}")))')


def board_text(items: list) -> str:
    """A board of the raw items, each given a uuid by its index."""
    return HEAD + "".join(x.replace("{uuid}", _uid(i)) + "\n" for i, x in enumerate(items)) + ")\n"


@unittest.skipUnless(pcbnew, "needs KiCad's Python")
class PcbnewLimitTests(unittest.TestCase):
    """What pcbnew does at the writer's limit and past KiCad's. A KiCad update
    that changes one fails here."""

    def setUp(self):
        self.boards = []                    # the loaded items live as long as their board

    def load_text(self, text: str, what: str) -> list:
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "limits.kicad_pcb")
            with open(p, "w", encoding="utf-8", newline="\n") as f:
                f.write(text)
            with no_problems(what):
                board = pcbnew.LoadBoard(p)
        self.boards.append(board)
        return list(board.GetTracks())

    def load(self, items: list, what: str) -> dict:
        """The raw items as one board; its tracks and vias by their index."""
        return {int(t.m_Uuid.AsString().rsplit("-", 1)[1], 16): t
                for t in self.load_text(board_text(items), what)}

    def test_values_past_the_limit_are_clamped(self):
        xs = [COORD_LIMIT, COORD_LIMIT + 1, -COORD_LIMIT, -COORD_LIMIT - 1, INT32_MAX + 1]
        got = self.load([raw_seg((x, 0), (0, x)) for x in xs], "clamped coordinates")
        self.assertEqual([(got[i].GetStart().x, got[i].GetEnd().y) for i in range(len(xs))],
                         [(min(max(x, -COORD_LIMIT), COORD_LIMIT),) * 2 for x in xs])

    def test_copper_past_2_31_gets_a_wrapped_box_and_no_problem(self):
        """A track or via whose copper crosses 2**31 loads with nothing
        reported (``load`` raises on a problem), and its bounding box does not
        hold it."""
        items, at = [], []
        for sx in (1, -1):
            items += [raw_seg((sx * (COORD_LIMIT - 4_000_000), 0), (sx * COORD_LIMIT, 0)),
                      raw_via((sx * COORD_LIMIT, 0))]
            at += [sx * COORD_LIMIT] * 2
        got = self.load(items, "copper past 2**31")
        for i, x in enumerate(at):
            bb = got[i].GetBoundingBox()
            self.assertFalse(bb.GetLeft() <= x <= bb.GetRight(), (i, bb.GetLeft(), bb.GetRight()))

    def test_an_arc_past_the_limit_is_a_problem(self):
        """A half circle of radius 1,074 mm spans more than 2**31 - 1: pcbnew
        asserts ("Overflow converting"); 1,073 mm is clean."""
        self.load([raw_arc(*half_circle(1_073_000_000))], "a half circle of 1,073 mm")
        with self.assertRaisesRegex(RuntimeError, "KiCad reported"):
            self.load([raw_arc(*half_circle(1_074_000_000))], "a half circle of 1,074 mm")

    def test_an_arc_whose_centre_is_out_of_range_is_a_segment(self):
        """KiCad's centre bound lies between the writer's limit and 2**31 - 50
        on each side of each axis (measured: 2**31 - 104 to 2**31 - 99), for
        a tiny arc and a 0.5 m one; three points on a line make a segment."""
        hi = INT32_MAX - 50
        cases = []
        for k, w in ((10, 2), (K, W)):
            inside = LIMIT - 5 * k - (w + 1) // 2 if k == 10 else LIMIT
            for at, kind in ((inside, "PCB_ARC"), (hi, "PCB_TRACK")):
                cases += [((arc345(0, at, k=k), w), kind), ((arc345(0, -at, k=k, toward=1), w), kind),
                          ((arc345x(at, 0, k=k), w), kind), ((arc345x(-at, 0, k=k, toward=1), w), kind)]
        cases += [((((0, 0), (5, 0), (10, 0)), W), "PCB_TRACK"), ((((0, 0), (0, 0), (10, 0)), W), "PCB_TRACK")]
        got = self.load([raw_arc(*pts, w=w) for (pts, w), _ in cases], "arcs at the centre bound")
        self.assertEqual([got[i].GetClass() for i in range(len(cases))], [kind for _, kind in cases])

    def test_what_the_writer_writes_at_its_limit_keeps_its_box(self):
        """Segments, vias and arcs written at the limit on each side of each
        axis load as written, nothing reported, each box holding the item's
        points grown by half its width or size."""
        h = (W + 1) // 2
        tracks, vias = [], []
        for axis, sign in SIDES:
            tracks.append(seg(on(axis, sign * (LIMIT - h - 4_000_000)), on(axis, sign * (LIMIT - h))))
            make = arc345x if axis == 0 else arc345
            tracks.append(arc_track(make(*on(axis, sign * (LIMIT - 6)), k=1, toward=-sign), w=2))
            tracks.append(arc_track(make(*on(axis, sign * (LIMIT - 5000 - h)), k=1000, toward=-sign)))
            vias.append(Via(pos=on(axis, sign * (LIMIT - 300_000)), **VIA))
        tracks.append(arc_track(half_circle(LIMIT - h)))
        ours = {t.start: (t, [t.start, t.end] + ([t.mid] if t.mid else []), (t.width + 1) // 2) for t in tracks}
        ours.update({v.pos: (v, [v.pos], (max(v.size, v.drill) + 1) // 2) for v in vias})
        self.assertEqual(len(ours), len(tracks) + len(vias))
        got = self.load_text(add_routing(HEAD + ")\n", tracks, vias), "the writer's limit")
        self.assertEqual(len(got), len(ours))
        for item in got:
            s = item.GetStart()
            mine, pts, half = ours[(s.x, s.y)]
            kind = "PCB_VIA" if isinstance(mine, Via) else "PCB_ARC" if mine.mid else "PCB_TRACK"
            self.assertEqual(item.GetClass(), kind, pts)
            bb = item.GetBoundingBox()
            self.assertLessEqual(bb.GetLeft(), min(p[0] for p in pts) - half, pts)
            self.assertGreaterEqual(bb.GetRight(), max(p[0] for p in pts) + half, pts)
            self.assertLessEqual(bb.GetTop(), min(p[1] for p in pts) - half, pts)
            self.assertGreaterEqual(bb.GetBottom(), max(p[1] for p in pts) + half, pts)


def shorts(edge: int, axis: int = 0, sign: int = 1):
    """Copper of nets A, B, D and F, each from a pad of its own: A's track
    ends with its copper at ``edge`` (along the axis, on the sign's side) and
    B's crosses it 1 mm in; D's via has its copper at ``edge`` and F's track
    crosses it. (pads, tracks, vias): pads raw, the rest model items."""
    def P(x, y):
        return (sign * x, y) if axis == 0 else (y, sign * x)
    e, c = edge - W // 2, edge - 300_000
    pads = [raw_pad(P(edge - 4_500_000, 0), "A"), raw_pad(P(edge - 1_000_000, -2_000_000), "B"),
            raw_pad(P(c, 4_000_000), "D"), raw_pad(P(c - 2_000_000, 2_000_000), "F")]
    tracks = [seg(P(edge - 4_500_000, 0), P(e, 0), net="A"),
              seg(P(edge - 1_000_000, -2_000_000), P(edge - 1_000_000, 1_000_000), net="B"),
              seg(P(c, 4_000_000), P(c, 2_000_000), net="D"),
              seg(P(c - 2_000_000, 2_000_000), P(c, 2_000_000), net="F")]
    return pads, tracks, [Via(pos=P(c, 2_000_000), **dict(VIA, net="D"))]


@unittest.skipUnless(KICAD_CLI, "needs kicad-cli")
class KicadCliLimitTests(unittest.TestCase):
    """kicad-cli's DRC at the writer's limit and past KiCad's, run on the
    hidden desktop (tests/hidden_desktop.py) whoever runs the tests: these
    boards are made to trouble KiCad."""

    def drc(self, text: str) -> tuple[dict, str]:
        with tempfile.TemporaryDirectory() as d:
            p, out, log = (os.path.join(d, n) for n in ("b.kicad_pcb", "b.json", "log.txt"))
            with open(p, "w", encoding="utf-8", newline="\n") as f:
                f.write(text)
            r = hidden_desktop.run([KICAD_CLI, "pcb", "drc", "--format", "json", "--units", "mm",
                                    "--severity-all", "-o", out, p], 600, output=log)
            with open(log, encoding="utf-8", errors="replace") as f:
                said = f.read()
            self.assertEqual((r.code, r.timed_out, r.windows), (0, False, []), said)
            with open(out, encoding="utf-8") as f:
                return json.load(f), said

    def found(self, text: str) -> set:
        """What DRC found, by type and the items' nets (positions left out)."""
        rep, _ = self.drc(text)
        skip = {"invalid_outline", "track_dangling", "via_dangling", "lib_footprint_issues"}
        return {(v["type"], tuple(sorted(i["description"].split(" on ")[0] for i in v["items"])))
                for v in rep["violations"] if v["type"] not in skip}

    def test_at_the_writers_limit_drc_finds_what_it_finds_at_the_origin(self):
        """On each side of each axis, as the writer writes it; past 2**31
        (written by hand: the writer refuses it) DRC misses the via shorted
        to F's track."""
        short = ("shorting_items", ("Track [F]", "Via [D]"))
        pads, tracks, vias = shorts(10_000_000)
        origin = self.found(add_routing(board_text(pads), tracks, vias))
        self.assertIn(short, origin)
        self.assertIn(("tracks_crossing", ("Track [A]", "Track [B]")), origin)
        for axis, sign in SIDES:
            pads, tracks, vias = shorts(LIMIT, axis, sign)
            self.assertEqual(self.found(add_routing(board_text(pads), tracks, vias)), origin, (axis, sign))
        for axis, sign in SIDES:
            pads, tracks, vias = shorts(COORD_LIMIT + W // 2, axis, sign)
            raw = [raw_seg(t.start, t.end, net=t.net) for t in tracks] + [raw_via(v.pos, net=v.net) for v in vias]
            self.assertNotIn(short, self.found(board_text(pads + raw)), (axis, sign))

    def test_no_sign_of_a_board_that_makes_pcbnew_assert(self):
        """A half circle of radius 1,074 mm (pcbnew asserts on it): kicad-cli
        shows no window, says nothing of it and exits 0, and its DRC finds
        copper slivers that are not there at 1,073 mm."""
        for r, slivers in ((1_073_000_000, 0), (1_074_000_000, 4)):
            rep, said = self.drc(board_text([raw_arc(*half_circle(r))]))
            self.assertEqual(sum(v["type"] == "copper_sliver" for v in rep["violations"]), slivers, r)
            self.assertNotIn("assert", said.lower())
            self.assertNotIn("overflow", said.lower())


if __name__ == "__main__":
    unittest.main()
