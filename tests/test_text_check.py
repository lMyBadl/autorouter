"""Copper text checked against kicad-cli's drawing of it (autorouter.text_check)."""

import glob
import gettext
import itertools
import json
import math
import os
import random
import re
import shutil
import struct
import tempfile
import unittest
import uuid as uuidlib
from collections import Counter
from contextlib import contextmanager
from unittest import mock

from tests import ROOT
from autorouter import kicad_cli
from autorouter.geometry import Capsule, RPoly, shape_bbox, signed_dist_point_prim, signed_dist_point_shape
from autorouter.io.kicad_pcb import (load_board, pad_number, pinned_variables, read_board, splice, text_hidden,
                                     text_nodes, written_without_copper)
from autorouter.io.sexpr import parse
from autorouter.load import load_checked, require_checked
from autorouter.model import CopperGraphic
from autorouter.text_check import (_MSGID, _SLACK, _STEPS, _catalog_dirs, _convex, _project_copy, _read_plot,
                                   check_board_text, copper_stack, covered, find_substitutions, move_step,
                                   outline_points, owners_by_move, RunOwners, pad_numbers_read, parse_gerber,
                                   pin_variables, plot_copper_text, run_copy, run_numbers, settle,
                                   substitution_patterns)

SYNTHETIC = os.path.join(ROOT, "tests", "fixtures", "synthetic", "synthetic.kicad_pcb")
MM = 1_000_000

try:
    kicad_cli.find_kicad_cli()
    HAVE_CLI = True
except kicad_cli.KicadCliError:  # pragma: no cover
    HAVE_CLI = False


def _read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def _strip_render_cache(text: str) -> str:
    root = parse(text)
    caches = []

    def walk(n):
        for c in n.nodes():
            if c.head == "render_cache":
                caches.append(c)
            else:
                walk(c)
    walk(root)
    return splice(text, root, caches, [])


def moved(outline, shift):
    """The outline moved by shift (nm)."""
    dx, dy = shift
    return tuple(Capsule((p.a[0] + dx, p.a[1] + dy), (p.b[0] + dx, p.b[1] + dy), p.r)
                 if isinstance(p, Capsule) else RPoly(tuple((x + dx, y + dy) for x, y in p.pts), p.r)
                 for p in outline)


def _texts(board):
    return [g for g in board.graphics if g.kind in ("text", "textbox")]


def _rect(x0, y0, x1, y1):
    return RPoly(((x0, y0), (x1, y0), (x1, y1), (x0, y1)))


def _grown_box(box, d):
    return (box[0] - d, box[1] - d, box[2] + d, box[3] + d)


