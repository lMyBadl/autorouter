"""Bench bookkeeping: matching DRC reports when items share a uuid."""

import os
import sys
import unittest

from tests import ROOT
from autorouter.model import Pad

sys.path.insert(0, os.path.join(ROOT, "bench"))
import bench  # noqa: E402

U = "4d3b4077-7f5c-4944-bfe5-c386a2d9aa76"     # the Feather's J1 pad 1: two pads, one uuid
EDGE = {"uuid": "fa6054aa", "pos": {"x": 174.98, "y": 116.41}, "description": "Segment on Edge.Cuts"}


def pad_item(y):
    return {"uuid": U, "pos": {"x": 133.07, "y": y}, "description": "PTH pad 1 of J1"}


def viol(*items, type="copper_edge_clearance"):
    return {"type": type, "severity": "error", "items": list(items)}


def report(*vs):
    return {"violations": list(vs), "unconnected_items": []}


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
