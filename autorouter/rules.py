"""Design-rule resolution: effective netclass, clearances, widths, via sizes.

KiCad's order, pinned to 1 um by the DRC probe (tests/drc_probe.py):

Clearance between two items on a layer:
1. if either item is a pad with a clearance override (its own, else its
   footprint's; 0 means none), the larger override, never below the board
   minimum clearance; netclasses and custom rules are not consulted;
2. else the last matching custom rule (.kicad_dru) with a ``clearance``
   constraint, condition tried with (A, B) and (B, A); this wins even when it
   is below the board minimum clearance;
3. else the larger of the two items' own clearances (netclass value; a zone's
   own clearance if larger), never below the board minimum.
Hole clearance: the hole owner's override (floored at the board minimum hole
clearance), else the last matching rule, else the board minimum. Hole-to-hole,
edge clearance and track width: the last matching rule, else the board
minimum; overrides play no part. In every case a custom rule may go below the
board minimum.

Every query that can meet a layer-scoped custom rule must say which layer it is
about. Queries about an item that spans layers with no single layer (via size,
hole-to-hole) are evaluated on every layer the item is on, and the strictest
result is kept.
"""

from __future__ import annotations

from typing import Iterable, Optional

from .geometry import Capsule, RPoly, arc_points
from .geometry_exact import point_in_polygon, segments_intersect, seg_seg_dist_ge, shapes_overlap
from .io.kicad_dru import (Constraint, DruResult, ItemView, LayerRequired, PositionDependent,
                           wild_eq)
from .io.kicad_pro import NetClass, Project, effective_netclass
from .model import Board, CopperGraphic, Pad, Track, Via, Zone


def match_dp_suffix(name: str) -> Optional[tuple[int, str, str]]:
    """Port of KiCad's MatchDpSuffix.

    Scans from the end, skipping digits and underscores, for a final P/N/+/-.
    Returns (sign, base_name, complement_name) or None. sign is +1 for P/+.
    """
    rv = 0
    count = 0
    comp = ""
    for ch in reversed(name):
        count += 1
        if ch.isdigit() and ch.isascii() or ch == "_":
            continue
        if ch == "+":
            comp, rv = "-", 1
        elif ch == "-":
            comp, rv = "+", -1
        elif ch == "N":
            comp, rv = "P", -1
        elif ch == "P":
            comp, rv = "N", 1
        break
    if rv == 0:
        return None
    base = name[:len(name) - count]
    return rv, base, base + comp + name[len(name) - count + 1:]


