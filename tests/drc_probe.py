"""DRC probe of minimum values (tests only; needs KiCad's Python and kicad-cli).

For each case our Rules gives a minimum c (a clearance, or a track width). The
case is built twice with pcbnew: once exactly at c, once 1 um under it. KiCad's
own DRC must then report no violation of the case's type for the first and
exactly one for the second. That pins c to KiCad's value within 1 um, in both
directions: a c that is too small fails the first board, one that is too
large fails the second.

A suite is a project (netclasses, board rules), a rules file and a list of
cases ("pairs"). Kinds, with the DRC violation type each one probes:
  tt  track-track                       clearance
  vt  via-track                         clearance
  pt  pad-track (pad/footprint override) clearance
  tz  track-zone (fill drawn by hand)   clearance
  ht  NPTH hole-track (pad/fp override) hole_clearance
  hp  NPTH hole - SMD pad (overrides)   hole_clearance
  hh  via hole - via hole, same net     hole_to_hole
  te  track - board edge cut-out        copper_edge_clearance
  pe  pad - board edge cut-out          copper_edge_clearance
  tw  one track, width = c              track_width
  vp  pad (with override) - via         clearance
  vhp pad copper - via hole, the via has no copper (removes unused layers)
                                        hole_clearance
  vd  one via, diameter = c (its minimum) via_diameter
  vh  one via, drill = c (its minimum)  drill_out_of_range
  vdx one via, diameter = c (its maximum) via_diameter
  vhx one via, drill = c (its maximum)  drill_out_of_range
on outer and inner layers, optionally inside a named rule area. For the
maximum kinds the second board is 1 um over c instead of under it.

KiCad reports a pair once per layer the two items share, and some pairs (a via
hole by an SMD pad) twice; such cases set expect=None, "at least one". A case
with expect=0 records a check KiCad does not make at all.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from typing import Optional

MM = 1_000_000
PITCH_X, PITCH_Y = 12 * MM, 9 * MM
LENGTH = 5 * MM


@dataclass
class Pair:
    kind: str                      # see the module docstring
    layer: str                     # layer the clearance is measured on
    net_a: str
    net_b: str
    width_a: int = 200_000         # track A width, via size, pad height, NPTH drill
    width_b: int = 200_000         # track B width (B is a track, except tz: A is; vp, vhp:
                                   # B is a via of this size, drilled to half of it)
    pad_clearance: Optional[int] = None
    fp_clearance: Optional[int] = None
    pad_clearance_b: Optional[int] = None   # hp: the SMD pad's override
    zone_clearance: int = 0
    area: Optional[str] = None     # rule area name around the pair
    note: str = ""
    expect: Optional[int] = 1      # KiCad violations 1 um past c; None: at least one
    npth_ring: int = 0             # ht, hp: copper ring around the NPTH hole (0: bare hole)


VIOLATION = {"tt": "clearance", "vt": "clearance", "pt": "clearance", "tz": "clearance",
             "ht": "hole_clearance", "hp": "hole_clearance", "hh": "hole_to_hole", "te": "copper_edge_clearance",
             "pe": "copper_edge_clearance",
             "tw": "track_width", "vp": "clearance", "vhp": "hole_clearance",
             "vd": "via_diameter", "vh": "drill_out_of_range",
             "vdx": "via_diameter", "vhx": "drill_out_of_range"}
MAX_KINDS = {"vdx", "vhx"}           # c is a maximum: probe 1 um over it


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
    clearance: int                 # ours (a clearance, or a width for tw)
    at: int                        # KiCad violations of the pair's type with gap == clearance
    under: int                     # ... with gap == clearance - 1 um
    others: list = field(default_factory=list)


def _pcbnew():
    from tests.kicad_python import import_pcbnew
    return import_pcbnew()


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

    def via(x, y, net, size, drill, mode=None):
        v = pcbnew.PCB_VIA(b)
        v.SetPosition(V(x, y))
        v.SetLayerPair(pcbnew.F_Cu, pcbnew.B_Cu)
        v.SetWidth(int(size))
        v.SetDrill(int(drill))
        v.SetNet(nets[net])
        v.Padstack().SetUnconnectedLayerMode(
            pcbnew.UNCONNECTED_LAYER_MODE_KEEP_ALL if mode is None else mode)
        b.Add(v)
        return v

    def pad(k, p, x, y):
        """A 2 mm x width_a rectangular pad: SMD on F.Cu, else a keep-all PTH."""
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
        return a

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
        elif p.kind in ("ht", "hp"):
            fp = pcbnew.FOOTPRINT(b)
            fp.SetReference(f"H{k}")
            fp.SetPosition(V(x + LENGTH // 2, y))
            b.Add(fp)
            if p.fp_clearance is not None:
                fp.SetLocalClearance(int(p.fp_clearance))
            a = pcbnew.PAD(fp)
            a.SetNumber("")
            a.SetShape(pcbnew.PAD_SHAPE_CIRCLE)
            a.SetAttribute(pcbnew.PAD_ATTRIB_NPTH)
            a.SetSize(V(p.width_a + 2 * p.npth_ring, p.width_a + 2 * p.npth_ring))
            a.SetDrillSize(V(p.width_a, p.width_a))
            a.SetLayerSet(a.UnplatedHoleMask())
            fp.Add(a)
            a.SetFPRelativePosition(V(0, 0))
            if p.pad_clearance is not None:
                a.SetLocalClearance(int(p.pad_clearance))
            off = p.width_a // 2 + gap + p.width_b // 2
            if p.kind == "hp":
                q = pad(k + 1000, Pair("pt", p.layer, p.net_b, p.net_b, width_a=p.width_b,
                                       pad_clearance=p.pad_clearance_b), x, y + off)
                uuids.append((a.m_Uuid.AsString(), q.m_Uuid.AsString()))
                continue
        elif p.kind == "hh":
            vias = []
            for cx in (x + LENGTH // 2, x + LENGTH // 2 + p.width_a // 4 + gap + p.width_b // 4):
                v = pcbnew.PCB_VIA(b)
                v.SetPosition(V(cx, y))
                v.SetLayerPair(pcbnew.F_Cu, pcbnew.B_Cu)
                w = p.width_a if not vias else p.width_b
                v.SetWidth(int(w))
                v.SetDrill(int(w // 2))
                v.SetNet(nets[p.net_a])
                v.Padstack().SetUnconnectedLayerMode(pcbnew.UNCONNECTED_LAYER_MODE_KEEP_ALL)
                b.Add(v)
                vias.append(v)
            uuids.append((vias[0].m_Uuid.AsString(), vias[1].m_Uuid.AsString()))
            continue
        elif p.kind in ("te", "pe"):
            if p.kind == "te":
                a = track((x, y), (x + LENGTH, y), p.layer, p.net_a, p.width_a)
            else:
                a = pad(k, p, x, y)
            top = y + p.width_a // 2 + gap
            pts = ((x - MM, top), (x + LENGTH + MM, top), (x + LENGTH + MM, top + 2 * MM),
                   (x - MM, top + 2 * MM))
            for q0, q1 in zip(pts, pts[1:] + pts[:1]):
                e = pcbnew.PCB_SHAPE(b, pcbnew.SHAPE_T_SEGMENT)
                e.SetLayer(pcbnew.Edge_Cuts)
                e.SetStart(V(*q0))
                e.SetEnd(V(*q1))
                e.SetWidth(50_000)
                b.Add(e)
            uuids.append((a.m_Uuid.AsString(), a.m_Uuid.AsString()))
            continue
        elif p.kind == "tw":
            a = track((x, y), (x + LENGTH, y), p.layer, p.net_a, gap)
            uuids.append((a.m_Uuid.AsString(), a.m_Uuid.AsString()))
            continue
        elif p.kind == "pt":
            a = pad(k, p, x, y)
            off = p.width_a // 2 + gap + p.width_b // 2
        elif p.kind in ("vp", "vhp"):
            a = pad(k, p, x, y)
            if p.kind == "vp":
                q = via(x + LENGTH // 2, y + p.width_a // 2 + gap + p.width_b // 2, p.net_b,
                        p.width_b, p.width_b // 2)
            else:
                q = via(x + LENGTH // 2, y + p.width_a // 2 + gap + p.width_b // 4, p.net_b,
                        p.width_b, p.width_b // 2, pcbnew.UNCONNECTED_LAYER_MODE_REMOVE_ALL)
            uuids.append((a.m_Uuid.AsString(), q.m_Uuid.AsString()))
            continue
        elif p.kind in ("vd", "vdx"):
            a = via(x + LENGTH // 2, y, p.net_a, gap, p.width_b)
            uuids.append((a.m_Uuid.AsString(), a.m_Uuid.AsString()))
            continue
        elif p.kind in ("vh", "vhx"):
            a = via(x + LENGTH // 2, y, p.net_a, p.width_a, gap)
            uuids.append((a.m_Uuid.AsString(), a.m_Uuid.AsString()))
            continue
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
    out = []
    for (a, b), p in zip(uuids, suite.pairs):
        A, B = by_uuid[a], by_uuid[b]
        if p.kind in ("ht", "hp"):
            out.append(rules.hole_clearance(B, A, p.layer))
        elif p.kind == "vhp":
            out.append(rules.hole_clearance(A, B, p.layer))
        elif p.kind == "vd":
            out.append(rules.min_via_diameter(A.net))
        elif p.kind == "vh":
            out.append(rules.min_via_drill(A.net))
        elif p.kind == "vdx":
            out.append(rules.max_via_diameter(A.net))
        elif p.kind == "vhx":
            out.append(rules.max_via_drill(A.net))
        elif p.kind == "hh":
            out.append(rules.hole_to_hole(A, B))
        elif p.kind in ("te", "pe"):
            out.append(rules.edge_clearance(A, p.layer))
        elif p.kind == "tw":
            out.append(rules.min_track_width(A.net, p.layer))
        else:
            out.append(rules.clearance(A, B, p.layer))
    return out


def kicad_violations(path: str, uuids, pairs) -> tuple[list[int], list]:
    """Per pair, KiCad's violations of the pair's type; plus the violations of
    a probed type between items of different pairs."""
    from autorouter.kicad_cli import drc
    report = drc(path, os.path.splitext(path)[0] + "-drc.json", refill_zones=False)
    pair_of = {}
    for k, (a, b) in enumerate(uuids):
        pair_of[a] = pair_of[b] = k
    probed = set(VIOLATION.values())
    counts = [0] * len(uuids)
    others = []
    for v in report.get("violations", []):
        ks = {pair_of.get(it.get("uuid")) for it in v.get("items", [])} - {None}
        if v.get("type") not in probed or not ks:
            continue
        if len(ks) > 1:
            others.append(v)
            continue
        k = next(iter(ks))
        if v.get("type") == VIOLATION[pairs[k].kind]:
            counts[k] += 1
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
    under_u = build(suite, [c + 1000 if p.kind in MAX_KINDS else c - 1000
                            for p, c in zip(suite.pairs, cs)], under_path)
    # our view of the built boards must not change with the gap (area membership)
    assert our_clearances(at_path, at_u, suite) == cs
    at, o1 = kicad_violations(at_path, at_u, suite.pairs)
    under, o2 = kicad_violations(under_path, under_u, suite.pairs)
    return [Result(p, c, a, u, o1 + o2) for p, c, a, u in zip(suite.pairs, cs, at, under)]


# ----------------------------------------------------------------- suites

FULL = {"clearance": 0.2, "track_width": 0.2, "via_diameter": 0.6, "via_drill": 0.3,
        "microvia_diameter": 0.3, "microvia_drill": 0.1, "diff_pair_width": 0.2,
        "diff_pair_gap": 0.25, "diff_pair_via_gap": 0.25, "wire_width": 6, "bus_width": 12}


def synthetic_suite() -> Suite:
    project = {
        "board": {"design_settings": {"rules": {
            "min_clearance": 0.15, "min_track_width": 0.2, "min_hole_clearance": 0.25,
            "min_copper_edge_clearance": 0.5, "min_hole_to_hole": 0.25,
            "min_via_diameter": 0.4, "min_through_hole_diameter": 0.3,
            "min_via_annular_width": 0.05}}},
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
(rule "ovr" (constraint clearance (min 0.2mm)) (condition "A.NetName == 'O_*'"))
(rule "trk_r" (constraint clearance (min 0.5mm)) (condition "A.NetName == 'R_*'"))
(rule "tw_low" (constraint track_width (min 0.1mm)) (condition "A.NetName == 'W_*'"))
(rule "hc_low" (constraint hole_clearance (min 0.1mm)) (condition "A.NetName == 'HC_*'"))
(rule "hc_high" (constraint hole_clearance (min 0.4mm)) (condition "A.NetName == 'HX_*'"))
(rule "ec_low" (constraint edge_clearance (min 0.2mm)) (condition "A.NetName == 'E_*'"))
(rule "hh_low" (constraint hole_to_hole (min 0.1mm)) (condition "A.NetName == 'HH_*'"))
(rule "vd_low" (constraint via_diameter (min 0.3mm)) (condition "A.NetName == 'VD_*'"))
(rule "vd_inner" (layer inner) (constraint via_diameter (min 0.5mm)) (condition "A.NetName == 'VI_*'"))
(rule "vd_front" (layer F.Cu) (constraint via_diameter (min 0.5mm)) (condition "A.NetName == 'VF_*'"))
(rule "vd_back" (layer B.Cu) (constraint via_diameter (min 0.5mm)) (condition "A.NetName == 'VB_*'"))
(rule "vd_max" (constraint via_diameter (max 0.8mm)) (condition "A.NetName == 'VX_*'"))
(rule "vh_low" (constraint hole_size (min 0.2mm)) (condition "A.NetName == 'VH_*'"))
(rule "vh_inner" (layer inner) (constraint hole_size (min 0.4mm)) (condition "A.NetName == 'HI_*'"))
(rule "vh_back" (layer B.Cu) (constraint hole_size (min 0.45mm)) (condition "A.NetName == 'HL_*'"))
(rule "vh_front" (layer F.Cu) (constraint hole_size (min 0.35mm)) (condition "A.NetName == 'HL_*'"))
(rule "vh_max" (constraint hole_size (max 0.5mm)) (condition "A.NetName == 'VY_*'"))
(rule "hh_back" (layer B.Cu) (constraint hole_to_hole (min 0.45mm)) (condition "A.NetName == 'HT_*'"))
(rule "hh_front" (layer F.Cu) (constraint hole_to_hole (min 0.35mm)) (condition "A.NetName == 'HT_*'"))
(rule "ec_back" (layer B.Cu) (constraint edge_clearance (min 0.3mm)) (condition "A.NetName == 'EL_*'"))
(rule "ec_front" (layer F.Cu) (constraint edge_clearance (min 0.2mm)) (condition "A.NetName == 'EL_*'"))
(rule "ec_inner" (layer inner) (constraint edge_clearance (min 0.3mm)) (condition "A.NetName == 'EM_*'"))
(rule "hc_inner" (layer inner) (constraint hole_clearance (min 0.35mm)) (condition "A.NetName == 'HQ_*'"))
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
        # pad / footprint overrides beat netclasses and custom rules, floored at the board minimum
        P("pt", "F.Cu", "O_1", "D25", width_a=MM, pad_clearance=450_000, note="pad override over a rule"),
        P("pt", "F.Cu", "O_2", "D26", width_a=MM, fp_clearance=450_000, note="footprint override over a rule"),
        P("pt", "F.Cu", "D27", "HV4", width_a=MM, pad_clearance=160_000, note="override under the netclass"),
        P("pt", "F.Cu", "D28", "D29", width_a=MM, pad_clearance=100_000, note="override under the board min"),
        P("pt", "F.Cu", "D30", "R_1", width_a=MM, pad_clearance=250_000, note="override vs a rule on the track"),
        P("pt", "F.Cu", "D31", "HV5", width_a=MM, pad_clearance=0, note="override 0 is none"),
        P("pt", "F.Cu", "D32", "HV6", width_a=MM, pad_clearance=0, fp_clearance=400_000,
          note="pad 0 hides the footprint's"),
        P("pt", "In1.Cu", "O_3", "D33", width_a=MM, fp_clearance=350_000, note="fp override, THT inner"),
        # hole clearance: the hole owner's override, else a rule (may go under the board min)
        P("ht", "F.Cu", "", "D34", width_a=MM, note="hole: board minimum"),
        P("ht", "F.Cu", "", "D35", width_a=MM, pad_clearance=400_000, note="hole: NPTH override"),
        P("ht", "F.Cu", "", "D36", width_a=MM, pad_clearance=100_000, note="hole: override floored"),
        P("ht", "F.Cu", "", "HC_1", width_a=MM, note="hole: rule under the board min"),
        P("ht", "F.Cu", "", "HX_1", width_a=MM, pad_clearance=300_000, note="hole: override over a rule"),
        P("ht", "F.Cu", "", "HV7", width_a=MM, note="hole: netclass plays no part"),
        P("ht", "In1.Cu", "", "D37", width_a=MM, fp_clearance=400_000, note="hole: fp override, inner"),
        P("hp", "F.Cu", "", "D38", width_a=MM, width_b=MM, pad_clearance_b=400_000,
          note="hole: copper pad's override ignored"),
        P("hp", "F.Cu", "", "HX_2", width_a=MM, width_b=MM, pad_clearance_b=300_000,
          note="hole: rule despite copper override"),
        P("hp", "F.Cu", "", "D39", width_a=MM, width_b=MM, pad_clearance=300_000,
          pad_clearance_b=350_000, note="hole: hole owner's override only"),
        P("hp", "In1.Cu", "", "D63", width_a=MM, width_b=MM, npth_ring=100_000, expect=0,
          note="NPTH with a copper ring: KiCad never checks its hole against inner copper"),
        # hole-to-hole, edge clearance, track width: a rule may go under the board min
        P("hh", "F.Cu", "HH_1", "HH_1", width_a=600_000, width_b=600_000, note="hole-to-hole rule"),
        P("hh", "F.Cu", "D40", "D40", width_a=600_000, width_b=600_000, note="hole-to-hole board"),
        P("te", "F.Cu", "E_1", "E_1", note="edge rule under the board min"),
        P("te", "In1.Cu", "D41", "D41", note="edge board minimum, inner"),
        P("pe", "F.Cu", "D42", "D42", width_a=MM, pad_clearance=800_000, note="edge: override ignored"),
        P("pe", "F.Cu", "E_2", "E_2", width_a=MM, pad_clearance=300_000, note="edge: rule, override ignored"),
        P("tw", "F.Cu", "W_1", "W_1", note="width rule under the board min"),
        P("tw", "In1.Cu", "W_2", "W_2", note="width rule, inner"),
        P("tw", "F.Cu", "D43", "D43", note="width board minimum"),
        # a via next to a pad: the pad's override governs copper, not the via's hole
        P("vp", "F.Cu", "D46", "D47", width_a=MM, width_b=600_000, pad_clearance=450_000,
          note="via by a pad override"),
        P("vp", "F.Cu", "O_4", "D48", width_a=MM, width_b=600_000, fp_clearance=400_000,
          note="via by a footprint override over a rule"),
        P("vp", "In1.Cu", "D49", "HV8", width_a=MM, width_b=600_000, pad_clearance=350_000,
          note="via (HV, inner rule) by an override under both", expect=None),
        P("vp", "F.Cu", "D50", "D51", width_a=MM, width_b=600_000, pad_clearance=100_000,
          note="via by an override under the board min"),
        P("vp", "F.Cu", "D52", "HV9", width_a=MM, width_b=600_000, note="via by a pad, no override"),
        P("vhp", "In1.Cu", "D53", "D54", width_a=MM, width_b=600_000, pad_clearance=400_000,
          note="via hole (no copper) by a pad override, inner", expect=None),
        P("vhp", "F.Cu", "D55", "D56", width_a=MM, width_b=600_000, pad_clearance=300_000,
          note="via hole (no copper) by an SMD pad override", expect=None),
        P("vhp", "F.Cu", "D60", "D61", width_a=MM, width_b=600_000, pad_clearance=100_000,
          note="via hole by an override under the board min", expect=None),
        P("vhp", "In1.Cu", "D57", "HC_2", width_a=MM, width_b=600_000, note="via hole, rule on the via",
          expect=None),
        P("vhp", "In1.Cu", "HQ_1", "D62", width_a=MM, width_b=600_000,
          note="via hole, inner-layer rule on the pad", expect=None),
        # via sizes: rule minimums may go under the board minimums
        P("vd", "F.Cu", "VD_1", "VD_1", note="via diameter rule under the board min"),
        P("vd", "F.Cu", "D58", "D58", note="via diameter board min (not the netclass)"),
        P("vd", "F.Cu", "VI_1", "VI_1", note="via diameter: inner-layer rule ignored"),
        P("vd", "F.Cu", "VF_1", "VF_1", note="via diameter: F.Cu rule applies"),
        P("vd", "F.Cu", "VB_1", "VB_1", note="via diameter: B.Cu rule ignored"),
        P("vd", "F.Cu", "VX_1", "VX_1", note="max-only rule: board min still applies"),
        P("vdx", "F.Cu", "VX_2", "VX_2", note="via diameter maximum"),
        P("vh", "F.Cu", "VH_1", "VH_1", width_a=800_000, note="via drill rule under the board min"),
        P("vh", "F.Cu", "D59", "D59", width_a=800_000, note="via drill board min"),
        P("vh", "F.Cu", "HI_1", "HI_1", width_a=800_000, note="via drill: inner-layer rule applies"),
        P("vh", "F.Cu", "HL_1", "HL_1", width_a=800_000, note="via drill: last rule, any layer"),
        P("hh", "F.Cu", "HT_1", "HT_1", width_a=600_000, width_b=600_000,
          note="hole-to-hole: last rule, any layer"),
        P("te", "In1.Cu", "EL_1", "EL_1", note="edge: last rule, any layer (F.Cu rule, inner track)"),
        P("te", "F.Cu", "EM_1", "EM_1", note="edge: inner-layer rule on an F.Cu track"),
        P("vhx", "F.Cu", "VY_1", "VY_1", width_a=800_000, note="via drill maximum"),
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
