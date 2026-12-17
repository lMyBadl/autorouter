"""Build tests/fixtures/synthetic/synthetic.kicad_pcb with pcbnew (tests only).

Run with KiCad's Python:  <KiCad>/bin/python.exe tests/fixtures/make_synthetic.py

Everything the parser must get right but the demo boards do not exercise:
padstack pads and vias, chamfered/trapezoid/rotated pads, drill offsets and
slots, custom pads with arcs, footprint clearance overrides, zones and rule
areas inside rotated footprints, a rotated B.Cu footprint, every "remove
unused layers" mode, copper shapes and text (board and footprint, knockout,
mirrored, multi-line, bold/italic, outline fonts with their render cache), text
boxes, NPTH holes, and a net in two netclasses. The .kicad_pro next to it holds
the netclasses.

KiCad saves the board, so the file is in KiCad's own format. The tests compare
our reader with pcbnew on this file.

Rebuilding is reproducible: KiCad gives every item a new random uuid, so the
build replaces each with one derived from what the item is, and sorts items by
it (stable_uuids). Two builds are byte-identical, and a change to the fixture
shows up in the diff as just that change.
"""

import json
import math
import os
import sys
import warnings

warnings.simplefilter("ignore")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests.kicad_python import import_pcbnew  # noqa: E402
pcbnew = import_pcbnew()

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "synthetic")
MM = 1_000_000


def V(x, y):
    return pcbnew.VECTOR2I(int(round(x * MM)), int(round(y * MM)))


