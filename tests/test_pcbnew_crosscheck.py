"""Cross-checks against KiCad's own pcbnew (tests only; needs KiCad's Python).

The router core never imports pcbnew. Here it is the reference: pad polygons
(both ways), flashed layers, copper graphics and text, footprint zones, own
clearances and effective netclass names must match what KiCad computes.

Boards: the bench boards plus tests/fixtures/synthetic (built by
tests/fixtures/make_synthetic.py), which covers what the demos do not.

pcbnew is imported through tests/kicad_python.py, which keeps LoadBoard from
blocking on a hidden message box (the Feather demo's missing font did that).
"""

import math
import os
import unittest

import numpy as np

from tests import ROOT, TARGETS, board_path
from autorouter.geometry import Capsule, shape_bbox, signed_dist_point_shape
from autorouter.io.kicad_dru import load_dru
from autorouter.io.kicad_pcb import load_board
from autorouter.io.kicad_pro import load_project
from autorouter.rules import Rules

try:
    from tests.kicad_python import import_pcbnew
    pcbnew = import_pcbnew()
except ImportError:  # pragma: no cover
    pcbnew = None

TOL = 2_000      # nm; KiCad arc approximation (max error 1 µm requested below) + rounding
SYNTHETIC = os.path.join(ROOT, "tests", "fixtures", "synthetic", "synthetic.kicad_pcb")
BOARDS = {name: board_path(name) for name in TARGETS}
BOARDS["synthetic"] = SYNTHETIC


def _poly_set(item, layer_id):
    ps = pcbnew.SHAPE_POLY_SET()
    item.TransformShapeToPolygon(ps, layer_id, 0, 1000, pcbnew.ERROR_INSIDE)
    return ps


def _poly_points(item, layer_id):
    ps = _poly_set(item, layer_id)
    return [(ps.COutline(i).CPoint(j).x, ps.COutline(i).CPoint(j).y)
            for i in range(ps.OutlineCount()) for j in range(ps.COutline(i).PointCount())]


def _poly_edges(ps):
    """All boundary segments (outlines and holes) as two (m, 2) arrays."""
    chains = []
    for i in range(ps.OutlineCount()):
        chains.append(ps.COutline(i))
        for h in range(ps.HoleCount(i)):
            chains.append(ps.CHole(i, h))
    a, b = [], []
    for ch in chains:
        n = ch.PointCount()
        pts = [(ch.CPoint(j).x, ch.CPoint(j).y) for j in range(n)]
        for j in range(n):
            a.append(pts[j])
            b.append(pts[(j + 1) % n])
    return np.array(a, dtype=float), np.array(b, dtype=float)


def _dist_to_edges(pts, a, b):
    """Distance from each point to the nearest segment (numpy)."""
    p = np.asarray(pts, dtype=float)[:, None, :]
    ab = (b - a)[None, :, :]
    ap = p - a[None, :, :]
    ll = np.maximum((ab ** 2).sum(-1), 1e-9)
    t = np.clip((ap * ab).sum(-1) / ll, 0, 1)
    d = ap - t[..., None] * ab
    return np.sqrt((d ** 2).sum(-1)).min(axis=1)


