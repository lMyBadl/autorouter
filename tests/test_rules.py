import os
import unittest

from tests import ROOT  # noqa: F401
from autorouter.io.kicad_dru import DruError, ItemView, LayerRequired, parse_dru, parse_value
from autorouter.io.kicad_pro import parse_project, effective_netclass, pattern_matches
from autorouter.model import Board, CopperLayer, Pad, Track, Via
from autorouter.rules import Rules, match_dp_suffix

DEMOS = r"C:\Program Files\KiCad\10.0\share\kicad\demos"


def _project(classes, patterns=(), assignments=None, rules=None):
    return parse_project({
        "net_settings": {
            "classes": classes,
            "netclass_patterns": [{"pattern": p, "netclass": c} for p, c in patterns],
            "netclass_assignments": assignments or {},
        },
        "board": {"design_settings": {"rules": rules or {}}},
    })


DEFAULT = {"name": "Default", "priority": 2147483647, "clearance": 0.2, "track_width": 0.25,
           "via_diameter": 0.6, "via_drill": 0.3}


def _board(nets):
    b = Board("x", 20260206, [CopperLayer(0, "F.Cu", "signal"), CopperLayer(2, "B.Cu", "signal", 1)])
    b.nets = sorted(nets)
    return b


class NetclassTests(unittest.TestCase):
    def test_pattern_matcher(self):
        self.assertTrue(pattern_matches("+3.3V", "+3.3V"))         # invalid regex, wildcard literal
        self.assertFalse(pattern_matches("+3.3V", "+3.3VA"))
        self.assertTrue(pattern_matches("/USB_*", "/USB_D+"))
        self.assertTrue(pattern_matches("DDR_D[0-7]", "DDR_D5"))  # regex
        self.assertFalse(pattern_matches("GND", "AGND"))          # anchored

    def test_merge_by_priority_and_default_fill(self):
        proj = _project([DEFAULT,
                         {"name": "HiPrio", "priority": 0, "clearance": 0.3},
                         {"name": "LoPrio", "priority": 5, "clearance": 0.15, "track_width": 0.5}],
                        patterns=[("PWR*", "LoPrio")], assignments={"PWR1": ["HiPrio"]})
        nc = effective_netclass(proj, "PWR1")
        self.assertEqual(nc.clearance, 300_000)       # HiPrio wins
        self.assertEqual(nc.track_width, 500_000)     # only LoPrio sets it
        self.assertEqual(nc.via_diameter, 600_000)    # from Default
        self.assertEqual(nc.members, ("HiPrio", "LoPrio", "Default"))   # Default filled gaps
        self.assertEqual(nc.name, "HiPrio,LoPrio,Default")
        self.assertEqual(effective_netclass(proj, "OTHER").name, "Default")

    def test_name_says_when_default_fills_a_gap(self):
        """KiCad 10.0.8 (measured with pcbnew): a net whose classes leave any of
        ten fields unset is named with ",Default"; diff_pair_via_gap, line
        style, colours and the tuning profile do not count."""
        full = {"clearance": 0.2, "track_width": 0.25, "via_diameter": 0.8, "via_drill": 0.4,
                "microvia_diameter": 0.3, "microvia_drill": 0.1, "diff_pair_width": 0.2,
                "diff_pair_gap": 0.25, "wire_width": 6, "bus_width": 12}
        usb_full = dict(full, name="USB", priority=2)
        usb_part = {"name": "USB", "priority": 2, "clearance": 0.18}
        default_full = dict(full, name="Default", priority=2147483647)
        fine_part = {"name": "Fine", "priority": 1, "clearance": 0.12}
        cases = [
            ([default_full, usb_full], {"U": ["USB"]}, "USB"),
            ([default_full, usb_part], {"U": ["USB"]}, "USB,Default"),
            ([default_full, {k: v for k, v in usb_full.items() if k != "wire_width"}],
             {"U": ["USB"]}, "USB,Default"),
            ([default_full, dict(usb_full, diff_pair_via_gap=None)], {"U": ["USB"]}, "USB"),
            ([default_full, fine_part], {"U": ["Fine", "Default"]}, "Fine,Default"),
            ([DEFAULT, fine_part], {"U": ["Fine", "Default"]}, "Fine,Default,Default"),
            ([default_full, usb_full, dict(full, name="HV", priority=0)], {"U": ["USB", "HV"]},
             "HV,USB"),
        ]
        for classes, assign, name in cases:
            self.assertEqual(effective_netclass(_project(classes, assignments=assign), "U").name,
                             name, (classes, assign))

    def test_board_minimum_is_a_floor(self):
        proj = _project([DEFAULT], rules={"min_clearance": 0.3, "min_track_width": 0.3})
        b = _board(["A", "B"])
        r = Rules(b, proj)
        t1 = Track((0, 0), (1, 0), 200_000, "F.Cu", "A")
        t2 = Track((0, 5), (1, 5), 200_000, "F.Cu", "B")
        self.assertEqual(r.own_clearance(t1), 300_000)
        self.assertEqual(r.clearance(t1, t2, "F.Cu"), 300_000)
        self.assertEqual(r.track_width("A", "F.Cu"), 300_000)


