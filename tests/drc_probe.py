"""DRC clearance probe (tests only; needs KiCad's Python and kicad-cli).

For each pair of items, our Rules.clearance(a, b, layer) gives c. The pair is
built twice with pcbnew: once with the copper exactly c apart, once 1 um
closer. KiCad's own DRC must then report no clearance violation for the first
and exactly one for the second. That pins c to KiCad's value within 1 um, in
both directions: a c that is too small fails the first board, one that is too
large fails the second.

A suite is a project (netclasses, board rules), a rules file and a list of
pairs. Pairs: track-track, via-track, pad-track (with pad or footprint
clearance overrides) and track-zone (zone fill drawn by hand, DRC without
refill), on outer and inner layers, optionally inside a named rule area.
"""

from __future__ import annotations

import json
import os
import warnings
from dataclasses import dataclass, field
from typing import Optional

MM = 1_000_000
PITCH_X, PITCH_Y = 12 * MM, 9 * MM
LENGTH = 5 * MM


@dataclass
class Pair:
    kind: str                      # tt / vt / pt / tz
    layer: str                     # layer the clearance is measured on
    net_a: str
    net_b: str
    width_a: int = 200_000         # track A width, via size, pad height, -
    width_b: int = 200_000         # track B width (B is always a track, except tz: A is)
    pad_clearance: Optional[int] = None
    fp_clearance: Optional[int] = None
    zone_clearance: int = 0
    area: Optional[str] = None     # rule area name around the pair
    note: str = ""


@dataclass
class Suite:
    name: str
    project: dict
    dru: str
    pairs: list[Pair]
    nets: list[str] = field(default_factory=list)


@dataclass
class Result:
    pair: Pair
    clearance: int                 # ours
    at: int                        # KiCad clearance violations with gap == clearance
    under: int                     # ... with gap == clearance - 1 um
    others: list = field(default_factory=list)


def _pcbnew():
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        import pcbnew  # type: ignore
    return pcbnew