class Rules:
    def __init__(self, board: Board, project: Project, dru: Optional[DruResult] = None):
        self.board = board
        self.proj = project
        self.dru = dru or DruResult()
        self.br = project.rules
        self.messages: list[tuple[str, str]] = []      # runtime (level, text), each once
        self._nc: dict[Optional[str], NetClass] = {}
        nets = set(board.nets)
        self.diff_pairs: dict[str, str] = {}
        for n in board.nets:
            m = match_dp_suffix(n)
            if m and m[2] in nets and m[1]:
                self.diff_pairs[n] = m[2]
        self._rules_by_kind: dict[str, list] = {}
        for r in sorted(self.dru.rules, key=lambda r: r.index):
            for c in r.constraints:
                self._rules_by_kind.setdefault(c.kind, []).append((r, c))

    def _note(self, level: str, text: str):
        if (level, text) not in self.messages:
            self.messages.append((level, text))

    # ------------------------------------------------------------ netclasses

    def netclass(self, net: Optional[str]) -> NetClass:
        nc = self._nc.get(net)
        if nc is None:
            nc = self._nc[net] = effective_netclass(self.proj, net)
        return nc

    def item_layers(self, item) -> list[str]:
        """Every copper layer the item is on (KiCad's IsOnLayer)."""
        if isinstance(item, Pad):
            return list(item.span_layers)
        if isinstance(item, Via):
            return self.board.span(*item.layers)
        if isinstance(item, (Track, CopperGraphic)):
            return [item.layer]
        if isinstance(item, Zone):
            return list(item.layers)
        if isinstance(item, ItemView):
            return list(item.layers)
        raise TypeError(f"no layers for {type(item).__name__}")

    def view(self, item, layer: Optional[str] = None) -> ItemView:
        if isinstance(item, ItemView):
            return item
        v = self._view(item, layer)
        v.area_test = lambda pat, mode, L, item=item: self.in_area(item, pat, mode, L)
        return v

    # ------------------------------------------------------------ areas

    def copper_shape(self, item, layer: str):
        """The item's copper on a layer, as KiCad's GetEffectiveShape gives it
        (a pad or via not flashed there is its hole), or None if it has none."""
        if isinstance(item, Pad):
            if layer in item.layers:
                return item.shapes.get(layer)
            h = item.hole_shape()
            return (h,) if h is not None and layer in item.span_layers else None
        if isinstance(item, Via):
            if layer not in self.board.span(*item.layers):
                return None
            flashed = item.flashed is None or layer in item.flashed
            d = item.size_on(layer) if flashed else item.drill
            return (Capsule(item.pos, item.pos, d // 2),)
        if isinstance(item, Track):
            if layer != item.layer:
                return None
            pts = [item.start, item.end] if item.mid is None else \
                arc_points(item.start, item.mid, item.end, 1000)
            return tuple(Capsule(a, b, item.width // 2) for a, b in zip(pts, pts[1:]))
        if isinstance(item, CopperGraphic):
            return item.shape if layer == item.layer else None
        if isinstance(item, Zone):
            return tuple(RPoly(tuple(o)) for o in item.outlines) if layer in item.layers else None
        return None

    def in_area(self, item, pattern: str, mode: str, layer: Optional[str]) -> bool:
        """KiCad's intersectsArea / enclosedByArea for an item with a position.

        Intersects: the item's copper on the layer overlaps the area outline.
        (KiCad first shrinks the outline by its DRC epsilon, 0.5 um, so an item
        reaching less than 0.5 um into the area may be judged differently.)
        Enclosed: none of the item's copper on the layer is outside the outline.
        With no layer, any layer both are on counts.
        """
        areas = [z for z in self.board.zones if z is not item and
                 (wild_eq(pattern, z.name, ignore_case=False) or z.uuid == pattern)]
        own = self.item_layers(item)
        for z in areas:
            for ln in ([layer] if layer is not None else own):
                if ln not in z.layers or ln not in own:
                    continue
                sh = self.copper_shape(item, ln)
                if not sh:
                    continue
                for outline in z.outlines:
                    poly = RPoly(tuple(outline))
                    if mode == "intersects" and shapes_overlap(sh, (poly,)):
                        return True
                    if mode == "enclosed" and all(_enclosed(p, outline) for p in sh):
                        return True
        return False

    def _view(self, item, layer: Optional[str] = None) -> ItemView:
        net = getattr(item, "net", None)
        nc = self.netclass(net)
        members = nc.members or (nc.name,)
        layers = tuple(self.item_layers(item))
        dp = net in self.diff_pairs
        if isinstance(item, Pad):
            return ItemView("Pad", net, nc.name, members, layer, item.footprint,
                            plated=item.kind != "np_thru_hole", diff_pair=dp, layers=layers)
        if isinstance(item, Via):
            return ItemView("Via", net, nc.name, members, layer, None, True, dp, item.via_type,
                            layers=layers)
        if isinstance(item, Track):
            return ItemView("Track" if item.mid is None else "Arc", net, nc.name, members,
                            item.layer, None, True, dp, layers=layers)
        if isinstance(item, Zone):
            return ItemView("Zone", net, nc.name, members, layer, item.footprint, True, dp,
                            layers=layers)
        if isinstance(item, CopperGraphic):
            kind = "Text" if item.kind in ("text", "textbox") else "Graphic"
            return ItemView(kind, net, nc.name, members, item.layer, item.footprint, True, dp,
                            layers=layers)
        raise TypeError(f"no rule view for {type(item).__name__}")

    def track_view(self, net: Optional[str], layer: str) -> ItemView:
        nc = self.netclass(net)
        return ItemView("Track", net, nc.name, nc.members or (nc.name,), layer, None, True,
                        net in self.diff_pairs, layers=(layer,))

    def via_view(self, net: Optional[str], layer: Optional[str], via_type: str = "through",
                 span: Optional[tuple[str, str]] = None) -> ItemView:
        """A via not placed yet. ``span``: its (start, end) layers; default all."""
        nc = self.netclass(net)
        layers = tuple(self.board.span(*span)) if span else tuple(self.board.copper_names)
        return ItemView("Via", net, nc.name, nc.members or (nc.name,), layer, None, True,
                        net in self.diff_pairs, via_type, layers=layers)

    # ------------------------------------------------------------ custom rules

    def custom(self, kind: str, A: ItemView, B: Optional[ItemView] = None,
               layer: Optional[str] = None, any_layer: bool = False) -> Optional[Constraint]:
        """Last matching custom-rule constraint of this kind, or None.

        With any_layer, a rule's layer scope is ignored, as KiCad does for the
        constraints it checks without a layer: hole_size, hole_to_hole and
        edge_clearance (probed). Otherwise raises LayerRequired if a
        layer-scoped rule of this kind exists and no layer was given.
        """
        found = None
        for rule, con in self._rules_by_kind.get(kind, ()):
            if not any_layer and not rule.applies_to_layer(layer):
                continue
            if rule.condition is None:
                found = con
                continue
            try:
                ok = rule.condition(A, B, layer) or (B is not None and rule.condition(B, A, layer))
            except PositionDependent as e:
                self._note("warning", f"rule {rule.name!r} depends on where an item is ({e}); "
                                      "queries without a position treat it as not matching")
                ok = False
            except Exception as e:     # noqa: BLE001 - reported, never silent
                self._note("warning", f"rule {rule.name!r}: condition could not be evaluated "
                                      f"({type(e).__name__}: {e}); treated as not matching")
                ok = False
            if ok:
                found = con
        return found

    # ------------------------------------------------------------ clearances

    @staticmethod
    def clearance_override(item) -> Optional[int]:
        """A pad's local clearance override (its own, else its footprint's), or
        None. A value of 0 is no override: KiCad then uses the netclass, and a
        pad's own 0 still hides the footprint's value (probed)."""
        if isinstance(item, Pad) and item.local_clearance:
            return item.local_clearance
        return None

    def own_clearance(self, item, layer: Optional[str] = None) -> int:
        """Item's own clearance, as pcbnew's GetOwnClearance reports it:
        local override, else netclass (a zone: the larger of its own clearance
        and its netclass); never below the board minimum."""
        o = self.clearance_override(item)
        if o is not None:
            val = o
        elif isinstance(item, Zone) and not item.is_rule_area:
            val = max(item.clearance, self.netclass(item.net).clearance)
        else:
            val = self.netclass(getattr(item, "net", None)).clearance
        return max(val, self.br.min_clearance)

    def _query_layer(self, a, b, layer: Optional[str]) -> str:
        if layer is not None:
            return layer
        la, lb = self.item_layers(a), self.item_layers(b)
        if isinstance(a, (Track, CopperGraphic)) and isinstance(b, (Track, CopperGraphic)) \
                and la == lb:
            return la[0]
        raise LayerRequired("clearance involving pads, vias, zones or tracks on different "
                            "layers needs an explicit layer")

    def clearance(self, a, b, layer: Optional[str] = None) -> int:
        """Copper to copper between two items, on one layer.

        An NPTH pad that is no copper item (``copper_item``) but has copper
        here is checked by KiCad 10.0.8 only through an override (probed on
        a circle over a slot and on padstacks bare on some layers,
        tests/drc_probe.py's npth suite): its own or its footprint's, floored
        at the board minimum, even when the other item's is larger; else the
        other pad's own override, not floored (its footprint's does not
        count); else none at all, netclasses and custom rules included. Then
        this gives the clearance it would give a copper item, which the
        router keeps from that copper anyway. Two such pads: not probed; the
        same."""
        layer = self._query_layer(a, b, layer)
        if self.copper_item(a) != self.copper_item(b):
            n, x = (b, a) if self.copper_item(a) else (a, b)
            own = self.clearance_override(n)
            if own is not None:
                return max(own, self.br.min_clearance)
            if isinstance(x, Pad) and x.pad_clearance:
                return x.pad_clearance
        overrides = [o for o in (self.clearance_override(a), self.clearance_override(b))
                     if o is not None]
        if overrides:
            # an override beats netclasses and custom rules; board minimum is its floor
            return max(max(overrides), self.br.min_clearance)
        A, B = self.view(a, layer), self.view(b, layer)
        c = self.custom("clearance", A, B, layer)
        if c is not None and c.min is not None:
            return c.min                  # KiCad lets a custom rule go below the board minimum
        return max(self.own_clearance(a, layer), self.own_clearance(b, layer))

    @staticmethod
    def copper_item(item) -> bool:
        """KiCad's IsOnCopperLayer, which decides whether the other item's
        override applies (``hole_clearance``, ``clearance``): False for an
        NPTH pad with a ringless layer, bare everywhere or not
        (``Pad.copper_item``); True for every item that is not a pad."""
        return not isinstance(item, Pad) or item.copper_item

    def hole_clearance(self, copper, hole_owner, layer: str) -> int:
        """Copper to another item's drilled hole, on one layer.

        Overrides first: the hole owner's, and the copper item's unless the
        hole owner is no copper item (``copper_item``). KiCad applies an
        item's override only against a copper item, so an SMD pad's override
        counts against a via's hole, even on a layer where the via has no
        copper, but not against a bare NPTH hole, nor against the hole of an
        NPTH pad with a ringless layer (probed). The larger override wins,
        floored at the board minimum hole clearance. Else the last matching
        custom rule on this layer, which may go below the board minimum; else
        the board minimum. Netclasses play no part (probed).

        KiCad 10.0.8 never checks the hole of an NPTH pad written on F.Cu and
        B.Cu only, with a ring there, against inner copper (probed). It checks
        the hole of one that is no copper item on every layer, and that of a
        square pad the size of its hole under its copper. For one that is a
        copper item with copper nowhere (written on In7.Cu on a 4-layer
        board) its check against a pad with an override is racy: from one run
        to the next it uses that override, the board minimum or nothing
        (sampled); this gives the override. Where the copper's own clearance
        is broken as well, KiCad reported only that one (sampled). The value
        returned for a hole KiCad does not check is what the rule above
        gives: the router keeps that clearance anyway, since the hole is
        real."""
        overrides = [self.clearance_override(hole_owner)]
        if self.copper_item(hole_owner):
            overrides.append(self.clearance_override(copper))
        overrides = [o for o in overrides if o is not None]
        if overrides:
            return max(max(overrides), self.br.min_hole_clearance)
        c = self.custom("hole_clearance", self.view(copper, layer), self.view(hole_owner, layer), layer)
        if c is not None and c.min is not None:
            return c.min
        return self.br.min_hole_clearance

    def _rule_or_board(self, kind: str, A: ItemView, B: Optional[ItemView],
                       layers: Iterable[str], board_min: int) -> int:
        """Per layer, the last matching custom rule's min (it may be below the
        board minimum), else the board minimum; the strictest layer wins."""
        best = None
        for ln in layers:
            c = self.custom(kind, A, B, ln)
            v = c.min if c is not None and c.min is not None else board_min
            best = v if best is None else max(best, v)
        return board_min if best is None else best

    def _rule_any_layer(self, kind: str, A: ItemView, B: Optional[ItemView], board_min: int) -> int:
        """The last matching custom rule's min, whatever layer the rule is
        limited to (it may be below the board minimum), else the board minimum."""
        c = self.custom(kind, A, B, None, any_layer=True)
        return c.min if c is not None and c.min is not None else board_min

    def hole_to_hole(self, a, b) -> int:
        """Drill to drill. KiCad checks it without a layer: the last matching
        rule wins whatever layer it names (probed)."""
        return self._rule_any_layer("hole_to_hole", self.view(a), self.view(b),
                                    self.br.min_hole_to_hole)

    def edge_clearance(self, item, layer: Optional[str] = None) -> int:
        """Copper to board edge: Edge.Cuts, and the holes KiCad takes as
        edges (``Pad.hole_is_edge``: NPTH slots; probed, the same value).
        KiCad checks it without a layer: the last
        matching rule wins whatever layer it names, so a rule limited to inner
        layers also applies to an F.Cu track (probed); `layer` is accepted and
        ignored. Pad and footprint overrides do not apply (probed)."""
        return self._rule_any_layer("edge_clearance", self.view(item), None,
                                    self.br.min_copper_edge_clearance)

    def min_clearance_any(self) -> int:
        """Smallest clearance any pair of items could legally have on this board:
        overrides and own clearances are floored by the board minimum, custom
        rules are not."""
        own = [nc.clearance for nc in self.proj.classes.values() if nc.clearance is not None]
        own += [p.local_clearance for p in self.board.pads if p.local_clearance]
        rules = [c.min for r, c in self._rules_by_kind.get("clearance", ()) if c.min is not None]
        return min([max(min(own, default=0), self.br.min_clearance), *rules])

    # ------------------------------------------------------------ sizes

    def min_track_width(self, net: Optional[str], layer: str) -> int:
        """Narrowest track DRC accepts for this net on this layer: the last
        matching track_width rule's min, which may be below the board minimum
        (probed), else the board minimum."""
        return self._rule_or_board("track_width", self.track_view(net, layer), None, [layer],
                                   self.br.min_track_width)

    def track_width(self, net: Optional[str], layer: str) -> int:
        """Width to route with: netclass width, set by a matching rule's opt
        and clamped to its min/max; never below the narrowest legal width."""
        nc = self.netclass(net)
        w = nc.track_width
        c = self.custom("track_width", self.track_view(net, layer), None, layer)
        if c is not None:
            if c.opt is not None:
                w = c.opt
            if c.min is not None:
                w = max(w, c.min)
            if c.max is not None:
                w = min(w, c.max)
        return max(w, self.min_track_width(net, layer))

    def neckdown_floor(self, net: Optional[str], layer: str, config_floor: int = 0) -> int:
        """Narrowest width to neck down to near fine-pitch pads: the narrowest
        legal width, or the config floor if that is wider."""
        return max(self.min_track_width(net, layer), config_floor)

    def min_legal_width(self, net: Optional[str]) -> int:
        """Narrowest width DRC accepts for this net on any copper layer."""
        return min(self.min_track_width(net, ln) for ln in self.board.copper_names)

    def _via_default_min(self, kind: str, net: Optional[str], via_type: str) -> int:
        """The minimum when no rule sets one (KiCad 10.0.8, probed): the
        board minimums, except a microvia's diameter, whose minimum is its
        netclass's microvia diameter; the board's microvia minimum diameter
        is not checked. (A netclass without a microvia size falls back to the
        board's microvia minimum: not measured.)"""
        micro = via_type == "micro"
        if kind == "via_diameter":
            if micro:
                nc = self.netclass(net).uvia_diameter
                return nc if nc is not None else self.br.min_microvia_diameter
            return self.br.min_via_diameter
        return self.br.min_microvia_drill if micro else self.br.min_through_hole

    def _via_limits(self, kind: str, net: Optional[str], via_type: str = "through",
                    span: Optional[tuple[str, str]] = None):
        """(min, max, opt) of a new via's diameter or drill, from the last
        matching rule, picked as KiCad 10.0.8's DRC picks it (probed for
        through, blind, buried and micro vias with one size on all layers):

        - diameter (via_diameter): among the rules that apply on F.Cu only,
          whatever layers the via spans. A rule limited to inner layers or
          B.Cu never applies, even to a buried via on inner layers only, and
          an F.Cu rule applies to a via that does not reach F.Cu.
        - drill (hole_size): whatever layer the rule names.

        The min is the rule's, even below the board minimum, else the default
        minimum (also when the rule sets only a max): the board minimum, the
        microvia one for a microvia's drill, and the netclass's microvia
        diameter for a microvia's diameter (see _via_default_min). Max and opt
        come from the rule only (None if it sets none)."""
        if kind == "via_diameter":
            c = self.custom(kind, self.via_view(net, "F.Cu", via_type, span), None, "F.Cu")
        else:
            c = self.custom(kind, self.via_view(net, None, via_type, span), None, None,
                            any_layer=True)
        lo = c.min if c is not None and c.min is not None else self._via_default_min(kind, net, via_type)
        return lo, (c.max if c is not None else None), (c.opt if c is not None else None)

    def min_via_diameter(self, net: Optional[str], via_type: str = "through",
                         span: Optional[tuple[str, str]] = None) -> int:
        """Smallest via diameter DRC accepts for this net, via type and span
        ((start, end) layers; default all: a rule's condition may ask which
        layers the via is on, ``A.existsOnLayer(...)``)."""
        return self._via_limits("via_diameter", net, via_type, span)[0]

    def max_via_diameter(self, net: Optional[str], via_type: str = "through",
                         span: Optional[tuple[str, str]] = None) -> Optional[int]:
        """Largest via diameter DRC accepts for this net, via type and span, or None."""
        return self._via_limits("via_diameter", net, via_type, span)[1]

    def min_via_drill(self, net: Optional[str], via_type: str = "through",
                      span: Optional[tuple[str, str]] = None) -> int:
        """Smallest via drill DRC accepts for this net, via type and span."""
        return self._via_limits("hole_size", net, via_type, span)[0]

    def max_via_drill(self, net: Optional[str], via_type: str = "through",
                      span: Optional[tuple[str, str]] = None) -> Optional[int]:
        """Largest via drill DRC accepts for this net, via type and span, or None."""
        return self._via_limits("hole_size", net, via_type, span)[1]

    def via_size(self, net: Optional[str], via_type: str = "through",
                 span: Optional[tuple[str, str]] = None) -> tuple[int, int]:
        """Diameter and drill for a new via: a matching rule's opt, else the
        netclass's (its microvia sizes for a microvia); clamped into the
        rule's [min, max] (see _via_limits); then the diameter is raised to
        keep the board's minimum annular ring. Rules no size can meet are
        reported."""
        nc = self.netclass(net)
        micro = via_type == "micro"
        defaults = {"via_diameter": nc.uvia_diameter if micro else nc.via_diameter,
                    "hole_size": nc.uvia_drill if micro else nc.via_drill}
        sizes = []
        for kind in ("via_diameter", "hole_size"):
            lo, hi, opt = self._via_limits(kind, net, via_type, span)
            v = max(opt if opt is not None else (defaults[kind] or 0), lo)
            if hi is not None:
                v = min(v, hi)
            sizes.append((v, lo, hi))
        (dia, dlo, dhi), (drill, _, _) = sizes
        if self.br.min_via_annular_width:
            dia = max(dia, drill + 2 * self.br.min_via_annular_width)
        if dia < dlo or (dhi is not None and dia > dhi) or any(v < lo or (hi is not None and v > hi)
                                                               for v, lo, hi in sizes[1:]):
            self._note("warning", f"net {net!r}: no {via_type} via meets the rules (diameter "
                                  f"{dia} nm, drill {drill} nm chosen); vias of this net will "
                                  "fail DRC")
        return dia, drill


def _enclosed(prim, outline) -> bool:
    """A primitive lies inside a simple polygon (touching the edge allowed)."""
    core = [prim.a, prim.b] if isinstance(prim, Capsule) else list(prim.pts)
    if any(point_in_polygon(q, outline) < 0 for q in core):
        return False
    n = len(outline)
    edges = [(outline[i], outline[(i + 1) % n]) for i in range(n)]
    m = len(core)
    core_edges = [(core[0], core[1])] if isinstance(prim, Capsule) else \
        [(core[i], core[(i + 1) % m]) for i in range(m)]
    for a, b in core_edges:
        for c, d in edges:
            if prim.r > 0 and not seg_seg_dist_ge(a, b, c, d, prim.r):
                return False
            if prim.r == 0 and segments_intersect(a, b, c, d) and not (
                    point_in_polygon(a, outline) == 0 or point_in_polygon(b, outline) == 0):
                return False
    return True