class DiffPairNameTests(unittest.TestCase):
    def test_kicad_suffix_rule(self):
        self.assertEqual(match_dp_suffix("USB_D+"), (1, "USB_D", "USB_D-"))
        self.assertEqual(match_dp_suffix("USB_D-"), (-1, "USB_D", "USB_D+"))
        self.assertEqual(match_dp_suffix("CLK_P"), (1, "CLK_", "CLK_N"))
        self.assertEqual(match_dp_suffix("LVDS_P0"), (1, "LVDS_", "LVDS_N0"))
        self.assertEqual(match_dp_suffix("DATA0_N_"), (-1, "DATA0_", "DATA0_P_"))
        self.assertEqual(match_dp_suffix("TX-"), (-1, "TX", "TX+"))
        self.assertIsNone(match_dp_suffix("NET1"))
        self.assertIsNone(match_dp_suffix("+5V"))
        self.assertIsNone(match_dp_suffix("VCC"))

    def test_pairs_need_both_nets(self):
        r = Rules(_board(["USB_D+", "USB_D-", "LONELY_P"]), _project([DEFAULT]))
        self.assertEqual(r.diff_pairs, {"USB_D+": "USB_D-", "USB_D-": "USB_D+"})


class DruTests(unittest.TestCase):
    def test_values(self):
        self.assertEqual(parse_value("0.2mm"), 200_000)
        self.assertEqual(parse_value("10mil"), 254_000)
        self.assertEqual(parse_value("1.5"), 1_500_000)
        self.assertIsNone(parse_value("45deg"))

    def test_supported_rule_applies(self):
        dru = parse_dru("""(version 1)
(rule "tight" (constraint clearance (min 0.1mm)) (condition "A.NetClass == 'Fine' && B.NetClass == 'Fine'"))
(rule "wide" (layer outer) (constraint track_width (min 0.3mm) (opt 0.4mm)) (condition "A.NetName == 'PWR*'"))
""")
        self.assertEqual(dru.warnings, [])
        proj = _project([DEFAULT, {"name": "Fine", "priority": 0, "clearance": 0.25}],
                        patterns=[("F*", "Fine")])
        r = Rules(_board(["F1", "F2", "PWR1", "X"]), proj, dru)
        a = Track((0, 0), (1, 0), 1, "F.Cu", "F1")
        b = Track((0, 0), (1, 0), 1, "F.Cu", "F2")
        x = Track((0, 0), (1, 0), 1, "F.Cu", "X")
        self.assertEqual(r.clearance(a, b, "F.Cu"), 100_000)       # custom rule overrides
        self.assertEqual(r.clearance(a, x, "F.Cu"), 250_000)       # max of own clearances
        self.assertEqual(r.track_width("PWR1", "F.Cu"), 400_000)
        self.assertEqual(r.track_width("PWR1", "In1.Cu"), 250_000)  # rule is outer-only
        self.assertEqual(r.neckdown_floor("PWR1", "F.Cu"), 300_000)

    def test_netclass_condition_matches_members(self):
        """Measured with kicad-cli DRC on KiCad 10.0.8: Fine sets only a
        clearance, so the net's class is "Fine,Default"; NetClass == matches the
        name or any member (any case, wildcards); hasNetclass is case-sensitive."""
        proj = _project([DEFAULT, {"name": "Fine", "priority": 0, "clearance": 0.25}],
                        patterns=[("F*", "Fine")])
        a = Track((0, 0), (1, 0), 1, "F.Cu", "F1")
        b = Track((0, 0), (1, 0), 1, "F.Cu", "F2")
        for cond, applies in [("A.NetClass == 'Fine' && B.NetClass == 'Fine'", True),
                              ("A.NetClass == 'Fine,Default'", True),
                              ("A.NetClass == 'Default'", True),
                              ("A.NetClass == 'fine'", True),
                              ("A.NetClass == 'F?ne'", True),
                              ("A.NetClass != 'Default'", False),
                              ("A.NetClass == B.NetClass", True),
                              ("A.hasNetclass('fine')", False),
                              ("A.hasNetclass('Fi*')", True),
                              ("A.NetClass == 'Other'", False)]:
            dru = parse_dru(f'(version 1)\n(rule "t" (constraint clearance (min 0.1mm)) (condition "{cond}"))\n')
            r = Rules(_board(["F1", "F2"]), proj, dru)
            self.assertEqual(r.clearance(a, b, "F.Cu"), 100_000 if applies else 250_000, cond)

    def test_custom_rule_may_go_below_board_minimum(self):
        """Measured with kicad-cli DRC: a matching rule wins over the board
        minimum; netclass values are floored by it."""
        dru = parse_dru('(version 1)\n(rule "t" (constraint clearance (min 0.09mm)) '
                        '(condition "A.NetName == \'A\'"))\n')
        proj = _project([DEFAULT], rules={"min_clearance": 0.15})
        r = Rules(_board(["A", "B", "C"]), proj, dru)
        a, b, c = (Track((0, 0), (1, 0), 1, "F.Cu", n) for n in "ABC")
        self.assertEqual(r.clearance(a, b, "F.Cu"), 90_000)
        self.assertEqual(r.clearance(b, c, "F.Cu"), 200_000)
        self.assertEqual(r.min_clearance_any(), 90_000)

    def test_pad_override_beats_rules_and_netclasses(self):
        """Measured with kicad-cli DRC (tests/drc_probe.py): with an override on
        either pad, the clearance is the larger override, floored at the board
        minimum; netclasses and custom rules are not consulted. 0 is no override."""
        dru = parse_dru('(version 1)\n(rule "r" (constraint clearance (min 0.2mm)) '
                        '(condition "A.NetName == \'O*\'"))\n')
        proj = _project([DEFAULT, {"name": "HV", "priority": 0, "clearance": 0.6}],
                        patterns=[("HV*", "HV")], rules={"min_clearance": 0.15})
        r = Rules(_board(["O1", "HV1", "D"]), proj, dru)

        def pad(net, ovr):
            return Pad("U1", "1", "smd", net, (0, 0), 0, ["F.Cu"], {}, local_clearance=ovr)

        t_d = Track((0, 0), (1, 0), 1, "F.Cu", "D")
        t_hv = Track((0, 0), (1, 0), 1, "F.Cu", "HV1")
        self.assertEqual(r.clearance(pad("O1", 450_000), t_d, "F.Cu"), 450_000)   # over the rule
        self.assertEqual(r.clearance(pad("O1", None), t_d, "F.Cu"), 200_000)      # rule applies
        self.assertEqual(r.clearance(pad("D", 160_000), t_hv, "F.Cu"), 160_000)   # under the netclass
        self.assertEqual(r.clearance(pad("D", 100_000), t_d, "F.Cu"), 150_000)    # floored
        self.assertEqual(r.clearance(pad("D", 0), t_hv, "F.Cu"), 600_000)         # 0: no override
        self.assertEqual(r.clearance(pad("D", 300_000), pad("D", 350_000), "F.Cu"), 350_000)

    def test_hole_clearance_uses_the_hole_owners_override(self):
        dru = parse_dru("""(version 1)
(rule "lo" (constraint hole_clearance (min 0.1mm)) (condition "A.NetName == 'LO'"))
(rule "hi" (constraint hole_clearance (min 0.4mm)) (condition "A.NetName == 'HI'"))
""")
        proj = _project([DEFAULT], rules={"min_hole_clearance": 0.25})
        r = Rules(_board(["LO", "HI", "D"]), proj, dru)

        def npth(ovr):
            return Pad("H1", "", "np_thru_hole", None, (0, 0), 0, ["F.Cu", "B.Cu"], {},
                       local_clearance=ovr)

        def track(net):
            return Track((0, 0), (1, 0), 1, "F.Cu", net)

        self.assertEqual(r.hole_clearance(track("D"), npth(None), "F.Cu"), 250_000)   # board
        self.assertEqual(r.hole_clearance(track("LO"), npth(None), "F.Cu"), 100_000)  # rule under it
        self.assertEqual(r.hole_clearance(track("D"), npth(400_000), "F.Cu"), 400_000)
        self.assertEqual(r.hole_clearance(track("D"), npth(100_000), "F.Cu"), 250_000)
        self.assertEqual(r.hole_clearance(track("HI"), npth(300_000), "F.Cu"), 300_000)
        copper = Pad("U1", "1", "smd", "HI", (0, 0), 0, ["F.Cu"], {}, local_clearance=300_000)
        self.assertEqual(r.hole_clearance(copper, npth(None), "F.Cu"), 400_000)        # copper's ignored

    def test_other_minimums_follow_matching_rules(self):
        """Hole-to-hole, edge clearance and track width: a matching rule's min,
        even under the board minimum; else the board minimum."""
        dru = parse_dru("""(version 1)
(rule "w" (constraint track_width (min 0.1mm)) (condition "A.NetName == 'W'"))
(rule "e" (constraint edge_clearance (min 0.2mm)) (condition "A.NetName == 'W'"))
(rule "h" (constraint hole_to_hole (min 0.1mm)) (condition "A.NetName == 'W'"))
""")
        proj = _project([DEFAULT], rules={"min_track_width": 0.2, "min_copper_edge_clearance": 0.5,
                                          "min_hole_to_hole": 0.25})
        r = Rules(_board(["W", "D"]), proj, dru)
        self.assertEqual(r.min_track_width("W", "F.Cu"), 100_000)
        self.assertEqual(r.min_track_width("D", "F.Cu"), 200_000)
        self.assertEqual(r.min_legal_width("W"), 100_000)
        self.assertEqual(r.neckdown_floor("W", "F.Cu", 150_000), 150_000)
        self.assertEqual(r.track_width("W", "F.Cu"), 250_000)                  # netclass width
        tw, td = Track((0, 0), (1, 0), 1, "F.Cu", "W"), Track((0, 0), (1, 0), 1, "F.Cu", "D")
        self.assertEqual(r.edge_clearance(tw, "F.Cu"), 200_000)
        self.assertEqual(r.edge_clearance(td, "F.Cu"), 500_000)
        pad = Pad("U1", "1", "smd", "D", (0, 0), 0, ["F.Cu"], {}, local_clearance=800_000)
        self.assertEqual(r.edge_clearance(pad, "F.Cu"), 500_000)               # override ignored
        vw = Via((0, 0), 600_000, 300_000, ("F.Cu", "B.Cu"), "W")
        vd = Via((0, 0), 600_000, 300_000, ("F.Cu", "B.Cu"), "D")
        self.assertEqual(r.hole_to_hole(vw, vw), 100_000)
        self.assertEqual(r.hole_to_hole(vd, vd), 250_000)

    def test_symmetric_condition(self):
        dru = parse_dru("""(version 1)
(rule "pad-track" (constraint clearance (min 0.5mm)) (condition "A.Type == 'Pad' && B.Type == 'Track'"))""")
        r = Rules(_board(["A", "B"]), _project([DEFAULT]), dru)
        pad = Pad("U1", "1", "smd", "A", (0, 0), 0, ["F.Cu"], {})
        t = Track((0, 0), (1, 0), 1, "F.Cu", "B")
        self.assertEqual(r.clearance(t, pad, "F.Cu"), 500_000)    # (B, A) order also matches

    def test_every_skipped_rule_is_reported(self):
        dru = parse_dru("""(version 1)
(rule "court" (constraint clearance (min 0.1mm)) (condition "A.intersectsCourtyard('U1')"))
(rule "silk" (constraint silk_clearance (min 0.1mm)))
(rule "ann" (constraint annular_width (min 0.1mm)))
(rule "ok" (constraint clearance (min 0.3mm)) (condition "A.NetClass == 'Default'"))""")
        levels = [lvl for lvl, _ in dru.messages]
        self.assertEqual(levels.count("warning"), 2)               # courtyard, annular_width
        self.assertEqual(levels.count("note"), 1)                  # silk does not affect routing
        self.assertEqual([r.name for r in dru.rules], ["ok"])

    def test_comment_lines_cannot_drop_rules(self):
        # Before the fix, the ')' in this comment closed the file early and the
        # HV rule after it vanished without a message.
        dru = parse_dru("""(version 1)
# Mains spacing (see IEC 60950 (table 2K) here)
    # indented comment with a stray ) too
(rule "HV" (constraint clearance (min 2mm)) (condition "A.NetClass == 'HV'"))
(rule "after" (constraint clearance (min 0.3mm)) (condition "A.NetName == 'X'"))
""")
        self.assertEqual([r.name for r in dru.rules], ["HV", "after"])
        self.assertEqual(dru.warnings, [])

    def test_unreadable_file_stops_the_run(self):
        """KiCad refuses to run DRC on a rules file that does not parse;
        routing without its (usually tightening) rules could break them."""
        with self.assertRaises(DruError):
            parse_dru("""(version 1)
(rule "a" (constraint clearance (min 1mm))))
(rule "b" (constraint clearance (min 2mm)))""")
        with self.assertRaises(DruError) as cm:        # a condition that does not parse
            parse_dru('(version 1)\n(rule "a" (constraint clearance (min 1mm)) '
                      '(condition "A.NetName == \'X\' &&"))\n')
        self.assertIn("'a'", str(cm.exception))
        # parses, but uses something we do not support: skipped with a warning
        dru = parse_dru('(version 1)\n(rule "a" (constraint clearance (min 1mm)) '
                        '(condition "A.isPlated() && A.fancyNew()"))\n')
        self.assertEqual(dru.rules, [])
        self.assertEqual(len(dru.warnings), 1)

    def test_exists_on_layer_checks_the_items_layers(self):
        dru = parse_dru("""(version 1)
(rule "inner-vias" (constraint clearance (min 0.5mm))
  (condition "A.Type == 'Via' && A.existsOnLayer('In1.Cu')"))""")
        b = Board("x", 20260206, [CopperLayer(0, "F.Cu", "signal", 0), CopperLayer(4, "In1.Cu", "signal", 1),
                                  CopperLayer(6, "In2.Cu", "signal", 2), CopperLayer(2, "B.Cu", "signal", 3)])
        b.nets = ["A", "B"]
        r = Rules(b, _project([DEFAULT]), dru)
        through = Via((0, 0), 600_000, 300_000, ("F.Cu", "B.Cu"), "A")
        blind = Via((0, 0), 600_000, 300_000, ("F.Cu", "In1.Cu"), "A", via_type="blind")
        upper = Via((0, 0), 600_000, 300_000, ("In2.Cu", "B.Cu"), "A", via_type="buried")
        t = Track((0, 0), (1, 0), 1, "F.Cu", "B")
        tb = Track((0, 0), (1, 0), 1, "B.Cu", "B")
        # The via exists on In1.Cu, so the rule applies when checking F.Cu too.
        self.assertEqual(r.clearance(through, t, "F.Cu"), 500_000)
        self.assertEqual(r.clearance(blind, t, "F.Cu"), 500_000)
        self.assertEqual(r.clearance(upper, tb, "B.Cu"), 200_000)
        # A track on F.Cu does not exist on In1.Cu.
        t2 = Track((0, 0), (1, 0), 1, "F.Cu", "A")
        self.assertEqual(r.clearance(t, t2, "F.Cu"), 200_000)
        # Querying the inner layer itself does not make the track exist there.
        self.assertEqual(r.clearance(t, t2, "In1.Cu"), 200_000)

    def test_layer_scoped_rule_needs_a_layer(self):
        dru = parse_dru("""(version 1)
(rule "outer" (layer outer) (constraint clearance (min 0.4mm)))""")
        b = _board(["A", "B"])
        r = Rules(b, _project([DEFAULT]), dru)
        pad = Pad("U1", "1", "thru_hole", "A", (0, 0), 0, ["F.Cu", "B.Cu"], {})
        t = Track((0, 0), (1, 0), 1, "F.Cu", "B")
        with self.assertRaises(LayerRequired):
            r.clearance(pad, t)                     # pads span layers: must say which
        self.assertEqual(r.clearance(pad, t, "F.Cu"), 400_000)
        t2 = Track((0, 0), (1, 0), 1, "F.Cu", "A")
        self.assertEqual(r.clearance(t, t2), 400_000)   # two tracks on one layer: implied
        with self.assertRaises(LayerRequired):
            dru.rules[0].applies_to_layer(None)

    def test_condition_error_is_reported_once(self):
        dru = parse_dru("""(version 1)
(rule "cmp" (constraint clearance (min 0.4mm)) (condition "A.NetName < 3"))""")
        r = Rules(_board(["A", "B"]), _project([DEFAULT]), dru)
        t = Track((0, 0), (1, 0), 1, "F.Cu", "A")
        u = Track((0, 0), (1, 0), 1, "F.Cu", "B")
        self.assertEqual(r.clearance(t, u), 200_000)
        r.clearance(t, u)
        self.assertEqual(len(r.messages), 1)
        self.assertIn("'cmp'", r.messages[0][1])

    def test_area_conditions(self):
        """intersectsArea / enclosedByArea on items with a position; a query
        without one warns that the rule depends on position."""
        from autorouter.model import KeepoutFlags, Zone
        dru = parse_dru("""(version 1)
(rule "under" (constraint clearance (min 0.4mm)) (condition "A.intersectsArea('under*')"))
(rule "inside" (constraint clearance (min 0.6mm)) (condition "A.enclosedByArea('underFPGA') && B.enclosedByArea('underFPGA')"))
(rule "w" (constraint track_width (min 0.3mm)) (condition "A.insideArea('underFPGA')"))""")
        self.assertEqual(dru.warnings, [])
        b = _board(["A", "B"])
        mm = 1_000_000
        b.zones = [Zone(None, ["F.Cu"], [[(0, 0), (10 * mm, 0), (10 * mm, 10 * mm), (0, 10 * mm)]],
                        name="underFPGA", keepout=KeepoutFlags())]
        r = Rules(b, _project([DEFAULT]), dru)
        w = 200_000
        inside = Track((2 * mm, 2 * mm), (8 * mm, 2 * mm), w, "F.Cu", "A")
        inside2 = Track((2 * mm, 3 * mm), (8 * mm, 3 * mm), w, "F.Cu", "B")
        crossing = Track((8 * mm, 5 * mm), (12 * mm, 5 * mm), w, "F.Cu", "B")
        touching = Track((10 * mm + w // 2, 6 * mm), (12 * mm, 6 * mm), w, "F.Cu", "B")
        outside = Track((20 * mm, 0), (30 * mm, 0), w, "F.Cu", "A")
        outside2 = Track((20 * mm, 1 * mm), (30 * mm, 1 * mm), w, "F.Cu", "B")
        self.assertEqual(r.clearance(inside, inside2, "F.Cu"), 600_000)    # both enclosed
        self.assertEqual(r.clearance(inside, crossing, "F.Cu"), 400_000)   # crossing intersects
        self.assertEqual(r.clearance(outside, crossing, "F.Cu"), 400_000)  # (B, A) order
        self.assertEqual(r.clearance(outside, touching, "F.Cu"), 200_000)  # touching is outside
        self.assertEqual(r.clearance(outside, outside2, "F.Cu"), 200_000)
        self.assertEqual(r.messages, [])
        r.track_width("A", "F.Cu")                                         # no position
        self.assertEqual(len(r.messages), 1)
        self.assertIn("depends on where", r.messages[0][1])

    @unittest.skipUnless(os.path.isdir(DEMOS), "KiCad demos not installed")
    def test_demo_rule_files(self):
        for name in ("vme-wren/vme-wren.kicad_dru",
                     "jetson-agx-thor-baseboard/jetson-agx-thor-baseboard.kicad_dru"):
            with open(os.path.join(DEMOS, name), encoding="utf-8") as f:
                dru = parse_dru(f.read())
            text = " ".join(dru.warnings)
            self.assertTrue(dru.rules, name)
            if "vme" in name:
                self.assertNotIn("intersectsArea", text)           # supported now
                self.assertIn("fromTo", text)
                self.assertIn("diff_pair_uncoupled", text)
                kinds = {c.kind for r in dru.rules for c in r.constraints}
                self.assertTrue({"track_width", "diff_pair_gap"} <= kinds)


if __name__ == "__main__":
    unittest.main()