def _write(d, name, text, project=None):
    p = os.path.join(d, name + ".kicad_pcb")
    with open(p, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    if project is not None:
        with open(os.path.join(d, name + ".kicad_pro"), "w", encoding="utf-8") as f:
            f.write(project)
    return p


class GerberTests(unittest.TestCase):
    HEAD = "%FSLAX46Y46*%\n%MOMM*%\n%LPD*%\nG01*\n%ADD10C,0.100000*%\n%ADD11R,0.300000X0.400000*%\n"

    def test_regions_in_board_coordinates(self):
        g = (self.HEAD + "G36*\nX1000000Y-2000000D02*\nG01*\nX3000000Y-2000000D01*\n"
             "Y-4000000D01*\nX1000000D01*\nX1000000Y-2000000D01*\nG37*\n"
             "%LPC*%\nG36*\nX1500000Y-2500000D02*\nX2000000Y-2500000D01*\n"
             "X2000000Y-3000000D01*\nG37*\n%LPD*%\nM02*\n")
        self.assertEqual(parse_gerber(g),
                         [(RPoly(((1_000_000, 2_000_000), (3_000_000, 2_000_000), (3_000_000, 4_000_000),
                                  (1_000_000, 4_000_000), (1_000_000, 2_000_000))),)])

    def test_five_decimals(self):
        g = "%FSLAX45Y45*%\n%MOMM*%\nG36*\nX100Y-200D02*\nX300Y-200D01*\nX300Y-400D01*\nG37*\n"
        self.assertEqual(parse_gerber(g), [(RPoly(((1000, 2000), (3000, 2000), (3000, 4000))),)])

    def test_draws_and_flashes(self):
        """Stroke text and text-box borders are draws: capsules of the pen
        (exact: the plot is in whole nanometres); a flash is a disc holding
        its aperture,
        or, given a list, a position listed there and not drawn."""
        g = self.HEAD + "D10*\nX0Y0D02*\nX5000000Y0D01*\nD11*\nX7000000Y-1000000D03*\nM02*\n"
        draw, flash = parse_gerber(g)
        self.assertEqual(draw, (Capsule((0, 0), (5_000_000, 0), 50_000),))
        (disc,) = flash
        self.assertEqual((disc.a, disc.b), ((7_000_000, 1_000_000),) * 2)
        self.assertEqual(disc.r, math.ceil(math.hypot(300_000, 400_000) / 2))
        flashes = []
        self.assertEqual(parse_gerber(g, flashes), [draw])
        self.assertEqual(flashes, [(7_000_000, 1_000_000)])

    def test_flashes_must_be_the_pads(self):
        """A copy's pads are dots on F.Cu, and text is never flashed: a
        drawing whose flashes are not exactly the dots is refused."""
        one = self.HEAD + "D10*\nX0Y0D03*\nM02*\n"
        self.assertEqual(_read_plot(one, "F.Cu", 1), ([], []))
        for layer, pads in (("F.Cu", 2), ("F.Cu", 0), ("B.Cu", 0), ("B.Cu", 1)):
            with self.assertRaisesRegex(kicad_cli.KicadCliError, "flashes"):
                _read_plot(one, layer, pads)
        self.assertEqual(_read_plot(self.HEAD + "M02*\n", "B.Cu", 1), ([], []))

    @staticmethod
    def _drawing(dx=0, code=10, longer=0):
        """A line and an arc drawn with a pen, and a region with an arc in
        its contour, moved dx nm along x."""
        return (f"%FSLAX46Y46*%\n%MOMM*%\n%LPD*%\nG01*\n%ADD{code}C,0.150000*%\nG75*\nD{code}*\n"
                f"X{1_000_000 + dx}Y-2000000D02*\nX{3_000_000 + dx + longer}Y-2000000D01*\n"
                f"G03X{3_000_000 + dx + longer}Y-4000000I0J-1000000D01*\n"
                f"G36*\nG01*\nX{5_000_000 + dx}Y-1000000D02*\nX{6_000_000 + dx}Y-1000000D01*\n"
                f"G02X{6_000_000 + dx}Y-3000000I0J-1000000D01*\nG01*\nX{5_000_000 + dx}Y-1000000D01*\nG37*\nM02*\n")

    def test_keys_are_what_kicad_wrote(self):
        """Each outline's key is what KiCad wrote for it, exactly: its
        aperture as defined (whatever its number), each segment's mode, end
        and arc centre offset from its first point, and where that point is
        (board nm). The same drawing moved by whole nanometres has the same
        shapes at moved points; a line 1 nm longer has another shape."""
        pen = ("C", "0.150000")
        keys = []
        out = parse_gerber(self._drawing(), keys=keys)
        self.assertEqual(len(keys), len(out))
        self.assertEqual(keys, [
            (("draw", pen, 1, 2_000_000, 0, 0, 0), 1_000_000, 2_000_000),
            (("draw", pen, 3, 0, -2_000_000, 0, -1_000_000), 3_000_000, 2_000_000),
            (("region", (1, 1_000_000, 0, 0, 0), (2, 1_000_000, -2_000_000, 0, -1_000_000), (1, 0, 0, 0, 0)),
             5_000_000, 1_000_000)])
        there = []
        parse_gerber(self._drawing(dx=1_234_567, code=11), keys=there)
        self.assertEqual(there, [(k, x + 1_234_567, y) for k, x, y in keys])
        longer = []
        parse_gerber(self._drawing(longer=1), keys=longer)
        self.assertEqual([k == m for k, m in zip(keys, longer)], [False, False, True])

    def test_arcs_are_held(self):
        """A multi-quadrant arc draw (G75, G02/G03) is held by its capsules:
        every point of the true stroke lies inside them."""
        # a quarter circle of radius 2 mm about (0, 0), (2, 0) counter-clockwise to (0, 2), Gerber y up
        g = self.HEAD + "G75*\nD10*\nX2000000Y0D02*\nG03X0Y2000000I-2000000J0D01*\nM02*\n"
        (arc,) = parse_gerber(g)
        for k in range(101):
            t = math.pi / 2 * k / 100
            for rr in (1_950_000, 2_000_000, 2_050_000):     # inner edge, centre line, outer edge
                p = (rr * math.cos(t), -rr * math.sin(t))       # board y = -Gerber y
                self.assertLessEqual(signed_dist_point_shape(p, arc), 0.5, (k, rr))
        # clockwise from the same point to the same point: the other three quarters
        g = self.HEAD + "G75*\nD10*\nX2000000Y0D02*\nG02X0Y2000000I-2000000J0D01*\nM02*\n"
        (arc,) = parse_gerber(g)
        self.assertLessEqual(signed_dist_point_shape((-2_000_000, 0), arc), 0)
        self.assertGreater(signed_dist_point_shape((1_414_214, -1_414_214), arc), 0)

    def test_what_cannot_be_bounded_is_refused(self):
        macro = "%FSLAX46Y46*%\n%MOMM*%\n%AMRR*1,1,0.5,0,0*%\n%ADD12RR*%\nD12*\nX0Y0D03*\n"
        with self.assertRaises(ValueError):
            parse_gerber(macro)
        with self.assertRaises(ValueError):
            parse_gerber(self.HEAD + "G74*\nD10*\nX0Y0D02*\nG03X1000Y1000I1000J0D01*\n")


class RunCopyTests(unittest.TestCase):
    """The board a kicad-cli run draws (no kicad-cli: the reader reads it)."""

    def setUp(self):
        self.text = _read(SYNTHETIC)
        self.root = parse(self.text)
        self.full, _ = read_board(self.text)

    def _pads_in(self, fp):
        return sum(1 for _ in fp.nodes("pad"))

    def _dots_in(self, fp, numbers=None):
        """The footprint's pads that are dots on F.Cu in a copy: those on
        copper (with ``numbers``, of those only the ones KiCad numbers so)."""
        return sum(1 for p in fp.nodes("pad")
                   if str(p.atoms()[1]) != "np_thru_hole" and not written_without_copper(p)
                   and (numbers is None or pad_number(p) in numbers))

    def test_keeps_text_and_pads_as_dots(self):
        """Every pad stays, as a 10 um dot: on F.Cu if KiCad numbers it; the
        board's two NPTH pads stay NPTH, the dot the size of its drill, with
        no copper."""
        copy, pads = run_copy(self.text, self.root)
        only, _ = read_board(copy)
        self.assertTrue(self.full.tracks and self.full.vias and self.full.pads and self.full.zones)
        self.assertEqual((only.tracks, only.vias, only.zones), ([], [], []))
        self.assertEqual(len(only.pads), sum(self._pads_in(fp) for fp in self.root.nodes("footprint")))
        self.assertEqual(sum(p.kind == "np_thru_hole" for p in self.full.pads), 2)
        self.assertEqual(pads, len(only.pads) - 2)
        ident = lambda p: (p.footprint, p.number, p.net, p.pos)
        self.assertEqual(sorted(map(ident, only.pads), key=repr), sorted(map(ident, self.full.pads), key=repr))
        for p in only.pads:
            if p.kind == "np_thru_hole":
                self.assertEqual((p.layers, p.drill.w), ([], 10_000))
            else:                               # a 10 um dot on F.Cu
                self.assertEqual((p.kind, p.layers, shape_bbox(p.shapes["F.Cu"])),
                                 ("smd", ["F.Cu"], (p.pos[0] - 5_000, p.pos[1] - 5_000, p.pos[0] + 5_000, p.pos[1] + 5_000)))
        kinds = lambda b: sorted((g.kind, g.layer, g.font, g.text, g.shape) for g in _texts(b))
        self.assertEqual(kinds(only), kinds(self.full))
        self.assertEqual([g for g in only.graphics if g.kind not in ("text", "textbox")], [])

    def test_pads_keep_what_decides_their_number(self):
        """KiCad clears the number of an NPTH pad and of a pad written
        without copper (measured with pcbnew 10.0.8), and text shows the
        first pad with a number: the copy keeps what decides it, so KiCad
        reads the copy's pads as the board's. Those two are off copper;
        every other pad, even one written with an empty number (KiCad keeps
        it, and it is on copper), is a dot on F.Cu."""
        copy, pads = run_copy(PADS_BOARD, parse(PADS_BOARD))
        full, _ = read_board(PADS_BOARD)
        only, _ = read_board(copy)
        self.assertEqual([p.number for p in full.pads], ["", "", "1", "", "2", "3", ""])
        self.assertEqual([(p.number, p.net) for p in only.pads], [(p.number, p.net) for p in full.pads])
        self.assertEqual([g.text for g in _texts(full)], ["SIG IN7 NOLAYERS PASTE"])
        self.assertEqual([g.text for g in _texts(only)], ["SIG IN7 NOLAYERS PASTE"])
        self.assertEqual(pads, 4)
        kinds = [(str(n.atoms()[1]), [str(a) for a in n.get("layers").atoms()])
                 for fp in parse(copy).nodes("footprint") for n in fp.nodes("pad")]
        self.assertEqual(kinds, [("smd", ["F.Paste"]), ("np_thru_hole", ["*.Cu", "*.Mask"]), ("smd", ["F.Cu"]),
                                 ("smd", ["*.Mask"]), ("smd", ["F.Cu"]), ("smd", ["F.Cu"]), ("smd", ["F.Cu"])])

    def test_a_moved_copy_holds_the_pads_its_text_reads(self):
        """Footprint text drawn moved is drawn from a copy of its footprint
        that shows only it. When all it shows of pads is pad data with
        written numbers, the copy holds only the pads KiCad numbers so, in
        file order (so the first of each number, the one KiCad reads, is
        still first); text showing any other variable, a cross-reference or
        a nested variable keeps every pad, and text showing none keeps none."""
        everything = ["PASTE", "NPTH", "SIG", "THM", "IN7", "NOLAYERS", "EMPTY"]
        cases = [("${NET_NAME(2)}${PIN_NAME(1)}", ["SIG", "IN7"]), ("${NET_NAME()}", ["PASTE", "NPTH", "THM", "EMPTY"]),
                 ("${SHORT_NET_NAME(3)} ${NET_NAME(9)}", ["NOLAYERS"]), ("PLAIN", []),
                 ("${REFERENCE}${NET_NAME(1)}", everything), ("${NET_NAME(${X})}", everything),
                 ("${U1:NET_NAME(1)}", everything), ("${NET_NAME(1)x}", everything), ("${NET_NAME(1", everything)]
        extra = "".join(f'\t\t(fp_text user "{s}" (at 0 {5 + k} 0) (layer "F.Cu") '
                        f'(effects (font (size 1 1) (thickness 0.15))))\n' for k, (s, _) in enumerate(cases))
        text = PADS_BOARD.replace('\t\t(pad "1" smd rect (at 0 0)', extra + '\t\t(pad "1" smd rect (at 0 0)', 1)
        root = parse(text)
        fp = next(iter(root.nodes("footprint")))
        node = {str(c.atoms()[1]): c for c in fp.nodes("fp_text")}
        for s, nets in cases:
            copy, pads = run_copy(text, root, {node[s].span[0]: (_STEPS[0], 0)})
            fps = list(parse(copy).nodes("footprint"))
            self.assertEqual(len(fps), 2)
            kept = list(fps[1].nodes("pad"))
            self.assertEqual([str(p.get("net").atoms()[-1]) for p in kept], nets, s)
            self.assertEqual(pads, 4 + sum(1 for p in kept if p.get("layers") is not None
                                           and [str(a) for a in p.get("layers").atoms()] == ["F.Cu"]), s)
            self.assertEqual(pad_numbers_read(node[s]) is None, nets == everything and s != "PLAIN", s)

    def test_keeps_only_the_texts_asked_for(self):
        """Other text goes; a footprint field is hidden instead, on its own
        layer, so text showing its value (or its ${LAYER}) reads the same."""
        back = next(g for g in _texts(self.full) if g.text == "BACK U2")       # "BACK ${REFERENCE}"
        value = next(g for g in _texts(self.full) if g.text == "FIXTURE")      # U1's Value field
        copy, _ = run_copy(self.text, self.root, {back.src: (0, 0)})
        only, _ = read_board(copy)
        self.assertEqual([(g.text, g.layer) for g in _texts(only)], [("BACK U2", "B.Cu")])
        field = next(c for fp in parse(copy).nodes("footprint") for c in fp.nodes("property")
                     if c.atoms()[:2] == ["Value", "FIXTURE"])
        self.assertEqual((field.value("layer"), text_hidden(field)), (value.layer, True))
        only, _ = read_board(run_copy(self.text, self.root, {value.src: (0, 0)})[0])
        self.assertEqual([g.text for g in _texts(only)], ["FIXTURE"])

    def test_a_kept_cache_gives_the_same_copy(self):
        """Footprint copies kept between the runs of one board (the check's
        cache) give the same copy as made afresh, whatever each run shows."""
        texts = _texts(self.full)
        fp_text = next(g for g in texts if g.footprint)
        cache = {}
        for show in (None, {g.src: (0, 0) for g in texts}, {fp_text.src: (0, 0)}, {texts[0].src: (0, 0)},
                     {fp_text.src: (MM, 2 * MM)}, {fp_text.src: (0, 0)}, None):
            self.assertEqual(run_copy(self.text, self.root, show, cache), run_copy(self.text, self.root, show))
        self.assertTrue(cache)

    def test_moved_text_is_the_text_moved(self):
        """Every text moved (board text by its coordinates, a text box by its
        corners, footprint text by a copy of its footprint that shows only
        it and holds the pads it reads, on rotated and flipped footprints)
        is read in the copy exactly where it was, moved: its saved outlines
        moved with it, and the footprint it was in no longer shows it."""
        texts = _texts(self.full)
        self.assertEqual(len(texts), 13)
        self.assertTrue({"textbox"} < {g.kind for g in texts} and any(g.footprint for g in texts))
        shifts = {g.src: (3 * MM + 1_234_567 * k, 2 * MM + 7 * k) for k, g in enumerate(texts)}
        copy, pads = run_copy(self.text, self.root, shifts)
        by_src = {c.span[0]: (fp, c) for fp in self.root.nodes("footprint") for c in fp.nodes()}
        self.assertEqual(pads, sum(self._dots_in(fp) for fp in self.root.nodes("footprint"))
                         + sum(self._dots_in(by_src[g.src][0], pad_numbers_read(by_src[g.src][1]))
                               for g in texts if g.src in by_src))
        only, _ = read_board(copy)
        self.assertFalse([w for w in only.warnings if "do not fit" in w], only.warnings)
        self.assertEqual(len(_texts(only)), len(texts))
        for g in texts:
            (h,) = [h for h in _texts(only) if h.uuid == g.uuid]
            self.assertEqual((h.text, h.layer, h.shape), (g.text, g.layer, moved(g.shape, shifts[g.src])), g.text)


class PinTests(unittest.TestCase):
    BOARD = """(kicad_pcb (version 20260206)
\t(title_block (title "T ${FILEPATH}"))
\t(property "P" "${VCSHASH}")
\t(gr_text "${FILEPATH} ${VCSSHORTHASH} ${filepath}" (layer "F.Cu"))
\t(footprint "a:b" (property "Reference" "U1") (fp_text user "${FILEPATH}" (layer "F.Cu")))
\t(footprint "a:b" (property "Reference" "U2") (property "FILEPATH" "mine")
\t\t(fp_text user "${FILEPATH} ${VCSHASH}" (layer "F.Cu")))
)
"""

    def test_values_written_out_but_not_where_a_field_wins(self):
        values = {"FILEPATH": 'C:\\dir "x"\\b.kicad_pcb', "VCSHASH": "0" * 40, "VCSSHORTHASH": "0" * 8}
        root = parse(pin_variables(self.BOARD, values))
        self.assertEqual(root.get("title_block").value("title"), 'T C:\\dir "x"\\b.kicad_pcb')
        self.assertEqual(root.get("property").atoms()[1], "0" * 40)
        self.assertEqual(root.get("gr_text").atoms()[0], values["FILEPATH"] + " 00000000 ${filepath}")
        u1, u2 = root.nodes("footprint")
        self.assertEqual(u1.get("fp_text").atoms()[1], values["FILEPATH"])
        self.assertEqual(u2.get("fp_text").atoms()[1], "${FILEPATH} " + "0" * 40)   # U2's field wins

    def test_nothing_to_pin_leaves_the_text_alone(self):
        text = _read(SYNTHETIC)
        self.assertIs(pin_variables(text, pinned_variables(SYNTHETIC)), text)

    def test_project_variables(self):
        with tempfile.TemporaryDirectory() as d:
            pro = os.path.join(d, "x.kicad_pro")
            with open(pro, "w", encoding="utf-8") as f:
                f.write('{"meta": {"version": 3}, "text_variables": {"A": "at ${FILEPATH}", "B": "b"}}')
            tv = json.loads(_project_copy(pro, {"FILEPATH": "C:\\p"}))["text_variables"]
        self.assertEqual(tv, {"A": "at C:\\p", "B": "b"})


# KiCad numbers these pads "", "", "1", "", "2", "3" (a paste-only pad, an
# NPTH pad, a thru-hole pad written with masks only, a pad on a copper layer
# the board lacks, a pad with no layers given: measured with pcbnew 10.0.8)
PADS_BOARD = """(kicad_pcb (version 20260206) (generator "pcbnew") (generator_version "10.0")
\t(general (thickness 1.6) (legacy_teardrops no))
\t(layers (0 "F.Cu" signal) (4 "In1.Cu" signal) (6 "In2.Cu" signal) (2 "B.Cu" signal) (13 "F.Paste" user)
\t\t(1 "F.Mask" user) (3 "B.Mask" user) (25 "Edge.Cuts" user) (35 "F.Fab" user))
\t(setup (pad_to_mask_clearance 0))
\t(footprint "a:b" (layer "F.Cu") (at 10 10)
\t\t(property "Reference" "U1" (at 0 -3 0) (layer "F.Fab") (effects (font (size 1 1) (thickness 0.15))))
\t\t(fp_text user "${NET_NAME(1)} ${NET_NAME(2)} ${NET_NAME(3)} ${NET_NAME()}" (at 0 3 0) (layer "F.Cu")
\t\t\t(effects (font (face "Arial") (size 1 1) (thickness 0.15))))
\t\t(pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Paste") (net "PASTE"))
\t\t(pad "1" np_thru_hole circle (at 2 0) (size 1 1) (drill 1) (layers "*.Cu" "*.Mask") (net "NPTH"))
\t\t(pad "1" smd rect (at 4 0) (size 1 1) (layers "F.Cu" "F.Mask") (net "SIG"))
\t\t(pad "2" thru_hole circle (at 6 0) (size 1 1) (drill 0.5) (layers "*.Mask") (net "THM"))
\t\t(pad "2" smd rect (at 8 0) (size 1 1) (layers "In7.Cu") (net "IN7"))
\t\t(pad "3" smd rect (at 10 0) (size 1 1) (net "NOLAYERS"))
\t\t(pad "" thru_hole circle (at 12 0) (size 1 1) (drill 0.5) (layers "*.Cu" "*.Mask") (net "EMPTY"))
\t)
)
"""


def _label(src, x, y, w=2 * MM, h=MM, text="L", layer="F.Cu"):
    return CopperGraphic("text", layer, (_rect(x, y, x + w, y + h),), font="Arial", text=text, src=src)


def _keys(*boxes):
    """Keys of box outlines (one shape per size), as parse_gerber gives them."""
    return [(("box", x1 - x0, y1 - y0), x0, y0) for x0, y0, x1, y1 in boxes]


def _drive_runs(here, truth, n):
    """RunOwners answered as KiCad would: a run draws in place the outlines
    of the texts it holds (truth: each outline's text). Returns the owners
    told and the further runs taken."""
    r = RunOwners(here, n)
    runs = 0
    while (numbers := r.next_run()) is not None:
        r.take([k for k, t in zip(here, truth) if t is not None and t + 1 in numbers])
        runs += 1
        assert runs <= 200
    return r.owners(), r.further


def _bound(here, truth, n):
    """The further runs RunOwners may take: for each place, at each bit
    where its copies' numbers differ, one fewer than the classes their lower
    bits put them in; summed over the places."""
    places: dict = {}
    for k, t in zip(here, truth):
        places.setdefault(k, []).append(t + 1)
    return sum(len({x & ((1 << j) - 1) for x in xs}) - 1
               for xs in places.values() for j in range(1, n.bit_length()) if len({x >> j & 1 for x in xs}) > 1)


def _by_place(here, owners):
    """The texts at each place, as multisets: copies at one place are alike."""
    out: dict = {}
    for k, o in zip(here, owners):
        out.setdefault(k, []).append(-1 if o is None else o)
    return {k: sorted(v) for k, v in out.items()}


def _moved_keys(keys, owners, moves):
    return [(k, x + moves[o], y) for (k, x, y), o in zip(keys, owners)]


class OwnerTests(unittest.TestCase):
    """Telling each outline's text (no kicad-cli)."""

    def test_step_keeps_moves_apart(self):
        """No two outlines of one shape at one height may lie a multiple of
        the step apart within the moves' reach (2 n steps): the first step
        that keeps them apart is taken."""
        a = (0, 0, MM, MM)
        b = (3 * _STEPS[0], 0, MM + 3 * _STEPS[0], MM)             # a moved 3 steps
        self.assertEqual(move_step(_keys(a, b), 2), _STEPS[1])      # two texts' moves reach 4 steps apart
        self.assertEqual(move_step(_keys(a, b), 1), _STEPS[0])      # one text's, 2
        c = (_STEPS[0], 0, MM + _STEPS[0], MM)
        self.assertEqual(move_step(_keys(a, c), 2), _STEPS[1])
        self.assertEqual(move_step(_keys(a, (_STEPS[0], 5, MM + _STEPS[0], MM + 5)), 2), _STEPS[0])   # other height
        self.assertEqual(move_step(_keys(a, (_STEPS[0], 0, 2 * MM + _STEPS[0], MM)), 2), _STEPS[0])    # other shape
        every = [(k * math.prod(_STEPS), 0, k * math.prod(_STEPS) + MM, MM) for k in range(2)]
        self.assertEqual(move_step(_keys(*every), 10 ** 30), _STEPS[0])      # none keeps them apart

    def test_step_is_a_multiple_check_not_a_distance_check(self):
        """Identical outlines in a row within the moves' reach (1000 texts:
        2 mm) do not matter unless a multiple of the step apart."""
        row = [(k * 1_270_000, 0, k * 1_270_000 + MM, MM) for k in range(30)]
        self.assertEqual(move_step(_keys(*row), 1000), _STEPS[0])
        row[1] = (1009 * 1000, 0, 1009 * 1000 + MM, MM)
        self.assertEqual(move_step(_keys(*row), 1000), _STEPS[1])

    def test_pairing_names_each_outlines_text(self):
        """Outlines of one shape and height on three texts, two of them at
        one place drawn by two texts, and a text with nothing drawn: the
        moved drawing names each outline's text."""
        here = _keys((0, 0, MM, MM), (5 * MM, 0, 6 * MM, MM), (5 * MM, 0, 6 * MM, MM), (9 * MM, 0, 10 * MM, MM),
                     (9 * MM, 3 * MM, 9 * MM + 7, 3 * MM + 7))
        owners = [2, 0, 2, 1, 0]
        s = move_step(here, 4)
        moves = [s, 2 * s, -3 * s, 4 * s]
        there = _moved_keys(here, owners, moves)
        random.Random(1).shuffle(there)
        got = owners_by_move(here, there, moves)
        self.assertEqual([got[0], got[3], got[4]], [2, 1, 0])
        self.assertEqual(sorted(got[1:3]), [0, 2])

    def test_pairing_must_be_exact_and_complete(self):
        here = _keys((0, 0, MM, MM), (5 * MM, 0, 6 * MM, MM), (5 * MM, 2 * MM, 6 * MM, 3 * MM))
        owners = [0, 1, 1]
        moves = [_STEPS[0], 2 * _STEPS[0]]
        there = _moved_keys(here, owners, moves)
        self.assertEqual(owners_by_move(here, there, moves), owners)
        off = [(k, x + (i == 1), y) for i, (k, x, y) in enumerate(there)]          # drawn 1 nm otherwise
        self.assertIsNone(owners_by_move(here, off, moves))
        self.assertIsNone(owners_by_move(here, there[:-1], moves))                 # one missing
        self.assertIsNone(owners_by_move(here, there + there[:1], moves))          # one too many
        shape = [(("box", 9, 9), x, y) for _, x, y in there]
        self.assertIsNone(owners_by_move(here, shape, moves))                      # another shape

    def test_two_explanations_are_refused(self):
        """Outlines of one shape and height a step apart, with that step:
        one moved outline is the move of either; the pairing refuses it,
        and move_step does not choose that step."""
        p, q = (MM, 0, 2 * MM, MM), (MM - _STEPS[0], 0, 2 * MM - _STEPS[0], MM)
        here = _keys(p, q)
        moves = [_STEPS[0], 2 * _STEPS[0]]
        there = _moved_keys(here, [0, 1], moves)        # p by one step, q by two: the same place
        self.assertEqual(there[0], there[1])
        self.assertIsNone(owners_by_move(here, there, moves))
        s = move_step(here, 2)
        self.assertNotEqual(s, _STEPS[0])
        self.assertEqual(owners_by_move(here, _moved_keys(here, [0, 1], [s, 2 * s]), [s, 2 * s]), [0, 1])

    def test_pairing_never_names_a_wrong_text(self):
        """Every way two or three texts, each moved by its own number of
        steps either way, can have drawn up to four outlines of one shape on
        five places a step apart (one place repeated too): the pairing
        answers exactly when no moved outline is the move of two outlines
        in place, refusing even where one of the two would be right, and
        whenever it answers it gives each outline its text (identical
        outlines at one place shared out among their texts)."""
        s = _STEPS[0]
        answered = refused = 0
        for n in (2, 3):
            for signs in itertools.product((1, -1), repeat=n):
                moves = [sg * (k + 1) * s for k, sg in enumerate(signs)]
                for count in (2, 3, 4):
                    for xs in itertools.combinations_with_replacement(range(-2 * s, 3 * s, s), count):
                        here = [("a", x, 0) for x in xs]
                        for truth in itertools.product(range(n), repeat=count):
                            there = [("a", x + moves[o], 0) for x, o in zip(xs, truth)]
                            got = owners_by_move(here, there, moves)
                            two = any(sum(1 for x0 in set(xs) if x - x0 in moves) > 1 for _, x, _ in there)
                            self.assertEqual(got is None, two, (moves, xs, truth))
                            if got is not None:
                                self.assertEqual(sorted(zip(xs, got)), sorted(zip(xs, truth)), (moves, xs, truth))
                            answered += got is not None
                            refused += got is None
        self.assertGreater(min(answered, refused), 1000)

    def test_runs_spell_each_outlines_text(self):
        """Texts numbered 1 to n; run j draws in place those whose number has
        bit j: an outline's runs spell its text's number. Copies two texts
        drew at one place are told apart where the counts leave no choice
        (texts 2 and 4 at 6 mm: no number up to 5 has bits 0 and 2), with no
        further run. An outline drawn in place by no text alone (8 mm), or
        whose runs spell a number above n, is no text's; so is every
        outline if a run drew what the drawing in place does not have."""
        here = _keys((0, 0, MM, MM), (2 * MM, 0, 3 * MM, MM), (4 * MM, 0, 5 * MM, MM), (4 * MM, 0, 5 * MM, MM),
                     (6 * MM, 0, 7 * MM, MM), (6 * MM, 0, 7 * MM, MM), (8 * MM, 0, 9 * MM, MM),
                     (10 * MM, 0, 11 * MM, MM), (10 * MM, 0, 11 * MM, MM))
        owners = [0, 4, 2, 2, 1, 3, None, 0, 1]          # 8 mm: drawn by no text alone
        got, further = _drive_runs(here, owners, 5)
        self.assertEqual(_by_place(here, got), _by_place(here, owners))
        self.assertEqual(further, 0)
        r = RunOwners(here, 5)
        r.take(here + _keys((20 * MM, 0, 21 * MM, MM)))  # drawn apart, drew more
        self.assertIsNone(r.next_run())
        self.assertEqual(r.owners(), [None] * len(here))
        self.assertEqual(_drive_runs(here[:1], [6], 5)[0], [None])        # 7 > n

    def test_runs_tell_stacked_outlines_apart(self):
        """Every way up to three copies of an outline at each of two places
        can have been drawn by up to 7 texts (a text drawing one copy, or
        several): the runs tell each place's texts exactly. Two texts'
        copies at one place take at most one further run for each bit where
        their numbers differ, less one."""
        cases = 0
        for n in range(2, 8):
            stacks = [m for c in (1, 2, 3) for m in itertools.combinations_with_replacement(range(n), c)]
            for a in stacks:
                for b in stacks:
                    here = [("a", 0, 0)] * len(a) + [("b", 0, 0)] * len(b)
                    truth = list(a) + list(b)
                    got, _ = _drive_runs(here, truth, n)
                    self.assertEqual(_by_place(here, got), _by_place(here, truth), (n, a, b))
                    cases += 1
        self.assertGreater(cases, 25_000)
        for n in range(2, 40):
            for x, y in itertools.product(range(n), repeat=2):
                got, further = _drive_runs([("a", 0, 0)] * 2, [x, y], n)
                self.assertEqual(sorted(got), sorted([x, y]))
                self.assertLessEqual(further, max(bin((x + 1) ^ (y + 1)).count("1") - 1, 0), (n, x, y))

    def test_further_runs_serve_every_place_they_can(self):
        """Texts 1 and 6 at one place, 2 and 7 at another (n = 7): at bit 2
        both are open and share the class of low bits 10, so one run draws
        the first place's class 01 and the second's 11, settling both: two
        further runs in all (bit 1 takes one, for the first place)."""
        here = [("p", 0, 0)] * 2 + [("q", 0, 0)] * 2
        got, further = _drive_runs(here, [0, 5, 1, 6], 7)
        self.assertEqual(_by_place(here, got), _by_place(here, [0, 5, 1, 6]))
        self.assertEqual(further, 2)

    def test_counts_that_do_not_add_up(self):
        """A further run's count that the class it measures cannot hold, or
        a count at a settled place that its texts do not give, makes that
        place no text's; the others are still told."""
        here = [("p", 0, 0)] * 2 + [("r", 0, 0), ("s", 0, 0)]
        truth = [0, 5, 2, 3]                     # texts 1 and 6 at p, 3 at r, 4 at s
        for odd, want in ((("p", 0, 0), [None, None, 2, 3]), (("r", 0, 0), [0, 5, None, 3])):
            r = RunOwners(here, 7)
            further = []
            while (numbers := r.next_run()) is not None:
                keys = [k for k, o in zip(here, truth) if o + 1 in numbers]
                if r.taken == r.bits and not further:
                    self.assertEqual(numbers, {2, 6})     # p's class of even numbers, with bit 1
                    keys.append(odd)                      # p: 2 copies there (the class has 1); r: 1 (none drawn)
                    further.append(numbers)
                r.take(keys)
                self.assertLess(r.taken + len(further), 20)
            self.assertEqual(_by_place(here, r.owners()), _by_place(here, want), odd)
        # texts 3, 14 and 14 at p (n = 15): at bit 3 its classes are 110 (two
        # copies) and 011 (one); the run that measures 011 (text 11) counts two
        # copies there. Taken as it is, it would leave the bit's count for 110
        # none, and name texts 6 and 11 (and 6 again).
        here = [("p", 0, 0)] * 3 + [("q", 0, 0)]
        truth = [2, 13, 13, 5]
        r = RunOwners(here, 15)
        while (numbers := r.next_run()) is not None:
            keys = [k for k, o in zip(here, truth) if o + 1 in numbers]
            if numbers == {11}:
                self.assertEqual((r.level, r.classes[("p", 0, 0)]), (3, {6: 2, 3: 1}))
                keys += [("p", 0, 0)] * 2
            r.take(keys)
        self.assertEqual(r.owners(), [None, None, None, 5])

    def test_runs_tell_many_stacks_apart(self):
        """Random layers of up to 900 texts, each drawing an outline of its
        own, with up to 60 places where up to six copies were drawn by any
        texts: every place's texts are told exactly, in no more further runs
        than _bound; up to 49 (the module docstring's count)."""
        rng = random.Random(7)
        most = 0
        for trial in range(300):
            n = rng.randint(2, 900)
            here, truth = [], []
            for k in range(rng.randint(1, 60)):
                c = rng.choice([1, 2, 2, 3, 6])
                here += [("s", k, 0)] * c
                truth += [rng.randrange(n) for _ in range(c)]
            here += [("own", t, 0) for t in range(n)]
            truth += list(range(n))
            got, further = _drive_runs(here, truth, n)
            self.assertEqual(_by_place(here, got), _by_place(here, truth), trial)
            self.assertLessEqual(further, _bound(here, truth, n), trial)
            most = max(most, further)
        self.assertEqual(most, 49)

    def test_numbers_follow_the_obstacles(self):
        """run_numbers: distinct numbers from 1 to below 2n (as many bits as
        1 to n), some lacking each bit (no run draws every text), a Gray
        code in order of the texts' boxes, so texts next in that order get
        numbers one bit apart; two texts get 1 and 2."""
        rng = random.Random(3)
        for n in range(1, 300):
            boxes = [tuple(rng.randrange(4) for _ in range(4)) for _ in range(n)]
            xs = run_numbers(boxes)
            self.assertEqual(len(set(xs)), n)
            self.assertTrue(all(1 <= x < 2 * n for x in xs))
            self.assertEqual(max(xs).bit_length(), n.bit_length())
            if n > 1:
                self.assertTrue(all(any(not x >> j & 1 for x in xs) for j in range(n.bit_length())))
            order = sorted(range(n), key=lambda k: (boxes[k], k))
            if n != 2:
                self.assertTrue(all(bin(xs[a] ^ xs[b]).count("1") == 1 for a, b in zip(order, order[1:])))
        self.assertEqual(run_numbers([(5, 0, 6, 1), (1, 0, 2, 1)]), [2, 1])
        self.assertEqual(_drive_runs([("a", 0, 0)] * 2, [0, 1], 2)[1], 0)      # 3 is no number

    def test_labels_on_labels_take_no_further_run(self):
        """Random layers of labels (one outline a letter, left-justified),
        with labels pasted on themselves and pairs sharing their first
        letters at one place: numbered by run_numbers, each pair's copies at
        a place differ in one bit and take no further run; numbered in file
        order they mostly take some."""
        rng = random.Random(5)
        by_file = 0
        for trial in range(40):
            spots = rng.sample([(10 * x, y) for x in range(100) for y in range(100)], rng.randint(2, 300) + 8)
            texts = [(at, "".join(rng.choices("ABC12", k=rng.randint(1, 6)))) for at in spots[8:]]
            for at in spots[:rng.randint(1, 8)]:
                word = "".join(rng.choices("ABC", k=3))
                texts += [(at, word), (at, word if rng.random() < 0.5 else word[:2] + "9" * rng.randint(0, 3))]
            rng.shuffle(texts)
            here = [(ch, x + i, y) for (x, y), w in texts for i, ch in enumerate(w)]
            for numbers, by_box in ((run_numbers([(x, y, x + len(w), y + 1) for (x, y), w in texts]), True),
                                    (list(range(1, len(texts) + 1)), False)):
                truth = [numbers[k] - 1 for k, (_, w) in enumerate(texts) for _ in w]
                got, further = _drive_runs(here, truth, max(numbers))
                self.assertEqual(_by_place(here, got), _by_place(here, truth), trial)
                if by_box:
                    self.assertEqual(further, 0, trial)
                else:
                    by_file += further > 0
        self.assertGreater(by_file, 30)


class CoverTests(unittest.TestCase):
    def test_no_tolerance(self):
        """An outline fits when every primitive lies in one convex part, to
        the nanometre."""
        box = (_rect(0, 0, 2 * MM, MM),)
        self.assertTrue(covered((_rect(0, 0, 2 * MM, MM),), box))
        self.assertFalse(covered((_rect(0, 0, 2 * MM + 1, MM),), box))
        self.assertFalse(covered((RPoly(((MM, MM // 2),), MM // 2 + 1),), box))
        self.assertTrue(covered((RPoly(((MM, MM // 2),), MM // 2),), box))
        r = 50_001
        self.assertTrue(covered((Capsule((r, MM // 2), (2 * MM - r, MM // 2), r),), box))
        self.assertFalse(covered((Capsule((r, MM // 2), (2 * MM - r + 1, MM // 2), r),), box))
        # two parts that together hold a primitive do not hold it
        halves = (_rect(0, 0, MM, MM), _rect(MM, 0, 2 * MM, MM))
        self.assertFalse(covered((_rect(MM // 2, 0, 3 * MM // 2, MM),), halves))

    def test_settle_adds_the_hull_once(self):
        g = _label(1, 0, 0)
        board = mock.Mock(warnings=[])
        self.assertIsNone(settle(board, g, [(_rect(MM // 2, 0, MM, MM),)]))
        self.assertEqual((len(g.shape), board.warnings), (1, []))
        out = (Capsule((50_001, MM // 2), (3 * MM, MM // 2), 50_001),)
        msg = settle(board, g, [out])
        self.assertEqual(board.warnings, [msg])
        self.assertIn("text 'L' (Arial) on F.Cu: KiCad on this computer draws it beyond", msg)
        self.assertEqual(len(g.shape), 2)
        self.assertTrue(covered(out, g.shape))
        for q in outline_points(out):
            self.assertLessEqual(signed_dist_point_prim(q, g.shape[1]), 0)


# ----------------------------------------------------------------- the check, with kicad-cli as a stand-in

_FAKE_HEAD = "%FSLAX46Y46*%\n%MOMM*%\n%LPD*%\nG01*\n"


def _region(x0, y0, x1, y1):
    pts = [(x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0)]
    return "G36*\n" + "".join(f"X{x}Y{-y}D0{2 if k == 0 else 1}*\n" for k, (x, y) in enumerate(pts)) + "G37*\n"


@contextmanager
def _fake_kicad(drawings: dict, layer_of: dict, warp=None):
    """kicad-cli as a stand-in: each text a run shows draws the boxes
    ``drawings`` gives for it (in place, nm), moved as the run moves it, or
    as ``warp(src, box, shift, show)`` says (None: not drawn). Yields the
    list of what each run showed."""
    shows = []

    def run_copy(pcb_text, root, show=None, cache=None):
        shows.append(dict(show))
        return "", 0

    def drawn(src, box, s, show):
        if warp is not None:
            return warp(src, box, s, show)
        return (box[0] + s[0], box[1] + s[1], box[2] + s[0], box[3] + s[1])

    def export(pcb_path, board_text, layers, stack, timeout, shown_path=None):
        show = shows[-1]
        return {ln: _FAKE_HEAD + "".join(_region(*d) for src, s in sorted(show.items()) if layer_of[src] == ln
                                         for box in drawings.get(src, ()) for d in [drawn(src, box, s, show)]
                                         if d is not None) + "M02*\n"
                for ln in layers}, ""
    with mock.patch("autorouter.text_check.run_copy", run_copy), \
            mock.patch("autorouter.text_check._export", export):
        yield shows


def _gr(s, x, y, layer="F.Cu", face="Arial"):
    f = f'(face "{face}") ' if face else ""
    return f'(gr_text "{s}" (at {x} {y} 0) (layer "{layer}") (effects (font {f}(size 1 1) (thickness 0.15))))'


def _board_text(*items):
    return ('(kicad_pcb (version 20260206) (layers (0 "F.Cu" signal) (2 "B.Cu" signal))\n'
            + "".join("\t" + i + "\n" for i in items) + ")\n")


class OwnerCheckTests(unittest.TestCase):
    """Which runs the check makes and whose outline is whose, with kicad-cli
    as a stand-in drawing given boxes."""

    def _read(self, *items):
        text = _board_text(*items)
        board, root = read_board(text, "x.kicad_pcb")
        layer_of = {n.span[0]: str(n.value("layer")) for n in text_nodes(root, board.copper_names)}
        return board, text, layer_of

    def _by_text(self, board):
        return {g.text: g for g in _texts(board)}

    def _inner(self, g, d=50_000):
        x0, y0, x1, y1 = shape_bbox(g.shape)
        return (x0 + d, y0 + d, x1 - d, y1 - d)

    def _assert_hull(self, g, *boxes):
        """g's obstacle has one part added: the hull of its outlines (these
        boxes), grown by _SLACK, held by a polygon at most _SLACK more."""
        self.assertEqual(len(g.shape), 2)
        got = shape_bbox(g.shape[1:])
        want = (min(b[0] for b in boxes), min(b[1] for b in boxes), max(b[2] for b in boxes), max(b[3] for b in boxes))
        lo, hi = _grown_box(want, _SLACK), _grown_box(want, 2 * _SLACK)
        self.assertTrue(hi[0] <= got[0] <= lo[0] and hi[1] <= got[1] <= lo[1]
                        and lo[2] <= got[2] <= hi[2] and lo[3] <= got[3] <= hi[3], (got, want))
        for b in boxes:
            self.assertTrue(covered((RPoly(_rect(*b).pts, _SLACK),), g.shape))

    def _widened(self, board):
        return sorted(re.search(r"text '([^']+)'", w).group(1) for w in board.warnings if "beyond" in w)

    def _assert_moves(self, show, texts, step):
        """The moved run: text k (by file order) moved k + 1 steps along x."""
        srcs = sorted(g.src for g in texts)
        self.assertEqual(sorted(show), srcs)
        self.assertEqual([show[src] for src in srcs], [((k + 1) * step, 0) for k in range(len(srcs))])

    def test_estimates_that_hold_take_two_runs(self):
        """Every text drawn in place, together: DRC's view; then each moved
        by its own number of steps along x, in one run, which tells each
        outline's text. Close texts and text whose string is not known cost
        nothing more; the caveats are settled. A layer with one text (B.Cu)
        is not drawn again."""
        b, text, layer_of = self._read(*[_gr(f"L{k}", 1 + 1.5 * k, 5) for k in range(40)],
                                       _gr("${X}", 5, 9), _gr("B", 5, 5, "B.Cu"))
        self.assertTrue(any("unknown variable" in w for w in b.warnings))
        drawings = {g.src: [self._inner(g)] for g in _texts(b)}
        before = {g.src: g.shape for g in _texts(b)}
        with _fake_kicad(drawings, layer_of) as shows:
            check_board_text(b, "x.kicad_pcb", text)
        self.assertEqual(b.text_runs, 2)
        self.assertEqual(shows[0], {g.src: (0, 0) for g in _texts(b)})
        self._assert_moves(shows[1], [g for g in _texts(b) if g.layer == "F.Cu"], _STEPS[0])
        self.assertEqual({g.src: g.shape for g in _texts(b)}, before)
        self.assertEqual(b.warnings, [])

    def test_moves_go_away_from_the_y_axis(self):
        """A text whose obstacle's middle lies left of the y axis moves left,
        the others right: KiCad draws text moved within its quadrant exactly
        as in place, moved (across the y axis corners move by a few nm, see
        KicadDrawingTests.test_text_across_the_axis_is_told_by_runs)."""
        b, text, layer_of = self._read(_gr("LEFT", -20, 5), _gr("RIGHT", 20, 5), _gr("LEFT2", -20, 9))
        drawings = {g.src: [self._inner(g)] for g in _texts(b)}
        with _fake_kicad(drawings, layer_of) as shows:
            check_board_text(b, "x.kicad_pcb", text)
        self.assertEqual(b.text_runs, 2)
        side = {g.src: -1 if g.text.startswith("LEFT") else 1 for g in _texts(b)}
        srcs = sorted(side)
        self.assertEqual([shows[1][src] for src in srcs],
                         [(side[src] * (k + 1) * _STEPS[0], 0) for k, src in enumerate(srcs)])
        self.assertEqual(sorted(side.values()), [-1, -1, 1])
        self.assertEqual(b.warnings, [])

    def test_one_text_a_layer_takes_one_run(self):
        """With one text on a layer, every outline there is its."""
        b, text, layer_of = self._read(_gr("A", 5, 5), _gr("${X}", 5, 5, "B.Cu"))
        t = self._by_text(b)
        x0, y0, x1, y1 = shape_bbox(t["${X}"].shape)
        drawings = {t["A"].src: [self._inner(t["A"])], t["${X}"].src: [(x0, y0, x1 + 9 * MM, y1)]}
        with _fake_kicad(drawings, layer_of) as shows:
            check_board_text(b, "x.kicad_pcb", text)
        self.assertEqual((b.text_runs, len(shows)), (1, 1))
        self.assertEqual(self._widened(b), ["${X}"])
        self._assert_hull(t["${X}"], *drawings[t["${X}"].src])

    def test_overflow_inside_another_texts_obstacle(self):
        """Text X drawn beyond its estimate only inside text Y's obstacle
        (review of round 6): in place every outline fits some obstacle, but
        X's must fit X's. X is widened by its own outline, Y is not, and
        X's caveat goes only once X is checked."""
        b, text, layer_of = self._read(_gr("W" * 40, 40, 20), _gr("${X}", 40, 20))
        t = self._by_text(b)
        y, x = t["W" * 40], t["${X}"]
        yb, xb = shape_bbox(y.shape), shape_bbox(x.shape)
        self.assertTrue(yb[0] < xb[0] and xb[2] < yb[2] and yb[1] <= xb[1] and xb[3] <= yb[3])
        drawn = (xb[0], xb[1] + 50_000, yb[2] - MM, xb[3] - 50_000)        # far past X's estimate, inside Y's
        self.assertTrue(covered((RPoly(_rect(*drawn).pts, _SLACK),), y.shape))
        self.assertFalse(covered((RPoly(_rect(*drawn).pts, _SLACK),), x.shape))
        drawings = {y.src: [self._inner(y)], x.src: [drawn]}
        ys = y.shape
        with _fake_kicad(drawings, layer_of) as shows:
            check_board_text(b, "x.kicad_pcb", text)
        self.assertEqual(b.text_runs, 2)
        self.assertEqual(self._widened(b), ["${X}"])
        self._assert_hull(x, drawn)
        self.assertEqual(y.shape, ys)
        self.assertFalse([w for w in b.warnings if "unknown variable" in w], b.warnings)

    def test_unknown_strings_are_credited_by_their_moves(self):
        """Text whose string the reader could not work out may be drawn at
        any length, across other texts: its outlines are told by its move,
        however far they reach. A known text whose drawing fits is not
        widened."""
        b, text, layer_of = self._read(_gr("${A}", 60, 20), _gr("${B}", 60, 14), _gr("NEAR", 80, 20))
        t = self._by_text(b)
        drawings = {t["${A}"].src: [(43 * MM, 19_400_000, 77 * MM, 20_600_000)],
                    t["${B}"].src: [(41 * MM, 13_400_000, 70 * MM, 14_600_000), (75 * MM, 13 * MM, 79 * MM, 15 * MM)],
                    t["NEAR"].src: [self._inner(t["NEAR"])]}
        near = t["NEAR"].shape
        with _fake_kicad(drawings, layer_of) as shows:
            check_board_text(b, "x.kicad_pcb", text)
        self.assertEqual(b.text_runs, 2)
        self._assert_moves(shows[1], _texts(b), _STEPS[0])
        self.assertEqual(self._widened(b), ["${A}", "${B}"])
        self.assertEqual(t["NEAR"].shape, near)
        self._assert_hull(t["${A}"], *drawings[t["${A}"].src])
        self._assert_hull(t["${B}"], *drawings[t["${B}"].src])
        self.assertFalse([w for w in b.warnings if "near (" in w or "unknown variable" in w], b.warnings)

    def test_known_text_beyond_its_estimate(self):
        """A known text drawn beyond its estimate, across its neighbours: only
        it is widened, by its own outline."""
        b, text, layer_of = self._read(*[_gr(f"L{k}", 10 + 1.5 * k, 5) for k in range(5)], _gr("B", 5, 5, "B.Cu"))
        t = self._by_text(b)
        wide = t["L1"]
        x0, y0, x1, y1 = shape_bbox(wide.shape)
        drawings = {g.src: [self._inner(g)] for g in _texts(b)}
        drawings[wide.src] = [(x0 - MM, y0, x1 + 2 * MM, y1)]
        with _fake_kicad(drawings, layer_of):
            check_board_text(b, "x.kicad_pcb", text)
        self.assertEqual(b.text_runs, 2)
        self.assertEqual(self._widened(b), ["L1"])
        self._assert_hull(wide, *drawings[wide.src])
        self.assertEqual([len(t[f"L{k}"].shape) for k in range(5)], [1, 2, 1, 1, 1])

    def test_identical_outlines_a_step_apart(self):
        """Two texts drawing outlines of one shape at one height a step apart,
        beyond both estimates: with that step, one moved outline would be the
        move of either; the check takes the next step and each text gets its
        own."""
        b, text, layer_of = self._read(_gr("L0", 10, 5), _gr("L1", 30, 5))
        t = self._by_text(b)
        far0 = (50 * MM, 40 * MM, 52 * MM, 41 * MM)
        far1 = (far0[0] - _STEPS[0], far0[1], far0[2] - _STEPS[0], far0[3])
        drawings = {t["L0"].src: [self._inner(t["L0"]), far0], t["L1"].src: [self._inner(t["L1"]), far1]}
        with _fake_kicad(drawings, layer_of) as shows:
            check_board_text(b, "x.kicad_pcb", text)
        self.assertEqual(b.text_runs, 2)
        self._assert_moves(shows[1], _texts(b), _STEPS[1])
        self.assertEqual(self._widened(b), ["L0", "L1"])
        self._assert_hull(t["L0"], *drawings[t["L0"].src])
        self._assert_hull(t["L1"], *drawings[t["L1"].src])

    def test_a_moved_text_drawn_otherwise_is_told_by_runs(self):
        """A text KiCad draws otherwise when moved (as across an axis): the
        pairing fails, so the layer's n texts are drawn in place in one run
        per bit of n, run j holding those whose number has bit j (the Gray
        codes of 1 to 5 in order of their boxes: 1, 3, 2, 6, 7), and each
        outline's runs spell its text's number.
        Each text gets its own outlines: L3, drawn beyond its estimate, is
        widened, and no other."""
        b, text, layer_of = self._read(*[_gr(f"L{k}", 10 + 1.5 * k, 5) for k in range(5)])
        t = self._by_text(b)
        x0, y0, x1, y1 = shape_bbox(t["L3"].shape)
        drawings = {g.src: [self._inner(g)] for g in _texts(b)}
        drawings[t["L3"].src].append((x0, y1 + MM, x1 + 5 * MM, y1 + 2 * MM))

        def warp(src, box, s, show):
            grow = 1 if src == t["L2"].src and s != (0, 0) else 0
            return (box[0] + s[0], box[1] + s[1], box[2] + s[0] + grow, box[3] + s[1])
        with _fake_kicad(drawings, layer_of, warp) as shows:
            check_board_text(b, "x.kicad_pcb", text)
        self.assertEqual(b.text_runs, 5)                          # in place, moved, 3 runs for 5 texts
        srcs = sorted(g.src for g in _texts(b))
        self.assertEqual(shows[2:], [{src: (0, 0) for src, x in zip(srcs, (1, 3, 2, 6, 7)) if x >> j & 1}
                                     for j in range(3)])
        self.assertEqual(self._widened(b), ["L3"])
        self._assert_hull(t["L3"], *drawings[t["L3"].src])
        self.assertFalse([w for w in b.warnings if "no text could be found" in w], b.warnings)

    def test_stacked_outlines_are_told_by_further_runs(self):
        """L0 and L3 of 7 texts (numbers 1 and 6: in order of their boxes
        L0 to L6 get 1, 3, 2, 6, 7, 5, 4) draw an identical outline at one
        place, beyond both estimates, and the pairing fails (L2 is drawn
        otherwise when moved). Their counts there in the three numbered runs
        fit 1 and 6, 2 and 5, or 3 and 4: a run drawing numbers 2 and 6 (L2,
        L3) tells the class of even numbers holds 6, and one drawing 5 (L5)
        that the class of 1 is 1. Each text is widened by the outline; none
        is a stray. (Texts far apart in that order, as here, can take
        further runs; a label pasted on itself has neighbours' numbers.)"""
        b, text, layer_of = self._read(*[_gr(f"L{k}", 10 + 1.5 * k, 5) for k in range(7)])
        t = self._by_text(b)
        far = (50 * MM, 40 * MM, 52 * MM, 41 * MM)
        drawings = {g.src: [self._inner(g)] for g in _texts(b)}
        drawings[t["L0"].src].append(far)
        drawings[t["L3"].src].append(far)

        def warp(src, box, s, show):
            grow = 1 if src == t["L2"].src and s != (0, 0) else 0
            return (box[0] + s[0], box[1] + s[1], box[2] + s[0] + grow, box[3] + s[1])
        with _fake_kicad(drawings, layer_of, warp) as shows:
            check_board_text(b, "x.kicad_pcb", text)
        self.assertEqual(b.text_runs, 7)                          # in place, moved, 3 numbered, 2 further
        self.assertEqual(shows[5], {t["L2"].src: (0, 0), t["L3"].src: (0, 0)})
        self.assertEqual(shows[6], {t["L5"].src: (0, 0)})
        self.assertEqual(self._widened(b), ["L0", "L3"])
        self._assert_hull(t["L0"], *drawings[t["L0"].src])
        self._assert_hull(t["L3"], *drawings[t["L3"].src])
        self.assertFalse([w for w in b.warnings if "no text could be found" in w], b.warnings)

    def test_a_label_pasted_on_itself_takes_no_further_run(self):
        """A label pasted on itself, its copies first and sixth of 7 texts in
        the file (numbers 1 and 6 by file order, which the counts would not
        tell apart), drawing beyond its estimate, with the pairing failing:
        numbered in order of their boxes, the two copies are neighbours and
        their numbers differ in one bit, so the three numbered runs tell
        them apart. Both copies are widened by their outline."""
        b, text, layer_of = self._read(_gr("TW", 30, 5), *[_gr(f"L{k}", 10 + 1.5 * k, 5) for k in range(1, 5)],
                                       _gr("TW", 30, 5), _gr("L6", 19, 5))
        twins = [g for g in _texts(b) if g.text == "TW"]
        far = (50 * MM, 40 * MM, 52 * MM, 41 * MM)
        drawings = {g.src: [self._inner(g)] for g in _texts(b)}
        for g in twins:
            drawings[g.src].append(far)
        l2 = self._by_text(b)["L2"].src

        def warp(src, box, s, show):
            grow = 1 if src == l2 and s != (0, 0) else 0
            return (box[0] + s[0], box[1] + s[1], box[2] + s[0] + grow, box[3] + s[1])
        with _fake_kicad(drawings, layer_of, warp):
            check_board_text(b, "x.kicad_pcb", text)
        self.assertEqual(sorted(g.src for g in _texts(b)).index(twins[1].src), 5)
        self.assertEqual(b.text_runs, 5)                          # in place, moved, 3 numbered
        self.assertEqual(self._widened(b), ["TW", "TW"])
        for g in twins:
            self._assert_hull(g, *drawings[g.src])
        self.assertFalse([w for w in b.warnings if "no text could be found" in w], b.warnings)

    def test_what_no_text_is_found_for(self):
        """An outline drawn in place but neither moved with a text nor in any
        numbered run (none expected: KiCad draws each text on its own) is an
        obstacle of its own, with a warning, and the layer's texts keep the
        reader's caveats: any of them may have drawn it."""
        b, text, layer_of = self._read(_gr("${X}", 10, 5), _gr("L", 30, 5), _gr("${Y}", 10, 5, "B.Cu"))
        t = self._by_text(b)
        odd = (60 * MM, 40 * MM, 61 * MM, 41 * MM)
        drawings = {g.src: [self._inner(g)] for g in _texts(b)}
        drawings[t["L"].src].append(odd)
        everything = {g.src for g in _texts(b) if g.layer == "F.Cu"}

        def warp(src, box, s, show):
            if box == odd and (s != (0, 0) or not everything <= set(show)):
                return None                                     # only when all are drawn in place
            return (box[0] + s[0], box[1] + s[1], box[2] + s[0], box[3] + s[1])
        with _fake_kicad(drawings, layer_of, warp):
            check_board_text(b, "x.kicad_pcb", text)
        self.assertEqual(b.text_runs, 4)                          # in place, moved, 2 runs for 2 texts
        (stray,) = [g for g in b.graphics if g.text == "(as KiCad draws it)"]
        self.assertTrue(covered((RPoly(_rect(*odd).pts, _SLACK),), stray.shape))
        self.assertTrue([w for w in b.warnings if "that no text could be found for" in w and "F.Cu" in w])
        self.assertEqual(self._widened(b), [])
        caveats = [w for w in b.warnings if "unknown variable" in w]
        self.assertEqual(len(caveats), 1, caveats)               # ${X}'s, on F.Cu; ${Y}'s on B.Cu is settled
        self.assertIn("${X}", caveats[0])

    def test_text_the_reader_made_no_item_for(self):
        """Drawn in a run of its own on its layer: each outline an obstacle
        of its own, with one warning; no text's obstacle grows."""
        b, text, layer_of = self._read(_gr("KEEP", 10, 5), _gr("GONE", 30, 5, face=""))
        gone = self._by_text(b)["GONE"]
        b.graphics.remove(gone)
        drawings = {g.src: [self._inner(g)] for g in _texts(b)}
        drawings[gone.src] = [(30 * MM, 4 * MM, 31 * MM, 5 * MM), (32 * MM, 4 * MM, 33 * MM, 5 * MM)]
        with _fake_kicad(drawings, layer_of) as shows:
            check_board_text(b, "x.kicad_pcb", text)
        self.assertEqual(len(shows), 2)                         # KEEP alone on F.Cu: one run in place
        self.assertEqual(shows[1], {gone.src: (0, 0)})
        added = sorted((g for g in b.graphics if g.text == "(as KiCad draws it)"), key=lambda g: shape_bbox(g.shape))
        self.assertEqual(len(added), 2)
        for g, box in zip(added, drawings[gone.src]):
            self.assertTrue(covered((RPoly(_rect(*box).pts, _SLACK),), g.shape))
            self.assertTrue(_box_in(shape_bbox(g.shape), _grown_box(box, 2 * _SLACK)))
        (msg,) = [w for w in b.warnings if "made no item for" in w]
        self.assertIn("on F.Cu near (30.50, 4.50), (32.50, 4.50) mm", msg)
        self.assertEqual(len(self._by_text(b)["KEEP"].shape), 1)


class LoadTests(unittest.TestCase):
    def test_raw_reader_is_not_checked(self):
        b = load_board(SYNTHETIC)
        self.assertFalse(b.text_checked)
        with self.assertRaises(ValueError):
            require_checked(b)

    def test_a_changed_file_is_refused(self):
        b = load_board(SYNTHETIC)
        with self.assertRaisesRegex(ValueError, "not the file this board was read from"):
            check_board_text(b, SYNTHETIC, _read(SYNTHETIC) + "\n")

    def test_shown_path(self):
        """A copy read for where the board is (an upgraded temporary copy; the
        router's output) shows that place's name and path, with a warning."""
        text = ('(kicad_pcb (version 20260206) (layers (0 "F.Cu" signal) (2 "B.Cu" signal)) '
                '(gr_text "${FILEPATH}|${FILENAME}|${PROJECTNAME}" (at 0 0 0) (layer "F.Cu") '
                '(effects (font (size 1 1) (thickness 0.1)))))')
        shown = os.path.join("somewhere", "board.kicad_pcb")
        b, _ = read_board(text, os.path.join(tempfile.gettempdir(), "x", "board.kicad_pcb"), shown_path=shown)
        self.assertEqual(_texts(b)[0].text, f"{os.path.abspath(shown)}|board.kicad_pcb|board")
        self.assertEqual(b.shown_path, shown)
        self.assertEqual(len([w for w in b.warnings if "changes when the board is saved" in w]), 3, b.warnings)
        self.assertFalse(_texts(b)[0].needs_drawing)

    def test_stroke_text_needs_no_kicad_cli(self):
        """A board whose copper text is all stroke font, none knocked out, is
        checked without kicad-cli."""
        text = re.sub(r'\(face "[^"]+"\)', "", _read(SYNTHETIC)).replace(" knockout)", ")")
        with tempfile.TemporaryDirectory() as d:
            p = _write(d, "s", text)
            with mock.patch("autorouter.kicad_cli._run", side_effect=AssertionError("kicad-cli ran")):
                b = load_checked(p)
        self.assertTrue(b.text_checked)
        self.assertEqual((len(_texts(b)), b.text_runs), (13, 0))
        self.assertFalse(any(g.plots_as_regions for g in _texts(b)))
        self.assertEqual((b.warnings, b.notes), ([], []))

    BLANK = """(kicad_pcb (version 20260206) (layers (0 "F.Cu" signal) (2 "B.Cu" signal))
\t(title_block (title "T"))
\t(gr_text "${COMMENT1}" (at 5 5 0) (layer "F.Cu") (effects (font (face "Arial") (size 1 1) (thickness 0.15))))
\t(gr_text " " (at 5 8 0) (layer "F.Cu") (effects (font (size 1 1) (thickness 0.15))))
\t(gr_text "${COMMENT1}${COMMENT9}\\u3000 \\t\\n" (at 5 11 0) (layer "B.Cu") (effects (font (size 1 1) (thickness 0.15)) (justify mirror)))
\t(gr_text "\\t\\n" (at 5 14 0) (layer "F.Cu") (effects (font (face "Arial") (size 1 1) (thickness 0.15))))
\t(footprint "a:b" (layer "F.Cu") (at 20 20)
\t\t(property "Reference" "U1" (at 0 0 0) (layer "F.Fab") (effects (font (size 1 1) (thickness 0.15))))
\t\t(property "Empty" "" (at 0 2 0) (layer "F.Cu") (effects (font (face "Arial") (size 1 1) (thickness 0.15))))
\t\t(fp_text user "${Empty}" (at 0 4 0) (layer "F.Cu") (effects (font (size 1 1) (thickness 0.15))))
\t)
)
"""

    def test_blank_text_needs_no_kicad_cli(self):
        """Copper text that draws nothing (an unset title-block comment, an
        empty field, spaces in the stroke font, tabs and newlines in any
        font: measured with pcbnew 10.0.8) is read as such: no obstacle, and
        no kicad-cli."""
        text = self.BLANK.replace("\\u3000", "\u3000")
        with tempfile.TemporaryDirectory() as d:
            p = _write(d, "blank", text)
            with mock.patch("autorouter.kicad_cli._run", side_effect=AssertionError("kicad-cli ran")):
                b = load_checked(p)
        self.assertTrue(b.text_checked)
        self.assertEqual((_texts(b), len(b.blank_texts), b.text_runs), ([], 6, 0))
        self.assertEqual((b.warnings, b.notes), ([], []))

    NOT_BLANK = """(kicad_pcb (version 20260206) (layers (0 "F.Cu" signal) (2 "B.Cu" signal))
\t(gr_text " " (at 5 5 0) (layer "F.Cu") (effects (font (face "Arial") (size 1 1) (thickness 0.15))))
\t(gr_text "\u00a0" (at 5 8 0) (layer "F.Cu") (effects (font (face "Arial") (size 1 1) (thickness 0.15))))
\t(gr_text "${COMMENT1}" (at 5 11 0) (layer "F.Cu" knockout) (effects (font (size 1 1) (thickness 0.15))))
\t(gr_text "\\r" (at 5 14 0) (layer "F.Cu") (effects (font (size 1 1) (thickness 0.15))))
\t(gr_text "\x0b\x1f\x85\u1680" (at 5 17 0) (layer "F.Cu") (effects (font (size 1 1) (thickness 0.15))))
)
"""

    def test_what_is_not_blank(self):
        """What Python calls whitespace but KiCad draws: a space or no-break
        space in an outline font (some fonts draw them), a knocked-out empty
        text (its box), a carriage return and other control and space
        characters in the stroke font (KiCad draws glyphs for them; measured
        with pcbnew 10.0.8). Obstacles, not blank."""
        b, _ = read_board(self.NOT_BLANK)
        self.assertEqual(sorted(g.text for g in _texts(b)), sorted(["", " ", "\x0b\x1f\x85\u1680", "\r", "\xa0"]))
        self.assertEqual(b.blank_texts, [])
        self.assertTrue(all(g.shape for g in _texts(b)))
        self.assertTrue(all(g.needs_drawing for g in _texts(b) if g.font or g.knockout))


def _kicad_text_drawing(path: str) -> dict:
    """kicad-cli's drawing of the copper of the board file itself (no copy:
    given the file's absolute path), pads left out (pads are flashed, text
    never is), per copper layer: what DRC sees of a board whose other copper
    is all pads."""
    path = os.path.abspath(path)
    with open(path, encoding="utf-8") as f:
        stack = copper_stack(parse(f.read()))
    with tempfile.TemporaryDirectory() as out:
        kicad_cli._run([kicad_cli.find_kicad_cli(), "pcb", "export", "gerbers", "--layers", ",".join(stack),
                        "--no-x2", "--no-netlist", "--no-protel-ext", "--precision", "6",
                        "-o", out + os.sep, path])
        with open(glob.glob(os.path.join(out, "*.gbrjob"))[0], encoding="utf-8") as f:
            files = {stack[int(re.match(r"Copper,L(\d+),", a["FileFunction"]).group(1)) - 1]: a["Path"]
                     for a in json.load(f)["FilesAttributes"] if a["FileFunction"].startswith("Copper,")}
        drawn = {}
        for ln, name in files.items():
            with open(os.path.join(out, name), encoding="utf-8") as f:
                drawn[ln] = parse_gerber(f.read(), [])
    return drawn


# A board with what makes text hard to read: renamed copper layers (inner
# ones too), a pad's net shown in text (stroke and outline font, the pad on
# the text's layer, after a paste-only pad and an NPTH pad of the same
# number, which KiCad leaves unnumbered), a field whose value holds ${LAYER} shown by other text
# (${A}: the reader does not take values that hold variables, and KiCad
# draws it 40 characters long), a project variable that holds another
# (${NESTED}), a known text beside where those reach, the file's path, its
# name and a project variable, the git hash. Text showing the file's path,
# the project's name or a pad's net beside ${NESTED} is drawn by KiCad, so
# its obstacle is the copy's drawing: it holds the board's only if the copy
# reads as the board does.
_LONG_DIR = "a_folder_whose_long_name_makes_the_board_path_longer_than_a_temporary_copys"
_HARD_PROJECT = ('{"meta": {"version": 3}, "text_variables": {"PROJVAR": "from the project file", '
                 '"NESTED": "${PROJVAR} twice: ${PROJVAR}"}}')


def _hard_board() -> str:
    def t(head, s, at, layer, font="", extra=""):
        face = f'(face "{font}") ' if font else ""
        return (f'({head} "{s}" (at {at}) (layer "{layer}") {extra}(uuid "{uuidlib.uuid4()}") '
                f'(effects (font {face}(size 1 1) (thickness 0.15)){" (justify mirror)" if layer == "B.Cu" else ""}))')
    fp = "\n\t\t".join([
        '(property "Reference" "U1" (at 0 -20 0) (layer "F.Fab") (uuid "%s") (effects (font (size 1 1) (thickness 0.15))))'
        % uuidlib.uuid4(),
        t("property", "${LAYER}-a", "0 -6 0", "F.Cu").replace('(property "', '(property "A" "', 1),
        t("fp_text user", "${A}", "0 -10 0", "F.Cu"),
        t("fp_text user", "${NET_NAME(1)}", "0 3 0", "F.Cu"),
        t("fp_text user", "${NET_NAME(1)}", "0 8 0", "B.Cu", "Arial"),
        t("fp_text user", "${NET_NAME(1)}|${NESTED}", "0 14 0", "B.Cu"),
        '(pad "1" smd rect (at 3 0) (size 1 1) (layers "F.Paste") (net 2 "P") (uuid "%s"))' % uuidlib.uuid4(),
        '(pad "1" np_thru_hole circle (at -3 0) (size 1 1) (drill 1) (layers "*.Cu" "*.Mask") (net 3 "N") '
        '(uuid "%s"))' % uuidlib.uuid4(),
        '(pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 1 "A_RATHER_LONG_NET_NAME") (uuid "%s"))'
        % uuidlib.uuid4(),
    ])
    texts = "\n\t".join([
        t("gr_text", "${FILEPATH}|${PROJVAR}", "20 60 0", "In1.Cu"),
        t("gr_text", "${FILEPATH}|${NESTED}", "20 70 0", "In1.Cu"),
        t("gr_text", "${PROJVAR}", "100 30 0", "In2.Cu", "Arial"),
        t("gr_text", "${PROJECTNAME}|${PROJVAR}", "100 80 0", "In2.Cu"),
        t("gr_text", "${PROJECTNAME}|${NESTED}", "100 90 0", "In2.Cu"),
        t("gr_text", "${VCSHASH}", "100 50 0", "B.Cu"),
        t("gr_text", "NEAR", "80 20 0", "F.Cu", "Arial"),
        t("gr_text", "${NESTED}", "60 14 0", "F.Cu"),
    ])
    return f"""(kicad_pcb (version 20260206) (generator "pcbnew") (generator_version "10.0")
\t(general (thickness 1.6) (legacy_teardrops no))
\t(paper "A4")
\t(layers (0 "F.Cu" signal "Top Side Copper Layer With A Long Name") (4 "In1.Cu" signal)
\t\t(6 "In2.Cu" power "GND") (2 "B.Cu" signal "Bottom") (25 "Edge.Cuts" user) (13 "F.Fab" user))
\t(setup (pad_to_mask_clearance 0))
\t(net 0 "")
\t(net 1 "A_RATHER_LONG_NET_NAME")
\t(net 2 "P")
\t(net 3 "N")
\t{texts}
\t(footprint "lib:part" (layer "F.Cu") (uuid "{uuidlib.uuid4()}") (at 60 30)
\t\t{fp}
\t)
)
"""


def _shadow_board() -> str:
    """Text drawn beyond its estimate only inside another text's obstacle:
    ${NESTED} (stroke font; KiCad draws 50 characters where the reader
    estimates 9; _HARD_PROJECT) inside an Arial text box's frame, on F.Cu
    as board text and on B.Cu in a flipped, turned footprint."""
    u = uuidlib.uuid4
    return f'''(kicad_pcb (version 20260206) (generator "pcbnew") (generator_version "10.0")
\t(general (thickness 1.6) (legacy_teardrops no))
\t(paper "A4")
\t(layers (0 "F.Cu" signal) (2 "B.Cu" signal) (25 "Edge.Cuts" user) (13 "F.Fab" user) (14 "B.Fab" user))
\t(setup (pad_to_mask_clearance 0))
\t(gr_text_box "Y" (start 40 10) (end 110 30) (margins 1 1 1 1) (layer "F.Cu") (uuid "{u()}")
\t\t(effects (font (face "Arial") (size 1 1) (thickness 0.15)) (justify left top)) (border yes)
\t\t(stroke (width 0.1) (type solid)))
\t(gr_text "${{NESTED}}" (at 45 20 0) (layer "F.Cu") (uuid "{u()}")
\t\t(effects (font (size 1 1) (thickness 0.15)) (justify left)))
\t(gr_text "KNOWN" (at 45 40 0) (layer "F.Cu") (uuid "{u()}")
\t\t(effects (font (face "Arial") (size 1 1) (thickness 0.15)) (justify left)))
\t(footprint "lib:part" (layer "B.Cu") (uuid "{u()}") (at 150 80 180)
\t\t(property "Reference" "U1" (at 0 -20 180) (layer "B.Fab") (uuid "{u()}")
\t\t\t(effects (font (size 1 1) (thickness 0.15)) (justify mirror)))
\t\t(fp_text_box "Y2" (start -60 -10) (end 60 10) (margins 1 1 1 1) (layer "B.Cu") (uuid "{u()}")
\t\t\t(effects (font (face "Arial") (size 1 1) (thickness 0.15)) (justify left top mirror)) (border yes)
\t\t\t(stroke (width 0.1) (type solid)))
\t\t(fp_text user "${{NESTED}}" (at 0 0 180) (layer "B.Cu") (uuid "{u()}")
\t\t\t(effects (font (size 1 1) (thickness 0.15)) (justify left mirror)))
\t\t(pad "1" smd rect (at 0 15 180) (size 1 1) (layers "B.Cu") (net "N") (uuid "{u()}"))
\t)
)
'''


def _axis_board() -> str:
    """Texts across the y axis (Arial, Georgia, stroke font), beside one
    that is not."""
    u = uuidlib.uuid4
    return f'''(kicad_pcb (version 20260206) (generator "pcbnew") (generator_version "10.0")
\t(general (thickness 1.6) (legacy_teardrops no))
\t(paper "A4")
\t(layers (0 "F.Cu" signal) (2 "B.Cu" signal) (25 "Edge.Cuts" user) (13 "F.Fab" user))
\t(setup (pad_to_mask_clearance 0))
\t(gr_text "ACROSS THE AXIS" (at 0.0003 10.0007 0) (layer "F.Cu") (uuid "{u()}")
\t\t(effects (font (face "Arial") (size 1.3 1.1) (thickness 0.15))))
\t(gr_text "across the axis" (at -0.0011 20.0013 17) (layer "F.Cu") (uuid "{u()}")
\t\t(effects (font (face "Georgia") (size 1.7 1.3) (thickness 0.15))))
\t(gr_text "STROKE ${{NOPE}}" (at 0.00041 30 33) (layer "F.Cu") (uuid "{u()}")
\t\t(effects (font (size 1.37 1.13) (thickness 0.17))))
\t(gr_text "ELSEWHERE" (at 50 10 0) (layer "F.Cu") (uuid "{u()}")
\t\t(effects (font (face "Arial") (size 1 1) (thickness 0.15))))
)
'''


def _stacked_board() -> str:
    """The axis board with a label pasted twice on itself and two labels that
    share their first letters at one place (left-justified, so the shared
    letters lie alike)."""
    u = uuidlib.uuid4
    extra = "".join(
        f'\t(gr_text "{s}" (at {x} 40 0) (layer "F.Cu") (uuid "{u()}")\n'
        f'\t\t(effects (font (face "Arial") (size 1.5 1.5) (thickness 0.15)) (justify left)))\n'
        for s, x in (("TWICE", 20), ("TWICE", 20), ("AB1", 40), ("AB2", 40)))
    return _axis_board().rstrip()[:-1] + extra + ")\n"


def _pad_row_board(n=12) -> str:
    """Two connectors, one flipped to B.Cu and turned, each with a row of
    outline-font labels showing its pads' data, 1.27 mm apart."""
    def fp(ref, layer, at, mirror):
        pads = "".join(f'\t\t(pad "{k}" smd rect (at {1.27 * k:g} 0) (size 0.6 1.2) (layers "{layer}") '
                       f'(net "{ref}_SIG{k}") (pinfunction "P{k}"))\n' for k in range(1, n + 1))
        labels = "".join(
            f'\t\t(fp_text user "${{{fn}({k})}}" (at {1.27 * k:g} {y} 90) (layer "{layer}") '
            f'(uuid "f0000000-0000-0000-{ref[-1]}{j}00-{k:012d}") '
            f'(effects (font (face "Arial") (size 0.8 0.8) (thickness 0.1)) (justify left{mirror})))\n'
            for k in range(1, n + 1)
            for j, (fn, y) in enumerate((("NET_NAME", -2), ("PIN_NAME", 3), ("SHORT_NET_NAME", 6))))
        return (f'\t(footprint "lib:conn" (layer "{layer}") (at {at})\n'
                f'\t\t(property "Reference" "{ref}" (at 0 -8 0) (layer "F.Fab") '
                f'(effects (font (size 1 1) (thickness 0.15))))\n{pads}{labels}\t)\n')
    return ('(kicad_pcb (version 20260206) (generator "pcbnew") (generator_version "10.0")\n'
            '\t(general (thickness 1.6) (legacy_teardrops no))\n'
            '\t(layers (0 "F.Cu" signal) (2 "B.Cu" signal) (25 "Edge.Cuts" user) (13 "F.Fab" user) '
            '(14 "B.Fab" user))\n'
            '\t(setup (pad_to_mask_clearance 0))\n'
            + fp("J1", "F.Cu", "20 20", "") + fp("J2", "B.Cu", "40 50 180", " mirror") + ")\n")


def _alone(path: str, board, texts=None) -> dict:
    """kicad-cli's drawing of each copper text (default: the board's) drawn
    alone, by its node's offset: one text per layer per run."""
    per: dict = {}
    for g in sorted(_texts(board) if texts is None else texts, key=lambda g: g.src):
        per.setdefault(g.layer, []).append(g)
    out = {}
    for k in range(max(map(len, per.values()))):
        batch = [gs[k] for gs in per.values() if k < len(gs)]
        plot = plot_copper_text(path, sorted({g.layer for g in batch}, key=board.copper_names.index),
                                {g.src: (0, 0) for g in batch})
        for g in batch:
            out[g.src] = plot.outlines[g.layer]
    return out


@unittest.skipUnless(HAVE_CLI, "needs kicad-cli")
class KicadDrawingTests(unittest.TestCase):
    def _copy(self, d, text, name="s"):
        p = _write(d, name, text)
        shutil.copyfile(os.path.splitext(SYNTHETIC)[0] + ".kicad_pro", os.path.join(d, name + ".kicad_pro"))
        return p

    def _assert_covered(self, board, drawn):
        """Every primitive KiCad drew (as drawn, not grown) lies in one convex
        part of a text obstacle on its layer, to the nanometre: a polygon's
        corners, grown by its rounding, and a stroke's end discs."""
        n = 0
        for ln, outlines in drawn.items():
            parts = [p for g in _texts(board) if g.layer == ln for p in g.shape]
            for c in outlines:
                for p in c:
                    ends = [p.a, p.b] if isinstance(p, Capsule) else list(p.pts)
                    ok = any(max(signed_dist_point_prim(q, part) for q in ends) + p.r <= 0
                             for part in parts if _convex(part))
                    self.assertTrue(ok, (ln, p))
                    n += 1
        self.assertGreater(n, 0)

    def _assert_own(self, board, alone):
        """Every primitive KiCad draws for each text, drawn alone, lies in
        one convex part of that text's own obstacle, to the nanometre."""
        for g in _texts(board):
            self.assertIn(g.src, alone, g.text)
            for c in alone[g.src]:
                for p in c:
                    ends = [p.a, p.b] if isinstance(p, Capsule) else list(p.pts)
                    ok = any(max(signed_dist_point_prim(q, part) for q in ends) + p.r <= 0
                             for part in g.shape if _convex(part))
                    self.assertTrue(ok, (g.text, g.layer, p))

    def test_estimates_cover_kicads_drawing(self):
        """With the fonts on this computer, every outline KiCad draws for the
        board's copper text (stroke font too; the board has other copper, so
        the text is drawn from a copy holding only it) lies in the reader's
        obstacles: two runs (in place; moved, to tell whose outline is
        whose), nothing widened."""
        b = load_checked(SYNTHETIC)
        self.assertEqual(sorted(g.text for g in _texts(b) if g.plots_as_regions),
                         ["FP TTF", "KNOCKOUT", "Knock TTF", "Mirror TTF", "Outline font text box", "Wide TTF"])
        self.assertEqual(b.text_runs, 2)
        drawn = plot_copper_text(SYNTHETIC, sorted({g.layer for g in _texts(b)}, key=b.copper_names.index)).outlines
        self.assertTrue(any(isinstance(p, Capsule) for v in drawn.values() for c in v for p in c))
        self._assert_covered(b, drawn)
        self.assertTrue(any("does not embed" in n and "Georgia" in n for n in b.notes), b.notes)
        self.assertEqual(b.warnings, [])

    def test_too_narrow_estimate_is_widened(self):
        """Estimates KiCad's drawing pokes out of (here forced by a tiny
        width per character, and no saved outlines to catch it) are widened
        to cover KiCad's outlines, each text by its own (told by their moves:
        two runs), with a warning naming it.
        The reader's caveat that the estimate is unchecked goes once KiCad
        has checked it."""
        with tempfile.TemporaryDirectory() as d:
            p = self._copy(d, _strip_render_cache(_read(SYNTHETIC)))
            with mock.patch("autorouter.io.text_bounds.TTF_ADV", 0.2):
                b = load_board(p)
            self.assertTrue(any("no render cache" in w for w in b.warnings))
            check_board_text(b, p)
            drawn = plot_copper_text(p, sorted({g.layer for g in _texts(b)}, key=b.copper_names.index)).outlines
        self.assertEqual(b.text_runs, 2)
        widened = sorted(re.search(r"text '([^']+)' \(([\w ]+)(?:, knocked out)?\) on [\w.]+(?: in \w+)?: "
                                   r"KiCad on this computer draws it beyond", w).group(1, 2)
                         for w in b.warnings if "beyond the router's estimate" in w)
        # the four outline-font texts; the text box's obstacle is its frame, which holds its text
        self.assertEqual(widened, [("FP TTF", "Georgia"), ("Knock TTF", "Verdana"), ("Mirror TTF", "Segoe UI"),
                                   ("Wide TTF", "Arial Black")], b.warnings)
        self.assertFalse(any("no render cache" in w or "near (" in w for w in b.warnings), b.warnings)
        self._assert_covered(b, drawn)

    def test_text_the_reader_did_not_read(self):
        """Text with no item (here: items taken out after reading, one stroke
        font, one outline font) is drawn on its own: each outline becomes an
        obstacle of its own, and no other text's obstacle grows. It is drawn
        after the layer's texts in place and moved: three runs."""
        b = load_board(SYNTHETIC)
        gone = [g for g in _texts(b) if g.text in ("FPTXT", "FP TTF")]
        self.assertEqual(len(gone), 2)
        for g in gone:
            b.graphics.remove(g)
        before = {g.src: g.shape for g in _texts(b)}
        plot = plot_copper_text(SYNTHETIC, ["F.Cu"], {g.src: (0, 0) for g in gone})
        check_board_text(b, SYNTHETIC)
        self.assertEqual(b.text_runs, 3)
        self.assertEqual({g.src: g.shape for g in _texts(b) if g.src >= 0}, before)
        added = [g for g in b.graphics if g.text == "(as KiCad draws it)"]
        self.assertEqual(len(added), len(plot.outlines["F.Cu"]))
        strokes = [c for c in plot.outlines["F.Cu"] if all(isinstance(p, Capsule) for p in c)]
        regions = [c for c in plot.outlines["F.Cu"] if c not in strokes]
        self.assertTrue(strokes and regions)
        for c in strokes:                          # a stroke is its own capsules, grown by _SLACK
            self.assertIn(tuple(Capsule(p.a, p.b, p.r + _SLACK) for p in c), [g.shape for g in added])
        for c in regions:                          # a region is held by its hull
            self.assertTrue(any(covered(c, g.shape) for g in added))
        msgs = [w for w in b.warnings if "made no item for" in w]
        self.assertEqual(len(msgs), 1, b.warnings)
        self.assertIn("on F.Cu near", msgs[0])
        self.assertFalse(any("beyond" in w for w in b.warnings), b.warnings)

    def test_hard_text_is_credited_to_its_own_text(self):
        """On a board whose text reads differently in a careless copy (see
        _hard_board): every outline KiCad draws for the board file itself
        lies in a text obstacle; the texts whose strings the reader cannot
        work out, which KiCad draws far beyond their estimates (${A} 40
        characters long), are widened by their own outlines, told by their
        moves; NEAR, which ${A}'s outlines pass, is not widened; nothing is a
        stray; each text's obstacle holds what it draws alone."""
        with tempfile.TemporaryDirectory() as d:
            folder = os.path.join(d, _LONG_DIR)
            os.makedirs(folder)
            path = _write(folder, "a_board_whose_file_name_is_long", _hard_board(), _HARD_PROJECT)
            raw = load_board(path)
            b = load_checked(path)
            drawn = _kicad_text_drawing(path)
            alone = _alone(path, b)
        self._assert_own(b, alone)
        self.assertEqual(sorted(drawn), ["B.Cu", "F.Cu", "In1.Cu", "In2.Cu"])
        self.assertTrue(all(drawn.values()))
        self._assert_covered(b, drawn)
        texts = {g.text for g in _texts(b)}
        self.assertLessEqual({"A_RATHER_LONG_NET_NAME", "from the project file", "Top Side Copper Layer With A "
                              "Long Name-a", "0" * 40}, texts)          # ${VCSHASH}: any commit
        unknown = sorted(re.search(r"variable (\$\{\w+\})", w).group(1) for w in raw.warnings
                         if "uses unknown variable" in w)
        self.assertEqual(unknown, ["${A}"] + ["${NESTED}"] * 4, raw.warnings)
        self.assertFalse(any("uses unknown variable" in w for w in b.warnings), b.warnings)
        self.assertTrue(any("${FILEPATH}" in w and "path" in w for w in b.warnings), b.warnings)
        self.assertEqual(b.text_runs, 2)                       # in place, moved
        widened = {g.text for g in _texts(b) if len(g.shape) > 1}
        self.assertEqual(widened, {g.text for g in _texts(b) if not g.string_known})    # each by its own
        self.assertEqual(len(widened), 5)
        self.assertEqual(len([w for w in b.warnings if "beyond" in w]), 5, b.warnings)
        self.assertFalse([w for w in b.warnings if "near (" in w], b.warnings)
        by = {g.text: g for g in _texts(b)}
        self.assertEqual(len(by["NEAR"].shape), 1)
        x0, y0, x1, y1 = shape_bbox(by["${A}"].shape[1:])      # 40 characters about x = 60 mm, y = 20 mm
        self.assertTrue(x0 < 46 * MM and x1 > 74 * MM and 19 * MM < y0 and y1 < 21 * MM, (x0, y0, x1, y1))

    def test_a_row_of_pad_labels_takes_two_runs(self):
        """Outline-font labels showing pads' data (net, pin name, short net
        name), 1.27 mm apart, on a connector on each side: the reader works
        out every string, and two runs check them all, each label against
        its own obstacle."""
        with tempfile.TemporaryDirectory() as d:
            path = _write(d, "pads", _pad_row_board(), "{}")
            b = load_checked(path)
            drawn = _kicad_text_drawing(path)
        texts = sorted(g.text for g in _texts(b))
        self.assertEqual(len(texts), 72)
        self.assertFalse([s for s in texts if "${" in s])
        self.assertIn("J2_SIG12", texts)
        self.assertIn("P7", texts)
        self.assertEqual(b.text_runs, 2)
        self.assertFalse([w for w in b.warnings if "beyond" in w or "near (" in w], b.warnings)
        self._assert_covered(b, drawn)

    def test_moves_tell_each_outlines_text(self):
        """What the pairing rests on, measured: kicad-cli draws every text of
        the synthetic board (every kind of copper text, on rotated and
        flipped footprints) moved along x away from the y axis exactly as in
        place, moved, to the nanometre: at the check's moves, and at those
        plus up to 400 mm more per text. So the pairing names each outline's
        text, and the outlines it gives a text are those the text draws
        alone."""
        b = load_board(SYNTHETIC)
        texts = _texts(b)
        layers = sorted({g.layer for g in texts}, key=b.copper_names.index)
        here = plot_copper_text(SYNTHETIC, layers, {g.src: (0, 0) for g in texts})
        alone = _alone(SYNTHETIC, b)
        rng = random.Random(7)
        for name, more in (("steps", lambda: 0), ("far", lambda: rng.randrange(400 * MM))):
            moves, show = {}, {}
            for ln in layers:
                on = sorted((g for g in texts if g.layer == ln), key=lambda g: g.src)
                step = move_step(here.keys[ln], len(on))
                ms = [(-1 if sum(shape_bbox(g.shape)[0::2]) < 0 else 1) * ((k + 1) * step + more())
                      for k, g in enumerate(on)]
                self.assertEqual(len(set(ms)), len(ms))
                moves[ln] = (on, ms)
                show.update({g.src: (m, 0) for g, m in zip(on, ms)})
            there = plot_copper_text(SYNTHETIC, layers, show)
            for ln in layers:
                on, ms = moves[ln]
                owners = owners_by_move(here.keys[ln], there.keys[ln], ms)
                self.assertIsNotNone(owners, (name, ln))
                for k, g in enumerate(on):
                    mine = [c for c, o in zip(here.outlines[ln], owners) if o == k]
                    self.assertEqual(sorted(mine, key=repr), sorted(alone[g.src], key=repr), (name, g.text))
        self.assertGreater(max(len([g for g in texts if g.layer == ln]) for ln in layers), 2)

    def test_overflow_inside_another_texts_obstacle(self):
        """Text drawn beyond its estimate only inside another text's obstacle
        (_shadow_board; review of round 6): every outline fits the text
        boxes' obstacles, so round 6 widened nothing and dropped ${NESTED}'s
        caveat. Each ${NESTED}, board text and footprint text, is widened by
        its own outlines and holds what it draws alone; the text boxes and
        KNOWN are not widened."""
        with tempfile.TemporaryDirectory() as d:
            path = _write(d, "shadow", _shadow_board(), _HARD_PROJECT)
            b = load_checked(path)
            alone = _alone(path, b)
        self._assert_own(b, alone)
        self.assertEqual(b.text_runs, 2)
        self.assertEqual(sorted((g.text, g.layer) for g in _texts(b) if len(g.shape) > 1),
                         [("${NESTED}", "B.Cu"), ("${NESTED}", "F.Cu")])
        self.assertEqual(len([w for w in b.warnings if "beyond" in w]), 2, b.warnings)
        self.assertFalse([w for w in b.warnings if "unknown variable" in w or "no text" in w], b.warnings)

    def test_text_across_the_axis_is_told_by_runs(self):
        """KiCad draws text across the y axis otherwise when it moves, so the
        pairing fails there (_axis_board); the layer's four texts are told
        apart by three runs in place: each text's obstacle holds what it
        draws alone, and nothing is a stray."""
        with tempfile.TemporaryDirectory() as d:
            path = _write(d, "axis", _axis_board(), "{}")
            b = load_checked(path)
            alone = _alone(path, b)
        self._assert_own(b, alone)
        self.assertEqual(b.text_runs, 5)                      # in place, moved, 3 numbered
        self.assertFalse([w for w in b.warnings if "no text" in w or "beyond" in w], b.warnings)

    def test_stacked_labels_across_the_axis(self):
        """The axis board with a label pasted twice on itself and two labels
        that share their first letters at one place (_stacked_board): the
        pairing fails, and the numbered runs tell the stacked copies apart
        (with no further run: each pair has neighbours' numbers): each text's
        obstacle holds what it draws alone, and nothing is a stray."""
        with tempfile.TemporaryDirectory() as d:
            path = _write(d, "stacked", _stacked_board(), "{}")
            b = load_checked(path)
            alone = _alone(path, b)
            here = plot_copper_text(path, ["F.Cu"]).keys["F.Cu"]
        self._assert_own(b, alone)
        stacked = [k for k, c in Counter(here).items() if c > 1]
        self.assertGreaterEqual(len(stacked), 7)               # TWICE's 5 letters, A and B
        # in place, moved, 4 numbered (8 texts), and no further: in order of their
        # boxes the TWICE copies are neighbours (numbers 6 and 7), and so are AB1
        # and AB2 (5 and 4), so each pair's numbers differ in one bit (numbered by
        # file order, 5 and 6, 7 and 8, they took two further runs)
        self.assertEqual(b.text_runs, 6)
        self.assertFalse([w for w in b.warnings if "no text" in w or "beyond" in w], b.warnings)

    def test_moved_labels_read_the_pads_they_read_in_place(self):
        """Pad labels drawn moved, each from a copy of its footprint holding
        only the pads it names, read what they read in place: the pairing
        holds (two runs) and each label's obstacle holds what it draws
        alone. Their pads are the ones KiCad's numbering decides: pad 2
        comes after a thru-hole pad numbered 2 that KiCad does not number."""
        labels = ["${NET_NAME(2)}", "${SHORT_NET_NAME(3)}", "${NET_NAME()}", "${NET_NAME(1)} ${NET_NAME(3)}"]
        extra = "".join(f'\t\t(fp_text user "{s}" (at 0 {5 + 2 * k} 0) (layer "F.Cu") '
                        f'(effects (font (face "Arial") (size 1 1) (thickness 0.15))))\n' for k, s in enumerate(labels))
        text = PADS_BOARD.replace('\t\t(pad "1" smd rect (at 0 0)', extra + '\t\t(pad "1" smd rect (at 0 0)', 1)
        with tempfile.TemporaryDirectory() as d:
            path = _write(d, "labels", text, "{}")
            b = load_checked(path)
            alone = _alone(path, b)
        self.assertEqual(sorted(g.text for g in _texts(b)),
                         sorted(["SIG IN7 NOLAYERS PASTE", "IN7", "NOLAYERS", "PASTE", "SIG NOLAYERS"]))
        self.assertEqual(b.text_runs, 2)
        self._assert_own(b, alone)

    def test_the_copy_reads_pads_as_the_board_does(self):
        """kicad-cli draws the copy's text showing the data of pads KiCad
        leaves unnumbered (PADS_BOARD) exactly as the board file's own."""
        with tempfile.TemporaryDirectory() as d:
            path = _write(d, "pads", PADS_BOARD, "{}")
            copy = plot_copper_text(path, ["F.Cu"]).outlines["F.Cu"]
            board = _kicad_text_drawing(path)["F.Cu"]
            b = load_checked(path)
        self.assertTrue(copy)
        self.assertEqual(sorted(copy, key=repr), sorted(board, key=repr))
        self.assertEqual([g.text for g in _texts(b)], ["SIG IN7 NOLAYERS PASTE"])
        self.assertFalse([w for w in b.warnings if "beyond" in w], b.warnings)

    def test_missing_font_is_reported(self):
        text = _read(SYNTHETIC).replace('(face "Georgia")', '(face "Autorouter Missing Font")')
        self.assertIn("Autorouter Missing Font", text)
        with tempfile.TemporaryDirectory() as d:
            b = load_checked(self._copy(d, text))
        subst = [w for w in b.warnings if "is not on this computer" in w]
        self.assertEqual(len(subst), 1, b.warnings)
        self.assertTrue(re.search(r"'Autorouter Missing Font' is not on this computer: KiCad draws "
                                  r"its copper text in '[^']+'", subst[0]), subst[0])

    def test_missing_font_is_reported_in_another_language(self):
        """With KiCad set to German (in its own settings, as a user would set
        it), kicad-cli says so in German; the substitution is still found."""
        text = _read(SYNTHETIC).replace('(face "Georgia")', '(face "Autorouter Missing Font")')
        major_minor = ".".join(kicad_cli.version().split(".")[:2])
        with tempfile.TemporaryDirectory() as d:
            cfg = os.path.join(d, "config", major_minor)
            os.makedirs(cfg)
            with open(os.path.join(cfg, "kicad_common.json"), "w", encoding="utf-8") as f:
                f.write('{"system": {"language": "Deutsch"}}')
            p = self._copy(d, text)
            with mock.patch.dict(os.environ, {"KICAD_CONFIG_HOME": os.path.join(d, "config")}):
                cp = kicad_cli._run([kicad_cli.find_kicad_cli(), "pcb", "export", "gerbers", "--layers", "F.Cu",
                                     "-o", os.path.join(d, "out") + os.sep, p])
                b = load_checked(p)
        self.assertIn("nicht gefunden", cp.stderr + cp.stdout)          # the message is German
        self.assertNotIn("not found", cp.stderr + cp.stdout)
        self.assertEqual(len([w for w in b.warnings if "is not on this computer" in w]), 1, b.warnings)


def _box_in(box, outer):
    """The box lies in the outer box."""
    return outer[0] <= box[0] and outer[1] <= box[1] and box[2] <= outer[2] and box[3] <= outer[3]


def _write_mo(path, msgid: str, msgstr: str):
    """A one-message gettext catalog."""
    ids = [b"", msgid.encode()]
    strs = [b"Content-Type: text/plain; charset=UTF-8\n", msgstr.encode()]
    off = 28 + 16 * len(ids)
    table, data = [], b""
    for s in ids + strs:
        table.append((len(s), off + len(data)))
        data += s + b"\0"
    blob = struct.pack("<7I", 0x950412DE, 0, len(ids), 28, 28 + 8 * len(ids), 0, 0)
    with open(path, "wb") as f:
        f.write(blob + b"".join(struct.pack("<2I", *t) for t in table) + data)


class FontMessageTests(unittest.TestCase):
    def test_english(self):
        subs, other = find_substitutions("2:22:43 AM: Font 'Ubuntu Sans' not found; substituting "
                                         "'DejaVu Sans Bold'.\nPlotted to 'x'.\n")
        self.assertEqual(subs, [("Ubuntu Sans", "DejaVu Sans Bold")])
        self.assertEqual(other, ["Plotted to 'x'."])

    @unittest.skipUnless(any(glob.glob(os.path.join(d, "*", "kicad.mo")) for d in _catalog_dirs()),
                         "needs KiCad's translations")
    def test_every_translation(self):
        """KiCad prints the message in its own language (set in KiCad, not by
        the system locale): every catalog's wording is recognised."""
        catalogs = [mo for d in _catalog_dirs() for mo in glob.glob(os.path.join(d, "*", "kicad.mo"))]
        self.assertGreater(len(catalogs), 30)
        seen = 0
        for mo in catalogs:
            with open(mo, "rb") as f:
                msg = gettext.GNUTranslations(f).gettext(_MSGID)
            if msg == _MSGID:
                continue
            seen += 1
            line = "02:28:51: " + msg.replace("%s", "Missing Face 1", 1).replace("%s", "Used Face 2", 1)
            self.assertEqual(find_substitutions(line)[0], [("Missing Face 1", "Used Face 2")], (mo, line))
        self.assertGreater(seen, 30)
        self.assertGreaterEqual(len(substitution_patterns()), seen)

    def test_reordered_arguments(self):
        """A translation may put the arguments the other way round (%2$s first)."""
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(os.path.join(d, "xx"))
            _write_mo(os.path.join(d, "xx", "kicad.mo"), _MSGID, "Statt '%2$s' fehlt '%1$s'.")
            pats = substitution_patterns((d,))
        line = "Statt 'Used' fehlt 'Missing'."
        hits = [(m.group(a), m.group(b)) for rx, (a, b) in pats for m in [rx.search(line)] if m]
        self.assertEqual(hits, [("Missing", "Used")])


if __name__ == "__main__":
    unittest.main()
