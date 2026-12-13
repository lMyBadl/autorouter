"""Cross-checks against KiCad's own pcbnew (tests only; needs KiCad's Python).

The router core never imports pcbnew. Here it is the reference: pad polygons
(both ways), flashed layers, copper graphics and text, footprint zones, own
clearances and effective netclass names must match what KiCad computes.

Boards: the bench boards plus tests/fixtures/synthetic (built by
tests/fixtures/make_synthetic.py), which covers what the demos do not.

pcbnew.LoadBoard (KiCad 10.0.8) often blocks, using no CPU, on the Feather
demo (8 layers, 263 teardrop zones); the low-level file reader
(PCB_IO_KICAD_SEXPR) reads it in about a second, so the wait is in
LoadBoard's project / DRC setup. It blocked every time with the teardrops in
our tries, and without them sometimes, so the Feather is left out here
(PCBNEW_SKIP) and can be run by hand with AUTOROUTER_CROSSCHECK_ONLY=feather
(through a copy without teardrop zones, loaded by both sides). Teardrop
reading has its own tests in test_kicad_pcb; the bench covers the Feather
with kicad-cli.
"""

import math
import os
import unittest
import warnings

import numpy as np

from tests import ROOT, TARGETS, board_path
from autorouter.geometry import Capsule, RPoly, shape_bbox, signed_dist_point_shape
from autorouter.io.kicad_dru import load_dru
from autorouter.io.kicad_pcb import load_board
from autorouter.io.kicad_pro import load_project
from autorouter.rules import Rules

try:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        import pcbnew  # type: ignore
except ImportError:  # pragma: no cover
    pcbnew = None

TOL = 2_000      # nm; KiCad arc approximation (max error 1 µm requested below) + rounding
SYNTHETIC = os.path.join(ROOT, "tests", "fixtures", "synthetic", "synthetic.kicad_pcb")
PCBNEW_SKIP = {"feather"}        # pcbnew.LoadBoard blocks on it (see above)
ONLY = os.environ.get("AUTOROUTER_CROSSCHECK_ONLY")
BOARDS = {name: board_path(name) for name in TARGETS}
BOARDS["synthetic"] = SYNTHETIC
BOARDS = {n: p for n, p in BOARDS.items() if (n == ONLY if ONLY else n not in PCBNEW_SKIP)}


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


def _without_teardrops(path, workdir):
    """The board itself, or a copy (with its project and rules files) whose
    teardrop zones are removed, for pcbnew.LoadBoard's sake (see the module
    docstring)."""
    import shutil
    from autorouter.io.kicad_pcb import splice
    from autorouter.io.sexpr import parse
    with open(path, encoding="utf-8") as f:
        text = f.read()
    if "(teardrop" not in text:
        return path
    root = parse(text)
    td = [z for z in root.nodes("zone")
          if z.get("attr") is not None and z.get("attr").get("teardrop") is not None]
    if not td:
        return path
    stem = os.path.splitext(os.path.basename(path))[0]
    d = os.path.join(workdir, stem)
    os.makedirs(d, exist_ok=True)
    for ext in (".kicad_pro", ".kicad_dru"):
        src = os.path.splitext(path)[0] + ext
        if os.path.exists(src):
            shutil.copy(src, d)
    out = os.path.join(d, stem + ".kicad_pcb")
    with open(out, "w", encoding="utf-8", newline="") as f:
        f.write(splice(text, root, td, []))
    return out


@unittest.skipIf(pcbnew is None, "pcbnew not importable (run with KiCad's Python)")
@unittest.skipUnless(os.path.exists(board_path("ecc83_pp")), "run `bench.py prepare` first")
@unittest.skipUnless(os.path.exists(SYNTHETIC), "run tests/fixtures/make_synthetic.py first")
@unittest.skipUnless(all(os.path.exists(p) for p in BOARDS.values()), "a board is missing")
class PcbnewCrossCheck(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import tempfile
        cls._tmp = tempfile.TemporaryDirectory()
        cls.loaded = {}
        for name, path in BOARDS.items():
            path = _without_teardrops(path, cls._tmp.name)
            b = load_board(path)
            cls.loaded[name] = (b, Rules(b, load_project(path), load_dru(path)), pcbnew.LoadBoard(path))

    @classmethod
    def tearDownClass(cls):
        cls.loaded = {}
        cls._tmp.cleanup()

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


if __name__ == "__main__":
    unittest.main()
