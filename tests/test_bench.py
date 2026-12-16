"""Bench bookkeeping: matching DRC reports when items share a uuid, and DRC
reports KiCad cut short."""

import os
import sys
import tempfile
import unittest
from unittest import mock

from tests import ROOT
from autorouter import kicad_cli
from autorouter.model import Pad

sys.path.insert(0, os.path.join(ROOT, "bench"))
import bench  # noqa: E402

U = "4d3b4077-7f5c-4944-bfe5-c386a2d9aa76"     # the Feather's J1 pad 1: two pads, one uuid
EDGE = {"uuid": "fa6054aa", "pos": {"x": 174.98, "y": 116.41}, "description": "Segment on Edge.Cuts"}


def pad_item(y):
    return {"uuid": U, "pos": {"x": 133.07, "y": y}, "description": "PTH pad 1 of J1"}


def viol(*items, type="copper_edge_clearance", severity="error"):
    return {"type": type, "severity": severity, "items": list(items)}


def report(*vs, unconnected=0):
    return {"violations": list(vs),
            "unconnected_items": [{"items": [{"uuid": f"u{k}"}]} for k in range(unconnected)]}


def many(type, ks, severity="error"):
    """Violations of one type, one per k, each between items of its own."""
    return [viol({"uuid": f"{type}-{k}", "pos": {"x": k, "y": 0}}, type=type, severity=severity) for k in ks]


class DiffTests(unittest.TestCase):
    def test_twin_pads_are_told_apart_by_position(self):
        base = report(viol(EDGE, pad_item(116.41)))
        # the same violation on the other pad of the pair is new, not hidden
        d = bench.diff_drc(base, report(viol(EDGE, pad_item(116.41)), viol(EDGE, pad_item(115.14))), set())
        self.assertEqual(d["new_errors"], 1)
        d = bench.diff_drc(base, report(viol(EDGE, pad_item(116.41))), set())
        self.assertEqual(d["new_errors"], 0)

    def test_identical_reports_count_as_a_multiset(self):
        base = report(viol(EDGE, pad_item(116.41)))
        d = bench.diff_drc(base, report(viol(EDGE, pad_item(116.41)), viol(EDGE, pad_item(116.41))), set())
        self.assertEqual(d["new_errors"], 1)


class LimitTests(unittest.TestCase):
    """KiCad's DRC lists at most 199 violations of a type (499 clearance
    violations and unconnected items) and drops the rest."""

    def test_capped_types(self):
        rep = report(*many("hole_clearance", range(198)), *many("track_dangling", range(199), "warning"),
                     *many("clearance", range(498)), unconnected=499)
        self.assertEqual(kicad_cli.capped_types(rep), {"track_dangling": 199, "unconnected_items": 499})
        rep = report(*many("clearance", range(499)), unconnected=498)
        self.assertEqual(kicad_cli.capped_types(rep), {"clearance": 499})

    def test_a_type_at_its_limit_in_the_base_is_not_diffed(self):
        """The base lists only some: a routed one it lacks may be one it dropped."""
        base = report(*many("silk_overlap", range(199), "warning"))
        routed = report(*many("silk_overlap", range(1, 200), "warning"))
        d = bench.diff_drc(base, routed, set())
        self.assertEqual((d["new_warnings"], d["capped"], d["unknown"], d["pass"]),
                         (0, {"silk_overlap": [199, 199]}, ["silk_overlap"], None))

    def test_a_type_at_its_limit_in_the_routed_report_alone_is_a_lower_bound(self):
        base = report(*many("clearance", range(3)))
        routed = report(*many("clearance", range(499)))
        d = bench.diff_drc(base, routed, set())
        self.assertEqual((d["new_errors"], d["at_least"], d["pass"]), (496, ["clearance"], False))

    def test_the_verdict_is_unknown_while_a_type_that_counts_is_cut_short(self):
        base = report(*many("track_dangling", range(198), "warning"))
        routed = report(*many("track_dangling", range(198), "warning"), *many("track_dangling", [0], "warning"))
        # one more of a pair KiCad cannot tell apart: new, and more may have been dropped
        d = bench.diff_drc(base, routed, set())
        self.assertEqual((d["new_warnings"], d["at_least"], d["pass"]), (1, ["track_dangling"], False))
        # nothing new listed, but the base is cut short: unknown
        d = bench.diff_drc(routed, routed, set())
        self.assertIsNone(d["pass"])
        # unless the type is an allowlisted warning, which cannot fail the board
        self.assertTrue(bench.diff_drc(routed, routed, {"track_dangling"})["pass"])
        # an allowlisted type that is an error still counts
        errs = report(*many("track_dangling", range(199)))
        self.assertIsNone(bench.diff_drc(errs, errs, {"track_dangling"})["pass"])
        self.assertTrue(bench.diff_drc(base, base, set())["pass"])

    def test_unconnected_items_past_the_limit(self):
        self.assertEqual(bench.unconnected("x.kicad_pcb", report(unconnected=498)), (498, "drc"))
        with mock.patch.object(bench, "pcbnew", None):
            self.assertEqual(bench.unconnected("x.kicad_pcb", report(unconnected=499)), (None, "capped"))
        with mock.patch.object(bench, "unconnected_count", lambda pcb: 1234):
            self.assertEqual(bench.unconnected("x.kicad_pcb", report(unconnected=499)), (1234, "pcbnew"))


