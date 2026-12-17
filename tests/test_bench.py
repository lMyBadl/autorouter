"""Bench bookkeeping: matching DRC reports when items share a uuid, and DRC
reports KiCad cut short."""

import io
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

    def test_cut_types(self):
        """A type at its limit makes the types KiCad tests with it unsure too."""
        copper = {"shorting_items", "clearance", "hole_clearance", "tracks_crossing", "zones_intersect"}
        self.assertEqual(kicad_cli.cut_types(report(*many("clearance", range(499)))), copper)
        self.assertEqual(kicad_cli.cut_types(report(*many("shorting_items", range(199)))), copper)
        self.assertEqual(kicad_cli.cut_types(report(*many("through_hole_pad_without_hole", range(199)))),
                         {"padstack", "padstack_invalid", "through_hole_pad_without_hole"})
        self.assertEqual(kicad_cli.cut_types(report(*many("track_dangling", range(199)), unconnected=499)),
                         {"track_dangling", "unconnected_items"})
        self.assertEqual(kicad_cli.cut_types(report(*many("clearance", range(498)))), set())

    def test_a_type_at_its_limit_in_the_base(self):
        """The base lists only some: a routed one it lacks may be one it
        dropped, unless it names an item the stripped board does not have."""
        base = report(*many("hole_to_hole", range(199)))
        routed = report(*many("hole_to_hole", range(1, 200)))
        d = bench.diff_drc(base, routed, set())
        self.assertEqual((d["new_errors"], d["unsure_errors_by_type"], d["capped"], d["at_least"], d["pass"]),
                         (0, {"hole_to_hole": 1}, {"hole_to_hole": [199, 199]}, ["hole_to_hole"], None))
        old = {f"hole_to_hole-{k}" for k in range(199)}
        d = bench.diff_drc(base, routed, set(), base_uuids=old)
        self.assertEqual((d["new_errors"], d["unsure_errors_by_type"], d["pass"]), (1, {}, False))
        d = bench.diff_drc(base, routed, set(), base_uuids=old | {"hole_to_hole-199"})
        self.assertEqual((d["new_errors"], d["unsure_errors_by_type"], d["pass"]), (0, {"hole_to_hole": 1}, None))
        # complete in the routed report: every routed one is accounted for
        routed = report(*many("hole_to_hole", range(1, 199)))
        d = bench.diff_drc(base, routed, set())
        self.assertEqual((d["new_errors"], d["unsure_errors_by_type"], d["at_least"], d["pass"]),
                         (0, {}, [], True))
        # ... and one the base may have dropped is unsure, the verdict unknown
        routed = report(*many("hole_to_hole", [*range(1, 198), 300]))
        d = bench.diff_drc(base, routed, set())
        self.assertEqual((d["new_errors"], d["unsure_errors_by_type"], d["at_least"], d["pass"]),
                         (0, {"hole_to_hole": 1}, [], None))

    def test_a_type_at_its_limit_in_the_routed_report_alone_is_a_lower_bound(self):
        base = report(*many("clearance", range(3)))
        routed = report(*many("clearance", range(499)))
        d = bench.diff_drc(base, routed, set())
        self.assertEqual((d["new_errors"], d["more_errors"], d["pass"]), (496, True, False))
        self.assertEqual(d["at_least"], ["clearance", "hole_clearance", "shorting_items", "tracks_crossing",
                                         "zones_intersect"])

    def test_violations_moved_to_a_linked_type_are_not_new(self):
        """Past the clearance limit KiCad lists a pair that also fails the
        hole clearance under hole_clearance: in the routed report alone
        (review 11, case 1), or in both, where which pairs move differs
        between the boards (case 2)."""
        moved = many("clearance", [0])[0] | {"type": "hole_clearance"}
        fresh = viol({"uuid": "new-track"}, {"uuid": "clearance-1", "pos": {"x": 1, "y": 0}}, type="hole_clearance")
        base = report(*many("clearance", range(3)))
        routed = report(*many("clearance", range(1, 500)), moved, fresh)
        d = bench.diff_drc(base, routed, set(), base_uuids={f"clearance-{k}" for k in range(500)})
        self.assertEqual((d["new_errors_by_type"], d["unsure_errors_by_type"], d["pass"]),
                         ({"clearance": 497, "hole_clearance": 1}, {}, False))
        base = report(*many("clearance", range(499)))
        routed = report(*many("clearance", range(1, 500)), moved)
        d = bench.diff_drc(base, routed, set())
        self.assertEqual((d["new_errors"], d["unsure_errors_by_type"], d["pass"]),
                         (0, {"clearance": 1}, None))
        d = bench.diff_drc(base, routed, set(), base_uuids={f"clearance-{k}" for k in range(499)})
        self.assertEqual((d["new_errors"], d["unsure_errors_by_type"], d["pass"]), (1, {}, False))
        # no limit reached: a pair listed under another type is a new violation
        base = report(*many("clearance", range(3)))
        d = bench.diff_drc(base, report(*many("clearance", range(1, 3)), moved), set())
        self.assertEqual((d["new_errors_by_type"], d["pass"]), ({"hole_clearance": 1}, False))

    def test_routing_free_types(self):
        """Routing cannot change silk_overlap: at its limit in both reports,
        whichever ones KiCad keeps, none is new (review 11, vme_wren)."""
        base = report(*many("silk_overlap", range(199), "warning"))
        routed = report(*many("silk_overlap", range(1, 200), "warning"))
        free = kicad_cli.ROUTING_FREE
        d = bench.diff_drc(base, routed, set(), free=free)
        self.assertEqual((d["new_warnings"], d["unsure_warnings_by_type"], d["routing_free"], d["at_least"],
                          d["free_changed"], d["pass"]), (0, {}, ["silk_overlap"], [], [], True))
        self.assertIsNone(bench.diff_drc(base, routed, set())["pass"])
        # one naming an item the stripped board does not have is still new,
        # and shows routing changed the type after all
        d = bench.diff_drc(base, routed, set(), base_uuids={f"silk_overlap-{k}" for k in range(199)}, free=free)
        self.assertEqual((d["new_warnings"], d["free_changed"], d["pass"]), (1, ["silk_overlap"], False))
        # below the limit the reports are diffed as usual
        three = report(*many("silk_overlap", range(3), "warning"))
        d = bench.diff_drc(three, report(*many("silk_overlap", range(1, 4), "warning")), set(), free=free)
        self.assertEqual((d["new_warnings"], d["routing_free"], d["free_changed"], d["pass"]),
                         (1, [], ["silk_overlap"], False))
        d = bench.diff_drc(three, report(*many("silk_overlap", range(2), "warning")), set(), free=free)
        self.assertEqual((d["new_warnings"], d["free_changed"], d["pass"]), (0, ["silk_overlap"], True))
        d = bench.diff_drc(three, three, set(), free=free)
        self.assertEqual((d["free_changed"], d["pass"]), ([], True))
        # only routing-free types are evidence against the measurement
        d = bench.diff_drc(three, report(*many("silk_overlap", range(1, 4), "warning")), set())
        self.assertEqual((d["new_warnings"], d["free_changed"]), (1, []))

    def test_a_routing_free_type_at_its_limit_in_one_report_only(self):
        """Routing cannot change how many of a routing-free type there are
        either, so one at its limit in one report only is diffed like any
        other type, and the change is reported (review 13)."""
        free = kicad_cli.ROUTING_FREE
        few = many("silk_overlap", range(150), "warning")
        full = report(*many("silk_overlap", range(199), "warning"))
        # at its limit after routing only: those listed then are new, and
        # KiCad may have dropped more
        d = bench.diff_drc(report(*few), full, set(), free=free)
        self.assertEqual((d["new_warnings"], d["at_least"], d["more_warnings"], d["routing_free"],
                          d["free_changed"], d["pass"]), (49, ["silk_overlap"], True, [], ["silk_overlap"], False))
        self.assertEqual(bench.diff_drc(report(*few), full, set())["free_changed"], [])
        # allowlisted, they are allowed, and those dropped can be warnings only
        d = bench.diff_drc(report(*few), full, {"silk_overlap"}, free=free)
        self.assertEqual((d["new_warnings"], d["allowlisted"], d["at_least"], d["free_changed"], d["pass"]),
                         (0, {"silk_overlap": 49}, ["silk_overlap"], ["silk_overlap"], True))
        self.assertIsNone(bench.diff_drc(report(*few), full, {"silk_overlap"}, free=free,
                                         rule_severities={"error"})["pass"])
        # at its limit before routing only: one listed only after routing may
        # be among those KiCad dropped before
        d = bench.diff_drc(full, report(*few), set(), free=free)
        self.assertEqual((d["new_warnings"], d["unsure_warnings_by_type"], d["at_least"], d["free_changed"],
                          d["pass"]), (0, {}, [], ["silk_overlap"], True))
        d = bench.diff_drc(full, report(*few, *many("silk_overlap", [300], "warning")), set(), free=free)
        self.assertEqual((d["new_warnings"], d["unsure_warnings_by_type"], d["routing_free"], d["free_changed"],
                          d["pass"]), (0, {"silk_overlap": 1}, [], ["silk_overlap"], None))

    def test_the_report_names_routing_free_types_routing_changed(self):
        free = kicad_cli.ROUTING_FREE
        few = report(*many("silk_overlap", range(150), "warning"))
        full = report(*many("silk_overlap", range(199), "warning"))
        rows = []
        for board, base, routed in (("changed", few, full), ("same", full, full)):
            r = bench.diff_drc(base, routed, set(), free=free)
            r.update(board=board, engine="original", layers=2, completion=1.0, routing_only=True,
                     unconnected_base_from="drc", unconnected_routed_from="drc",
                     vias={"total": 0}, wirelength_ratio=None, wirelength_nets=None,
                     feasibility={"worst_ratio": 0, "worst_cut": "-", "overflow_cuts": 0, "cuts": 0,
                                  "plane_layers": []},
                     flashing={"conditional": 0}, load={"text_runs": 0, "seconds": 0})
            rows.append(r)
        with tempfile.TemporaryDirectory() as out, mock.patch.object(bench, "OUT", out), \
                mock.patch("sys.stdout", new_callable=io.StringIO):
            bench.write_report(rows)
            with open(os.path.join(out, "results.md"), encoding="utf-8") as f:
                text = f.read()
        changed, same = (next(ln for ln in text.splitlines() if ln.startswith(f"| {b} |")) for b in ("changed", "same"))
        self.assertIn("silk_overlap: 150→199 |", changed)
        self.assertIn("silk_overlap: 199→199 (routing-free) |", same)
        self.assertIn("which routing should not cause (diffed like the others): changed original: silk_overlap.",
                      text)

    def test_the_verdict_is_unknown_while_a_type_that_counts_is_cut_short(self):
        base = report(*many("track_dangling", range(198), "warning"))
        routed = report(*many("track_dangling", range(198), "warning"), *many("track_dangling", [0], "warning"))
        # one more of a pair KiCad cannot tell apart: new, and more may have been dropped
        d = bench.diff_drc(base, routed, set())
        self.assertEqual((d["new_warnings"], d["at_least"], d["pass"]), (1, ["track_dangling"], False))
        # nothing new listed, but the routed report is cut short: unknown
        d = bench.diff_drc(routed, routed, set())
        self.assertIsNone(d["pass"])
        # unless the type is an allowlisted warning, which cannot fail the board
        self.assertTrue(bench.diff_drc(routed, routed, {"track_dangling"})["pass"])
        # an allowlisted type that is an error still counts
        errs = report(*many("track_dangling", range(199)))
        self.assertIsNone(bench.diff_drc(errs, errs, {"track_dangling"})["pass"])
        self.assertTrue(bench.diff_drc(base, base, set())["pass"])

    def test_a_rule_may_set_the_severity_of_those_dropped(self):
        """Every listed one an allowlisted warning: those KiCad dropped can be
        errors only if a rule sets a severity (review 11)."""
        rep = report(*many("track_dangling", range(199), "warning"))
        allow = {"track_dangling"}
        self.assertTrue(bench.diff_drc(rep, rep, allow, rule_severities=set())["pass"])
        self.assertIsNone(bench.diff_drc(rep, rep, allow, rule_severities={"error"})["pass"])
        self.assertIsNone(bench.diff_drc(rep, rep, allow, rule_severities=None)["pass"])
        self.assertTrue(bench.diff_drc(rep, rep, allow, rule_severities={"warning"})["pass"])

    def test_a_violation_moved_to_an_allowlisted_type(self):
        """With the copper types cut short, a new violation is listed under
        one of them but may be KiCad's under another: it fails the board for
        certain only if none of them is allowlisted."""
        copper = sorted(kicad_cli.linked("clearance"))
        base = report(*many("clearance", range(499), "warning"),
                      *(many(t, [0], "warning")[0] for t in copper if t != "clearance"))
        new_err = viol({"uuid": "new-via"}, type="hole_clearance")
        new_warn = viol({"uuid": "new-via"}, type="hole_clearance", severity="warning")
        uu = {i["uuid"] for v in base["violations"] for i in v["items"]}
        for v, allow, verdict in ((new_err, set(), False), (new_err, set(copper), None),
                                  (new_warn, set(copper) - {"clearance"}, None), (new_warn, set(copper), True)):
            routed = report(*base["violations"], v)
            d = bench.diff_drc(base, routed, allow, base_uuids=uu, rule_severities=set())
            self.assertEqual(d["pass"], verdict, (v["severity"], allow))
        # a linked type with none listed in either report may be an error type
        rep = report(*many("clearance", range(499), "warning"))
        self.assertIsNone(bench.diff_drc(rep, rep, set(copper), rule_severities=set())["pass"])

    def test_rule_facts(self):
        from autorouter.io import kicad_dru
        with tempfile.TemporaryDirectory() as d:
            pcb = os.path.join(d, "b.kicad_pcb")
            self.assertEqual(bench.rule_facts(pcb), (kicad_cli.ROUTING_FREE, set()))
            for text, free, sevs in (
                    ('(version 1)\n(rule "s" (constraint silk_clearance (min 0.1mm)))\n',
                     {"courtyards_overlap"}, set()),
                    ('(version 1)\n(rule "s" (layer "F.SilkS") (constraint silk_clearance (min 0.1mm)))\n'
                     '(rule "c" (severity warning) (constraint clearance (min 0.3mm)))\n',
                     kicad_cli.ROUTING_FREE, {"warning"}),
                    ("(version 1", {"courtyards_overlap"}, None)):
                with open(os.path.join(d, "b.kicad_dru"), "w", encoding="utf-8") as f:
                    f.write(text)
                self.assertEqual(bench.rule_facts(pcb), (frozenset(free), sevs), text)
        self.assertTrue(kicad_dru.silk_rules_reach_copper(
            '(version 1)\n(rule "s" (layer outer) (constraint silk_clearance (min 0.1mm)))'))

    def test_only_routing(self):
        """An engine's board counts as routing alone only if stripping it
        gives the stripped board: not if it moved a silk line too."""
        from autorouter.io.kicad_pcb import strip_routing
        with open(os.path.join(ROOT, "tests", "fixtures", "synthetic", "synthetic.kicad_pcb"), encoding="utf-8") as f:
            text = f.read()
        stripped = strip_routing(text)
        self.assertTrue(bench.only_routing(text, stripped))
        self.assertTrue(bench.only_routing(stripped, stripped))
        i = text.index('(layer "F.SilkS")')
        self.assertFalse(bench.only_routing(text[:i] + '(layer "B.SilkS")' + text[i + 17:], stripped))

    def test_unconnected_items_past_the_limit(self):
        """Past the limit, pcbnew's count, if it is at least the list's
        length and takes every listed item as unconnected (review 11); from
        the cache where pcbnew is missing."""
        self.assertEqual(bench.unconnected("x.kicad_pcb", report(unconnected=498)), (498, "drc"))
        with mock.patch.object(bench, "pcbnew", None), tempfile.TemporaryDirectory() as d, \
                mock.patch.object(bench, "CACHE", d), mock.patch.object(bench, "_cache_key", lambda pcb: "k"):
            self.assertEqual(bench.unconnected("x.kicad_pcb", report(unconnected=499)), (None, "capped"))
            with open(os.path.join(d, "k.unconnected.json"), "w", encoding="utf-8") as f:
                f.write('{"unconnected": 1234}')          # an unchecked count, from review 11
            self.assertEqual(bench.unconnected("x.kicad_pcb", report(unconnected=499)), (None, "capped"))
            with open(os.path.join(d, "k.unconnected.json"), "w", encoding="utf-8") as f:
                f.write('{"unconnected": 1234, "disagree": 0}')
            self.assertEqual(bench.unconnected("x.kicad_pcb", report(unconnected=499)), (1234, "pcbnew"))
        for got, want in (({"unconnected": 1234, "disagree": 0}, (1234, "pcbnew")),
                          ({"unconnected": 1234, "disagree": 3}, (None, "pcbnew disagrees")),
                          ({"unconnected": 498, "disagree": 0}, (None, "pcbnew disagrees")),
                          ({"unconnected": 499, "disagree": 0}, (499, "pcbnew"))):
            with mock.patch.object(bench, "unconnected_count", lambda pcb, listed: got):
                self.assertEqual(bench.unconnected("x.kicad_pcb", report(unconnected=499)), want, got)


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