def build(suite: Suite, gaps: list[int], path: str) -> list[tuple[str, str]]:
    """Write the board with pair k's copper gaps[k] apart; return the uuids
    (a, b) of each pair."""
    pcbnew = _pcbnew()

    def V(x, y):
        return pcbnew.VECTOR2I(int(x), int(y))

    b = pcbnew.BOARD()
    b.SetCopperLayerCount(4)
    nets = {}
    for n in sorted({p.net_a for p in suite.pairs} | {p.net_b for p in suite.pairs} | set(suite.nets)):
        ni = pcbnew.NETINFO_ITEM(b, n)
        b.Add(ni)
        nets[n] = ni
    lid = {"F.Cu": pcbnew.F_Cu, "In1.Cu": pcbnew.In1_Cu, "In2.Cu": pcbnew.In2_Cu, "B.Cu": pcbnew.B_Cu}

    def track(a, c, layer, net, w):
        t = pcbnew.PCB_TRACK(b)
        t.SetStart(V(*a))
        t.SetEnd(V(*c))
        t.SetLayer(lid[layer])
        t.SetWidth(int(w))
        t.SetNet(nets[net])
        b.Add(t)
        return t

    rows = (len(suite.pairs) + 5) // 6
    w, h = 6 * PITCH_X + 10 * MM, rows * PITCH_Y + 10 * MM
    for (x0, y0), (x1, y1) in (((0, 0), (w, 0)), ((w, 0), (w, h)), ((w, h), (0, h)), ((0, h), (0, 0))):
        e = pcbnew.PCB_SHAPE(b, pcbnew.SHAPE_T_SEGMENT)
        e.SetLayer(pcbnew.Edge_Cuts)
        e.SetStart(V(x0, y0))
        e.SetEnd(V(x1, y1))
        e.SetWidth(100_000)
        b.Add(e)

    uuids = []
    for k, (p, gap) in enumerate(zip(suite.pairs, gaps)):
        x = 5 * MM + (k % 6) * PITCH_X
        y = 5 * MM + (k // 6) * PITCH_Y
        if p.area:
            z = pcbnew.ZONE(b)
            z.SetIsRuleArea(True)
            z.SetZoneName(p.area)
            z.SetLayerSet(pcbnew.LSET.AllCuMask())
            for f in ("SetDoNotAllowTracks", "SetDoNotAllowVias", "SetDoNotAllowPads",
                      "SetDoNotAllowZoneFills", "SetDoNotAllowFootprints"):
                getattr(z, f)(False)
            ol = z.Outline()
            ol.NewOutline()
            for qx, qy in ((x - 2 * MM, y - 3 * MM), (x + LENGTH + 2 * MM, y - 3 * MM),
                           (x + LENGTH + 2 * MM, y + 5 * MM), (x - 2 * MM, y + 5 * MM)):
                ol.Append(int(qx), int(qy))
            b.Add(z)
        if p.kind == "tt":
            a = track((x, y), (x + LENGTH, y), p.layer, p.net_a, p.width_a)
            off = p.width_a // 2 + gap + p.width_b // 2
        elif p.kind == "vt":
            a = pcbnew.PCB_VIA(b)
            a.SetPosition(V(x + LENGTH // 2, y))
            a.SetLayerPair(pcbnew.F_Cu, pcbnew.B_Cu)
            a.SetWidth(int(p.width_a))
            a.SetDrill(int(p.width_a // 2))
            a.SetNet(nets[p.net_a])
            a.Padstack().SetUnconnectedLayerMode(pcbnew.UNCONNECTED_LAYER_MODE_KEEP_ALL)
            b.Add(a)
            off = p.width_a // 2 + gap + p.width_b // 2
        elif p.kind == "pt":
            fp = pcbnew.FOOTPRINT(b)
            fp.SetReference(f"P{k}")
            fp.SetPosition(V(x + LENGTH // 2, y))
            b.Add(fp)
            if p.fp_clearance is not None:
                fp.SetLocalClearance(int(p.fp_clearance))
            a = pcbnew.PAD(fp)
            a.SetNumber("1")
            a.SetShape(pcbnew.PAD_SHAPE_RECT)
            a.SetSize(V(2 * MM, p.width_a))
            if p.layer == "F.Cu":
                a.SetAttribute(pcbnew.PAD_ATTRIB_SMD)
                a.SetLayerSet(a.SMDMask())
            else:
                a.SetAttribute(pcbnew.PAD_ATTRIB_PTH)
                a.SetDrillSize(V(300_000, 300_000))
                a.SetLayerSet(a.PTHMask())
                a.Padstack().SetUnconnectedLayerMode(pcbnew.UNCONNECTED_LAYER_MODE_KEEP_ALL)
            fp.Add(a)
            a.SetFPRelativePosition(V(0, 0))
            a.SetNet(nets[p.net_a])
            if p.pad_clearance is not None:
                a.SetLocalClearance(int(p.pad_clearance))
            off = p.width_a // 2 + gap + p.width_b // 2
        elif p.kind == "tz":
            a = track((x, y), (x + LENGTH, y), p.layer, p.net_a, p.width_a)
            top = y + p.width_a // 2 + gap
            z = pcbnew.ZONE(b)
            z.SetLayer(lid[p.layer])
            z.SetNet(nets[p.net_b])
            z.SetLocalClearance(int(p.zone_clearance))
            z.SetMinThickness(100_000)
            rect = ((x - MM, top), (x + LENGTH + MM, top), (x + LENGTH + MM, top + 2 * MM),
                    (x - MM, top + 2 * MM))
            ol = z.Outline()
            ol.NewOutline()
            for q in rect:
                ol.Append(int(q[0]), int(q[1]))
            fill = pcbnew.SHAPE_POLY_SET()
            fill.NewOutline()
            for q in rect:
                fill.Append(int(q[0]), int(q[1]))
            b.Add(z)
            z.SetFilledPolysList(lid[p.layer], fill)
            z.SetIsFilled(True)
            z.SetNeedRefill(False)
            uuids.append((a.m_Uuid.AsString(), z.m_Uuid.AsString()))
            continue
        else:
            raise ValueError(p.kind)
        t = track((x - MM, y + off), (x + LENGTH + MM, y + off), p.layer, p.net_b, p.width_b)
        uuids.append((a.m_Uuid.AsString(), t.m_Uuid.AsString()))

    pcbnew.SaveBoard(path, b)
    stem = os.path.splitext(path)[0]
    with open(stem + ".kicad_pro", "w", encoding="utf-8") as f:     # SaveBoard may have written one
        json.dump(suite.project, f, indent=2)
    with open(stem + ".kicad_dru", "w", encoding="utf-8") as f:
        f.write(suite.dru)
    return uuids


def our_clearances(path: str, uuids, suite: Suite) -> list[int]:
    from autorouter.io.kicad_dru import load_dru
    from autorouter.io.kicad_pcb import load_board
    from autorouter.io.kicad_pro import load_project
    from autorouter.rules import Rules
    board = load_board(path)
    rules = Rules(board, load_project(path), load_dru(path))
    by_uuid = {it.uuid: it for it in [*board.tracks, *board.vias, *board.pads, *board.zones]}
    return [rules.clearance(by_uuid[a], by_uuid[b], p.layer) for (a, b), p in zip(uuids, suite.pairs)]


def kicad_violations(path: str, uuids) -> tuple[list[int], list]:
    from autorouter.kicad_cli import drc
    report = drc(path, os.path.splitext(path)[0] + "-drc.json", refill_zones=False)
    pair_of = {}
    for k, (a, b) in enumerate(uuids):
        pair_of[a] = pair_of[b] = k
    counts = [0] * len(uuids)
    others = []
    for v in report.get("violations", []):
        ks = {pair_of.get(it.get("uuid")) for it in v.get("items", [])} - {None}
        if v.get("type") == "clearance" and len(ks) == 1:
            counts[ks.pop()] += 1
        elif v.get("type") == "clearance":
            others.append(v)
    return counts, others


def run(suite: Suite, workdir: str) -> list[Result]:
    os.makedirs(workdir, exist_ok=True)

    def path(tag):
        d = os.path.join(workdir, tag)
        os.makedirs(d, exist_ok=True)
        return os.path.join(d, "probe.kicad_pcb")

    base = path("base")
    uuids = build(suite, [MM] * len(suite.pairs), base)
    cs = our_clearances(base, uuids, suite)
    at_path, under_path = path("at"), path("under")
    at_u = build(suite, cs, at_path)
    under_u = build(suite, [c - 1000 for c in cs], under_path)
    # our view of the built boards must not change with the gap (area membership)
    assert our_clearances(at_path, at_u, suite) == cs
    at, o1 = kicad_violations(at_path, at_u)
    under, o2 = kicad_violations(under_path, under_u)
    return [Result(p, c, a, u, o1 + o2) for p, c, a, u in zip(suite.pairs, cs, at, under)]


# ----------------------------------------------------------------- suites

FULL = {"clearance": 0.2, "track_width": 0.2, "via_diameter": 0.6, "via_drill": 0.3,
        "microvia_diameter": 0.3, "microvia_drill": 0.1, "diff_pair_width": 0.2,
        "diff_pair_gap": 0.25, "diff_pair_via_gap": 0.25, "wire_width": 6, "bus_width": 12}


def synthetic_suite() -> Suite:
    project = {
        "board": {"design_settings": {"rules": {"min_clearance": 0.15}}},
        "net_settings": {
            "classes": [dict(FULL, name="Default", priority=2147483647),
                        {"name": "HV", "priority": 0, "clearance": 0.6},
                        {"name": "Fine", "priority": 1, "clearance": 0.12},
                        {"name": "Tiny", "priority": 3, "clearance": 0.1}],
            "netclass_patterns": [{"netclass": "HV", "pattern": "HV*"},
                                  {"netclass": "Fine", "pattern": "F_*"},
                                  {"netclass": "Tiny", "pattern": "T_*"}],
            "netclass_assignments": {"BOTH": ["Fine", "HV"]},
        },
        "meta": {"filename": "probe.kicad_pro", "version": 3},
    }
    dru = """(version 1)
# later rules win
(rule "hv_inner" (layer inner) (constraint clearance (min 0.8mm)) (condition "A.NetClass == 'HV'"))
(rule "via_track" (constraint clearance (min 0.33mm)) (condition "A.Type == 'Via' && B.Type == 'Track'"))
(rule "fine_pair" (constraint clearance (min 0.09mm)) (condition "A.NetClass == 'Fine' && B.NetClass == 'Fine'"))
(rule "late" (constraint clearance (min 0.27mm)) (condition "A.NetName == 'S_LATE*'"))
(rule "later" (constraint clearance (min 0.31mm)) (condition "A.NetName == 'S_LATE1'"))
(rule "in_area" (constraint clearance (min 0.42mm)) (condition "A.intersectsArea('probe_area')"))
"""
    P = Pair
    pairs = [
        P("tt", "F.Cu", "D1", "D2", note="netclass Default"),
        P("tt", "In1.Cu", "D3", "D4", note="netclass Default, inner"),
        P("tt", "F.Cu", "HV1", "D5", note="HV netclass (pattern)"),
        P("tt", "In1.Cu", "HV2", "D6", note="layer-scoped rule (inner)"),
        P("tt", "F.Cu", "F_1", "F_2", note="rule below the board minimum"),
        P("tt", "F.Cu", "F_3", "D7", note="max of own clearances"),
        P("tt", "F.Cu", "T_1", "T_2", note="netclasses below the board minimum"),
        P("tt", "F.Cu", "F_4", "T_3", note="custom rule, one side below the minimum"),
        P("tt", "F.Cu", "BOTH", "D8", note="net in two classes"),
        P("vt", "F.Cu", "D9", "D10", width_a=600_000, note="via-track type rule"),
        P("vt", "In1.Cu", "D11", "D12", width_a=600_000, note="via-track rule, inner"),
        P("pt", "F.Cu", "D13", "D14", width_a=1_000_000, pad_clearance=450_000, note="pad override"),
        P("pt", "In1.Cu", "D15", "D16", width_a=1_000_000, fp_clearance=350_000,
          note="footprint override, THT pad inner"),
        P("tt", "F.Cu", "S_LATE1", "D17", note="last matching rule wins"),
        P("tt", "F.Cu", "D18", "D19", area="probe_area", note="intersectsArea"),
        P("tz", "F.Cu", "D20", "D21", zone_clearance=100_000, note="track to zone fill"),
        P("tz", "In1.Cu", "HV3", "D22", zone_clearance=100_000, note="HV track to zone, inner"),
        P("tz", "F.Cu", "D23", "D24", zone_clearance=300_000, note="zone local clearance"),
    ]
    return Suite("synthetic", project, dru, pairs)


def demo_suite(name: str, demos: str) -> Suite:
    """A suite on a shipped demo's netclasses and rules file."""
    d = {"vme": "vme-wren", "jetson": "jetson-agx-thor-baseboard"}[name]
    with open(os.path.join(demos, d, d + ".kicad_pro"), encoding="utf-8") as f:
        pro = json.load(f)
    with open(os.path.join(demos, d, d + ".kicad_dru"), encoding="utf-8") as f:
        dru = f.read()
    ns = pro.setdefault("net_settings", {})
    P = Pair
    if name == "vme":
        ns["netclass_assignments"] = {}
        pairs = [
            P("tt", "F.Cu", "N1", "N2", note="Default below the board minimum"),
            P("tt", "F.Cu", "X_VMEPX.A1", "N3", width_a=150_000, note="VMEPX by pattern"),
            P("tt", "In1.Cu", "/FP_IO_7", "N4", width_a=100_000, note="zse_50r by pattern, inner"),
            P("tt", "F.Cu", "X_VMEPX.A2", "N5", area="underFPGA", note="clearance rule under the FPGA"),
            P("tt", "In1.Cu", "X_VMEPX.A3", "N6", area="underDDR", note="... under the DDR, inner"),
            P("vt", "F.Cu", "X_VMEPX.A4", "N7", width_a=600_000, area="underFPGA", note="via under FPGA"),
            P("pt", "F.Cu", "X_VMEPX.A5", "N8", width_a=1_000_000, area="underFPGA",
              note="pad under FPGA"),
            P("vt", "In1.Cu", "X_VMEPX.A6", "N9", width_a=600_000, note="via, VMEPX, inner"),
        ]
    else:
        ns["netclass_assignments"] = {"PCIE_TX0_P": ["85Ohm-diff_PCIE"], "PCIE_TX0_N": ["85Ohm-diff_PCIE"],
                                      "CSI0_D0_P": ["90Ohm-diff_CSI"], "USB2_D_P": ["90Ohm-diff_USB_2.0"],
                                      "USB3_TX_P": ["85Ohm-diff_USB_SS"]}
        pairs = [
            P("tt", "F.Cu", "N1", "N2", note="Default"),
            P("tt", "F.Cu", "PCIE_TX0_P", "N3", note="diff class (no own clearance)"),
            P("tt", "In1.Cu", "CSI0_D0_P", "N4", note="diff class, inner"),
            P("tz", "F.Cu", "PCIE_TX0_N", "GND", zone_clearance=100_000, note="hs_zone_clearance 1 mm"),
            P("tz", "In1.Cu", "CSI0_D0_P", "GND2", zone_clearance=100_000, note="... inner"),
            P("tz", "F.Cu", "USB2_D_P", "GND3", zone_clearance=100_000, note="USB excluded by name"),
            P("tz", "F.Cu", "USB3_TX_P", "GND4", zone_clearance=100_000, note="USB SS excluded too"),
            P("tz", "F.Cu", "N5", "GND5", zone_clearance=100_000, note="not a diff class"),
        ]
    pro.setdefault("meta", {})["filename"] = "probe.kicad_pro"
    return Suite(name, pro, dru, pairs)
