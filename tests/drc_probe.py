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
  hpt NPTH hole - thru-hole pad (overrides)
                                        hole_clearance
  hv  NPTH hole - via                   hole_clearance
  bt  plated hole of a via or thru-hole pad where it has no copper (npth_form
      via_unused, pth_unused) - track   clearance or hole_clearance
  bv, bp, bpt  the same - via, SMD pad (thru-hole off F.Cu), thru-hole pad
                                        clearance or hole_clearance
  nt  NPTH copper - track               clearance
  np  NPTH copper - SMD pad (overrides) clearance
  npt NPTH copper - thru-hole pad (overrides), met on every layer the NPTH
      pad has copper on                 clearance
  nv  NPTH copper - via                 clearance
  nn  NPTH copper - NPTH copper (overrides; B in form npth_form_b)
                                        clearance
  hh  via hole - via hole, same net     hole_to_hole
  te  track - board edge cut-out        copper_edge_clearance
  pe  pad - board edge cut-out          copper_edge_clearance
  he  NPTH hole KiCad takes as an edge - track   copper_edge_clearance
  tw  one track, width = c              track_width
  vp  pad (with override) - via         clearance
  vhp pad copper - via hole, the via has no copper (removes unused layers)
                                        hole_clearance
  vd  one via, diameter = c (its minimum) via_diameter
  vh  one via, drill = c (its minimum)  drill_out_of_range
  vdx one via, diameter = c (its maximum) via_diameter
  vhx one via, drill = c (its maximum)  drill_out_of_range
on outer and inner layers, optionally with a named rule area. The NPTH
kinds take a form (``npth_form``): a round pad over a round hole, bare or with
a ring (the default), or one KiCad gives copper while not counting it as a
copper item, or the reverse (see ``_NPTH_FORMS``). For the
maximum kinds the second board is 1 um over c instead of under it. The via
kinds take any via type and layer pair (a microvia's drill reports
microvia_drill_out_of_range).

Rule areas (``area_on``): "pair" puts both items inside; "a" only item A;
"a_end" only the far end of track A, so the two items' closest approach is
outside the area; "b_end" only the far end of track B. KiCad applies an
area rule to a pair when either item touches the area, wherever they meet.

KiCad reports a pair once per layer the two items share, and some pairs (a via
hole by an SMD pad) twice; such cases set expect=None, "at least one". A case
with expect=0 records a check KiCad does not make at all. KiCad reports one
violation per pair and layer, the first check that fails, so a kind counts
its own type only where no other check of the pair fails first; the b kinds
count either type, as either check can decide. KiCad also stops reporting a
type after 199 violations in a run (499 for clearance;
kicad_cli.report_limit) and then reports pairs under the types linked to
it (kicad_cli.LINKED), which kicad_violations refuses.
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
                                   # B is a via of this size, drilled to half of it; nv: a via
                                   # of this size drilled 0.3 mm; hp, np, npt: a pad this high;
                                   # nn: unused)
    pad_clearance: Optional[int] = None
    fp_clearance: Optional[int] = None
    pad_clearance_b: Optional[int] = None   # hp, np, npt, nn: pad B's override
    fp_clearance_b: Optional[int] = None    # hp, np, npt, nn: pad B's footprint override
    zone_clearance: int = 0
    area: Optional[str] = None     # rule area name around the pair
    note: str = ""
    expect: Optional[int] = 1      # KiCad violations 1 um past c; None: at least one
    npth_ring: int = 0             # ht, hp: copper ring around the NPTH hole (0: bare hole)
    npth_form: str = ""            # ht, hp, nt, np, npt, nv, nn, he: see _NPTH_FORMS
    npth_form_b: Optional[str] = None   # nn: pad B's form (None: npth_form), ring 100 um
    area_on: str = "pair"          # what the rule area covers: pair / a / a_end / b_end
    via_type: str = "through"      # vd, vh, vdx, vhx: through / blind / buried / micro
    via_span: tuple = ("F.Cu", "B.Cu")


VIOLATION = {"tt": "clearance", "vt": "clearance", "pt": "clearance", "tz": "clearance",
             "ht": "hole_clearance", "hp": "hole_clearance", "hpt": "hole_clearance",
             "hv": "hole_clearance", "bt": ("clearance", "hole_clearance"),
             "bv": ("clearance", "hole_clearance"), "bp": ("clearance", "hole_clearance"),
             "bpt": ("clearance", "hole_clearance"), "nt": "clearance", "np": "clearance",
             "npt": "clearance", "nv": "clearance", "nn": "clearance", "hh": "hole_to_hole", "te": "copper_edge_clearance",
             "pe": "copper_edge_clearance", "he": "copper_edge_clearance",
             "tw": "track_width", "vp": "clearance", "vhp": "hole_clearance",
             "vd": "via_diameter", "vh": "drill_out_of_range",
             "vdx": "via_diameter", "vhx": "drill_out_of_range"}
MAX_KINDS = {"vdx", "vhx"}           # c is a maximum: probe 1 um over it
NPTH_COPPER_KINDS = ("nt", "np", "npt", "nv", "nn")
# kinds built from npth() (item A), and what item B is: B is placed below
# A's copper (NPTH copper kinds) or hole (the others) on the case's layer
OTHER = {"nt": "track", "np": "pad", "npt": "pth", "nv": "via", "nn": "npth",
         "ht": "track", "hp": "pad", "hpt": "pth", "hv": "via", "he": "track",
         "bt": "track", "bp": "pad", "bpt": "pth", "bv": "via"}


