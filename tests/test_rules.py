import os
import unittest

from tests import ROOT  # noqa: F401
from autorouter.io.kicad_dru import (ConditionSyntaxError, DruError, ItemView, LayerRequired,
                                     Unsupported, compile_condition, load_dru, parse_dru,
                                     parse_value)
from autorouter.kicad_cli import KicadCliError
from autorouter.io.kicad_pro import parse_project, effective_netclass, pattern_matches
from autorouter.model import Board, CopperLayer, Drill, Pad, Track, Via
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
        self.assertEqual(parse_value("0.02in"), 508_000)
        self.assertEqual(parse_value("0.5 mm"), 500_000)       # unit as its own atom
        # Measured: KiCad rejects the whole file for each of these.
        for v in ("1.5", "500um", "500000nm", "20thou", "20mils", "0.02inch", "0.5MM", "20Mil", "45deg"):
            self.assertIsNone(parse_value(v), v)

    # (condition, nets matched by KiCad) for tracks on nets /A and /B, measured
    # with kicad-cli DRC (10.0.8) one rule at a time; None: KiCad rejects the file.
    MEASURED_CONDITIONS = [
        ("A.NetName == '/A' || A.NetName == '/B' && A.NetName == '/X'", []),    # (a || b) && c
        ("A.NetName == '/X' && A.NetName == '/B' || A.NetName == '/A'", []),    # a && (b || c)
        ("1 || 0 && 0", []), ("0 && 0 || 1", []),
        ("!A.NetName == '/A'", []), ("!(A.NetName == '/A')", ["/B"]),         # (!x) == y
        ("A.NetName == '/A' && !A.NetName == '/B'", []),
        ("!0 + 1 == 2", []), ("1 + !0 + 2 == 1", ["/A", "/B"]),                # !(sum)
        ("1 * !0 + 2 == 0", ["/A", "/B"]), ("!0 == 0 + 1", ["/A", "/B"]), ("!!1 == 1", ["/A", "/B"]),
        ("!0 == 1", ["/A", "/B"]), ("!1 == 0", ["/A", "/B"]), ("! 0 && 0", []), ("! 1 || 1", ["/A", "/B"]),
        ("2 + 3 * 4 == 14", ["/A", "/B"]), ("2 + 3 * 4 == 20", []), ("1 - 2 - 3 == -4", ["/A", "/B"]),
        ("8 / 4 / 2 == 1", ["/A", "/B"]), ("12 / 3 * 2 == 8", ["/A", "/B"]), ("10 - 4 - 3 == 3", ["/A", "/B"]),
        ("2 * 3 + 1 == 7", ["/A", "/B"]), ("1 + 2 * 3 == 7", ["/A", "/B"]), ("-2 * 3 == -6", ["/A", "/B"]),
        ("- 2 + 3 == 1", ["/A", "/B"]), ("2 - -1 == 3", ["/A", "/B"]), ("0.5 == 1/2", ["/A", "/B"]),
        ("1 / 0 == 0", []), ("1. == 1", ["/A", "/B"]), ("1 == 1.0", ["/A", "/B"]),
        ("-0.1mm < 0", ["/A", "/B"]), ("1in == 25.4mm", ["/A", "/B"]), ("1mil == 0.0254mm", ["/A", "/B"]),
        ("1 mm == 1mm", ["/A", "/B"]), ("1mm * 2 == 2mm", ["/A", "/B"]), ("1mm + 1 == 2mm", []),
        ("1mm * 1mm == 1mm", []), ("1mm == 1", []), ("0.5mm < 1", []), ("1deg == 1", ["/A", "/B"]),
        ("1deg == 1mm", []), ("'1mm' == 1mm", []), ("'a' + 'b' == 'ab'", []),
        ("A.NetName", []), ("!A.NetName", ["/A", "/B"]), ("1 < 2 && 3", ["/A", "/B"]),
        ("1 == 1 && !0", ["/A", "/B"]), ("(1 < 2) == (2 < 3)", ["/A", "/B"]),
        ("A.NetName == '/a'", ["/A"]), ("A.NetName == '/?'", ["/A", "/B"]), ("A.NetName == ''", []),
        ("A.NetName == '/*' && A.NetName != '*B'", ["/A"]), ("A.Type == 'track'", ["/A", "/B"]),
        ("3 > 2 > 1", None), ("1 == 1 == 1", None), ("1 < 2 == 1", None), ("A.NetName == '/A' == 1", None),
        ("true", None), ("1mm == 1000um", None), ("1um == 0.001mm", None), ("1nm == 0.000001mm", None),
        ("1thou == 1mil", None), ("1e-3 == 0.001", None), (".5 == 0.5", None),
        ("A.NetName == 'X' &&", None),
        ("A.NetName < 3", None), ("A.NetName >= 0", None), ("'abc' < 1", None), ("'abc' == 0", None),
        ("A.NetName > -1", ["/A", "/B"]), ("A.NetName + 1 == 1", ["/A", "/B"]),
        ("0.1 + 0.2 == 0.3", []), ("1/3 == 0.333333333", []),
    ]

    def test_condition_grammar_matches_kicad(self):
        """Precedence is not C's: || binds tighter than &&, and ! tighter than
        == but looser than +. Every case was measured with kicad-cli."""
        for cond, nets in self.MEASURED_CONDITIONS:
            if nets is None:
                with self.assertRaises(Unsupported, msg=cond):   # ConditionSyntaxError is one too
                    compile_condition(cond)
                continue
            f = compile_condition(cond)
            got = [n for n in ("/A", "/B") if f(ItemView("Track", net=n), None, "F.Cu")]
            self.assertEqual(got, nets, cond)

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
        self.assertEqual(r.lowest_clearance(), 90_000)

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

    def test_hole_clearance_overrides(self):
        """The hole owner's override, and the copper item's unless the hole's
        owner is no copper item (a bare NPTH hole); floored at the board
        minimum (probed)."""
        dru = parse_dru("""(version 1)
(rule "lo" (constraint hole_clearance (min 0.1mm)) (condition "A.NetName == 'LO'"))
(rule "hi" (constraint hole_clearance (min 0.4mm)) (condition "A.NetName == 'HI'"))
""")
        proj = _project([DEFAULT], rules={"min_hole_clearance": 0.25})
        r = Rules(_board(["LO", "HI", "D"]), proj, dru)

        def npth(ovr):
            return Pad("H1", "", "np_thru_hole", None, (0, 0), 0, [], {},
                       local_clearance=ovr, copper_item=False)

        def track(net):
            return Track((0, 0), (1, 0), 1, "F.Cu", net)

        self.assertEqual(r.hole_clearance(track("D"), npth(None), "F.Cu"), 250_000)   # board
        self.assertEqual(r.hole_clearance(track("LO"), npth(None), "F.Cu"), 100_000)  # rule under it
        self.assertEqual(r.hole_clearance(track("D"), npth(400_000), "F.Cu"), 400_000)
        self.assertEqual(r.hole_clearance(track("D"), npth(100_000), "F.Cu"), 250_000)
        self.assertEqual(r.hole_clearance(track("HI"), npth(300_000), "F.Cu"), 300_000)
        copper = Pad("U1", "1", "smd", "HI", (0, 0), 0, ["F.Cu"], {}, local_clearance=300_000)
        self.assertEqual(r.hole_clearance(copper, npth(None), "F.Cu"), 400_000)        # copper's ignored
        # a via's hole is a copper item's: the pad's override counts, even where the via has no copper
        via = Via((0, 0), 600_000, 300_000, ("F.Cu", "B.Cu"), "D", remove_unused_layers=True)
        smd = Pad("U1", "1", "smd", "D", (0, 0), 0, ["F.Cu"], {"F.Cu": None}, local_clearance=300_000)
        self.assertEqual(r.hole_clearance(smd, via, "F.Cu"), 300_000)
        smd.local_clearance = 100_000
        self.assertEqual(r.hole_clearance(smd, via, "F.Cu"), 250_000)                  # floored
        smd.local_clearance = None
        self.assertEqual(r.hole_clearance(smd, via, "F.Cu"), 250_000)

    def test_npth_copper_that_is_no_copper_item(self):
        """An NPTH pad that is no copper item (a circle over a slot, a padstack
        bare on some layers) may have copper; KiCad checks it only through an
        override (probed, drc_probe.npth_suite): the pad's own or its
        footprint's, floored, even when the other pad's is larger; else the
        other pad's own, not floored, and not its footprint's; else nothing,
        and this gives the usual clearance, which the router keeps anyway.
        The other pad's override does not count against its hole. An NPTH
        pad that is a copper item gets the usual clearances."""
        dru = parse_dru('(version 1)\n(rule "r" (constraint clearance (min 0.5mm)) '
                        '(condition "A.NetName == \'R*\'"))\n')
        proj = _project([DEFAULT, {"name": "HV", "priority": 0, "clearance": 0.6}],
                        patterns=[("HV*", "HV")], rules={"min_clearance": 0.15, "min_hole_clearance": 0.25})
        r = Rules(_board(["D", "HV1", "R1"]), proj, dru)

        def npth(own=None, fp=None, item=False):
            return Pad("H1", "", "np_thru_hole", None, (0, 0), 0, ["F.Cu"], {"F.Cu": None},
                       local_clearance=own if own is not None else fp, pad_clearance=own, copper_item=item)

        def smd(own=None, fp=None):
            return Pad("U1", "1", "smd", "D", (0, 0), 0, ["F.Cu"], {"F.Cu": None},
                       local_clearance=own if own is not None else fp, pad_clearance=own)

        def track(net):
            return Track((0, 0), (1, 0), 1, "F.Cu", net)

        via = Via((0, 0), 600_000, 300_000, ("F.Cu", "B.Cu"), "D")
        # (a, b, clearance, KiCad's check or None, why)
        for a, b, want, checked, why in [
                (npth(), track("D"), 200_000, None, "KiCad no check: the usual"),
                (npth(), track("HV1"), 600_000, None, "KiCad no check: the usual"),
                (npth(), track("R1"), 500_000, None, "KiCad no check: the usual"),
                (npth(), via, 200_000, None, "a via: no check either"),
                (npth(350_000), track("HV1"), 350_000, 350_000, "own override"),
                (npth(100_000), track("D"), 150_000, 150_000, "own override floored"),
                (npth(fp=300_000), track("D"), 300_000, 300_000, "own footprint's override"),
                (npth(100_000), via, 150_000, 150_000, "a via: own override floored"),
                (npth(), smd(400_000), 400_000, 400_000, "the SMD pad's override"),
                (npth(), smd(100_000), 100_000, 100_000, "the SMD pad's override, not floored"),
                (smd(100_000), npth(), 100_000, 100_000, "either order"),
                (npth(350_000), smd(400_000), 350_000, 350_000, "own beats a larger one"),
                (smd(400_000), npth(fp=350_000), 350_000, 350_000, "own footprint's beats a larger one"),
                (npth(0, fp=350_000), smd(400_000), 400_000, 400_000, "own 0 hides its footprint's"),
                (npth(), smd(fp=450_000), 450_000, None, "SMD footprint's: KiCad no check; the usual"),
                (npth(), smd(fp=100_000), 150_000, None, "SMD footprint's: the usual, floored"),
                # two NPTH pads that are no copper item: the larger own override, not floored
                (npth(), npth(), 200_000, None, "two: no check"),
                (npth(100_000), npth(), 100_000, 100_000, "two: one's own, not floored"),
                (npth(), npth(100_000), 100_000, 100_000, "two: the other's own, not floored"),
                (npth(350_000), npth(400_000), 400_000, 400_000, "two: the larger"),
                (npth(fp=300_000), npth(), 300_000, None, "two: a footprint's: no check; the usual"),
                (npth(100_000), npth(fp=300_000), 100_000, 100_000, "two: own, not the other's footprint's"),
                # with an NPTH pad that is a copper item, as with any pad
                (npth(item=True), smd(100_000), 150_000, 150_000, "a copper item: floored"),
                (npth(350_000, item=True), smd(400_000), 400_000, 400_000, "a copper item: the larger"),
                (npth(item=True), track("HV1"), 600_000, 600_000, "a copper item: netclass"),
                (npth(100_000), npth(item=True), 150_000, 150_000, "by a copper item: own floored"),
                (npth(), npth(100_000, item=True), 100_000, 100_000, "by a copper item: its own, not floored"),
                (npth(), npth(fp=300_000, item=True), 300_000, None, "by a copper item: its footprint's: no check")]:
            self.assertEqual(r.clearance(a, b, "F.Cu"), want, why)
            self.assertEqual(r.checked_clearance(a, b, "F.Cu"), checked, why)
            self.assertEqual(r.checked_clearance(b, a, "F.Cu"), checked, why + " (B, A)")
        self.assertIsNone(r.npth_copper_clearance(npth()))
        self.assertEqual(r.npth_copper_clearance(npth(100_000)), 150_000)
        self.assertEqual(r.npth_copper_clearance(npth(fp=300_000)), 300_000)
        self.assertIsNone(r.npth_copper_clearance(npth(0, fp=300_000)))      # own 0 hides it
        self.assertEqual(r.hole_clearance(smd(400_000), npth(), "F.Cu"), 250_000)
        self.assertEqual(r.hole_clearance(smd(400_000), npth(item=True), "F.Cu"), 400_000)
        self.assertEqual(r.hole_clearance(track("D"), npth(fp=400_000), "F.Cu"), 400_000)

    def test_plated_hole_where_its_item_has_no_copper(self):
        """KiCad checks the plated hole of a via or thru-hole pad where the
        item has no copper both as copper, at the clearance against the item,
        and as a hole: the larger decides (probed, drc_probe.plated_hole_suite)."""
        dru = parse_dru("""(version 1)
(rule "vt" (constraint clearance (min 0.33mm)) (condition "A.Type == 'Via' && B.Type == 'Track'"))
(rule "r" (constraint clearance (min 0.5mm)) (condition "A.NetName == 'R*'"))
(rule "hx" (constraint hole_clearance (min 0.4mm)) (condition "A.NetName == 'HX*'"))
(rule "hc" (constraint hole_clearance (min 0.1mm)) (condition "A.NetName == 'HC*'"))
""")
        proj = _project([DEFAULT, {"name": "HV", "priority": 0, "clearance": 0.6}],
                        patterns=[("HV*", "HV")], rules={"min_clearance": 0.15, "min_hole_clearance": 0.25})
        r = Rules(_board(["D", "HV1", "R1", "HX1", "HC1"]), proj, dru)
        via = Via((0, 0), 1_200_000, 1_000_000, ("F.Cu", "B.Cu"), "D", remove_unused_layers=True)

        def pth(own=None):
            return Pad("J1", "1", "thru_hole", None, (0, 0), 0, [], {}, drill=Drill(1_000_000, 1_000_000, True),
                       local_clearance=own, pad_clearance=own, remove_unused_layers=True)

        def track(net):
            return Track((0, 0), (1, 0), 1, "B.Cu", net)

        for copper, owner, want, why in [
                (track("D"), via, 330_000, "via-track rule over the hole clearance"),
                (track("R1"), via, 500_000, "a clearance rule"),
                (track("HX1"), via, 400_000, "a hole rule over the copper clearance"),
                (track("HC1"), via, 330_000, "a hole rule under it"),
                (track("D"), pth(), 250_000, "the hole clearance"),
                (track("HV1"), pth(), 600_000, "the netclass"),
                (track("D"), pth(400_000), 400_000, "the pad's override"),
                (track("D"), pth(100_000), 250_000, "a low override: the hole clearance")]:
            self.assertEqual(r.barrel_clearance(copper, owner, "B.Cu"), want, why)
            self.assertEqual(r.barrel_clearance(copper, owner, "B.Cu"),
                             max(r.clearance(copper, owner, "B.Cu"), r.hole_clearance(copper, owner, "B.Cu")))

    def test_lowest_clearances(self):
        """What any pair a router makes can be held to: rules below the board
        minimum count, overrides and netclasses are floored by it."""
        dru = parse_dru("""(version 1)
(rule "c" (constraint clearance (min 0.09mm)) (condition "A.NetName == 'A'"))
(rule "h" (constraint hole_clearance (min 0.12mm)) (condition "A.NetName == 'A'"))
(rule "e" (constraint edge_clearance (min 0.3mm)) (condition "A.NetName == 'A'"))
(rule "hi" (constraint hole_clearance (min 0.6mm)) (condition "A.NetName == 'B'"))
""")
        proj = _project([DEFAULT], rules={"min_clearance": 0.15, "min_hole_clearance": 0.25,
                                          "min_copper_edge_clearance": 0.5})
        r = Rules(_board(["A", "B"]), proj, dru)
        self.assertEqual((r.lowest_clearance(), r.lowest_hole_clearance(), r.lowest_edge_clearance()),
                         (90_000, 120_000, 300_000))
        r = Rules(_board(["A", "B"]), proj, parse_dru("(version 1)\n"))
        self.assertEqual((r.lowest_clearance(), r.lowest_hole_clearance(), r.lowest_edge_clearance()),
                         (200_000, 250_000, 500_000))

    def test_layer_scope_follows_kicad(self):
        """KiCad checks hole size, hole-to-hole and edge clearance without a
        layer: the last matching rule wins whatever layer it names. A via's
        diameter is checked with the rules for F.Cu only (probed)."""
        dru = parse_dru("""(version 1)
(rule "eb" (layer B.Cu) (constraint edge_clearance (min 0.3mm)) (condition "A.NetName == 'EL'"))
(rule "ef" (layer F.Cu) (constraint edge_clearance (min 0.2mm)) (condition "A.NetName == 'EL'"))
(rule "ei" (layer inner) (constraint edge_clearance (min 0.3mm)) (condition "A.NetName == 'EM'"))
(rule "hb" (layer B.Cu) (constraint hole_to_hole (min 0.45mm)) (condition "A.NetName == 'HT'"))
(rule "hf" (layer F.Cu) (constraint hole_to_hole (min 0.35mm)) (condition "A.NetName == 'HT'"))
(rule "sb" (layer B.Cu) (constraint hole_size (min 0.45mm)) (condition "A.NetName == 'HL'"))
(rule "sf" (layer F.Cu) (constraint hole_size (min 0.35mm)) (condition "A.NetName == 'HL'"))
(rule "si" (layer inner) (constraint hole_size (min 0.4mm)) (condition "A.NetName == 'HI'"))
(rule "vi" (layer inner) (constraint via_diameter (min 0.5mm)) (condition "A.NetName == 'VI'"))
(rule "vf" (layer F.Cu) (constraint via_diameter (min 0.5mm)) (condition "A.NetName == 'VF'"))
(rule "vb" (layer B.Cu) (constraint via_diameter (min 0.5mm)) (condition "A.NetName == 'VB'"))
""")
        proj = _project([DEFAULT], rules={"min_copper_edge_clearance": 0.5, "min_hole_to_hole": 0.25,
                                          "min_via_diameter": 0.4, "min_through_hole_diameter": 0.3})
        b = Board("x", 20260206, [CopperLayer(0, "F.Cu", "signal"), CopperLayer(4, "In1.Cu", "signal"),
                                  CopperLayer(6, "In2.Cu", "signal"), CopperLayer(2, "B.Cu", "signal")])
        b.nets = sorted(["EL", "EM", "HT", "HL", "HI", "VI", "VF", "VB", "D"])
        r = Rules(b, proj, dru)
        self.assertEqual(r.edge_clearance(Track((0, 0), (1, 0), 1, "In1.Cu", "EL")), 200_000)
        self.assertEqual(r.edge_clearance(Track((0, 0), (1, 0), 1, "F.Cu", "EM")), 300_000)
        self.assertEqual(r.edge_clearance(Track((0, 0), (1, 0), 1, "F.Cu", "D")), 500_000)
        v = Via((0, 0), 600_000, 300_000, ("F.Cu", "B.Cu"), "HT")
        self.assertEqual(r.hole_to_hole(v, v), 350_000)
        self.assertEqual(r.min_via_drill("HL"), 350_000)
        self.assertEqual(r.min_via_drill("HI"), 400_000)
        self.assertEqual(r.min_via_drill("D"), 300_000)
        self.assertEqual(r.min_via_diameter("VI"), 400_000)
        self.assertEqual(r.min_via_diameter("VF"), 500_000)
        self.assertEqual(r.min_via_diameter("VB"), 400_000)

    def test_via_size(self):
        """A rule's opt, else the netclass size; clamped to the rule's min and
        max (a min may go under the board minimum, a max-only rule keeps the
        board minimum); then widened for the annular ring. A size no via can
        have is reported."""
        dru = parse_dru("""(version 1)
(rule "opt" (constraint via_diameter (opt 0.45mm)) (condition "A.NetName == 'O'"))
(rule "low" (constraint via_diameter (min 0.3mm)) (condition "A.NetName == 'L'"))
(rule "max" (constraint via_diameter (max 0.5mm)) (condition "A.NetName == 'X'"))
(rule "big" (constraint hole_size (min 0.4mm)) (condition "A.NetName == 'B'"))
(rule "bad" (constraint hole_size (max 0.25mm)) (condition "A.NetName == 'Y'"))
""")
        proj = _project([DEFAULT], rules={"min_via_diameter": 0.4, "min_through_hole_diameter": 0.3,
                                          "min_via_annular_width": 0.1})
        r = Rules(_board(["O", "L", "X", "B", "Y", "D"]), proj, dru)
        self.assertEqual(r.via_size("D"), (600_000, 300_000))                 # netclass
        self.assertEqual(r.via_size("O"), (500_000, 300_000))                 # opt, widened for the ring
        self.assertEqual(r.min_via_diameter("L"), 300_000)                    # under the board min
        self.assertEqual(r.min_via_diameter("X"), 400_000)                    # max-only keeps it
        self.assertEqual(r.max_via_diameter("X"), 500_000)
        self.assertEqual(r.via_size("X"), (500_000, 300_000))                 # clamped to the max
        self.assertEqual(r.via_size("B"), (600_000, 400_000))
        self.assertEqual(r.messages, [])
        r.via_size("Y")                                                       # drill max under the min
        self.assertTrue(any("no through via meets the rules" in t for _, t in r.messages), r.messages)

    def test_via_limits_by_via_type(self):
        """Probed on KiCad 10.0.8 for through, blind, buried and micro vias:
        diameter rules are matched on F.Cu whatever layers the via spans,
        drill rules on any layer; a microvia's drill minimum is the board's
        microvia one, its diameter minimum its netclass's microvia size (the
        board's microvia minimum diameter is not checked)."""
        dru = parse_dru("""(version 1)
(rule "front" (layer F.Cu) (constraint via_diameter (min 0.5mm)) (condition "A.NetName == 'F'"))
(rule "inner" (layer inner) (constraint via_diameter (min 0.5mm)) (condition "A.NetName == 'I'"))
(rule "hole_in" (layer inner) (constraint hole_size (min 0.4mm)) (condition "A.NetName == 'H'"))
(rule "micro" (constraint via_diameter (min 0.2mm)) (condition "A.NetName == 'M' && A.isMicroVia()"))
""")
        proj = _project([dict(DEFAULT, microvia_diameter=0.3, microvia_drill=0.15),
                         {"name": "Small", "priority": 0, "microvia_diameter": 0.18}],
                        patterns=[("S", "Small")],
                        rules={"min_via_diameter": 0.4, "min_through_hole_diameter": 0.3,
                               "min_microvia_diameter": 0.25, "min_microvia_drill": 0.1})
        r = Rules(_board(["F", "I", "H", "M", "S", "D"]), proj, dru)
        for vt in ("through", "blind", "buried"):
            self.assertEqual(r.min_via_diameter("F", vt), 500_000, vt)    # F.Cu rule, any via
            self.assertEqual(r.min_via_diameter("I", vt), 400_000, vt)    # inner rule never
            self.assertEqual(r.min_via_drill("H", vt), 400_000, vt)       # any layer
            self.assertEqual(r.min_via_drill("D", vt), 300_000, vt)
        self.assertEqual(r.min_via_diameter("D", "micro"), 300_000)        # netclass microvia size
        self.assertEqual(r.min_via_diameter("S", "micro"), 180_000)        # ... under the board's
        self.assertEqual(r.min_via_diameter("M", "micro"), 200_000)        # a rule wins
        self.assertEqual(r.min_via_diameter("M", "through"), 400_000)      # rule asks for microvias
        self.assertEqual(r.min_via_drill("D", "micro"), 100_000)           # board microvia drill
        self.assertEqual(r.via_size("D", "micro"), (300_000, 150_000))     # netclass microvia sizes

    def test_via_limits_by_span(self):
        """A rule's condition may ask which layers a via is on (probed:
        tests/drc_probe.py HB_*, VE_*). The size queries take the via's span,
        and agree with via_size for that span; without one the via spans
        every layer."""
        dru = parse_dru("""(version 1)
(rule "back" (constraint hole_size (min 0.45mm)) (condition "A.existsOnLayer('B.Cu')"))
(rule "in2" (constraint via_diameter (min 0.9mm) (max 1.2mm)) (condition "A.existsOnLayer('In2.Cu')"))
""")
        proj = _project([DEFAULT], rules={"min_via_diameter": 0.4, "min_through_hole_diameter": 0.3})
        b = Board("x", 20260206, [CopperLayer(0, "F.Cu", "signal", 0), CopperLayer(4, "In1.Cu", "signal", 1),
                                  CopperLayer(6, "In2.Cu", "signal", 2), CopperLayer(2, "B.Cu", "signal", 3)])
        b.nets = ["D"]
        r = Rules(b, proj, dru)
        cases = {("blind", ("F.Cu", "In1.Cu")): (400_000, None, 300_000),
                 ("blind", ("In2.Cu", "B.Cu")): (900_000, 1_200_000, 450_000),
                 ("buried", ("In1.Cu", "In2.Cu")): (900_000, 1_200_000, 300_000),
                 ("through", ("F.Cu", "B.Cu")): (900_000, 1_200_000, 450_000),
                 ("through", None): (900_000, 1_200_000, 450_000)}
        for (vt, span), (dmin, dmax, hmin) in cases.items():
            got = (r.min_via_diameter("D", vt, span), r.max_via_diameter("D", vt, span),
                   r.min_via_drill("D", vt, span))
            self.assertEqual(got, (dmin, dmax, hmin), (vt, span))
            self.assertIsNone(r.max_via_drill("D", vt, span))
            dia, drill = r.via_size("D", vt, span)
            self.assertEqual((dia, drill), (max(600_000, dmin), max(300_000, hmin)), (vt, span))
            self.assertTrue(dmin <= dia and (dmax is None or dia <= dmax) and drill >= hmin, (vt, span))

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

    def _load(self, text, checker):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "b.kicad_dru"), "w", encoding="utf-8") as f:
                f.write(text)
            return load_dru(os.path.join(d, "b.kicad_pcb"), checker=checker)

    def _no_kicad(self, path, text):
        raise KicadCliError("kicad-cli not found")

    def test_kicad_decides_whether_a_rules_file_is_valid(self):
        """KiCad ignores every rule of a file it rejects (kicad-cli's DRC says
        nothing), so a rejected file stops the run; a file KiCad accepts only
        loses the rules the router cannot read, with a warning."""
        broken = '(version 1)\n(rule "a" (constraint clearance (min 1mm)) (condition "A.NetName == \'X\' &&"))\n'
        dru = parse_dru(broken)                      # parsing alone never raises
        self.assertEqual(dru.rules, [])
        self.assertEqual(len(dru.unreadable), 1)
        self.assertIn("'a'", dru.unreadable[0])
        with self.assertRaises(DruError) as cm:
            self._load(broken, lambda p, t: False)
        self.assertIn("KiCad rejects", str(cm.exception))
        self.assertIn("ends too early", str(cm.exception))
        # KiCad accepts it (a construct the router cannot read): warning, rule skipped
        dru = self._load(broken, lambda p, t: True)
        self.assertEqual(dru.rules, [])
        self.assertEqual(len(dru.warnings), 1)
        self.assertIn("KiCad accepts", dru.warnings[0])
        # no kicad-cli: nothing can tell whether KiCad would use it, so stop,
        # whether or not the router reads every rule (same result on every computer)
        for text in (broken, '(version 1)\n(rule "a" (constraint clearance (min 1mm)))\n'):
            with self.assertRaises(DruError) as cm:
                self._load(text, self._no_kicad)
            self.assertIn("could not ask KiCad", str(cm.exception))
        # a file the router reads fully, rejected by KiCad: still stops
        with self.assertRaises(DruError) as cm:
            self._load('(version 1)\n(rule "a" (severity bogus) (constraint clearance (min 1mm)))\n',
                       lambda p, t: False)
        self.assertIn("found nothing wrong", str(cm.exception))
        # a file that does not parse at all stops even if KiCad accepted it
        with self.assertRaises(DruError):
            self._load('(version 1)\n(rule "a" (constraint clearance (min 1mm))))\n', lambda p, t: True)
        # no unit: unreadable (KiCad rejects such a file: measured)
        dru = parse_dru('(version 1)\n(rule "a" (constraint clearance (min 0.5)))\n')
        self.assertEqual((dru.rules, len(dru.unreadable)), ([], 1))
        self.assertEqual(len(parse_dru('(rule "a" (constraint clearance (min 0.5mm)))').unreadable), 1)
        # parses, but uses something we do not support: skipped with a warning
        dru = parse_dru('(version 1)\n(rule "a" (constraint clearance (min 1mm)) '
                        '(condition "A.isPlated() && A.fancyNew()"))\n')
        self.assertEqual((dru.rules, dru.unreadable, len(dru.warnings)), ([], [], 1))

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
(rule "cmp" (constraint clearance (min 0.4mm)) (condition "A.hasNetclass()"))""")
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