def build() -> pcbnew.BOARD:
    b = pcbnew.BOARD()
    b.SetCopperLayerCount(4)
    ds = b.GetDesignSettings()
    ds.m_MinClearance = int(0.15 * MM)
    nets = {}
    for n in ("GND", "VCC", "SIG1", "SIG2", "SIG3", "SIG4", "SIG5", "HV1", "MULTI", "USB_D+", "USB_D-"):
        ni = pcbnew.NETINFO_ITEM(b, n)
        b.Add(ni)
        nets[n] = ni

    # ---- board outline 80 x 50 mm with one arc corner
    def edge(kind, **kw):
        s = pcbnew.PCB_SHAPE(b, kind)
        s.SetLayer(pcbnew.Edge_Cuts)
        s.SetWidth(int(0.1 * MM))
        for k, v in kw.items():
            getattr(s, k)(*v) if isinstance(v, tuple) else getattr(s, k)(v)
        b.Add(s)
        return s
    edge(pcbnew.SHAPE_T_SEGMENT, SetStart=V(0, 0), SetEnd=V(75, 0))
    edge(pcbnew.SHAPE_T_ARC, SetArcGeometry=(V(75, 0), V(75 + 5 * 0.7071067811865476, 5 - 5 * 0.7071067811865476),
                                             V(80, 5)))
    edge(pcbnew.SHAPE_T_SEGMENT, SetStart=V(80, 5), SetEnd=V(80, 50))
    edge(pcbnew.SHAPE_T_SEGMENT, SetStart=V(80, 50), SetEnd=V(0, 50))
    edge(pcbnew.SHAPE_T_SEGMENT, SetStart=V(0, 50), SetEnd=V(0, 0))

    # ---- U1: rotated 30 deg on F.Cu, every pad flavour
    u1 = pcbnew.FOOTPRINT(b)
    u1.SetReference("U1")
    u1.SetValue("FIXTURE")
    u1.SetFPID(pcbnew.LIB_ID("fixture", "U1_PADS"))
    u1.SetPosition(V(20, 20))
    b.Add(u1)
    u1.SetOrientationDegrees(30)
    u1.SetLocalClearance(int(0.25 * MM))

    def pad(fp, num, rel, shape, size, attr=pcbnew.PAD_ATTRIB_SMD, net=None, angle=0.0):
        p = pcbnew.PAD(fp)
        p.SetNumber(num)
        p.SetAttribute(attr)
        p.SetShape(shape)
        p.SetSize(V(*size))
        if attr == pcbnew.PAD_ATTRIB_SMD:
            p.SetLayerSet(p.SMDMask())
        elif attr == pcbnew.PAD_ATTRIB_NPTH:
            p.SetLayerSet(p.UnplatedHoleMask())
        else:
            p.SetLayerSet(p.PTHMask())
        fp.Add(p)
        p.SetFPRelativePosition(V(*rel))
        p.SetFPRelativeOrientation(pcbnew.EDA_ANGLE(angle, pcbnew.DEGREES_T))
        if net:
            p.SetNet(nets[net])
        return p

    p = pad(u1, "1", (-4, -3), pcbnew.PAD_SHAPE_CHAMFERED_RECT, (1.2, 0.8), net="SIG1")
    p.SetChamferRectRatio(0.25)
    p.SetChamferPositions(1 | 8)                 # top-left, bottom-right
    p.SetLocalClearance(int(0.3 * MM))
    p = pad(u1, "2", (-2, -3), pcbnew.PAD_SHAPE_CHAMFERED_RECT, (1.0, 1.0), net="SIG2", angle=15)
    p.SetChamferRectRatio(0.2)
    p.SetRoundRectRadiusRatio(0.1)
    p.SetChamferPositions(2 | 4)
    p = pad(u1, "3", (0, -3), pcbnew.PAD_SHAPE_TRAPEZOID, (1.0, 1.4), net="SIG3")
    p.SetDelta(V(0.3, 0))
    p = pad(u1, "4", (2, -3), pcbnew.PAD_SHAPE_TRAPEZOID, (1.2, 0.9), net="SIG4", angle=-20)
    p.SetDelta(V(0, 0.25))
    p = pad(u1, "5", (4, -3), pcbnew.PAD_SHAPE_ROUNDRECT, (1.0, 0.6), net="SIG5", angle=15)
    p.SetRoundRectRadiusRatio(0.25)
    p = pad(u1, "6", (-4, 0), pcbnew.PAD_SHAPE_CIRCLE, (1.8, 1.8), pcbnew.PAD_ATTRIB_PTH, net="GND")
    p.SetDrillSize(V(0.8, 0.8))
    p.SetOffset(V(0.2, 0))
    p = pad(u1, "7", (-1, 0), pcbnew.PAD_SHAPE_OVAL, (2.4, 1.4), pcbnew.PAD_ATTRIB_PTH, net="VCC", angle=45)
    p.SetDrillShape(pcbnew.PAD_DRILL_SHAPE_OBLONG)
    p.SetDrillSize(V(1.4, 0.6))
    # padstack: different copper per layer, unused layers removed except the ends
    p = pad(u1, "8", (2.5, 0), pcbnew.PAD_SHAPE_CIRCLE, (1.8, 1.8), pcbnew.PAD_ATTRIB_PTH, net="SIG1")
    p.SetDrillSize(V(0.9, 0.9))
    ps = p.Padstack()
    ps.SetMode(pcbnew.PADSTACK.MODE_FRONT_INNER_BACK)
    ps.SetShape(pcbnew.PAD_SHAPE_CIRCLE, pcbnew.PADSTACK.INNER_LAYERS)
    ps.SetSize(V(1.2, 1.2), pcbnew.PADSTACK.INNER_LAYERS)
    ps.SetShape(pcbnew.PAD_SHAPE_RECTANGLE, pcbnew.B_Cu)
    ps.SetSize(V(1.6, 1.6), pcbnew.B_Cu)
    p.SetRemoveUnconnected(True)
    p.SetKeepTopBottom(True)
    # unused layers removed, ends not kept; a track will connect it on In1.Cu
    p = pad(u1, "9", (5, 0), pcbnew.PAD_SHAPE_CIRCLE, (1.6, 1.6), pcbnew.PAD_ATTRIB_PTH, net="SIG2")
    p.SetDrillSize(V(0.8, 0.8))
    p.SetRemoveUnconnected(True)
    p.SetKeepTopBottom(False)
    # heatsink pad: always flashed
    p = pad(u1, "10", (-4, 3), pcbnew.PAD_SHAPE_CIRCLE, (1.6, 1.6), pcbnew.PAD_ATTRIB_PTH, net="GND")
    p.SetDrillSize(V(0.8, 0.8))
    p.SetRemoveUnconnected(True)
    p.SetKeepTopBottom(False)
    p.SetProperty(pcbnew.PAD_PROP_HEATSINK)
    # custom pad: circle anchor plus an arc and a polygon
    p = pad(u1, "11", (0, 3.5), pcbnew.PAD_SHAPE_CUSTOM, (0.8, 0.8), net="SIG3", angle=10)
    p.SetAnchorPadShape(pcbnew.F_Cu, pcbnew.PAD_SHAPE_CIRCLE)
    a = pcbnew.PCB_SHAPE(None, pcbnew.SHAPE_T_ARC)
    a.SetArcGeometry(V(0.4, 0), V(1.2, 0.8), V(2.0, 0))
    a.SetWidth(int(0.3 * MM))
    p.AddPrimitiveShape(pcbnew.F_Cu, a)
    a.thisown = False                            # the pad owns it now
    poly = pcbnew.PCB_SHAPE(None, pcbnew.SHAPE_T_POLY)
    poly.SetPolyPoints([V(-0.3, 0), V(-1.5, -0.5), V(-1.5, 0.5)])
    poly.SetFilled(True)
    poly.SetWidth(0)
    p.AddPrimitiveShape(pcbnew.F_Cu, poly)
    poly.thisown = False
    # NPTH: bare hole and one with copper around it
    p = pad(u1, "", (3, 3.5), pcbnew.PAD_SHAPE_CIRCLE, (1.0, 1.0), pcbnew.PAD_ATTRIB_NPTH)
    p.SetDrillSize(V(1.0, 1.0))
    p = pad(u1, "", (5, 3.5), pcbnew.PAD_SHAPE_CIRCLE, (1.6, 1.6), pcbnew.PAD_ATTRIB_NPTH)
    p.SetDrillSize(V(0.9, 0.9))
    p = pad(u1, "12", (-2, 3.5), pcbnew.PAD_SHAPE_RECT, (0.8, 0.5), net="MULTI")

    # footprint copper graphics and text
    def fp_shape(fp, kind, layer, width, filled=False, **kw):
        s = pcbnew.PCB_SHAPE(fp, kind)
        s.SetLayer(layer)
        s.SetWidth(int(width * MM))
        s.SetFilled(filled)
        fp.Add(s)
        for k, v in kw.items():
            getattr(s, k)(v)
        return s
    s = fp_shape(u1, pcbnew.SHAPE_T_SEGMENT, pcbnew.F_Cu, 0.25)
    s.SetStart(u1.GetPosition() + V(-6, -5))
    s.SetEnd(u1.GetPosition() + V(-3, -5.5))
    s = fp_shape(u1, pcbnew.SHAPE_T_ARC, pcbnew.F_Cu, 0.3)
    c0 = u1.GetPosition()
    s.SetArcGeometry(c0 + V(6, -6), c0 + V(7.5, -4.5), c0 + V(6, -3))
    s = fp_shape(u1, pcbnew.SHAPE_T_CIRCLE, pcbnew.B_Cu, 0.2)
    s.SetCenter(c0 + V(7, 2))
    s.SetEnd(c0 + V(8, 2))
    t = pcbnew.PCB_TEXT(u1)
    t.SetText("FPTXT")
    t.SetLayer(pcbnew.F_Cu)
    t.SetTextSize(V(1.2, 0.9))
    t.SetTextThickness(int(0.15 * MM))
    u1.Add(t)
    t.SetPosition(c0 + V(-6, 5))
    t.SetTextAngleDegrees(40)
    val = u1.GetField(pcbnew.FIELD_T_VALUE) if hasattr(pcbnew, "FIELD_T_VALUE") else u1.Value()
    val.SetLayer(pcbnew.F_Cu)
    val.SetVisible(True)
    val.SetPosition(c0 + V(0, 6.5))
    ref = u1.Reference()
    ref.SetLayer(pcbnew.F_SilkS)
    # rule area inside the rotated footprint (keep tracks out)
    z = pcbnew.ZONE(u1)
    z.SetIsRuleArea(True)
    z.SetDoNotAllowTracks(True)
    z.SetDoNotAllowVias(True)
    z.SetLayerSet(pcbnew.LSET.AllCuMask())
    ol = z.Outline()
    ol.NewOutline()
    for dx, dy in ((7, 4), (9, 4), (9, 6), (7, 6)):
        q = c0 + V(dx, dy)
        ol.Append(q.x, q.y)
    u1.Add(z)

    # ---- U2: rotated 45 deg, flipped to B.Cu
    u2 = pcbnew.FOOTPRINT(b)
    u2.SetReference("U2")
    u2.SetValue("BACK")
    u2.SetFPID(pcbnew.LIB_ID("fixture", "U2_BACK"))
    u2.SetPosition(V(55, 25))
    b.Add(u2)
    for i, net in enumerate(("USB_D+", "USB_D-", "HV1", "GND")):
        p = pad(u2, str(i + 1), (-1.5 + i, -2), pcbnew.PAD_SHAPE_ROUNDRECT, (0.6, 1.2), net=net)
        p.SetRoundRectRadiusRatio(0.25)
    p = pad(u2, "5", (0, 2), pcbnew.PAD_SHAPE_RECT, (2.0, 2.0), pcbnew.PAD_ATTRIB_PTH, net="VCC")
    p.SetDrillSize(V(1.0, 1.0))
    t = pcbnew.PCB_TEXT(u2)
    t.SetText("BACK ${REFERENCE}")
    t.SetLayer(pcbnew.F_Cu)
    t.SetTextSize(V(1.0, 1.0))
    t.SetTextThickness(int(0.15 * MM))
    u2.Add(t)
    t.SetPosition(u2.GetPosition() + V(0, 4))
    u2.SetOrientationDegrees(45)
    u2.Flip(u2.GetPosition(), pcbnew.FLIP_DIRECTION_LEFT_RIGHT)

    # ---- board copper graphics and text
    def shape(kind, layer, width, filled=False, net=None):
        s = pcbnew.PCB_SHAPE(b, kind)
        s.SetLayer(layer)
        s.SetWidth(int(width * MM))
        s.SetFilled(filled)
        if net:
            s.SetNet(nets[net])
        b.Add(s)
        return s
    s = shape(pcbnew.SHAPE_T_SEGMENT, pcbnew.F_Cu, 0.3)
    s.SetStart(V(40, 5))
    s.SetEnd(V(48, 8))
    s = shape(pcbnew.SHAPE_T_ARC, pcbnew.In1_Cu, 0.4)
    s.SetArcGeometry(V(40, 12), V(44, 10), V(48, 12))
    s = shape(pcbnew.SHAPE_T_CIRCLE, pcbnew.F_Cu, 0.2, filled=True, net="GND")
    s.SetCenter(V(52, 6))
    s.SetEnd(V(53.5, 6))
    s = shape(pcbnew.SHAPE_T_CIRCLE, pcbnew.B_Cu, 0.25)
    s.SetCenter(V(58, 6))
    s.SetEnd(V(60, 6))
    s = shape(pcbnew.SHAPE_T_RECTANGLE, pcbnew.F_Cu, 0.2, filled=True)
    s.SetStart(V(62, 4))
    s.SetEnd(V(66, 7))
    s = shape(pcbnew.SHAPE_T_RECTANGLE, pcbnew.In2_Cu, 0.2)
    s.SetStart(V(62, 9))
    s.SetEnd(V(66, 12))
    s = shape(pcbnew.SHAPE_T_POLY, pcbnew.F_Cu, 0.1, filled=True)
    s.SetPolyPoints([V(68, 4), V(74, 4), V(74, 9), V(71, 7), V(68, 9)])
    s = shape(pcbnew.SHAPE_T_BEZIER, pcbnew.B_Cu, 0.3)
    s.SetStart(V(40, 40))
    s.SetBezierC1(V(43, 34))
    s.SetBezierC2(V(47, 46))
    s.SetEnd(V(50, 40))
    s.RebuildBezierToSegmentsPointsList(int(0.005 * MM))

    def text(txt, layer, pos, size, thick, angle=0.0, **flags):
        t = pcbnew.PCB_TEXT(b)
        t.SetText(txt)
        t.SetLayer(layer)
        t.SetTextSize(V(*size))
        t.SetTextThickness(int(thick * MM))
        t.SetPosition(V(*pos))
        t.SetTextAngleDegrees(angle)
        for k, v in flags.items():
            getattr(t, k)(v)
        b.Add(t)
        return t
    text("KNOCKOUT", pcbnew.F_Cu, (10, 44), (1.5, 1.5), 0.2, SetIsKnockout=True)
    text("Two\nLines", pcbnew.In1_Cu, (30, 44), (1.0, 1.6), 0.18, 90,
         SetBold=True, SetItalic=True, SetHorizJustify=pcbnew.GR_TEXT_H_ALIGN_LEFT)
    text("MIRROR", pcbnew.B_Cu, (50, 44), (1.2, 1.2), 0.15, 30, SetMirrored=True,
         SetVertJustify=pcbnew.GR_TEXT_V_ALIGN_TOP)
    text("${TITLE} rev ${REVISION}", pcbnew.F_Cu, (68, 44), (1.0, 1.0), 0.15, 0)
    tb = pcbnew.PCB_TEXTBOX(b)
    tb.SetLayer(pcbnew.F_Cu)
    tb.SetStart(V(6, 30))
    tb.SetEnd(V(16, 36))
    tb.SetText("Text box on copper with several words")
    tb.SetTextSize(V(1.0, 1.0))
    tb.SetTextThickness(int(0.15 * MM))
    tb.SetBorderEnabled(True)
    tb.SetBorderWidth(int(0.15 * MM))
    b.Add(tb)
    # outline-font (TrueType) copper text: KiCad saves the glyph outlines with
    # it (render_cache), which the reader uses
    def ttf(t, face, bold=False):
        t.SetBold(bold)
        t.SetUnresolvedFontName(face)
        t.ResolveFont(None)
        return t
    ttf(text("Wide TTF", pcbnew.F_Cu, (22, 48.3), (1.0, 1.0), 0.15, 20), "Arial Black")
    ttf(text("Knock TTF", pcbnew.In2_Cu, (40, 48.3), (1.0, 1.2), 0.15, 0, SetIsKnockout=True),
        "Verdana", bold=True)
    ttf(text("Mirror TTF", pcbnew.B_Cu, (58, 48.3), (0.9, 0.9), 0.15, 200, SetMirrored=True,
             SetHorizJustify=pcbnew.GR_TEXT_H_ALIGN_RIGHT), "Segoe UI", bold=True)
    tt = pcbnew.PCB_TEXT(u1)
    tt.SetText("FP TTF")
    tt.SetLayer(pcbnew.F_Cu)
    tt.SetTextSize(V(0.9, 0.9))
    tt.SetTextThickness(int(0.15 * MM))
    u1.Add(tt)
    tt.SetPosition(u1.GetPosition() + V(-6, 7))
    tt.SetTextAngleDegrees(-25)
    ttf(tt, "Georgia", bold=True)
    tb2 = pcbnew.PCB_TEXTBOX(b)
    tb2.SetLayer(pcbnew.In1_Cu)
    tb2.SetStart(V(18, 30))
    tb2.SetEnd(V(28, 35))
    tb2.SetText("Outline font text box")
    tb2.SetTextSize(V(1.0, 1.0))
    tb2.SetTextThickness(int(0.15 * MM))
    ttf(tb2, "Arial")
    b.Add(tb2)
    tbk = b.GetTitleBlock()
    tbk.SetTitle("SYNTHETIC")
    tbk.SetRevision("B")

    # ---- vias: padstack, every unconnected-layer mode, connections
    def via(pos, net, mode=None, size=0.8, drill=0.4, layers=(pcbnew.F_Cu, pcbnew.B_Cu), vtype=None):
        v = pcbnew.PCB_VIA(b)
        if vtype is not None:
            v.SetViaType(vtype)
        v.SetPosition(V(*pos))
        v.SetLayerPair(*layers)
        v.SetWidth(int(size * MM))
        v.SetDrill(int(drill * MM))
        if net is not None:
            v.SetNet(nets[net])
        if mode is not None:
            v.Padstack().SetUnconnectedLayerMode(mode)
        b.Add(v)
        return v
    UL = pcbnew
    v = via((30, 30), "SIG1", UL.UNCONNECTED_LAYER_MODE_REMOVE_EXCEPT_START_AND_END)
    ps = v.Padstack()
    ps.SetMode(pcbnew.PADSTACK.MODE_FRONT_INNER_BACK)
    ps.SetSize(V(0.5, 0.5), pcbnew.PADSTACK.INNER_LAYERS)
    ps.SetSize(V(0.7, 0.7), pcbnew.B_Cu)
    via((33, 30), "SIG2", UL.UNCONNECTED_LAYER_MODE_REMOVE_ALL)
    via((36, 30), "SIG3", UL.UNCONNECTED_LAYER_MODE_START_END_ONLY)
    via((39, 30), "SIG4", UL.UNCONNECTED_LAYER_MODE_KEEP_ALL)
    via((42, 30), "SIG5", UL.UNCONNECTED_LAYER_MODE_REMOVE_ALL)          # overlaps the next one
    via((42.7, 30), "SIG5", UL.UNCONNECTED_LAYER_MODE_REMOVE_ALL)
    via((45, 30), "VCC", UL.UNCONNECTED_LAYER_MODE_REMOVE_ALL)           # touches the next one only
    via((45.8, 30), "VCC", UL.UNCONNECTED_LAYER_MODE_REMOVE_ALL)
    via((48, 30), "GND", UL.UNCONNECTED_LAYER_MODE_REMOVE_ALL, size=0.6, drill=0.3,
        layers=(pcbnew.F_Cu, pcbnew.In1_Cu), vtype=pcbnew.VIATYPE_BLIND)

    # tracks that connect some of them on inner layers
    def track(a, b_, layer, net, width=0.2):
        t = pcbnew.PCB_TRACK(b)
        t.SetStart(V(*a))
        t.SetEnd(V(*b_))
        t.SetLayer(layer)
        t.SetWidth(int(width * MM))
        if net is not None:
            t.SetNet(nets[net])
        b.Add(t)
    track((30, 30), (30, 34), pcbnew.In2_Cu, "SIG1")
    track((33, 34), (33, 30), pcbnew.In1_Cu, "SIG2")
    track((36, 27), (36, 33), pcbnew.In2_Cu, "SIG3")                  # passes over the centre
    pad9 = [p for p in u1.Pads() if p.GetNumber() == "9"][0]
    q = pad9.GetPosition()
    track((q.x / MM, q.y / MM), (q.x / MM + 3, q.y / MM + 3), pcbnew.In1_Cu, "SIG2")

    # ---- flashing rules measured on KiCad 10.0.8, one net per case (y = 36..47)
    # A "remove unused" pad or via is only its hole on layers it may lose, so
    # connections there go through the hole; a pad ignores other remove-unused
    # pads; the heatsink property changes nothing.
    RA = UL.UNCONNECTED_LAYER_MODE_REMOVE_ALL
    RE = UL.UNCONNECTED_LAYER_MODE_REMOVE_EXCEPT_START_AND_END
    KA = UL.UNCONNECTED_LAYER_MODE_KEEP_ALL
    fl_n = [0]

    def fnet():
        fl_n[0] += 1
        name = f"FL{fl_n[0]}"
        ni = pcbnew.NETINFO_ITEM(b, name)
        b.Add(ni)
        nets[name] = ni
        return name

    def tht(pos, net, mode, size=1.6, drill=0.8, shape=pcbnew.PAD_SHAPE_CIRCLE):
        fp = pcbnew.FOOTPRINT(b)
        fp.SetReference(f"FL{len(list(b.GetFootprints())) + 1}")
        fp.SetPosition(V(*pos))
        b.Add(fp)
        q = pcbnew.PAD(fp)
        q.SetNumber("1")
        q.SetAttribute(pcbnew.PAD_ATTRIB_PTH)
        q.SetShape(shape)
        q.SetSize(V(size, size))
        q.SetDrillSize(V(drill, drill))
        q.SetLayerSet(q.PTHMask())
        fp.Add(q)
        q.SetFPRelativePosition(V(0, 0))
        q.SetNet(nets[net])
        q.Padstack().SetUnconnectedLayerMode(mode)
        return q

    def smd_pad(pos, net, size=1.0):
        fp = pcbnew.FOOTPRINT(b)
        fp.SetReference(f"FL{len(list(b.GetFootprints())) + 1}")
        fp.SetPosition(V(*pos))
        b.Add(fp)
        q = pcbnew.PAD(fp)
        q.SetNumber("1")
        q.SetAttribute(pcbnew.PAD_ATTRIB_SMD)
        q.SetShape(pcbnew.PAD_SHAPE_CIRCLE)
        q.SetSize(V(size, size))
        q.SetLayerSet(q.SMDMask())
        fp.Add(q)
        q.SetFPRelativePosition(V(0, 0))
        q.SetNet(nets[net])

    n = fnet(); via((32, 37), n, RA); via((32.3, 37), n, RA)             # holes overlap: all
    n = fnet(); via((35, 37), n, RA); via((35.5, 37), n, KA)             # hole meets copper: all
    n = fnet(); via((38, 37), n, RA); via((38.65, 37), n, KA)            # copper only: none
    n = fnet(); via((41, 37), n, RE); via((41.7, 37), n, RE)             # end-layer copper: all
    n = fnet(); via((44, 37), n, RA); track((43, 37.25), (45, 37.25), pcbnew.In1_Cu, n)   # through the hole
    n = fnet(); via((47, 37), n, RA); track((46, 37.3), (48, 37.3), pcbnew.In1_Cu, n)     # touches the hole
    n = fnet(); tht((32, 41), n, RA); tht((32.7, 41), n, RA)              # pad ignores a RU pad
    track((32.7, 41), (32.7, 43.5), pcbnew.In1_Cu, n)
    n = fnet(); tht((36, 41), n, RA); tht((37.0, 41), n, KA)              # keep-all pad counts
    n = fnet(); tht((40, 41), n, RA); tht((41.1, 41), n, RE)              # RE pad does not
    track((41.1, 41), (41.1, 43.5), pcbnew.In1_Cu, n)
    n = fnet(); tht((45, 41), n, RE); via((46.0, 41), n, KA)              # RE pad copper on F/B
    n = fnet(); tht((49, 41), n, RA); smd_pad((49.8, 41), n)              # SMD pad counts: F.Cu
    n = fnet(); via((52, 41), n, RA); smd_pad((52.6, 41), n)              # via + SMD pad: F.Cu
    n = fnet()                                                            # slot hole, not a circle;
    q = tht((56, 41), n, RA, shape=pcbnew.PAD_SHAPE_OVAL)                 # hole at the pad position,
    q.SetSize(V(2.4, 1.6))                                                # copper offset from it
    q.SetDrillShape(pcbnew.PAD_DRILL_SHAPE_OBLONG)
    q.SetDrillSize(V(1.6, 0.8))
    q.SetOffset(pcbnew.F_Cu, V(0.3, 0))
    q.SetFPRelativeOrientation(pcbnew.EDA_ANGLE(30, pcbnew.DEGREES_T))
    hs = q.GetEffectiveHoleShape()
    ha, hb = hs.GetSeg().A, hs.GetSeg().B
    lo = ha if (ha.x - q.GetPosition().x) < (hb.x - q.GetPosition().x) else hb
    ax, ay = (lo.x - q.GetPosition().x) / MM, (lo.y - q.GetPosition().y) / MM
    k = 0.45 / math.hypot(ax, ay)
    end = (lo.x / MM + ax * k, lo.y / MM + ay * k)                        # 0.45 past the slot end
    track(end, (end[0] - 2, end[1] + 2), pcbnew.In1_Cu, n)
    via((60, 41), None, RA); track((59, 41), (61, 41), pcbnew.In1_Cu, None)   # no net: nothing

    # GND pour on In2 with a zone-layer connection to pad 6
    zg = pcbnew.ZONE(b)
    zg.SetLayer(pcbnew.In2_Cu)
    zg.SetNet(nets["GND"])
    ol = zg.Outline()
    ol.NewOutline()
    for x, y in ((2, 2), (30, 2), (30, 28), (2, 28)):
        ol.Append(int(x * MM), int(y * MM))
    b.Add(zg)
    return b