class _Pcb:
    """A board built with pcbnew, items on a 4 mm grid, saved with a project
    (clearance 0.2 mm, hole clearance 0.25 mm) and optionally a rules file."""
    MM = 1_000_000

    def __init__(self):
        self.p = bench.pcbnew
        self.b = self.p.BOARD()
        self.nets, self.k = {}, 0

    def V(self, x, y):
        return self.p.VECTOR2I(int(x), int(y))

    def net(self, name):
        if name not in self.nets:
            self.nets[name] = self.p.NETINFO_ITEM(self.b, name)
            self.b.Add(self.nets[name])
        return self.nets[name]

    def cell(self):
        self.k += 1
        return 10 * self.MM + (self.k % 40) * 4 * self.MM, 10 * self.MM + (self.k // 40) * 4 * self.MM

    def track(self, a, c, net, layer=None):
        t = self.p.PCB_TRACK(self.b)
        t.SetStart(self.V(*a))
        t.SetEnd(self.V(*c))
        t.SetWidth(200_000)
        t.SetLayer(self.p.F_Cu if layer is None else layer)
        t.SetNet(self.net(net))
        self.b.Add(t)

    def via(self, x, y, net):
        v = self.p.PCB_VIA(self.b)
        v.SetPosition(self.V(x, y))
        v.SetWidth(600_000)
        v.SetDrill(300_000)
        v.SetNet(self.net(net))
        self.b.Add(v)

    def via_by_track(self, tag):
        """A via (0.6 mm, drill 0.3 mm) and a track of another net whose
        copper is 0.05 mm from the via's and 0.2 mm from its hole: it fails
        the clearance and the hole clearance."""
        x, y = self.cell()
        self.via(x, y, f"V{tag}")
        self.track((x + 450_000, y - self.MM), (x + 450_000, y + self.MM), f"T{tag}")

    def pads_overlapping(self, tag):
        """Two 1 mm SMD pads of two nets, 0.8 mm apart: a short."""
        x, y = self.cell()
        fp = self.p.FOOTPRINT(self.b)
        fp.SetPosition(self.V(x, y))
        self.b.Add(fp)
        for j in range(2):
            pad = self.p.PAD(fp)
            pad.SetAttribute(self.p.PAD_ATTRIB_SMD)
            pad.SetShape(self.p.PAD_SHAPE_RECT)
            pad.SetSize(self.V(self.MM, self.MM))
            pad.SetLayerSet(pad.SMDMask())
            pad.SetNumber(str(j + 1))
            fp.Add(pad)
            pad.SetFPRelativePosition(self.V(j * 800_000, 0))
            pad.SetNet(self.net(f"P{tag}_{j}"))

    def line(self, a, c, layer):
        s = self.p.PCB_SHAPE(self.b)
        s.SetShape(self.p.SHAPE_T_SEGMENT)
        s.SetStart(self.V(*a))
        s.SetEnd(self.V(*c))
        s.SetLayer(layer)
        s.SetWidth(150_000)
        self.b.Add(s)

    def save(self, path, dru=None, ignore=("track_dangling", "via_dangling")):
        w, h = 20 * self.MM + 160 * self.MM, 20 * self.MM + (self.k // 40 + 1) * 4 * self.MM
        corners = [(0, 0), (w, 0), (w, h), (0, h)]
        for i in range(4):
            self.line(corners[i], corners[(i + 1) % 4], self.p.Edge_Cuts)
        self.p.SaveBoard(path, self.b)
        write_project(path, dru, ignore)


def write_project(path, dru=None, ignore=("track_dangling", "via_dangling")):
    import json
    stem = os.path.splitext(path)[0]
    with open(stem + ".kicad_pro", "w", encoding="utf-8") as f:
        json.dump({"board": {"design_settings": {
            "rules": {"min_clearance": 0.2, "min_hole_clearance": 0.25, "min_track_width": 0.1},
            "rule_severities": {t: "ignore" for t in ignore}}},
            "net_settings": {"classes": [{"name": "Default", "priority": 2147483647, "clearance": 0.2,
                                          "track_width": 0.2, "via_diameter": 0.6, "via_drill": 0.3}]},
            "meta": {"filename": os.path.basename(stem) + ".kicad_pro", "version": 3}}, f)
    if dru is not None:
        with open(stem + ".kicad_dru", "w", encoding="utf-8") as f:
            f.write(dru)


def _types(rep):
    out = {}
    for v in rep["violations"]:
        out[v["type"]] = out.get(v["type"], 0) + 1
    return out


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
                self.assertEqual(bench.pcbnew_unconnected(path, rep["unconnected_items"]), (n, 0))
                if n == 150:              # each pair joined by a track: pcbnew takes none as unconnected
                    pcbnew = bench.pcbnew
                    b = pcbnew.LoadBoard(path)
                    for fp in b.GetFootprints():
                        pads = list(fp.Pads())
                        if len(pads) == 2:
                            t = pcbnew.PCB_TRACK(b)
                            t.SetStart(pads[0].GetPosition())
                            t.SetEnd(pads[1].GetPosition())
                            t.SetWidth(200_000)
                            t.SetLayer(pcbnew.F_Cu)
                            t.SetNet(pads[0].GetNet())
                            b.Add(t)
                    joined = os.path.join(d, "joined.kicad_pcb")
                    pcbnew.SaveBoard(joined, b)
                    self.assertEqual(bench.pcbnew_unconnected(joined, rep["unconnected_items"]), (0, n))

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
                self.assertEqual(bench.pcbnew_unconnected(path, rep["unconnected_items"]), (n, 0), tag)
                # the fill matters: unfilled, one more item is unconnected
                self.assertEqual(as_saved(path)[1], n + 1, tag)


    def test_a_type_at_its_limit_moves_pairs_to_linked_types(self):
        """KiCad reports a pair under the first type it fails that has room:
        past 499 clearance violations, pairs that also fail the hole
        clearance come back as hole_clearance; past 199 shorts, as
        clearance. A few are dropped instead (threads), never more than
        those past the limit come back."""
        with tempfile.TemporaryDirectory() as d:
            for kind, n, want in (("via_by_track", 5, {"clearance": 5}),
                                  ("via_by_track", 520, {"clearance": 499, "hole_clearance": 21}),
                                  ("pads_overlapping", 5, {"shorting_items": 5}),
                                  ("pads_overlapping", 220, {"shorting_items": 199, "clearance": 21})):
                b = _Pcb()
                for k in range(n):
                    getattr(b, kind)(k)
                path = os.path.join(d, f"{kind}{n}.kicad_pcb")
                b.save(path)
                got = _types(kicad_cli.drc(path, path[:-10] + ".json", refill_zones=False))
                got = {t: c for t, c in got.items() if t in kicad_cli.linked("clearance")}
                if n < 199:
                    self.assertEqual(got, want, (kind, n))
                    continue
                self.assertEqual(set(got), set(want), (kind, n))
                first, then = list(want)
                self.assertEqual(got[first], want[first], (kind, n))
                self.assertTrue(want[then] - 10 <= got[then] <= want[then], (kind, n, got))

    def test_old_pairs_moved_past_the_limit_are_not_new(self):
        """The stripped board at the clearance limit, and the same board
        with 40 more such pairs: the added pairs move old ones from
        clearance to hole_clearance, and only the violations naming an
        added item are new."""
        import re
        with tempfile.TemporaryDirectory() as d:
            b = _Pcb()
            for k in range(520):
                b.via_by_track(k)
            b.k = 600                       # room inside the outline for the pairs added
            base = os.path.join(d, "base.kicad_pcb")
            b.save(base)
            r = _Pcb()
            r.b = r.p.LoadBoard(base)
            r.k = 540
            for k in range(40):
                r.via_by_track(f"new{k}")
            routed = os.path.join(d, "routed.kicad_pcb")
            r.p.SaveBoard(routed, r.b)
            write_project(routed)
            rb = kicad_cli.drc(base, base[:-10] + ".json", refill_zones=False)
            rr = kicad_cli.drc(routed, routed[:-10] + ".json", refill_zones=False)
            with open(base, encoding="utf-8") as f:
                uu = set(re.findall(r'\(uuid\s+"([^"]*)"\)', f.read()))
        key = lambda v: tuple(sorted(i["uuid"] for i in v["items"]))
        was = {key(v): v["type"] for v in rb["violations"]}
        moved = sum(key(v) in was and was[key(v)] != v["type"] for v in rr["violations"])
        fresh = sum(any(i["uuid"] not in uu for i in v["items"]) for v in rr["violations"])
        self.assertGreater(moved, 0)
        self.assertGreater(fresh, 0)
        self.assertEqual({v["severity"] for v in rr["violations"]}, {"error"})
        d = bench.diff_drc(rb, rr, set(), base_uuids=uu)
        self.assertEqual((d["new_errors"], d["pass"]), (fresh, False))
        # moved ones match by their items; unsure: only those the stripped board's report dropped
        listed = sum(v["type"] in kicad_cli.linked("clearance") for v in rb["violations"])
        self.assertLessEqual(sum(d["unsure_errors_by_type"].values()), 520 - listed)

    def test_silk_against_copper(self):
        """A silk line across a track and a via: KiCad's own silk rule and a
        silk_clearance rule limited to F.SilkS report nothing; one that may
        apply off the silk layers reports both, as silk_overlap. A courtyard
        across them reports nothing, with or without a courtyard rule."""
        from autorouter.io import kicad_dru
        p, MM = bench.pcbnew, _Pcb.MM
        rules = {None: False,
                 '(version 1)\n(rule "s" (constraint silk_clearance (min 0.1mm)))\n': True,
                 '(version 1)\n(rule "s" (layer "F.SilkS") (constraint silk_clearance (min 0.1mm)))\n': False,
                 '(version 1)\n(rule "c" (constraint courtyard_clearance (min 0.5mm)))\n': False}
        with tempfile.TemporaryDirectory() as d:
            for k, (dru, reach) in enumerate(rules.items()):
                b = _Pcb()
                x, y = b.cell()
                b.track((x, y), (x + MM, y), "T")
                b.line((x + MM // 2, y - MM), (x + MM // 2, y + MM), p.F_SilkS)
                x, y = b.cell()
                b.via(x, y, "V")
                b.line((x, y - MM), (x, y + MM), p.F_SilkS)
                b.cell()
                x, y = b.cell()
                fp = p.FOOTPRINT(b.b)
                fp.SetPosition(b.V(x, y))
                b.b.Add(fp)
                s = p.PCB_SHAPE(fp)
                s.SetShape(p.SHAPE_T_RECT)
                s.SetStart(b.V(x - MM, y - MM))
                s.SetEnd(b.V(x + MM, y + MM))
                s.SetLayer(p.F_CrtYd)
                s.SetWidth(50_000)
                fp.Add(s)
                b.track((x - 2 * MM, y), (x + 2 * MM, y), "T2")
                b.via(x + MM, y + MM // 2, "V2")
                path = os.path.join(d, f"silk{k}.kicad_pcb")
                b.save(path, dru)
                rep = kicad_cli.drc(path, path[:-10] + ".json", refill_zones=False)
                silk = sorted(i["description"].split(" ")[0] for v in rep["violations"]
                              if v["type"] == "silk_overlap" for i in v["items"] if "Silkscreen" not in i["description"])
                self.assertEqual(silk, ["Track", "Via"] if reach else [], dru)
                self.assertNotIn("courtyards_overlap", _types(rep), dru)
                self.assertEqual(kicad_dru.silk_rules_reach_copper(dru or ""), reach, dru)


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


class DrcReportTests(unittest.TestCase):
    """kicad_cli.drc returns only a report the call had kicad-cli write
    (review 15): kicad-cli is replaced by a stand-in that writes, or not,
    the report it is asked for."""

    def drc(self, d, write, code=0):
        """kicad_cli.drc on d/b.kicad_pcb, report d/b.json; ``write(path)``
        plays kicad-cli writing its report to ``path``, then it exits with
        ``code`` (3: a failure)."""
        import subprocess

        def run(args, ok_codes=(0,), timeout=None):
            write(args[args.index("-o") + 1])
            if code not in ok_codes:
                raise kicad_cli.KicadCliError(f"failed ({code})")
            return subprocess.CompletedProcess(args, code, "", "")
        with mock.patch.object(kicad_cli, "_run", run), mock.patch.object(kicad_cli, "find_kicad_cli", lambda: "kicad-cli"):
            return kicad_cli.drc(os.path.join(d, "b.kicad_pcb"), os.path.join(d, "b.json"))

    @staticmethod
    def writes(text):
        def write(path):
            with open(path, "w", encoding="utf-8") as f:
                f.write(text)
        return write

    def test_a_report_left_from_before_is_never_returned(self):
        import json
        stale = json.dumps({"source": "b.kicad_pcb", "violations": [{"type": "stale"}]})
        fresh = {"source": "b.kicad_pcb", "violations": [], "unconnected_items": []}
        with tempfile.TemporaryDirectory() as d:
            out = os.path.join(d, "b.json")
            with open(out, "w", encoding="utf-8") as f:
                f.write(stale)
            # the name this process and thread write to, left by an earlier process with this id
            with open(f"{out}.{os.getpid()}-{__import__('threading').get_ident()}.tmp", "w", encoding="utf-8") as f:
                f.write(stale)
            for write, code, said in (
                    (lambda path: None, 0, "without writing a report"),
                    (lambda path: None, 5, "exited 5 without writing a report"),
                    (self.writes(json.dumps({"source": "a.kicad_pcb"})), 0, "a report of 'a.kicad_pcb'"),
                    (self.writes(json.dumps({"violations": []})), 5, "a report of None"),
                    (self.writes(json.dumps([])), 0, "a report of None"),
                    (self.writes('{"source": "b.kicad_pcb", "viola'), 0, "not JSON"),
                    (self.writes(json.dumps(fresh)), 3, "failed (3)")):
                with self.assertRaises(kicad_cli.KicadCliError) as e:
                    self.drc(d, write, code)
                self.assertIn(said, str(e.exception))
                with open(out, encoding="utf-8") as f:
                    self.assertEqual(f.read(), stale, said)             # left as it was
                self.assertEqual(os.listdir(d), ["b.json"], said)       # and nothing else
            self.assertEqual(self.drc(d, self.writes(json.dumps(fresh)), 5), fresh)
            with open(out, encoding="utf-8") as f:
                self.assertEqual(json.load(f), fresh)
            self.assertEqual(os.listdir(d), ["b.json"])

    def test_an_interrupt_takes_the_report_being_written_with_it(self):
        with tempfile.TemporaryDirectory() as d:
            def write(path):
                self.writes('{"source": "b.kicad_pcb", "viola')(path)
                raise KeyboardInterrupt
            with self.assertRaises(KeyboardInterrupt):
                self.drc(d, write)
            self.assertEqual(os.listdir(d), [])


class CacheTests(unittest.TestCase):
    def test_the_key_holds_what_drc_reads(self):
        """A board's key changes with its text, its project's and rules',
        KiCad's version and the path kicad-cli is given (copper text can
        show the file's name); the same files at the same path give the
        same key. Files that name the date, the time or the commit give
        none."""
        with tempfile.TemporaryDirectory() as d, mock.patch.object(bench.kicad_cli, "version", lambda: "10.0.9"):
            def board(name, pcb="(kicad_pcb)", **side):
                p = os.path.join(d, name + ".kicad_pcb")
                with open(p, "w", encoding="utf-8") as f:
                    f.write(pcb)
                for ext, text in side.items():
                    with open(os.path.join(d, name + "." + ext), "w", encoding="utf-8") as f:
                        f.write(text)
                return p
            a, b = board("original"), board("roundtrip")
            self.assertEqual(bench._cache_key(a), bench._cache_key(a))
            self.assertNotEqual(bench._cache_key(a), bench._cache_key(b))        # same text, another name
            key = bench._cache_key(a)
            for ext in ("kicad_pro", "kicad_dru"):
                board("original", **{ext: "{}"})
                self.assertNotEqual(bench._cache_key(a), key, ext)
                os.remove(os.path.join(d, "original." + ext))
            self.assertEqual(bench._cache_key(a), key)
            with mock.patch.object(bench.kicad_cli, "version", lambda: "10.0.10"):
                self.assertNotEqual(bench._cache_key(a), key)
            board("original", '(kicad_pcb (gr_text "x"))')
            self.assertNotEqual(bench._cache_key(a), key)
            for value in bench._OUTSIDE_VALUES:
                for where in ({"pcb": f'(kicad_pcb (gr_text "${{{value}}}"))'},
                              {"kicad_pro": f'{{"text_variables": {{"V": "${{{value}}}"}}}}'},
                              {"kicad_dru": f"# {value}"}):
                    self.assertIsNone(bench._cache_key(board("dated", **where)), (value, where))
                    for ext in ("kicad_pro", "kicad_dru"):
                        if os.path.exists(os.path.join(d, "dated." + ext)):
                            os.remove(os.path.join(d, "dated." + ext))

    def test_a_board_with_no_key_is_never_cached(self):
        """Its DRC runs every time, and its unconnected count is made every
        time, with nothing written to the cache."""
        calls = []

        def drc(pcb, out_json, refill_zones=True):
            calls.append(pcb)
            return {"source": os.path.basename(pcb), "violations": [], "unconnected_items": []}
        with tempfile.TemporaryDirectory() as d:
            cache = os.path.join(d, "cache")
            with mock.patch.object(bench, "CACHE", cache), mock.patch.object(bench, "_cache_key", lambda pcb: None), \
                    mock.patch.object(bench.kicad_cli, "drc", drc), \
                    mock.patch.object(bench, "pcbnew", object()), \
                    mock.patch.object(bench, "pcbnew_unconnected", lambda pcb, listed: (calls.append("count") or 7, 0)):
                for _ in range(2):
                    self.assertEqual(bench.cached_drc("x.kicad_pcb")["source"], "x.kicad_pcb")
                    self.assertEqual(bench.unconnected_count("x.kicad_pcb", []), {"unconnected": 7, "disagree": 0})
            self.assertEqual(calls, ["x.kicad_pcb", "count"] * 2)
            self.assertFalse(os.path.exists(cache))

    def test_an_entry_is_written_whole_or_not_at_all(self):
        """A run ended while it writes leaves no entry a later run would
        trust: in the middle of the JSON there is none yet (a run ended
        from outside then, as tests/hidden_desktop.py ends one, runs no
        cleanup), and an interrupt there leaves nothing at all."""
        import json
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "entry.json")
            seen = []

            def cut(data, f):
                f.write('{"unconnected": 13')
                f.flush()
                seen.append(os.path.exists(p))
                raise KeyboardInterrupt
            with mock.patch.object(bench.json, "dump", cut), self.assertRaises(KeyboardInterrupt):
                bench._write_cache(p, {"unconnected": 1345, "disagree": 0})
            self.assertEqual(seen, [False])                     # half written, under another name
            self.assertEqual(os.listdir(d), [])                 # and that name taken away
            bench._write_cache(p, {"unconnected": 1345, "disagree": 0})
            with open(p, encoding="utf-8") as f:
                self.assertEqual(json.load(f), {"unconnected": 1345, "disagree": 0})
            self.assertEqual(os.listdir(d), ["entry.json"])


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