def violation(p: Pair) -> tuple[str, ...]:
    """The DRC violation types a case counts."""
    if p.kind in ("vh", "vhx") and p.via_type == "micro":
        return ("microvia_drill_out_of_range",)
    v = VIOLATION[p.kind]
    return v if isinstance(v, tuple) else (v,)


# NPTH forms, over a hole width_a across (ring: npth_ring, else 100 um):
#   ""           round pad over a round hole: bare, or ringed on F.Cu and B.Cu
#   ps_inner     padstack: bare on F.Cu and B.Cu, ringed on inner layers
#   ps_outer     padstack: ringed on F.Cu and B.Cu, bare on inner layers
#   in7          ringed, on In7.Cu only (which the 4-layer board lacks): no copper
#   rect         a square pad the size of the round hole: its corners are copper
#   slot_circle  a round pad width_a across over a slot width_a by width_a / 2
#   offset_circle  a round pad the size of the hole, offset 100 um towards B: a
#                copper item, and copper to KiCad's DRC, that its Gerbers leave out
#   slot         an oval pad the size of its slot, width_a by width_a / 2: bare
#   round_stored a round pad the size of a round hole written (drill w 1.5w): bare
#   oval_round   an oval pad over (drill oval w w), a round hole: bare
#   pth_slot     not NPTH: a thru-hole oval pad with a 100 um ring over a slot
#                width_a by width_a / 2, with no net (a slot KiCad takes as no edge)
#   pth_unused   not NPTH: a thru-hole round pad with a 100 um ring, no net, that
#                removes unused layers: copper nowhere, as nothing connects to it
#   ring_front   ringed, written on F.Cu only
#   via_unused   not a pad: a through via width_a + 200 um across drilled width_a,
#                on net_a, that removes unused layers: copper nowhere
_NPTH_FORMS = ("", "ps_inner", "ps_outer", "in7", "rect", "slot_circle", "offset_circle",
               "slot", "round_stored", "oval_round", "pth_slot", "pth_unused", "ring_front",
               "via_unused")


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

    vtypes = {"through": pcbnew.VIATYPE_THROUGH, "blind": pcbnew.VIATYPE_BLIND,
              "buried": pcbnew.VIATYPE_BURIED, "micro": pcbnew.VIATYPE_MICROVIA}

    def via(x, y, net, size, drill, mode=None, vtype="through", span=("F.Cu", "B.Cu")):
        v = pcbnew.PCB_VIA(b)
        v.SetPosition(V(x, y))
        v.SetViaType(vtypes[vtype])
        v.SetLayerPair(lid[span[0]], lid[span[1]])
        v.SetWidth(int(size))
        v.SetDrill(int(drill))
        v.SetNet(nets[net])
        v.Padstack().SetUnconnectedLayerMode(
            pcbnew.UNCONNECTED_LAYER_MODE_KEEP_ALL if mode is None else mode)
        b.Add(v)
        return v

    def pad(k, p, x, y, pth=None):
        """A 2 mm x width_a rectangular pad: SMD on F.Cu, else a keep-all PTH
        (pth: either, whatever the layer)."""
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
        if (p.layer == "F.Cu") if pth is None else not pth:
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

    def npth(k, p, x, y):
        """The NPTH pad of an ht/hp/nt/np/he case, in its form (pth_slot: a
        thru-hole pad); with the half height of its hole and of its copper
        on the case's layer (0: none)."""
        assert p.npth_form in _NPTH_FORMS, p.npth_form
        if p.npth_form == "via_unused":
            v = via(x + LENGTH // 2, y, p.net_a, p.width_a + 200_000, p.width_a,
                    pcbnew.UNCONNECTED_LAYER_MODE_REMOVE_ALL)
            return v, p.width_a // 2, 0
        fp = pcbnew.FOOTPRINT(b)
        fp.SetReference(f"H{k}")
        fp.SetPosition(V(x + LENGTH // 2, y))
        b.Add(fp)
        if p.fp_clearance is not None:
            fp.SetLocalClearance(int(p.fp_clearance))
        d, ring, form = p.width_a, p.npth_ring or 100_000, p.npth_form
        a = pcbnew.PAD(fp)
        a.SetNumber("")
        a.SetAttribute(pcbnew.PAD_ATTRIB_NPTH)
        a.SetShape(pcbnew.PADSTACK.ALL_LAYERS, pcbnew.PAD_SHAPE_CIRCLE)
        a.SetDrillSize(V(d, d))
        every = pcbnew.LSET(a.UnplatedHoleMask())
        every.AddLayerSet(pcbnew.LSET.AllCuMask())
        outer = p.layer in ("F.Cu", "B.Cu")
        hole, copper = d // 2, 0
        if form == "":
            a.SetSize(pcbnew.PADSTACK.ALL_LAYERS, V(d + 2 * p.npth_ring, d + 2 * p.npth_ring))
            a.SetLayerSet(a.UnplatedHoleMask())             # F.Cu, B.Cu and the masks
            copper = d // 2 + p.npth_ring if p.npth_ring and outer else 0
        elif form in ("ps_inner", "ps_outer"):
            a.Padstack().SetMode(pcbnew.PADSTACK.MODE_FRONT_INNER_BACK)
            o, i = (d, d + 2 * ring) if form == "ps_inner" else (d + 2 * ring, d)
            for lay, size in ((pcbnew.F_Cu, o), (pcbnew.B_Cu, o), (pcbnew.PADSTACK.INNER_LAYERS, i)):
                a.SetShape(lay, pcbnew.PAD_SHAPE_CIRCLE)
                a.SetSize(lay, V(size, size))
            a.SetLayerSet(every)
            size = o if outer else i
            copper = size // 2 if size > d else 0
        elif form == "in7":
            a.SetSize(pcbnew.PADSTACK.ALL_LAYERS, V(d + 2 * ring, d + 2 * ring))
            on = pcbnew.LSET()
            for lay in (pcbnew.In7_Cu, pcbnew.F_Mask, pcbnew.B_Mask):
                on.AddLayer(lay)
            a.SetLayerSet(on)
        elif form == "rect":
            a.SetShape(pcbnew.PADSTACK.ALL_LAYERS, pcbnew.PAD_SHAPE_RECTANGLE)
            a.SetSize(pcbnew.PADSTACK.ALL_LAYERS, V(d, d))
            a.SetLayerSet(every)
            copper = d // 2
        elif form == "offset_circle":
            a.SetSize(pcbnew.PADSTACK.ALL_LAYERS, V(d, d))
            a.SetOffset(pcbnew.PADSTACK.ALL_LAYERS, V(0, 100_000))
            a.SetLayerSet(every)
            copper = d // 2 + 100_000
        elif form in ("slot", "oval_round"):
            h = d // 2 if form == "slot" else d
            a.SetShape(pcbnew.PADSTACK.ALL_LAYERS, pcbnew.PAD_SHAPE_OVAL)
            a.SetDrillShape(pcbnew.PAD_DRILL_SHAPE_OBLONG)
            a.SetDrillSize(V(d, h))
            a.SetSize(pcbnew.PADSTACK.ALL_LAYERS, V(d, h))
            a.SetLayerSet(every)
            hole = h // 2
        elif form == "pth_slot":
            a.SetAttribute(pcbnew.PAD_ATTRIB_PTH)
            a.SetShape(pcbnew.PADSTACK.ALL_LAYERS, pcbnew.PAD_SHAPE_OVAL)
            a.SetDrillShape(pcbnew.PAD_DRILL_SHAPE_OBLONG)
            a.SetDrillSize(V(d, d // 2))
            a.SetSize(pcbnew.PADSTACK.ALL_LAYERS, V(d + 2 * ring, d // 2 + 2 * ring))
            a.SetLayerSet(a.PTHMask())
            hole, copper = d // 4, d // 4 + ring
        elif form == "round_stored":
            a.SetDrillSize(V(d, 3 * d // 2))
            a.SetSize(pcbnew.PADSTACK.ALL_LAYERS, V(d, d))
            a.SetLayerSet(every)
        elif form == "pth_unused":
            a.SetAttribute(pcbnew.PAD_ATTRIB_PTH)
            a.SetSize(pcbnew.PADSTACK.ALL_LAYERS, V(d + 2 * ring, d + 2 * ring))
            a.SetLayerSet(a.PTHMask())
            a.Padstack().SetUnconnectedLayerMode(pcbnew.UNCONNECTED_LAYER_MODE_REMOVE_ALL)
        elif form == "ring_front":
            a.SetSize(pcbnew.PADSTACK.ALL_LAYERS, V(d + 2 * ring, d + 2 * ring))
            on = pcbnew.LSET()
            for lay in (pcbnew.F_Cu, pcbnew.F_Mask):
                on.AddLayer(lay)
            a.SetLayerSet(on)
            copper = d // 2 + ring if p.layer == "F.Cu" else 0
        else:                                               # slot_circle
            a.SetDrillShape(pcbnew.PAD_DRILL_SHAPE_OBLONG)
            a.SetDrillSize(V(d, d // 2))
            a.SetSize(pcbnew.PADSTACK.ALL_LAYERS, V(d, d))
            a.SetLayerSet(every)
            hole, copper = d // 4, d // 2
        fp.Add(a)
        a.SetFPRelativePosition(V(0, 0))
        if p.pad_clearance is not None:
            a.SetLocalClearance(int(p.pad_clearance))
        return a, hole, copper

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
            ha = p.width_a // 2
            if p.kind == "pt":
                ax0, ax1 = x + LENGTH // 2 - MM, x + LENGTH // 2 + MM
            else:
                ax0, ax1 = x, x + LENGTH
            gap_b = y + ha + gap                 # B's near edge (B lies below A)
            rect = {"pair": (x - 2 * MM, y - 3 * MM, x + LENGTH + 2 * MM, y + 5 * MM),
                    "a": (ax0 - MM // 2, y - ha - MM, ax1 + MM // 2, y + ha + gap // 2),
                    "a_end": (ax1 - MM // 2, y - ha - MM, ax1 + MM // 2, y + ha + gap // 2),
                    "b_end": (ax1 + ha + 300_000, y - MM, x + LENGTH + 3 * MM // 2,
                              gap_b + p.width_b + MM)}[p.area_on]
            z = pcbnew.ZONE(b)
            z.SetIsRuleArea(True)
            z.SetZoneName(p.area)
            z.SetLayerSet(pcbnew.LSET.AllCuMask())
            for f in ("SetDoNotAllowTracks", "SetDoNotAllowVias", "SetDoNotAllowPads",
                      "SetDoNotAllowZoneFills", "SetDoNotAllowFootprints"):
                getattr(z, f)(False)
            ol = z.Outline()
            ol.NewOutline()
            x0, y0, x1, y1 = rect
            for qx, qy in ((x0, y0), (x1, y0), (x1, y1), (x0, y1)):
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
        elif p.kind in OTHER:
            a, hole, copper = npth(k, p, x, y)
            if p.kind in NPTH_COPPER_KINDS:
                assert copper, (p, "no NPTH copper on the probed layer")
            if p.kind[0] == "b":
                assert p.npth_form in ("via_unused", "pth_unused"), (p, "b kinds need a plated hole")
            near = copper if p.kind in NPTH_COPPER_KINDS else hole
            off = near + gap + p.width_b // 2
            other = OTHER[p.kind]
            if other in ("pad", "pth"):
                q = pad(k + 1000, Pair("pt", p.layer, p.net_b, p.net_b, width_a=p.width_b,
                                       pad_clearance=p.pad_clearance_b,
                                       fp_clearance=p.fp_clearance_b), x, y + off,
                        pth=True if other == "pth" else None)
                uuids.append((a.m_Uuid.AsString(), q.m_Uuid.AsString()))
                continue
            if other == "via":
                q = via(x + LENGTH // 2, y + off, p.net_b, p.width_b, 300_000)
                uuids.append((a.m_Uuid.AsString(), q.m_Uuid.AsString()))
                continue
            if other == "npth":
                form = p.npth_form if p.npth_form_b is None else p.npth_form_b
                pb = Pair("nt", p.layer, p.net_b, p.net_b, width_a=p.width_a,
                          pad_clearance=p.pad_clearance_b, fp_clearance=p.fp_clearance_b,
                          npth_form=form, npth_ring=100_000 if form == "" else 0)
                q, _, copper_b = npth(k + 1000, pb, x, y)
                assert copper_b, (p, "no copper on pad B on the probed layer")
                q.GetParentFootprint().SetPosition(V(x + LENGTH // 2, y + near + gap + copper_b))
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
            a = via(x + LENGTH // 2, y, p.net_a, gap, p.width_b, vtype=p.via_type, span=p.via_span)
            uuids.append((a.m_Uuid.AsString(), a.m_Uuid.AsString()))
            continue
        elif p.kind in ("vh", "vhx"):
            a = via(x + LENGTH // 2, y, p.net_a, p.width_a, gap, vtype=p.via_type, span=p.via_span)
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
        if p.kind in ("ht", "hp", "hpt", "hv"):
            out.append(rules.hole_clearance(B, A, p.layer))
        elif p.kind in ("bt", "bv", "bp", "bpt"):
            out.append(rules.barrel_clearance(B, A, p.layer))
        elif p.kind in NPTH_COPPER_KINDS:
            out.append(rules.clearance(A, B, p.layer))
        elif p.kind == "he":                   # not an edge: the hole clearance, and expect=0
            out.append(rules.edge_clearance(B, p.layer) if A.hole_is_edge else rules.hole_clearance(B, A, p.layer))
        elif p.kind == "vhp":
            out.append(rules.hole_clearance(A, B, p.layer))
        elif p.kind == "vd":
            out.append(rules.min_via_diameter(A.net, A.via_type, A.layers))
        elif p.kind == "vh":
            out.append(rules.min_via_drill(A.net, A.via_type, A.layers))
        elif p.kind == "vdx":
            out.append(rules.max_via_diameter(A.net, A.via_type, A.layers))
        elif p.kind == "vhx":
            out.append(rules.max_via_drill(A.net, A.via_type, A.layers))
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
    from autorouter.kicad_cli import capped_types, drc, linked
    report = drc(path, os.path.splitext(path)[0] + "-drc.json", refill_zones=False)
    pair_of = {}
    for k, (a, b) in enumerate(uuids):
        pair_of[a] = pair_of[b] = k
    probed = {t for v in VIOLATION.values() for t in (v if isinstance(v, tuple) else (v,))}
    probed.add("microvia_drill_out_of_range")
    # a type at its limit cuts its own list short, and moves pairs to the
    # types KiCad tests with it (kicad_cli.LINKED)
    capped = {t: n for t, n in capped_types(report).items() if linked(t) & probed}
    assert not capped, f"KiCad stopped reporting {capped}: split the suite"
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
        if v.get("type") in violation(pairs[k]):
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
            "min_via_annular_width": 0.05, "min_microvia_diameter": 0.25,
            "min_microvia_drill": 0.1}}},
        "net_settings": {
            "classes": [dict(FULL, name="Default", priority=2147483647),
                        {"name": "HV", "priority": 0, "clearance": 0.6},
                        {"name": "Fine", "priority": 1, "clearance": 0.12},
                        {"name": "Tiny", "priority": 3, "clearance": 0.1},
                        {"name": "SmallVia", "priority": 4, "microvia_diameter": 0.2}],
            "netclass_patterns": [{"netclass": "HV", "pattern": "HV*"},
                                  {"netclass": "Fine", "pattern": "F_*"},
                                  {"netclass": "Tiny", "pattern": "T_*"},
                                  {"netclass": "SmallVia", "pattern": "SV_*"}],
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
(rule "vd_micro_low" (constraint via_diameter (min 0.2mm)) (condition "A.NetName == 'VM_*'"))
(rule "vh_micro_low" (constraint hole_size (min 0.06mm)) (condition "A.NetName == 'VN_*'"))
(rule "vh_reaches_back" (constraint hole_size (min 0.45mm)) (condition "A.NetName == 'HB_*' && A.existsOnLayer('B.Cu')"))
(rule "vd_reaches_in2" (constraint via_diameter (min 0.5mm)) (condition "A.NetName == 'VE_*' && A.existsOnLayer('In2.Cu')"))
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
        P("hp", "In1.Cu", "", "HX_3", width_a=MM, width_b=MM, npth_ring=100_000, expect=None,
          note="hole under its ring, inner: checked (a rule above the ring's clearance)"),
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
        # area rules belong to the pair of items, not to where they meet
        P("tt", "F.Cu", "D64", "D65", area="probe_area", area_on="a_end",
          note="area: track A dips into it, the pair meets outside"),
        P("tt", "In1.Cu", "D66", "D67", area="probe_area", area_on="a_end",
          note="area: track A dips into it, inner"),
        P("tt", "F.Cu", "D68", "D69", area="probe_area", area_on="b_end",
          note="area: only track B reaches into it"),
        P("pt", "F.Cu", "D70", "D71", width_a=MM, area="probe_area", area_on="a",
          note="area: pad inside, track outside"),
        # blind, buried and micro vias: diameter rules are matched on F.Cu even for a via
        # that does not reach F.Cu; drill rules on any layer; microvias have their own minimums
        P("vd", "F.Cu", "VF_2", "VF_2", via_type="buried", via_span=("In1.Cu", "In2.Cu"),
          note="via diameter: F.Cu rule applies to a buried via"),
        P("vd", "F.Cu", "VI_2", "VI_2", via_type="buried", via_span=("In1.Cu", "In2.Cu"),
          note="via diameter: inner rule ignored even on a buried via"),
        P("vd", "F.Cu", "VB_2", "VB_2", via_type="blind", via_span=("In2.Cu", "B.Cu"),
          note="via diameter: B.Cu rule ignored on a B.Cu blind via"),
        P("vd", "F.Cu", "D72", "D72", width_b=100_000, via_type="micro", via_span=("F.Cu", "In1.Cu"),
          note="microvia diameter: the netclass's microvia size, not the board's microvia min"),
        P("vd", "F.Cu", "VM_1", "VM_1", width_b=100_000, via_type="micro", via_span=("In2.Cu", "B.Cu"),
          note="microvia diameter: rule under the netclass's microvia size"),
        P("vd", "F.Cu", "SV_1", "SV_1", width_b=100_000, via_type="micro", via_span=("F.Cu", "In1.Cu"),
          note="microvia diameter: netclass size under the board's microvia min"),
        P("vd", "F.Cu", "VX_3", "VX_3", width_b=100_000, via_type="micro", via_span=("F.Cu", "In1.Cu"),
          note="microvia: max-only rule keeps the netclass's microvia size"),
        P("vh", "F.Cu", "D73", "D73", width_a=600_000, via_type="micro", via_span=("F.Cu", "In1.Cu"),
          note="microvia drill: board microvia min"),
        P("vh", "F.Cu", "VN_1", "VN_1", width_a=600_000, via_type="micro", via_span=("In2.Cu", "B.Cu"),
          note="microvia drill: rule under the microvia min"),
        P("vh", "F.Cu", "HI_2", "HI_2", width_a=800_000, via_type="buried", via_span=("In1.Cu", "In2.Cu"),
          note="buried via drill: inner rule applies"),
        P("vh", "F.Cu", "HL_2", "HL_2", width_a=800_000, via_type="blind", via_span=("In2.Cu", "B.Cu"),
          note="blind via drill: last rule, any layer"),
        P("vhx", "F.Cu", "VY_2", "VY_2", width_a=800_000, via_type="micro", via_span=("F.Cu", "In1.Cu"),
          note="microvia drill maximum"),
        # a rule's condition may ask which layers the via spans
        P("vh", "F.Cu", "HB_1", "HB_1", width_a=800_000, via_type="blind", via_span=("In2.Cu", "B.Cu"),
          note="via drill: rule for vias that reach B.Cu, blind In2-B"),
        P("vh", "F.Cu", "HB_2", "HB_2", width_a=800_000, via_type="blind", via_span=("F.Cu", "In1.Cu"),
          note="via drill: rule for vias that reach B.Cu, blind F-In1 (no)"),
        P("vd", "F.Cu", "VE_1", "VE_1", via_type="buried", via_span=("In1.Cu", "In2.Cu"),
          note="via diameter: rule for vias on In2.Cu, buried In1-In2"),
        P("vd", "F.Cu", "VE_2", "VE_2", via_type="blind", via_span=("F.Cu", "In1.Cu"),
          note="via diameter: rule for vias on In2.Cu, blind F-In1 (no)"),
        P("vd", "F.Cu", "VE_3", "VE_3", note="via diameter: rule for vias on In2.Cu, through"),
    ]
    return Suite("synthetic", project, dru, pairs)


def npth_suite() -> Suite:
    """NPTH pads in every form (``_NPTH_FORMS``) by tracks and SMD pads, on
    the synthetic suite's netclasses and rules. A ring, a square the size of
    a round hole, or a circle that size offset from it (which KiCad's
    Gerbers leave out) is a copper item and gets the usual clearances. A
    circle over a slot, and a padstack bare on F.Cu and B.Cu or on the inner
    layers, have copper but are no copper item: KiCad checks that copper
    only through an override (theirs, floored; else the other pad's, not
    floored; its own, not its footprint's), and the expect=0 cases record
    that it checks nothing else, not even a netclass or a custom rule. The
    same against a thru-hole pad (npt) and a via (nv). Between two such NPTH
    pads (nn) neither override counts as one against a copper item, so the
    larger own override decides, not floored; against an NPTH pad that is a
    copper item (a square), as against any pad. Their
    holes get the hole clearance on every layer, without the other pad's
    override. Not here: an NPTH pad
    written on In7.Cu alone (a copper item with copper nowhere) by a pad with
    an override, whose hole KiCad checks racily (see Rules.hole_clearance).
    Then holes KiCad takes as board edges (he, Pad.hole_is_edge): a slot,
    or a round hole written (drill w 1.5w), keeps tracks the edge
    clearance, a rule's included and the pad's override not; (drill oval w
    w), a round hole and a thru-hole pad's slot are no edges (expect=0, at
    the hole clearance)."""
    s = synthetic_suite()
    P = Pair
    pairs = []
    for form, layer in (("rect", "F.Cu"), ("", "F.Cu"), ("offset_circle", "F.Cu"), ("offset_circle", "In1.Cu")):
        tag = form or "ring"
        ring = 100_000 if form == "" else 0
        pairs += [
            P("nt", layer, "", "D110", width_a=MM, npth_form=form, npth_ring=ring, note=f"{tag}: netclass"),
            P("nt", layer, "", "HV30", width_a=MM, npth_form=form, npth_ring=ring, note=f"{tag}: HV netclass"),
            P("nt", layer, "", "R_30", width_a=MM, npth_form=form, npth_ring=ring, note=f"{tag}: custom rule"),
            P("nt", layer, "", "D111", width_a=MM, npth_form=form, npth_ring=ring, pad_clearance=350_000,
              note=f"{tag}: own override"),
            P("nt", layer, "", "D112", width_a=MM, npth_form=form, npth_ring=ring, pad_clearance=100_000,
              note=f"{tag}: own override floored"),
        ]
        if layer == "F.Cu":         # elsewhere B is a through-hole pad, met on every layer
            pairs += [
                P("np", layer, "", "D113", width_a=MM, width_b=MM, npth_form=form, npth_ring=ring,
                  pad_clearance_b=400_000, note=f"{tag}: SMD override"),
                P("np", layer, "", "D114", width_a=MM, width_b=MM, npth_form=form, npth_ring=ring,
                  pad_clearance_b=100_000, note=f"{tag}: SMD override floored"),
                P("np", layer, "", "D115", width_a=MM, width_b=MM, npth_form=form, npth_ring=ring,
                  pad_clearance=350_000, pad_clearance_b=400_000, note=f"{tag}: larger override wins"),
                P("np", layer, "", "D116", width_a=MM, width_b=MM, npth_form=form, npth_ring=ring,
                  note=f"{tag}: SMD pad, netclass"),
            ]
    for form, layer in (("slot_circle", "F.Cu"), ("ps_outer", "F.Cu"), ("ps_inner", "In1.Cu")):
        pairs += [
            P("nt", layer, "", "D120", width_a=MM, npth_form=form, expect=0, note=f"{form}: no netclass check"),
            P("nt", layer, "", "HV31", width_a=MM, npth_form=form, expect=0, note=f"{form}: no HV check"),
            P("nt", layer, "", "R_31", width_a=MM, npth_form=form, expect=0, note=f"{form}: no rule check"),
            P("nt", layer, "", "D121", width_a=MM, npth_form=form, pad_clearance=350_000,
              note=f"{form}: own override"),
            P("nt", layer, "", "D122", width_a=MM, npth_form=form, pad_clearance=100_000,
              note=f"{form}: own override floored"),
            P("nt", layer, "", "D123", width_a=MM, npth_form=form, fp_clearance=300_000,
              note=f"{form}: own footprint override"),
        ]
        if layer == "F.Cu":
            pairs += [
                P("np", layer, "", "D124", width_a=MM, width_b=MM, npth_form=form, pad_clearance_b=400_000,
                  note=f"{form}: SMD override"),
                P("np", layer, "", "D125", width_a=MM, width_b=MM, npth_form=form, pad_clearance_b=100_000,
                  note=f"{form}: SMD override, not floored"),
                P("np", layer, "", "D126", width_a=MM, width_b=MM, npth_form=form, fp_clearance_b=450_000,
                  expect=0, note=f"{form}: SMD footprint override: no check"),
                P("np", layer, "", "D139", width_a=MM, width_b=MM, npth_form=form, pad_clearance_b=300_000,
                  fp_clearance_b=450_000, note=f"{form}: SMD pad override, not its footprint's"),
                P("np", layer, "", "D140", width_a=MM, width_b=MM, npth_form=form, pad_clearance=0,
                  fp_clearance=350_000, pad_clearance_b=400_000,
                  note=f"{form}: own 0 hides own footprint's: the SMD override"),
                P("np", layer, "", "D127", width_a=MM, width_b=MM, npth_form=form, pad_clearance=350_000,
                  pad_clearance_b=400_000, note=f"{form}: own override beats a larger SMD one"),
                P("np", layer, "", "D128", width_a=MM, width_b=MM, npth_form=form, pad_clearance=350_000,
                  pad_clearance_b=300_000, note=f"{form}: own override over a smaller SMD one"),
                P("np", layer, "", "D129", width_a=MM, width_b=MM, npth_form=form, expect=0,
                  note=f"{form}: SMD pad, no check"),
            ]
    # holes: the hole clearance, without the other pad's override unless a copper item
    pairs += [
        P("ht", "F.Cu", "", "D130", width_a=MM, npth_form="in7", note="hole on In7 only"),
        P("ht", "F.Cu", "", "D131", width_a=MM, npth_form="in7", pad_clearance=400_000,
          note="hole on In7 only: own override"),
        P("ht", "F.Cu", "", "D132", width_a=MM, npth_form="ps_inner", note="hole, bare on F.Cu"),
        P("ht", "F.Cu", "", "D133", width_a=MM, npth_form="ps_inner", pad_clearance=400_000,
          note="hole, bare on F.Cu: own override"),
        P("hp", "F.Cu", "", "D134", width_a=MM, width_b=MM, npth_form="ps_inner", pad_clearance_b=400_000,
          note="hole, bare on F.Cu: SMD override ignored"),
        P("ht", "In1.Cu", "", "D135", width_a=MM, npth_form="ps_outer", note="hole, bare inner"),
        P("ht", "In1.Cu", "", "D136", width_a=MM, npth_form="ps_outer", pad_clearance=400_000,
          note="hole, bare inner: own override"),
        P("ht", "F.Cu", "", "D137", width_a=MM, npth_form="slot_circle", note="slot under copper"),
        P("ht", "F.Cu", "", "D138", width_a=MM, npth_form="rect", note="hole under a square's copper"),
    ]
    # holes KiCad takes as board edges: the edge clearance, a rule's included
    pairs += [
        P("he", "F.Cu", "", "D150", width_a=MM, npth_form="slot", note="slot: the board's edge clearance"),
        P("he", "In1.Cu", "", "D151", width_a=MM, npth_form="slot", note="slot, inner"),
        P("he", "F.Cu", "", "E_3", width_a=MM, npth_form="slot", note="slot: edge rule under the board min"),
        P("he", "In1.Cu", "", "EL_2", width_a=MM, npth_form="slot", note="slot: last edge rule, any layer"),
        P("he", "F.Cu", "", "D152", width_a=MM, npth_form="slot", pad_clearance=800_000,
          note="slot: its pad's override ignored"),
        P("he", "F.Cu", "", "D153", width_a=MM, npth_form="slot_circle", note="slot under copper"),
        P("he", "F.Cu", "", "D154", width_a=MM, npth_form="round_stored",
          note="round hole written (drill w 1.5w): an edge"),
        P("he", "F.Cu", "", "D155", width_a=MM, npth_form="oval_round", expect=0,
          note="(drill oval w w): no edge"),
        P("he", "F.Cu", "", "D156", width_a=MM, expect=0, note="round hole: no edge"),
        P("he", "F.Cu", "", "D157", width_a=MM, npth_form="pth_slot", expect=0,
          note="a thru-hole pad's slot: no edge"),
    ]
    # NPTH copper that is no copper item by a thru-hole pad (met on every layer
    # the NPTH pad has copper on) and by a via: as by an SMD pad or a track
    for form, layer in (("slot_circle", "F.Cu"), ("ps_inner", "In1.Cu")):
        pairs += [
            P("npt", layer, "", "D160", width_a=MM, width_b=MM, npth_form=form, expect=0,
              note=f"{form}: thru-hole pad, no check"),
            P("npt", layer, "", "D161", width_a=MM, width_b=MM, npth_form=form, pad_clearance_b=100_000,
              expect=None, note=f"{form}: thru-hole pad's override, not floored"),
            P("npt", layer, "", "D162", width_a=MM, width_b=MM, npth_form=form, fp_clearance_b=450_000,
              expect=0, note=f"{form}: thru-hole pad's footprint override: no check"),
            P("npt", layer, "", "D163", width_a=MM, width_b=MM, npth_form=form, pad_clearance=350_000,
              pad_clearance_b=400_000, expect=None, note=f"{form}: own override beats a larger one"),
            P("npt", layer, "", "D164", width_a=MM, width_b=MM, npth_form=form, pad_clearance=100_000,
              pad_clearance_b=400_000, expect=None, note=f"{form}: own override floored, the other's ignored"),
            P("nv", layer, "", "D165", width_a=MM, width_b=800_000, npth_form=form, expect=0,
              note=f"{form}: via, no check"),
            P("nv", layer, "", "R_42", width_a=MM, width_b=800_000, npth_form=form, expect=0,
              note=f"{form}: via, no rule check"),
            P("nv", layer, "", "D166", width_a=MM, width_b=800_000, npth_form=form, pad_clearance=100_000,
              expect=None, note=f"{form}: via, own override floored"),
            P("nv", layer, "", "D167", width_a=MM, width_b=800_000, npth_form=form, fp_clearance=300_000,
              expect=None, note=f"{form}: via, own footprint override"),
        ]
    # two NPTH pads: both no copper item, the larger own override, not floored;
    # one a copper item (a square), as an NPTH pad against any pad
    pairs += [
        P("nn", "F.Cu", "", "D170", width_a=MM, npth_form="slot_circle", expect=0,
          note="two no copper items: no check"),
        P("nn", "F.Cu", "", "D171", width_a=MM, npth_form="slot_circle", pad_clearance=100_000, expect=None,
          note="two no copper items: one's own override, not floored"),
        P("nn", "F.Cu", "", "D172", width_a=MM, npth_form="slot_circle", pad_clearance_b=100_000, expect=None,
          note="two no copper items: the other's own, not floored"),
        P("nn", "F.Cu", "", "D173", width_a=MM, npth_form="slot_circle", pad_clearance=350_000,
          pad_clearance_b=400_000, expect=None, note="two no copper items: the larger own override"),
        P("nn", "F.Cu", "", "D174", width_a=MM, npth_form="slot_circle", pad_clearance=400_000,
          pad_clearance_b=350_000, expect=None, note="two no copper items: the larger, either order"),
        P("nn", "F.Cu", "", "D175", width_a=MM, npth_form="slot_circle", fp_clearance=300_000, expect=0,
          note="two no copper items: a footprint override: no check"),
        P("nn", "In1.Cu", "", "D176", width_a=MM, npth_form="ps_inner", pad_clearance=100_000, expect=None,
          note="two padstacks, inner: own override, not floored"),
        P("nn", "F.Cu", "", "D177", width_a=MM, npth_form="slot_circle", npth_form_b="rect",
          pad_clearance=100_000, expect=None, note="by a square: own override floored"),
        P("nn", "F.Cu", "", "D178", width_a=MM, npth_form="slot_circle", npth_form_b="rect",
          pad_clearance_b=100_000, expect=None, note="by a square: the square's own, not floored"),
        P("nn", "F.Cu", "", "D179", width_a=MM, npth_form="slot_circle", npth_form_b="rect",
          fp_clearance_b=300_000, expect=0, note="by a square: its footprint's: no check"),
    ]
    return Suite("npth", s.project, s.dru, pairs)


def plated_hole_suite() -> Suite:
    """The plated hole of a via or thru-hole pad on a layer where it has no
    copper (it removes unused layers; npth_form via_unused, pth_unused), on
    the synthetic suite's netclasses and rules. KiCad checks it as copper,
    at the clearance against that item (rules, netclasses and the pad's
    override as usual: the via-track rule, a layer-scoped rule, HV), and as a
    hole, at the hole clearance; the larger decides (Rules.barrel_clearance).
    Against a track, a via, an SMD pad and a thru-hole pad."""
    s = synthetic_suite()
    P = Pair
    via, pth = "via_unused", "pth_unused"
    pairs = [
        P("bt", "In1.Cu", "D80", "D90", width_a=MM, npth_form=via, expect=None,
          note="via, track: via-track rule over the hole clearance"),
        P("bt", "F.Cu", "D81", "R_41", width_a=MM, npth_form=via, expect=None, note="via, track: rule 0.5"),
        P("bt", "In1.Cu", "D82", "HX_9", width_a=MM, npth_form=via, expect=None,
          note="via, track: hole rule over the copper clearance"),
        P("bt", "In1.Cu", "D83", "HC_9", width_a=MM, npth_form=via, expect=None,
          note="via, track: hole rule under the copper clearance"),
        P("bt", "In1.Cu", "HV43", "D91", width_a=MM, npth_form=via, expect=None,
          note="HV via, track, inner: the later via-track rule"),
        P("bv", "In1.Cu", "D84", "D70", width_a=MM, width_b=800_000, npth_form=via, expect=None,
          note="via, via: the hole clearance"),
        P("bv", "F.Cu", "D85", "R_70", width_a=MM, width_b=800_000, npth_form=via, expect=None,
          note="via, via: rule 0.5"),
        P("bp", "F.Cu", "D86", "R_71", width_a=MM, width_b=MM, npth_form=via, expect=None,
          note="via, SMD pad: rule 0.5"),
        P("bp", "F.Cu", "D87", "D72", width_a=MM, width_b=MM, npth_form=via, pad_clearance_b=100_000,
          expect=None, note="via, SMD pad with a low override: the hole clearance"),
        P("bpt", "In1.Cu", "D88", "D73", width_a=MM, width_b=MM, npth_form=via, pad_clearance_b=450_000,
          expect=None, note="via, thru-hole pad's override"),
        P("bt", "In1.Cu", "", "D92", width_a=MM, npth_form=pth, expect=None,
          note="pad, track: the hole clearance"),
        P("bt", "In1.Cu", "", "HV41", width_a=MM, npth_form=pth, expect=None,
          note="pad, HV track, inner: the inner HV rule"),
        P("bt", "F.Cu", "", "HV42", width_a=MM, npth_form=pth, expect=None, note="pad, HV track: netclass"),
        P("bt", "In1.Cu", "", "R_43", width_a=MM, npth_form=pth, expect=None, note="pad, track: rule 0.5"),
        P("bt", "F.Cu", "", "D93", width_a=MM, npth_form=pth, pad_clearance=400_000, expect=None,
          note="pad's own override"),
        P("bt", "In1.Cu", "", "D94", width_a=MM, npth_form=pth, fp_clearance=300_000, expect=None,
          note="pad's footprint override"),
        P("bt", "In1.Cu", "", "D95", width_a=MM, npth_form=pth, pad_clearance=100_000, expect=None,
          note="pad's low override: the hole clearance"),
        P("bt", "F.Cu", "", "HX_8", width_a=MM, npth_form=pth, expect=None, note="pad, track: hole rule"),
        P("bv", "In1.Cu", "", "R_72", width_a=MM, width_b=800_000, npth_form=pth, expect=None,
          note="pad, via: rule 0.5"),
        P("bp", "F.Cu", "", "R_73", width_a=MM, width_b=MM, npth_form=pth, expect=None,
          note="pad, SMD pad: rule 0.5"),
        P("bpt", "In1.Cu", "", "D74", width_a=MM, width_b=MM, npth_form=pth, expect=None,
          note="pad, thru-hole pad: the hole clearance"),
    ]
    return Suite("plated", s.project, s.dru, pairs)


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