PROJECT = {
    "board": {"design_settings": {"rules": {"min_clearance": 0.15, "min_track_width": 0.1,
                                            "min_copper_edge_clearance": 0.3, "max_error": 0.005}}},
    "net_settings": {
        "classes": [
            {"name": "Default", "priority": 2147483647, "clearance": 0.2, "track_width": 0.25,
             "via_diameter": 0.8, "via_drill": 0.4, "diff_pair_width": 0.2, "diff_pair_gap": 0.25},
            {"name": "HV", "priority": 0, "clearance": 0.6, "track_width": 0.4},
            {"name": "Fine", "priority": 1, "clearance": 0.12, "track_width": 0.15},
            {"name": "USB", "priority": 2, "clearance": 0.18},
        ],
        "netclass_patterns": [{"netclass": "HV", "pattern": "HV*"},
                              {"netclass": "USB", "pattern": "/?USB_D[+-]"}],
        "netclass_assignments": {"MULTI": ["Fine", "HV"]},
    },
    "meta": {"filename": "synthetic.kicad_pro", "version": 3},
}


_UUID = __import__("re").compile(r'"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})"')
_VOLATILE = {"uuid", "filled_polygon", "fill", "render_cache", "zone_layer_connections"}


def stable_uuids(text: str) -> str:
    """Give every item a uuid derived from what it is, so rebuilding the board
    changes only what changed (KiCad makes new random uuids on every build).

    An item's identity: its parent's, its kind, and for a footprint its
    reference, for a pad its number, for a property its name, else its content
    without volatile parts (uuids, zone fills, render caches); plus a count
    among siblings with the same identity. Every occurrence of an old uuid in
    the file is replaced, so references (group members) stay consistent."""
    import hashlib
    import uuid as uuidlib
    from autorouter.io.sexpr import Node, dumps, parse
    ns = uuidlib.UUID("6f1c2f9e-6d2a-4f1e-9d7b-3a0c8e5b2a10")
    mapping: dict = {}

    def content(n):
        return Node([c for c in n if not (isinstance(c, Node) and (c.head in _VOLATILE or c.get("uuid") is not None))])

    def ident(n):
        if n.head == "footprint":
            ref = next((str(p.atoms()[1]) for p in n.nodes("property") if p.atoms()[:1] == ["Reference"]), "")
            return f"footprint:{n.atoms()[0] if n.atoms() else ''}:{ref}"
        if n.head == "pad":
            return f"pad:{n.atoms()[0] if n.atoms() else ''}"
        if n.head == "property":
            return f"property:{n.atoms()[0] if n.atoms() else ''}"
        return n.head + ":" + hashlib.sha1(dumps(content(n)).encode("utf-8")).hexdigest()[:16]

    def walk(n, parent_key):
        seen: dict = {}
        for c in n.nodes():
            u = c.get("uuid")
            key = parent_key
            if u is not None and u.atoms():
                base = parent_key + "/" + ident(c)
                k = seen.get(base, 0)
                seen[base] = k + 1
                key = f"{base}#{k}"
                mapping.setdefault(str(u.atoms()[0]), str(uuidlib.uuid5(ns, key)))
            walk(c, key)

    walk(parse(text), "")
    return _sorted_items(_UUID.sub(lambda m: '"' + mapping.get(m.group(1), m.group(1)) + '"', text))