def _boundary_samples(prim, n=24):
    """Points on the boundary of one primitive."""
    out = []
    if isinstance(prim, Capsule):
        (ax, ay), (bx, by), r = prim.a, prim.b, prim.r
        if r == 0:
            return out
        ang = math.atan2(by - ay, bx - ax) if (ax, ay) != (bx, by) else 0.0
        for i in range(n + 1):
            t = ang + math.pi / 2 + math.pi * i / n
            out.append((ax + r * math.cos(t), ay + r * math.sin(t)))
            out.append((bx + r * math.cos(t + math.pi), by + r * math.sin(t + math.pi)))
        nx, ny = -math.sin(ang), math.cos(ang)
        for i in range(1, n):
            f = i / n
            px, py = ax + f * (bx - ax), ay + f * (by - ay)
            out += [(px + r * nx, py + r * ny), (px - r * nx, py - r * ny)]
        return out
    pts, r = prim.pts, prim.r
    m = len(pts)
    area = sum(pts[i][0] * pts[(i + 1) % m][1] - pts[(i + 1) % m][0] * pts[i][1] for i in range(m))
    sgn = 1 if area > 0 else -1
    for i in range(m):
        (x0, y0), (x1, y1) = pts[i], pts[(i + 1) % m]
        L = math.hypot(x1 - x0, y1 - y0) or 1.0
        nx, ny = sgn * (y1 - y0) / L, -sgn * (x1 - x0) / L       # outward normal
        for k in range(n):
            f = k / n
            out.append((x0 + f * (x1 - x0) + r * nx, y0 + f * (y1 - y0) + r * ny))
        if r:
            (xp, yp) = pts[i - 1]
            Lp = math.hypot(x0 - xp, y0 - yp) or 1.0
            a0 = math.atan2(-sgn * (x0 - xp) / Lp, sgn * (y0 - yp) / Lp)
            a1 = math.atan2(ny, nx)
            da = (a1 - a0 + math.pi) % (2 * math.pi) - math.pi
            for k in range(n // 4 + 1):
                t = a0 + da * k / (n // 4)
                out.append((x0 + r * math.cos(t), y0 + r * math.sin(t)))
    return out


def _outward_slack(p, b):
    """How far our pad outline may lie outside KiCad's. Custom-pad arcs are
    chords grown by their sag (up to max_error + 2 nm): on the outside of a
    thick arc that is exact, on the inside the chord and the growth add up to
    2 sags, and KiCad's own polygon lies inside the true arc by up to
    max_error. Every other pad shape is exact."""
    return 3 * b.max_error + 10 if p.shape_name == "custom" else 0


@unittest.skipIf(pcbnew is None, "pcbnew not importable (run with KiCad's Python)")
@unittest.skipUnless(os.path.exists(board_path("ecc83_pp")), "run `bench.py prepare` first")
@unittest.skipUnless(os.path.exists(SYNTHETIC), "run tests/fixtures/make_synthetic.py first")
@unittest.skipUnless(all(os.path.exists(p) for p in BOARDS.values()), "a board is missing")
class PcbnewCrossCheck(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.loaded = {}
        for name, path in BOARDS.items():
            b = load_board(path)
            cls.loaded[name] = (b, Rules(b, load_project(path), load_dru(path)), pcbnew.LoadBoard(path))

    @classmethod
    def tearDownClass(cls):
        cls.loaded = {}

    def _pairs(self, name):
        """(our pad, KiCad's pad) by footprint reference, number and uuid. Pads
        can share all three (the Feather's J1 has an oval and a rect pad "1"
        with one uuid; KiCad keeps both), so the k-th of each key pairs with
        the k-th: both sides list pads in file order."""
        b, rules, kb = self.loaded[name]
        ours: dict = {}
        for p in b.pads:
            ours.setdefault((p.footprint, p.number, p.uuid), []).append(p)
        seen: dict = {}
        for fp in kb.GetFootprints():
            for kp in fp.Pads():
                key = (fp.GetReference(), kp.GetNumber(), kp.m_Uuid.AsString())
                k = seen[key] = seen.get(key, -1) + 1
                yield ours[key][k], kp, kb, rules

    def test_pad_polygons(self):
        """KiCad's pad outline lies on ours, and ours on KiCad's (sampled both
        ways, so a missing or extra lobe in either is caught)."""
        for name in self.loaded:
            b = self.loaded[name][0]
            n = 0
            for p, kp, kb, _ in self._pairs(name):
                kicad_layers = [ln for ln in kb.GetEnabledLayers().CuStack()]
                slack = _outward_slack(p, b)
                for ln in p.layers:
                    lid = kb.GetLayerID(ln)
                    ps = _poly_set(kp, lid)
                    pts = _poly_points(kp, lid)
                    self.assertTrue(pts, (name, p.ident, ln))
                    sd = [signed_dist_point_shape(q, p.shapes[ln]) for q in pts]
                    self.assertLessEqual(max(sd), TOL, (name, p.ident, ln, p.shape_name, p.angle))
                    self.assertGreaterEqual(min(sd), -TOL - slack, (name, p.ident, ln, p.shape_name))
                    # the other way: our outline (minus parts buried in other
                    # primitives of the same pad) on KiCad's boundary
                    sh = p.shapes[ln]
                    samples = [q for k, prim in enumerate(sh) for q in _boundary_samples(prim)
                               if all(signed_dist_point_shape(q, (o,)) > -TOL
                                      for j, o in enumerate(sh) if j != k)]
                    if samples:
                        a, bb_ = _poly_edges(ps)
                        d = _dist_to_edges(samples, a, bb_)
                        self.assertLessEqual(float(d.max()), TOL + slack,
                                             (name, p.ident, ln, p.shape_name, p.angle))
                    bb = shape_bbox(p.shapes[ln])
                    kbb = (min(q[0] for q in pts), min(q[1] for q in pts),
                           max(q[0] for q in pts), max(q[1] for q in pts))
                    self.assertLessEqual(max(abs(x - c) for x, c in zip(bb, kbb)), TOL + slack,
                                         (name, p.ident, ln))
                    n += 1
                # copper exactly on the layers KiCad flashes the pad on
                flashed = [pcbnew.BOARD.GetStandardLayerName(l) for l in kicad_layers
                           if kp.IsOnLayer(l) and kp.FlashLayer(l)]
                if p.kind != "np_thru_hole":
                    self.assertEqual(sorted(flashed), sorted(p.layers), (name, p.ident))
            self.assertGreater(n, 0, name)

    def test_footprint_zones_in_board_coordinates(self):
        """Zones and rule areas inside footprints: our outline (read as board
        coordinates) is KiCad's outline."""
        n = 0
        for name in self.loaded:
            b, _, kb = self.loaded[name]
            ours = {z.uuid: z for z in b.zones}
            for fp in kb.GetFootprints():
                for kz in fp.Zones():
                    z = ours[kz.m_Uuid.AsString()]
                    ol = kz.Outline().COutline(0)
                    kpts = sorted((ol.CPoint(j).x, ol.CPoint(j).y) for j in range(ol.PointCount()))
                    self.assertEqual(kpts, sorted(z.outlines[0]), (name, z.footprint))
                    self.assertEqual(z.footprint, fp.GetReference())
                    n += 1
        self.assertGreater(n, 0)

    def test_via_flashing(self):
        """Via copper exactly on the layers KiCad flashes it on."""
        n = 0
        for name in self.loaded:
            b, _, kb = self.loaded[name]
            ours = {v.uuid: v for v in b.vias}
            for kv in kb.GetTracks():
                if not isinstance(kv, pcbnew.PCB_VIA):
                    continue
                v = ours[kv.m_Uuid.AsString()]
                kicad = sorted(pcbnew.BOARD.GetStandardLayerName(l)
                               for l in kb.GetEnabledLayers().CuStack() if kv.FlashLayer(l))
                ours_fl = sorted(v.flashed if v.flashed is not None else b.span(*v.layers))
                self.assertEqual(kicad, ours_fl, (name, v.uuid, v.pos))
                n += 1
        self.assertGreater(n, 0)

    def test_copper_graphics_enclose_kicad(self):
        """Every copper shape and text KiCad draws is read, and our obstacle
        shape encloses KiCad's own polygon."""
        for name in self.loaded:
            b, _, kb = self.loaded[name]
            ours = {g.uuid: g for g in b.graphics}
            items = [d for d in kb.GetDrawings()]
            for fp in kb.GetFootprints():
                items += list(fp.GraphicalItems()) + list(fp.GetFields())
            seen = 0
            for d in items:
                layer = d.GetLayer()
                if not pcbnew.IsCopperLayer(layer):
                    continue
                if isinstance(d, pcbnew.PCB_TEXT) and not d.IsVisible():
                    continue
                pts = _poly_points(d, layer)
                if not pts:
                    continue
                g = ours.get(d.m_Uuid.AsString())
                self.assertIsNotNone(g, (name, type(d).__name__, d.m_Uuid.AsString()))
                worst = max(signed_dist_point_shape(q, g.shape) for q in pts)
                self.assertLessEqual(worst, TOL, (name, g.kind, g.uuid))
                seen += 1
            self.assertEqual(seen, len(b.graphics), name)

    def test_random_text_boxes_enclose_kicad(self):
        """Seeded random text (all justifications, angles, mirror, bold,
        italic, knockout, markup, multi-line, tabs) stays inside our box."""
        import random
        from autorouter.io.text_bounds import text_box, unbounded_reason
        H = {"left": pcbnew.GR_TEXT_H_ALIGN_LEFT, "center": pcbnew.GR_TEXT_H_ALIGN_CENTER,
             "right": pcbnew.GR_TEXT_H_ALIGN_RIGHT}
        V = {"top": pcbnew.GR_TEXT_V_ALIGN_TOP, "center": pcbnew.GR_TEXT_V_ALIGN_CENTER,
             "bottom": pcbnew.GR_TEXT_V_ALIGN_BOTTOM}
        rng = random.Random(20261213)
        alphabet = [chr(o) for o in range(33, 127)] + list("ÄÖÜÉçßµ°±©®€Ω→ 中")
        kb = pcbnew.BOARD()
        checked = 0
        for _ in range(600):
            lines = []
            for _ in range(rng.choice([1, 1, 2, 3])):
                s = "".join(rng.choice(alphabet) for _ in range(rng.randint(1, 10)))
                if rng.random() < 0.3:
                    s = rng.choice(["~{%s}", "%s_{2}", "x^{%s}"]) % s
                if rng.random() < 0.3:
                    k = rng.randint(0, len(s))
                    s = s[:k] + "\t" * rng.randint(1, 3) + s[k:]
                lines.append(s)
            text = "\n".join(lines)
            if unbounded_reason(text):
                continue
            w = int(rng.uniform(0.3, 3.0) * 1e6)
            h = rng.choice([w, int(rng.uniform(0.3, 3.0) * 1e6)])
            th = rng.choice([0, int(rng.uniform(0.03, 0.6) * 1e6)])
            ang = rng.choice([0, 90, 180, 45, rng.uniform(0, 360)])
            hj, vj = rng.choice(list(H)), rng.choice(list(V))
            mirror, italic, bold, ko = (rng.random() < .3, rng.random() < .2,
                                        rng.random() < .2, rng.random() < .15)
            pos = (int(rng.uniform(-50, 50) * 1e6), int(rng.uniform(-50, 50) * 1e6))
            t = pcbnew.PCB_TEXT(kb)
            t.SetText(text)
            t.SetLayer(pcbnew.F_Cu)
            t.SetTextSize(pcbnew.VECTOR2I(w, h))
            t.SetTextThickness(th)
            t.SetPosition(pcbnew.VECTOR2I(*pos))
            t.SetTextAngleDegrees(ang)
            t.SetHorizJustify(H[hj])
            t.SetVertJustify(V[vj])
            t.SetMirrored(mirror)
            t.SetItalic(italic)
            t.SetBold(bold)
            t.SetIsKnockout(ko)
            pts = _poly_points(t, pcbnew.F_Cu)
            if len(pts) < 3:
                continue
            box = text_box(text, pos, ang, w, h, t.GetTextThickness(), hj, vj, mirror, italic, bold, ko)
            worst = max(signed_dist_point_shape(q, (box,)) for q in pts)
            self.assertLessEqual(worst, 0, (text, w, h, th, ang, hj, vj, mirror, italic, bold, ko))
            checked += 1
        self.assertGreater(checked, 400)

    def test_random_outline_font_estimate_encloses_kicad(self):
        """Outline-font text without a render cache: the estimate (TTF_ADV per
        character) holds for every installed font of a set measured wide."""
        import random
        from autorouter.io.text_bounds import text_box
        fonts = ["Arial", "Arial Black", "Segoe UI", "Verdana", "Tahoma", "Georgia",
                 "Comic Sans MS", "Lato", "Segoe Script"]
        rng = random.Random(1213)
        alphabet = [chr(o) for o in range(33, 127)] + list("ÄÖÜÉçßµ°±©®€Ω—Œ")
        kb = pcbnew.BOARD()
        checked = 0
        for _ in range(300):
            face = rng.choice(fonts)
            text = "\n".join("".join(rng.choice(alphabet) for _ in range(rng.randint(1, 8)))
                             for _ in range(rng.choice([1, 1, 2])))
            w = int(rng.uniform(0.5, 2.5) * 1e6)
            h = rng.choice([w, int(rng.uniform(0.5, 2.5) * 1e6)])
            ang = rng.choice([0, 90, 30, rng.uniform(0, 360)])
            hj = rng.choice(["left", "center", "right"])
            bold, italic, mirror = rng.random() < .3, rng.random() < .3, rng.random() < .3
            t = pcbnew.PCB_TEXT(kb)
            t.SetText(text)
            t.SetLayer(pcbnew.F_Cu)
            t.SetTextSize(pcbnew.VECTOR2I(w, h))
            t.SetTextThickness(int(0.15e6))
            t.SetBold(bold)
            t.SetItalic(italic)
            t.SetMirrored(mirror)
            t.SetUnresolvedFontName(face)
            t.ResolveFont(None)
            if t.GetFontName() != face:
                continue                   # not installed here
            t.SetHorizJustify({"left": pcbnew.GR_TEXT_H_ALIGN_LEFT, "center": pcbnew.GR_TEXT_H_ALIGN_CENTER,
                               "right": pcbnew.GR_TEXT_H_ALIGN_RIGHT}[hj])
            t.SetTextAngleDegrees(ang)
            pos = (int(rng.uniform(-50, 50) * 1e6), int(rng.uniform(-50, 50) * 1e6))
            t.SetPosition(pcbnew.VECTOR2I(*pos))
            pts = _poly_points(t, pcbnew.F_Cu)
            if len(pts) < 3:
                continue
            box = text_box(text, pos, ang, w, h, t.GetTextThickness(), hj, "center", mirror, italic,
                           bold, False, 1.0, True)
            worst = max(signed_dist_point_shape(q, (box,)) for q in pts)
            self.assertLessEqual(worst, 0, (face, text, w, h, ang, hj, bold, italic, mirror))
            checked += 1
        if checked < 100:
            self.skipTest(f"only {checked} outline-font cases (fonts not installed)")

    def test_own_clearance_and_netclass(self):
        for name in self.loaded:
            for p, kp, kb, rules in self._pairs(name):
                for ln in p.layers[:1]:
                    self.assertEqual(kp.GetOwnClearance(kb.GetLayerID(ln)), rules.own_clearance(p, ln),
                                     (name, p.ident))
                if p.net:
                    self.assertEqual(kp.GetNetClassName(), rules.netclass(p.net).name, (name, p.net))
            b, rules, kb = self.loaded[name]
            tracks = {t.uuid: t for t in b.tracks}
            for kt in kb.GetTracks():
                t = tracks.get(kt.m_Uuid.AsString())
                if t is not None:
                    self.assertEqual(kt.GetOwnClearance(kt.GetLayer()), rules.own_clearance(t), (name, t.uuid))



DEMOS = r"C:\Program Files\KiCad\10.0\share\kicad\demos"


@unittest.skipIf(pcbnew is None, "pcbnew not importable (run with KiCad's Python)")
@unittest.skipUnless(os.environ.get("AUTOROUTER_SLOW") == "1", "set AUTOROUTER_SLOW=1 (about a minute)")
@unittest.skipUnless(os.path.isdir(DEMOS), "KiCad demos not installed")
class SlowFlashingCheck(unittest.TestCase):
    """vme-wren: 4374 vias with "remove unused layers", 2315 zone-connection caches."""

    def test_vme_wren_via_and_pad_flashing(self):
        import shutil
        import tempfile
        from autorouter.kicad_cli import upgrade
        with tempfile.TemporaryDirectory() as d:
            for ext in (".kicad_pcb", ".kicad_pro"):
                shutil.copy(os.path.join(DEMOS, "vme-wren", "vme-wren" + ext), d)
            path = os.path.join(d, "vme-wren.kicad_pcb")
            upgrade(path)
            b = load_board(path)
            kb = pcbnew.LoadBoard(path)
            cu = list(kb.GetEnabledLayers().CuStack())
            vias = {v.uuid: v for v in b.vias}
            reduced = 0
            for kv in kb.GetTracks():
                if isinstance(kv, pcbnew.PCB_VIA):
                    v = vias[kv.m_Uuid.AsString()]
                    kicad = sorted(pcbnew.BOARD.GetStandardLayerName(l) for l in cu if kv.FlashLayer(l))
                    self.assertEqual(kicad, sorted(v.flashed if v.flashed is not None
                                                   else b.span(*v.layers)), v.pos)
                    reduced += kicad != sorted(b.span(*v.layers))
            self.assertGreater(reduced, 4000)
            pads = {(p.footprint, p.number, p.uuid): p for p in b.pads}
            for fp in kb.GetFootprints():
                for kp in fp.Pads():
                    p = pads[(fp.GetReference(), kp.GetNumber(), kp.m_Uuid.AsString())]
                    if p.kind != "np_thru_hole":
                        kicad = sorted(pcbnew.BOARD.GetStandardLayerName(l) for l in cu
                                       if kp.IsOnLayer(l) and kp.FlashLayer(l))
                        self.assertEqual(kicad, sorted(p.layers), p.ident)
            del kb



# Pad copper: every pad kind written with odd (layers ...) lists, on a
# footprint on each side of a 4-layer board. KiCad 10.0.8 puts a thru-hole pad
# on every copper layer whatever is written (In7.Cu, F.Cu alone, masks only,
# nothing), gives a pad with no (layers ...) a default set (B.Cu for smd and
# connect, every layer for an NPTH ring) and a bare NPTH hole no copper.
_PAD_KINDS = [
    ("smd", "smd rect", "(size 1 1)"),
    ("connect", "connect rect", "(size 1 1)"),
    ("thru_hole", "thru_hole circle", "(size 1.2 1.2) (drill 0.6)"),
    ("padstack", "thru_hole circle", "(size 1.2 1.2) (drill 0.6)"),
    ("npth_bare", "np_thru_hole circle", "(size 0.6 0.6) (drill 0.6)"),
    ("npth_ring", "np_thru_hole circle", "(size 1.2 1.2) (drill 0.6)"),
]
_PAD_SPECS = [None, "", '"*.Mask"', '"F.Paste"', '"In7.Cu"', '"In7.Cu" "F.Mask"', '"F.Cu"', '"B.Cu"',
              '"In1.Cu"', '"In2.Cu" "F.Mask"', '"*.Cu"', '"F&B.Cu"', '"In7.Cu" "F.Cu"',
              '"*.Cu" "*.Mask"', '"B.Paste"', '"F.Mask"', '"B.Mask"', '"F.Cu" "In2.Cu"']
_PADSTACK = ('(padstack (mode front_inner_back) (layer "Inner" (shape circle) (size 0.8 0.8)) '
             '(layer "B.Cu" (shape rect) (size 1.4 1.4)))')
_FLIP = {'"F.Cu"': '"B.Cu"', '"B.Cu"': '"F.Cu"', '"F.Paste"': '"B.Paste"', '"B.Paste"': '"F.Paste"',
         '"F.Mask"': '"B.Mask"', '"B.Mask"': '"F.Mask"'}


def _pad_board() -> str:
    """The board, and per pad uuid its (side, kind, spec)."""
    out, cases = [], {}
    for s, side in enumerate(("F.Cu", "B.Cu")):
        out.append(f'\t(footprint "m:{side}" (layer "{side}") (at 20 {20 + 40 * s}) '
                   f'(uuid "f0000000-0000-0000-0000-00000000000{s}")\n'
                   f'\t\t(property "Reference" "{side[0]}1" (at 0 -3 0) (layer "F.Fab") '
                   f'(uuid "f0000000-0000-0000-0001-00000000000{s}") (effects (font (size 1 1) (thickness 0.15))))\n')
        k = 0
        for kind, head, rest in _PAD_KINDS:
            for spec in _PAD_SPECS:
                written = spec if side == "F.Cu" or not spec else " ".join(_FLIP.get(t, t) for t in spec.split(" "))
                uid = f"f0000000-0000-0000-{s + 2:04d}-{k:012d}"
                cases[uid] = (side, kind, spec)
                out.append(f'\t\t(pad "{k + 1}" {head} (at {2 * (k % 18)} {2 * (k // 18)}) {rest}'
                           + ("" if written is None else f" (layers {written})")
                           + f' (net "N{side[0]}{k + 1}") (uuid "{uid}")'
                           + (" " + _PADSTACK if kind == "padstack" else "") + ")\n")
                k += 1
        out.append("\t)\n")
    return f"""(kicad_pcb (version 20260206) (generator "pcbnew") (generator_version "10.0")
\t(general (thickness 1.6) (legacy_teardrops no))
\t(paper "A4")
\t(layers (0 "F.Cu" signal) (4 "In1.Cu" signal) (6 "In2.Cu" signal) (2 "B.Cu" signal)
\t\t(13 "F.Paste" user) (15 "B.Paste" user) (1 "F.Mask" user) (3 "B.Mask" user)
\t\t(25 "Edge.Cuts" user) (35 "F.Fab" user))
\t(setup (pad_to_mask_clearance 0))
{"".join(out)})
""", cases


@unittest.skipIf(pcbnew is None, "pcbnew not importable (run with KiCad's Python)")
class PadCopperCrossCheck(unittest.TestCase):
    def test_pads_have_kicads_copper(self):
        """Per pad: the reader's copper layers are the ones KiCad flashes it
        on (pcbnew's IsOnLayer and FlashLayer) and plots it on (kicad-cli's
        Gerbers), its outline on each holds DRC's own shape of the pad there
        and has its bounding box, and its number and net are KiCad's."""
        import glob
        import re
        import subprocess
        import tempfile
        from autorouter.kicad_cli import find_kicad_cli
        from autorouter.text_check import parse_gerber
        text, cases = _pad_board()
        name = pcbnew.BOARD.GetStandardLayerName
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "pads.kicad_pcb")
            with open(path, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(text)
            b = load_board(path)
            kb = pcbnew.LoadBoard(path)
            cu = list(kb.GetEnabledLayers().CuStack())
            ours = {p.uuid: p for p in b.pads}
            self.assertEqual(len(ours), len(cases))
            n, odd = 0, 0
            for fp in kb.GetFootprints():
                for kp in fp.Pads():
                    p = ours[kp.m_Uuid.AsString()]
                    why = (cases[p.uuid], p.layers)
                    flashed = [name(l) for l in cu if kp.IsOnLayer(l) and kp.FlashLayer(l)]
                    self.assertEqual(p.layers, flashed, why)
                    self.assertEqual(sorted(p.shapes), sorted(flashed), why)
                    self.assertEqual(p.span_layers, flashed, why)
                    self.assertEqual(p.number, kp.GetNumber(), why)
                    self.assertEqual(p.net or "", kp.GetNetname(), why)
                    self.assertEqual(p.copper_item, kp.IsOnCopperLayer(), why)
                    self.assertEqual(p.hole_is_edge, kp.GetAttribute() == pcbnew.PAD_ATTRIB_NPTH
                                     and kp.GetDrillSizeX() != kp.GetDrillSizeY(), why)
                    for ln in flashed:
                        lid = kb.GetLayerID(ln)
                        drc = _drc_points(kp, lid)
                        self.assertTrue(drc, (why, ln))
                        self.assertLessEqual(max(signed_dist_point_shape(q, p.shapes[ln]) for q in drc),
                                             TOL, (why, ln))
                        pts = _poly_points(kp, lid)
                        kbb = (min(q[0] for q in pts), min(q[1] for q in pts),
                               max(q[0] for q in pts), max(q[1] for q in pts))
                        self.assertLessEqual(max(abs(x - c) for x, c in zip(shape_bbox(p.shapes[ln]), kbb)),
                                             TOL, (why, ln))
                        n += 1
                    # the board's copper that the written layers name
                    w = [] if cases[p.uuid][2] is None else re.findall(r'"([^"]*)"', cases[p.uuid][2])
                    named = [name(l) for l in cu if name(l) in w or "*.Cu" in w
                             or (name(l) in ("F.Cu", "B.Cu") and "F&B.Cu" in w)]
                    odd += flashed != named
            del kb
            self.assertGreater(n, 300)
            self.assertGreater(odd, 30)      # pads whose copper is not just their written copper
            plotted = _plotted(self, path, b.pads, d)
            for p in b.pads:
                self.assertEqual(sorted(plotted.get(p.uuid, [])), sorted(p.layers), cases[p.uuid])

    def test_npth_pads_have_kicads_copper(self):
        """Per NPTH pad of every shape over round and oblong drills, at
        sizes on both sides of the drill's in each direction, offset or not,
        with padstacks bare on some layers: the reader's copper layers are
        the ones KiCad flashes (pcbnew's FlashLayer, which its DRC checks;
        tests/drc_probe.py's npth suite), its outline on each holds DRC's own
        shape there with its bounding box, and it is a copper item exactly
        when pcbnew's IsOnCopperLayer says so (what decides whose override
        applies, Rules.clearance). kicad-cli's Gerbers plot that copper less
        two kinds of pad (measured exactly on 4,096): one that is no copper
        item, and a circle or oval the size of its drill but offset from it."""
        import tempfile
        from autorouter.io.kicad_pcb import npth_bare
        text, cases = _npth_board()
        name = pcbnew.BOARD.GetStandardLayerName
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "npth.kicad_pcb")
            with open(path, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(text)
            b = load_board(path)
            kb = pcbnew.LoadBoard(path)
            cu = list(kb.GetEnabledLayers().CuStack())
            ours = {p.uuid: p for p in b.pads}
            self.assertEqual(len(ours), len(cases))
            seen = {"inside": 0, "no item, copper": 0, "some layers": 0, "bare": 0, "item, copper": 0,
                    "not plotted": 0}
            plots: dict = {}
            for fp in kb.GetFootprints():
                for kp in fp.Pads():
                    p = ours[kp.m_Uuid.AsString()]
                    why = (cases[p.uuid], p.layers)
                    flashed = [name(l) for l in cu if kp.IsOnLayer(l) and kp.FlashLayer(l)]
                    self.assertEqual(p.layers, flashed, why)
                    self.assertEqual(sorted(p.shapes), sorted(flashed), why)
                    self.assertEqual(p.span_layers, flashed, why)
                    self.assertEqual(p.copper_item, kp.IsOnCopperLayer(), why)
                    self.assertEqual(p.hole_is_edge, kp.GetDrillSizeX() != kp.GetDrillSizeY(), why)
                    self.assertEqual(p.number, "", why)
                    for ln in flashed:
                        lid = kb.GetLayerID(ln)
                        drc = _drc_points(kp, lid)
                        self.assertTrue(drc, (why, ln))
                        self.assertLessEqual(max(signed_dist_point_shape(q, p.shapes[ln]) for q in drc),
                                             TOL, (why, ln))
                        pts = _poly_points(kp, lid)
                        kbb = (min(q[0] for q in pts), min(q[1] for q in pts),
                               max(q[0] for q in pts), max(q[1] for q in pts))
                        self.assertLessEqual(max(abs(x - c) for x, c in zip(shape_bbox(p.shapes[ln]), kbb)),
                                             TOL + _outward_slack(p, b), (why, ln))
                    drill = kp.GetDrillSize()
                    plots[p.uuid] = [ln for ln in flashed if p.copper_item and not (
                        kp.GetShape(kb.GetLayerID(ln)) in (pcbnew.PAD_SHAPE_CIRCLE, pcbnew.PAD_SHAPE_OVAL)
                        and kp.GetSize(kb.GetLayerID(ln)) == drill)]
                    seen["not plotted"] += plots[p.uuid] != flashed
                    on = [name(l) for l in cu if kp.IsOnLayer(l)]
                    size = kp.GetSize(cu[0])
                    seen["inside"] += bool(flashed) and max(size.x, size.y) <= max(drill.x, drill.y)
                    seen["no item, copper"] += bool(flashed) and not kp.IsOnCopperLayer()
                    seen["item, copper"] += bool(flashed) and kp.IsOnCopperLayer()
                    seen["some layers"] += bool(flashed) and flashed != on
                    seen["bare"] += not flashed
            del kb
            # the review-8 rule (bare when no larger than the drill) was wrong for the first
            self.assertGreater(seen["inside"], 700, seen)          # 768 when written
            self.assertGreater(seen["no item, copper"], 80, seen)  # 85
            self.assertGreater(seen["item, copper"], 900, seen)    # 910
            self.assertGreater(seen["some layers"], 20, seen)      # 24
            self.assertGreater(seen["bare"], 50, seen)             # 55
            self.assertGreater(seen["not plotted"], 120, seen)    # 133
            plotted = _plotted(self, path, b.pads, d)
            for p in b.pads:
                self.assertEqual(sorted(plotted.get(p.uuid, [])), sorted(plots[p.uuid]), cases[p.uuid])


def _plotted(test, path: str, pads, d: str) -> dict:
    """Per pad uuid, the copper layers kicad-cli's Gerbers draw it on: each
    flash, and each region (a custom pad's), goes to the pad whose position
    is nearest, which must be within 2.5 mm (the pads are 5 mm apart)."""
    import glob
    import re
    import subprocess
    from autorouter.kicad_cli import find_kicad_cli
    from autorouter.text_check import parse_gerber
    out = os.path.join(d, "g")
    os.makedirs(out)
    r = subprocess.run([find_kicad_cli(), "pcb", "export", "gerbers", "--layers",
                        "F.Cu,In1.Cu,In2.Cu,B.Cu", "--no-protel-ext", "-o", out, path],
                       capture_output=True, text=True, timeout=300)
    test.assertEqual(r.returncode, 0, r.stderr)
    at = np.array([p.pos for p in pads], dtype=float)
    test.assertEqual(len({p.uuid for p in pads}), len(pads))
    plotted: dict = {}
    files = sorted(glob.glob(os.path.join(out, "*.gbr")))
    test.assertEqual(len(files), 4, files)
    for f in files:
        ln = re.search(r"-(F_Cu|In1_Cu|In2_Cu|B_Cu)\.gbr$", f).group(1).replace("_", ".")
        flashes: list = []
        with open(f) as fh:
            regions = parse_gerber(fh.read(), flashes)
        where = [tuple(q) for q in flashes]
        for o in regions:
            x0, y0, x1, y1 = shape_bbox(list(o))
            where.append(((x0 + x1) / 2, (y0 + y1) / 2))
        for q in where:
            dist = np.hypot(at[:, 0] - q[0], at[:, 1] - q[1])
            k = int(np.argmin(dist))
            test.assertLess(dist[k], 2_500_000, (ln, q))
            plotted.setdefault(pads[k].uuid, []).append(ln)
    return plotted


# NPTH pads (kicad_pcb.npth_bare, npth_copper_item): each shape over a round
# drill, a round drill written with two numbers (KiCad keeps the second) and
# an oblong one, at sizes below, at and above the drill's in each direction,
# offset or not, written on no layers, every layer, F.Cu or In1.Cu; and
# padstacks bare or ringed on some layers only.
_NPTH_SHAPES = [
    ("circle", ""), ("oval", ""), ("rect", ""), ("roundrect", " (roundrect_rratio 0.25)"),
    ("roundrect", " (roundrect_rratio 0) (chamfer_ratio 0.2) (chamfer top_left)"),
    ("trapezoid", " (rect_delta 0 0.1)"),
    ("custom", " (options (clearance outline) (anchor circle)) "
               "(primitives (gr_circle (center 0.3 0) (end 0.4 0) (width 0) (fill yes)))"),
]
_NPTH_DRILLS = [("(drill 1{})", [(0.8, 0.8), (1, 1), (1.2, 1.2), (1, 1.5)]),
                ("(drill 1 1.5{})", [(1, 1.5)]),
                ("(drill oval 2 1{})", [(2, 1), (1.8, 0.8), (2, 1.2), (1, 2)])]
_NPTH_LAYERS = [None, '"*.Cu" "*.Mask"', '"F.Cu" "F.Mask"', '"In1.Cu"']
_NPTH_STACKS = [   # over a 1 mm round hole: main shape and size, padstack
    ("circle", 1, '(padstack (mode front_inner_back) (layer "Inner" (shape circle) (size 1.4 1.4)) '
                  '(layer "B.Cu" (shape circle) (size 1 1)))'),
    ("circle", 1.4, '(padstack (mode front_inner_back) (layer "Inner" (shape circle) (size 1 1)) '
                    '(layer "B.Cu" (shape circle) (size 1.4 1.4)))'),
    ("circle", 1, '(padstack (mode front_inner_back) (layer "Inner" (shape circle) (size 0.9 0.9)) '
                  '(layer "B.Cu" (shape rect) (size 1 1)))'),
    ("circle", 1, '(padstack (mode front_inner_back) (layer "Inner" (shape circle) (size 1 1) (offset 0.1 0)) '
                  '(layer "B.Cu" (shape circle) (size 1 1)))'),
    ("circle", 1, '(padstack (mode custom) (layer "In1.Cu" (shape circle) (size 1.3 1.3)) '
                  '(layer "In2.Cu" (shape circle) (size 1 1)) (layer "B.Cu" (shape oval) (size 1 1)))'),
    ("circle", 1.3, '(padstack (mode custom) (layer "In1.Cu" (shape circle) (size 0.9 0.9)) '
                    '(layer "In2.Cu" (shape roundrect) (size 1 1) (roundrect_rratio 0.25)) '
                    '(layer "B.Cu" (shape circle) (size 1 1)))'),
    ("rect", 1, '(padstack (mode front_inner_back) (layer "Inner" (shape rect) (size 1 1)) '
                '(layer "B.Cu" (shape rect) (size 1 1)))'),
]


def _npth_board() -> tuple:
    """The board, and per pad uuid its (side, case)."""
    bodies = []
    for (shape, extra), (drill, sizes), off in (
            (s, dr, o) for s in _NPTH_SHAPES for dr in _NPTH_DRILLS for o in ("", " (offset 0.1 0)")):
        for w, h in sizes:
            for lay in _NPTH_LAYERS:
                bodies.append((f"{shape}{extra[:12]} {w}x{h} {drill.format(off)} {lay}",
                               f"{shape} {{at}} (size {w} {h}) {drill.format(off)}{extra}", lay))
    for shape, size, stack in _NPTH_STACKS:
        for lay in _NPTH_LAYERS[:3]:
            bodies.append((f"{stack[:60]} {lay}", f"{shape} {{at}} (size {size} {size}) (drill 1) {stack}", lay))
    out, cases = [], {}
    for s, side in enumerate(("F.Cu", "B.Cu")):
        out.append(f'\t(footprint "m:{side}" (layer "{side}") (at 10 {10 + 200 * s}) '
                   f'(uuid "d0000000-0000-0000-0000-00000000000{s}")\n'
                   f'\t\t(property "Reference" "{side[0]}1" (at 0 -3 0) (layer "F.Fab") '
                   f'(uuid "d0000000-0000-0000-0001-00000000000{s}") (effects (font (size 1 1) (thickness 0.15))))\n')
        for k, (desc, body, lay) in enumerate(bodies):
            written = lay if side == "F.Cu" or not lay else " ".join(_FLIP.get(t, t) for t in lay.split(" "))
            uid = f"d0000000-0000-0000-{s + 2:04d}-{k:012d}"
            cases[uid] = (side, desc)
            at = f"(at {5 * (k % 36)} {5 * (k // 36)}{('', ' 30', ' 90')[k % 3]})"
            out.append(f'\t\t(pad "" np_thru_hole {body.format(at=at)}'
                       + ("" if written is None else f" (layers {written})") + f' (uuid "{uid}"))\n')
        out.append("\t)\n")
    return f"""(kicad_pcb (version 20260206) (generator "pcbnew") (generator_version "10.0")
\t(general (thickness 1.6) (legacy_teardrops no))
\t(paper "A3")
\t(layers (0 "F.Cu" signal) (4 "In1.Cu" signal) (6 "In2.Cu" signal) (2 "B.Cu" signal)
\t\t(13 "F.Paste" user) (15 "B.Paste" user) (1 "F.Mask" user) (3 "B.Mask" user)
\t\t(25 "Edge.Cuts" user) (35 "F.Fab" user))
\t(setup (pad_to_mask_clearance 0))
{"".join(out)})
""", cases


# Text variables: one stroke-font copper text per case, on a 4-layer board
# with renamed copper layers, a title block, board properties, project
# variables (one shadowing a board property, one holding a variable),
# footprint fields that shadow board names, and pads whose data text shows:
# among them pads KiCad gives no number (paste only, NPTH, a through-hole pad
# written with masks only) ahead of numbered pads that share their number,
# a pad on a copper layer the board lacks, one written with an empty number
# on copper and one written with no layers.
_VAR_BOARD_TEXTS = [
    "${TITLE}", "${title}", "${REVISION}", "${COMMENT1}", "${COMMENT5}", "${COMPANY}", "${ISSUE_DATE}",
    "${FILENAME}", "${PROJECTNAME}", "${FILEPATH}", "${filename}", "${LAYER}", "${layer}",
    "${PROJVAR}", "${BPROP}", "${DRC_ERROR}", "${ERC_WARNING}", "${VARIANT}", "${U9:VALUE}",
    "@{1+1}", "${CURRENT_DATE}", "${CURRENT_TIME_HH_MM_SS}", "${VCSHASH}", "${VCSSHORTHASH}",
    "a ${TITLE} b ${COMMENT1}", "${REFERENCE}", "${NOPE}", "${LAYER}!",
    "${SHARED}", "${HOLDS}", "${COMMENT9}${COMMENT5} ", "${NET_NAME(1)}", "\u3000\u2003",
]
_VAR_FP_TEXTS = [
    "${MyField}", "${MYFIELD}", "${myfield}", "${TITLE}", "${REVISION}", "${FILENAME}", "${REFERENCE}",
    "${Reference}", "${VALUE}", "${Value}", "${value}", "${LAYER}", "${FOOTPRINT_NAME}",
    "${FOOTPRINT_LIBRARY}", "${Nested}", "${DRC_ERROR}", "${PROJVAR}", "${NET_NAME(1)}", "${PROJECTNAME}",
    "${SHORT_NET_NAME(1)}", "${PIN_NAME(1)}", "${NET_CLASS(1)}", "${NET_NAME(1)x}", "${NET_NAME( 1 )}",
    "${PIN_TYPE(1)}", "${NET_NAME(9)}", "${U9:NET_NAME(1)}", "${NET_NAME(2)}", "${NET_NAME(3)}",
    "${SHORT_NET_NAME(3)}", "${PIN_NAME(2)}", "${SHARED}", "${Empty}",
    "${NET_NAME()}", "${PIN_NAME()}", "${SHORT_NET_NAME()}", "${NET_NAME(4)}", "${NET_NAME(5)}",
    "${NET_NAME(6)}", "${NET_NAME(7)}",
]
# The footprint's pads: number, kind, the rest of the pad, net, pin function.
_VAR_PADS = [
    ("1", "smd rect", '(size 1 1) (layers "F.Paste")', "PASTE", "PPF"),
    ("1", "smd rect", '(size 1 1) (layers "F.Cu")', "/top/SIG", "PF1"),
    ("2", "smd rect", '(size 1 1) (layers "F.Cu")', "", ""),
    ("3", "smd rect", '(size 1 1) (layers "F.Cu")', "Net-(U9-/A)", ""),
    ("3", "smd rect", '(size 1 1) (layers "F.Cu")', "OTHER", ""),
    ("4", "np_thru_hole circle", '(size 1 1) (drill 1) (layers "*.Cu" "*.Mask")', "NPTH4", ""),
    ("4", "smd rect", '(size 1 1) (layers "B.Cu")', "B4", ""),
    ("5", "thru_hole circle", '(size 1 1) (drill 0.5) (layers "*.Mask")', "MASK5", ""),
    ("5", "smd rect", '(size 1 1) (layers "F.Cu")', "F5", ""),
    ("6", "smd rect", '(size 1 1) (layers "In7.Cu")', "IN7", ""),
    ("", "thru_hole circle", '(size 1 1) (drill 0.5) (layers "*.Cu" "*.Mask")', "EMPTY", ""),
    ("7", "smd rect", '(size 1 1)', "NOLAYERS", ""),
]
_VAR_PROJECT = ('{"meta": {"filename": "vars.kicad_pro", "version": 3}, "text_variables": '
                '{"PROJVAR": "from the project", "TITLE": "project-title", "SHARED": "project-shared", '
                '"HOLDS": "${PROJVAR}!"}}')


def _var_board() -> str:
    def q(t):
        return '"' + t.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n") + '"'
    texts = "".join(
        f'\t(gr_text {q(t)} (at 10 {5 + 3 * i} 0) (layer "{ln}") (uuid "b0000000-0000-0000-0000-{i:012d}") '
        f'(effects (font (size 1 1) (thickness 0.15)) (justify left)))\n'
        for i, t in enumerate(_VAR_BOARD_TEXTS) for ln in ["F.Cu", "In1.Cu", "B.Cu"][i % 3:i % 3 + 1])
    fields = "".join(
        f'\t\t(property {q(k)} {q(v)} (at 0 {-20 - 2 * i} 0) (layer "F.Fab") (hide yes) '
        f'(uuid "c0000000-0000-0000-0000-{i:012d}") (effects (font (size 1 1) (thickness 0.15))))\n'
        for i, (k, v) in enumerate([("MyField", "mine"), ("TITLE", "field-title"), ("FILENAME", "field-filename"),
                                    ("REFERENCE", "field-REF"), ("LAYER", "field-layer"),
                                    ("FOOTPRINT_NAME", "field-fpn"), ("Nested", "${REFERENCE}-n"),
                                    ("Empty", "")]))
    fp_texts = "".join(
        f'\t\t(fp_text user {q(t)} (at 30 {5 + 3 * i} 0) (layer "{ln}") (uuid "d0000000-0000-0000-0000-{i:012d}") '
        f'(effects (font (size 1 1) (thickness 0.15)) (justify left)))\n'
        for i, t in enumerate(_VAR_FP_TEXTS) for ln in ["F.Cu", "In1.Cu"][i % 2:i % 2 + 1])
    pads = "".join(
        f'\t\t(pad "{n}" {kind} (at {2 * k} 0) {rest}' + (' (net "%s")' % net if net else "")
        + (' (pinfunction "%s")' % pf if pf else "") + f' (uuid "e0000000-0000-0000-0001-{k:012d}"))\n'
        for k, (n, kind, rest, net, pf) in enumerate(_VAR_PADS))
    return f"""(kicad_pcb (version 20260206) (generator "pcbnew") (generator_version "10.0")
\t(general (thickness 1.6) (legacy_teardrops no))
\t(paper "A4")
\t(title_block (title "My Board") (date "2026-1-5") (rev "${{FILENAME}}") (comment 1 "first"))
\t(layers (0 "F.Cu" signal "Top Side") (4 "In1.Cu" signal) (6 "In2.Cu" power "GND") (2 "B.Cu" signal "Bottom")
\t\t(25 "Edge.Cuts" user) (13 "F.Fab" user))
\t(setup (pad_to_mask_clearance 0))
\t(property "BPROP" "board-prop")
\t(property "SHARED" "board-shared")
{texts}\t(footprint "lib:fpname" (layer "F.Cu") (uuid "e0000000-0000-0000-0000-000000000001") (at 0 0)
\t\t(property "Reference" "U9" (at 0 -3 0) (layer "F.Fab") (uuid "e0000000-0000-0000-0000-000000000002") (effects (font (size 1 1) (thickness 0.15))))
\t\t(property "Value" "VAL" (at 0 -5 0) (layer "F.Fab") (uuid "e0000000-0000-0000-0000-000000000003") (effects (font (size 1 1) (thickness 0.15))))
{fields}{fp_texts}{pads}\t)
)
"""


def _drc_points(item, layer):
    """The corners of DRC's own shape of an item (GetEffectiveShape, as
    polygons inside it by at most 5 nm), and points every 20 um along its
    edges."""
    ps = pcbnew.SHAPE_POLY_SET()
    item.GetEffectiveShape(layer).TransformToPolygon(ps, 5, pcbnew.ERROR_INSIDE)
    pts = []
    for i in range(ps.OutlineCount()):
        o = ps.COutline(i)
        ring = [(o.CPoint(j).x, o.CPoint(j).y) for j in range(o.PointCount())]
        for (x0, y0), (x1, y1) in zip(ring, ring[1:] + ring[:1]):
            n = max(1, int(math.hypot(x1 - x0, y1 - y0) // 20_000))
            pts += [(x0 + (x1 - x0) * k / n, y0 + (y1 - y0) * k / n) for k in range(n)]
    return pts


@unittest.skipIf(pcbnew is None, "pcbnew not importable (run with KiCad's Python)")
class TextVariableCrossCheck(unittest.TestCase):
    def test_reader_expands_text_as_kicad_does(self):
        """Whenever the reader works out a copper text's string, it is the
        string KiCad shows, or (for values that change while the board does
        not) a stand-in at least as wide in the stroke font. Whenever it
        cannot, the text is marked for KiCad to draw. Text the reader finds
        blank KiCad draws nothing for; every other text has an item. The
        reader numbers every pad as KiCad does (none for an NPTH pad or one
        written without copper), so a pad's data is read from the pad KiCad
        reads it from."""
        import tempfile
        from autorouter.io.kicad_pcb import STANDINS, text_nodes
        from autorouter.io.sexpr import parse
        from autorouter.io.text_bounds import draws_nothing, line_width
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "vars.kicad_pcb")
            with open(path, "w", encoding="utf-8", newline="\n") as f:
                f.write(_var_board())
            with open(os.path.join(d, "vars.kicad_pro"), "w", encoding="utf-8") as f:
                f.write(_VAR_PROJECT)
            b = load_board(path)
            kb = pcbnew.LoadBoard(os.path.abspath(path))
            shown = {}
            items = list(kb.GetDrawings())
            for fp in kb.GetFootprints():
                items += list(fp.GraphicalItems())
            for t in items:
                if isinstance(t, pcbnew.PCB_TEXT):
                    shown[t.m_Uuid.AsString()] = t.GetShownText(True)
            numbers = {p.m_Uuid.AsString(): p.GetNumber() for fp in kb.GetFootprints() for p in fp.Pads()}
            with open(path, encoding="utf-8") as f:
                uuid_at = {n.span[0]: str(n.value("uuid")) for n in text_nodes(parse(f.read()), b.copper_names)}
        self.assertEqual(len(shown), len(_VAR_BOARD_TEXTS) + len(_VAR_FP_TEXTS))
        self.assertEqual({p.uuid: p.number for p in b.pads}, numbers)
        self.assertEqual([numbers[f"e0000000-0000-0000-0001-{k:012d}"] for k in range(len(_VAR_PADS))],
                         ["", "1", "2", "3", "3", "", "4", "", "5", "6", "", "7"])
        texts = {g.uuid: g for g in b.graphics if g.kind == "text"}
        blank = {uuid_at[s] for s in b.blank_texts}
        self.assertEqual(set(texts) | blank, set(shown))
        self.assertEqual(set(texts) & blank, set())
        for uid in blank:                        # the reader calls blank only what KiCad draws nothing for
            self.assertTrue(draws_nothing(shown[uid]), repr(shown[uid]))
        resolved = drawn = 0
        for uid, g in sorted(texts.items()):
            kicad = shown[uid]
            if not g.string_known:
                self.assertTrue(g.needs_drawing, (g.text, kicad))
                drawn += 1
                continue
            resolved += 1
            if any(v in g.text for v in STANDINS.values()):
                self.assertGreaterEqual(line_width(g.text, 1_000_000), line_width(kicad, 1_000_000), (g.text, kicad))
            else:
                self.assertEqual(g.text, kicad)
                self.assertFalse(g.needs_drawing, g.text)
        written = {f"b0000000-0000-0000-0000-{i:012d}": t for i, t in enumerate(_VAR_BOARD_TEXTS)}
        written.update({f"d0000000-0000-0000-0000-{i:012d}": t for i, t in enumerate(_VAR_FP_TEXTS)})
        self.assertEqual(sorted(written[u] for u in blank), sorted([
            "${COMMENT5}", "${DRC_ERROR}", "${ERC_WARNING}", "${COMMENT9}${COMMENT5} ", "\u3000\u2003",
            "${DRC_ERROR}", "${NET_NAME(2)}", "${PIN_NAME(2)}", "${Empty}", "${COMPANY}"]))
        self.assertEqual((resolved, drawn), (42, 21))
        by_text = {g.text for g in texts.values()}
        for expect in ("Top Side!", "Bottom", "In1.Cu", "field-title", "field-filename", "U9", "VAL", "mine",
                       "fpname", "lib", "My Board", "first", "vars.kicad_pcb", "vars", "a My Board b first",
                       "from the project", "board-prop", "/top/SIG", "SIG", "PF1", "Net-(U9-/A)", "A)",
                       "PASTE", "PPF", "B4", "F5", "IN7", "NOLAYERS"):
            self.assertIn(expect, by_text)
        unknown = {g.text for g in texts.values() if not g.string_known}
        for expect in ("${HOLDS}", "${NET_NAME(1)}", "${NET_CLASS(1)}", "${NET_NAME( 1 )}", "${PIN_TYPE(1)}",
                       "${NET_NAME(9)}", "${U9:NET_NAME(1)}", "${U9:VALUE}", "@{1+1}"):
            self.assertIn(expect, unknown)

    def test_blank_as_kicad_draws_it(self):
        """The characters the reader takes as drawing nothing in the stroke
        font draw nothing in KiCad (plain, bold, italic); the ones Python
        calls whitespace that KiCad draws are drawn. In an outline font only
        tabs and newlines draw nothing; knocked-out text draws its box."""
        from autorouter.io.text_bounds import OUTLINE_BLANK, STROKE_BLANK, draws_nothing
        kb = pcbnew.BOARD()

        def drc(text, bold=False, italic=False, face="", knockout=False):
            t = pcbnew.PCB_TEXT(kb)
            t.SetText(text)
            t.SetLayer(pcbnew.F_Cu)
            t.SetTextSize(pcbnew.VECTOR2I(1_000_000, 1_000_000))
            t.SetTextThickness(150_000)
            t.SetBold(bold)
            t.SetItalic(italic)
            t.SetIsKnockout(knockout)
            if face:
                t.SetUnresolvedFontName(face)
                t.ResolveFont(None)
                if t.GetFontName() != face:
                    self.skipTest(f"{face} not installed")
            return _drc_points(t, pcbnew.F_Cu)
        drawn_ws = "\r\x0b\x0c\x1c\x1d\x1e\x1f\x85\u1680\x7f"
        for ch in sorted(STROKE_BLANK) + list(drawn_ws):
            self.assertTrue(ch.isspace() or ch in "\x00\ufeff\u200b\x7f", repr(ch))
            for bold, italic in ((False, False), (True, False), (False, True)):
                self.assertEqual(bool(drc(ch * 3, bold, italic)), not draws_nothing(ch * 3), (repr(ch), bold, italic))
        for text in ("\t\n", " ", "\xa0", "a"):
            self.assertEqual(bool(drc(text, face="Arial")) or text in (" ", "\xa0"),
                             not draws_nothing(text, ttf=True), repr(text))
        self.assertEqual(OUTLINE_BLANK, frozenset("\t\n"))
        self.assertTrue(drc("", knockout=True))
        self.assertFalse(draws_nothing("", knockout=True))


@unittest.skipIf(pcbnew is None, "pcbnew not importable (run with KiCad's Python)")
class TextShapeCrossCheck(unittest.TestCase):
    def test_checked_obstacles_hold_drcs_shape(self):
        """After the check (autorouter.load), every copper text's obstacle
        holds DRC's own shape of it (pcbnew's GetEffectiveShape), to the
        nanometre: on the synthetic board, the same with every outline-font
        estimate far too narrow (so the obstacles are KiCad's outlines), the
        hard board (variables the reader cannot work out, drawn far beyond
        their estimates), two connectors' rows of pad labels, a board whose
        unknown strings overflow only into other texts' obstacles (each text
        must hold its own shape, not just some text), texts across the y
        axis (told apart by numbered runs), and the same with labels stacked
        on each other (told apart by further runs). Each text is matched to
        its item by uuid, so this is per text."""
        import tempfile
        from unittest import mock
        from autorouter import kicad_cli
        from autorouter.load import load_checked
        from autorouter.text_check import check_board_text
        from tests.test_text_check import (_HARD_PROJECT, _axis_board, _hard_board, _pad_row_board, _read,
                                           _shadow_board, _stacked_board, _strip_render_cache, _write)
        try:
            kicad_cli.find_kicad_cli()
        except kicad_cli.KicadCliError:
            self.skipTest("needs kicad-cli")

        def narrow(path):
            with mock.patch("autorouter.io.text_bounds.TTF_ADV", 0.2):
                b = load_board(path)
            check_board_text(b, path)
            self.assertTrue([w for w in b.warnings if "beyond the router's estimate" in w])
            return b
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.splitext(SYNTHETIC)[0] + ".kicad_pro", encoding="utf-8") as f:
                narrow_path = _write(d, "narrow", _strip_render_cache(_read(SYNTHETIC)), f.read())
            paths = [(SYNTHETIC, load_checked), (narrow_path, narrow),
                     (_write(d, "hard", _hard_board(), _HARD_PROJECT), load_checked),
                     (_write(d, "pads", _pad_row_board(), "{}"), load_checked),
                     (_write(d, "shadow", _shadow_board(), _HARD_PROJECT), load_checked),
                     (_write(d, "axis", _axis_board(), "{}"), load_checked),
                     (_write(d, "stacked", _stacked_board(), "{}"), load_checked)]
            for path, load in paths:
                b = load(path)
                kb = pcbnew.LoadBoard(os.path.abspath(path))
                ours = {}
                for g in b.graphics:
                    if g.kind in ("text", "textbox"):
                        ours.setdefault(g.uuid, []).append(g)
                items = list(kb.GetDrawings())
                for fp in kb.GetFootprints():
                    items += list(fp.GraphicalItems()) + list(fp.GetFields())
                seen = 0
                for it in items:
                    layer = it.GetLayer()
                    if not isinstance(it, (pcbnew.PCB_TEXT, pcbnew.PCB_TEXTBOX)) or not pcbnew.IsCopperLayer(layer):
                        continue
                    if isinstance(it, pcbnew.PCB_TEXT) and not it.IsVisible():
                        continue
                    pts = _drc_points(it, layer)
                    if not pts:
                        continue
                    (g,) = ours[it.m_Uuid.AsString()]
                    worst = max(signed_dist_point_shape(q, g.shape) for q in pts)
                    self.assertLessEqual(worst, 0, (os.path.basename(path), g.text, worst))
                    seen += 1
                self.assertEqual(seen, sum(map(len, ours.values())), path)
                del kb


@unittest.skipIf(pcbnew is None, "pcbnew not importable (run with KiCad's Python)")
@unittest.skipUnless(os.environ.get("AUTOROUTER_SLOW"), "set AUTOROUTER_SLOW=1 (rebuilds the synthetic board)")
class SyntheticReproducible(unittest.TestCase):
    def test_rebuild_matches_the_committed_board(self):
        """make_synthetic.py derives uuids from the items, so a rebuild is
        byte-identical to the committed fixture."""
        import subprocess
        import sys
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            subprocess.run([sys.executable, os.path.join(ROOT, "tests", "fixtures", "make_synthetic.py"), d],
                           check=True, capture_output=True, timeout=600)
            with open(os.path.join(d, "synthetic.kicad_pcb"), "rb") as f:
                fresh = f.read()
        with open(SYNTHETIC, "rb") as f:
            self.assertEqual(fresh, f.read())


if __name__ == "__main__":
    unittest.main()