def _limits_board(path: str, n: int):
    """A board with n of each: two pads of a net with nothing between them
    (an unconnected item), two tracks of two nets 0.1 mm apart (clearance
    0.2 mm), and a track 0.2 mm from an NPTH hole (hole clearance 0.25 mm);
    every track dangles."""
    pcbnew = bench.pcbnew
    V, MM = pcbnew.VECTOR2I, 1_000_000
    b = pcbnew.BOARD()
    b.GetDesignSettings().m_MinClearance = 200_000
    nets = {}

    def net(name):
        if name not in nets:
            nets[name] = pcbnew.NETINFO_ITEM(b, name)
            b.Add(nets[name])
        return nets[name]

    def track(a, c, layer, name):
        t = pcbnew.PCB_TRACK(b)
        t.SetStart(V(*a))
        t.SetEnd(V(*c))
        t.SetWidth(200_000)
        t.SetLayer(layer)
        t.SetNet(net(name))
        b.Add(t)
    cols, rows = 40, n // 40 + 1
    for k in range(n):
        x, y = 10 * MM + (k % cols) * 4 * MM, 10 * MM + (k // cols) * 3 * MM
        fp = pcbnew.FOOTPRINT(b)
        fp.SetPosition(V(x, y))
        on = pcbnew.LSET()
        on.AddLayer(pcbnew.F_Cu)
        for j in range(2):
            p = pcbnew.PAD(fp)
            p.SetAttribute(pcbnew.PAD_ATTRIB_SMD)
            p.SetShape(pcbnew.PAD_SHAPE_RECT)
            p.SetSize(V(MM // 2, MM // 2))
            p.SetLayerSet(on)
            p.SetNumber(str(j + 1))
            p.SetPosition(V(x + j * 2 * MM, y))
            p.SetNet(net(f"U{k}"))
            fp.Add(p)
        b.Add(fp)
        y += rows * 3 * MM
        track((x, y), (x + MM, y), pcbnew.B_Cu, f"A{k}")
        track((x, y + 300_000), (x + MM, y + 300_000), pcbnew.B_Cu, f"B{k}")
        y += rows * 3 * MM
        fp = pcbnew.FOOTPRINT(b)
        fp.SetPosition(V(x, y))
        p = pcbnew.PAD(fp)
        p.SetAttribute(pcbnew.PAD_ATTRIB_NPTH)
        p.SetShape(pcbnew.PAD_SHAPE_CIRCLE)
        p.SetSize(V(MM, MM))
        p.SetDrillSize(V(MM, MM))
        p.SetLayerSet(pcbnew.PAD.UnplatedHoleMask())
        p.SetPosition(V(x, y))
        fp.Add(p)
        b.Add(fp)
        track((x + 800_000, y - MM), (x + 800_000, y + MM), pcbnew.F_Cu, f"H{k}")
    w, h = 20 * MM + cols * 4 * MM, 20 * MM + 3 * rows * 3 * MM
    corners = [(0, 0), (w, 0), (w, h), (0, h)]
    for i in range(4):
        s = pcbnew.PCB_SHAPE(b)
        s.SetShape(pcbnew.SHAPE_T_SEGMENT)
        s.SetStart(V(*corners[i]))
        s.SetEnd(V(*corners[(i + 1) % 4]))
        s.SetLayer(pcbnew.Edge_Cuts)
        s.SetWidth(100_000)
        b.Add(s)
    pcbnew.SaveBoard(path, b)


@unittest.skipUnless(bench.pcbnew is not None, "needs KiCad's Python (pcbnew) and kicad-cli")
class KicadLimitTests(unittest.TestCase):
    def test_kicads_report_limits(self):
        """kicad-cli lists at most report_limit of a type, and pcbnew counts
        the unconnected items it leaves out."""
        with tempfile.TemporaryDirectory() as d:
            for n, capped in ((150, {"track_dangling": 199}),
                              (520, {"clearance": 499, "hole_clearance": 199, "track_dangling": 199,
                                     "unconnected_items": 499})):
                path = os.path.join(d, f"limits{n}.kicad_pcb")
                _limits_board(path, n)
                rep = kicad_cli.drc(path, path[:-10] + ".json", refill_zones=False)
                self.assertEqual(kicad_cli.capped_types(rep), capped, n)
                if n < 499:
                    self.assertEqual({t: sum(v["type"] == t for v in rep["violations"])
                                      for t in ("clearance", "hole_clearance")},
                                     {"clearance": n, "hole_clearance": n})
                    self.assertEqual(len(rep["unconnected_items"]), n)
                self.assertEqual(bench.pcbnew_unconnected(path), n)

    def test_pcbnew_counts_what_drc_lists_with_zones_refilled(self):
        """On the synthetic board, routed and stripped, saved with its zone
        unfilled, where the fill connects a pad: pcbnew's count is that of
        the DRC report with zones refilled, so it refills them too."""
        from autorouter.io.kicad_pcb import strip_routing
        pcbnew = bench.pcbnew
        src = os.path.join(ROOT, "tests", "fixtures", "synthetic", "synthetic.kicad_pcb")
        with open(src, encoding="utf-8") as f:
            text = f.read()

        def as_saved(path):
            board = pcbnew.LoadBoard(path)
            board.BuildConnectivity()
            conn = board.GetConnectivity()
            conn.RecalculateRatsnest()
            return board, conn.GetUnconnectedCount(True)
        with tempfile.TemporaryDirectory() as d:
            for tag, t in (("routed", text), ("stripped", strip_routing(text))):
                path = os.path.join(d, tag + ".kicad_pcb")
                bench._write_board(path, t, src)
                board, _ = as_saved(path)
                for z in board.Zones():
                    z.UnFill()
                pcbnew.SaveBoard(path, board, True)       # the board only, not its project
                rep = kicad_cli.drc(path, path[:-10] + ".json", refill_zones=True)
                n = len(rep["unconnected_items"])
                self.assertEqual(bench.pcbnew_unconnected(path), n, tag)
                # the fill matters: unfilled, one more item is unconnected
                self.assertEqual(as_saved(path)[1], n + 1, tag)


class NetTests(unittest.TestCase):
    def test_shared_uuid_resolves_by_position(self):
        class B:
            pads = [Pad("J1", "1", "thru_hole", "A", (133_070_000, 115_140_000), 0, ["F.Cu"], {}, uuid=U),
                    Pad("J1", "1", "thru_hole", "B", (133_070_000, 116_410_000), 0, ["F.Cu"], {}, uuid=U)]
            vias, tracks = [], []
        idx = bench.item_index(B)
        self.assertEqual(bench.item_nets(idx, pad_item(116.41)), {"B"})
        self.assertEqual(bench.item_nets(idx, pad_item(115.14)), {"A"})
        self.assertEqual(bench.item_nets(idx, {"uuid": U}), {"A", "B"})       # no position: both
        self.assertEqual(bench.item_nets(idx, {"uuid": "nope"}), set())


class TextBoardTests(unittest.TestCase):
    def test_text_added(self):
        """with_text adds, on the footprint with the most pads with a net, a
        label per pad number showing its net, and below it a knocked-out
        label, a text box and two texts the reader cannot work out."""
        import json
        from autorouter.io.kicad_pcb import read_board
        with open(os.path.join(ROOT, "tests", "fixtures", "synthetic", "synthetic.kicad_pcb"), encoding="utf-8") as f:
            text = f.read()
        before, _ = read_board(text)
        after, _ = read_board(bench.with_text(text), project_vars=json.loads(bench.with_project("{}"))["text_variables"])
        old = {g.uuid for g in before.graphics}
        added = [g for g in after.graphics if g.kind in ("text", "textbox") and g.uuid not in old]
        self.assertTrue(all(g.needs_drawing for g in added))
        labels = [g for g in added if g.footprint]
        self.assertEqual(len({g.footprint for g in labels}), 1)
        nets = {p.net for p in after.pads if p.footprint == labels[0].footprint and p.net}
        self.assertEqual({g.text for g in labels}, nets)
        self.assertEqual(sorted(g.text for g in added if not g.string_known),
                         ["${AR_LONG}", "${U1:VALUE}", "${U1:VALUE} on F.Cu"])
        self.assertEqual(sum(g.knockout for g in added), 1)
        self.assertEqual(sum(g.kind == "textbox" for g in added), 1)


if __name__ == "__main__":
    unittest.main()