def _sorted_items(text: str) -> str:
    """Each run of top-level items of one kind (KiCad writes all footprints,
    then all drawings, then tracks and vias mixed, ...), sorted by uuid: KiCad
    keeps the build order, which follows the random uuids it made."""
    from autorouter.io.sexpr import parse
    kids = list(parse(text).nodes())

    def kind(n):
        h = n.head
        return "track" if h in ("segment", "arc", "via") else "drawing" if h.startswith("gr_") else h

    out, pos, i = [], 0, 0
    while i < len(kids):
        j = i
        while j < len(kids) and kind(kids[j]) == kind(kids[i]):
            j += 1
        run = kids[i:j]
        key = lambda n: str(n.value("uuid", "")) if n.get("uuid") is not None else ""
        if len(run) > 1 and all(key(n) for n in run):
            seps = [text[pos:run[0].span[0]]] + [text[a.span[1]:b.span[0]] for a, b in zip(run, run[1:])]
            for sep, n in zip(seps, sorted(run, key=key)):
                out.append(sep + text[n.span[0]:n.span[1]])
            pos = run[-1].span[1]
        i = j
    out.append(text[pos:])
    return "".join(out)


def main():
    global OUT
    if len(sys.argv) > 1:                            # another folder (to check reproducibility)
        OUT = os.path.abspath(sys.argv[1])
    os.makedirs(OUT, exist_ok=True)
    pro = os.path.join(OUT, "synthetic.kicad_pro")
    with open(pro, "w", encoding="utf-8") as f:
        json.dump(PROJECT, f, indent=2)
    b = build()
    path = os.path.join(OUT, "synthetic.kicad_pcb")
    pcbnew.SaveBoard(path, b)
    with open(pro, "w", encoding="utf-8") as f:      # SaveBoard may rewrite it
        json.dump(PROJECT, f, indent=2)
    # Zone fills (and KiCad's zone-connection caches) come from kicad-cli:
    # pcbnew's ZONE_FILLER crashes when run outside the editor.
    sys.path.insert(0, os.path.dirname(os.path.dirname(HERE)))
    from autorouter.kicad_cli import drc
    report = drc(path, os.path.join(OUT, "drc.json"), refill_zones=True, save_board=True)
    os.remove(os.path.join(OUT, "drc.json"))
    with open(path, encoding="utf-8") as f:
        text = f.read()
    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write(stable_uuids(text))
    print("wrote", path, "-", len(report.get("violations", [])), "DRC violations (expected: it is a parser fixture)")


if __name__ == "__main__":
    from tests.kicad_python import no_problems
    with no_problems("building the fixture"):      # what pcbnew built after one is not trusted
        code = main()
    sys.exit(code)
