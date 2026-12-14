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


if __name__ == "__main__":
    unittest.main()
