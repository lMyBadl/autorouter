"""Neutral board model. Integer nanometres, degrees, layer names as KiCad writes them.

Nothing here imports KiCad. Adapters (file reader, IPC plugin) fill it in.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

from .geometry import Pt, Shape


@dataclass
class CopperLayer:
    index: int          # KiCad layer id (F.Cu=0, B.Cu=2, In1.Cu=4, ...)
    name: str
    kind: str           # signal / power / mixed / jumper
    order: int = 0      # 0 = top ... n-1 = bottom


@dataclass
class Drill:
    w: int              # == h for round holes
    h: int
    plated: bool

    @property
    def round(self) -> bool:
        return self.w == self.h


@dataclass
class Pad:
    footprint: str              # reference designator, e.g. "U3"
    number: str
    kind: str                   # smd / thru_hole / np_thru_hole / connect
    net: Optional[str]
    pos: Pt                     # absolute hole/anchor position
    angle: float                # absolute orientation (already includes the footprint's)
    layers: list[str]           # copper layers where KiCad flashes copper now
    shapes: dict[str, Shape]    # copper layer -> absolute shape (for every span layer)
    drill: Optional[Drill] = None
    local_clearance: Optional[int] = None   # pad override, else footprint override
    die_length: int = 0
    zone_connect: Optional[int] = None      # 0 none, 1 thermal, 2 solid, 3 tht thermal
    uuid: str = ""
    shape_name: str = ""
    span_layers: list[str] = field(default_factory=list)  # copper layers the pad is on (connectable)
    remove_unused_layers: bool = False
    keep_end_layers: bool = False
    zone_layers: tuple[str, ...] = ()       # KiCad's cache: layers a zone fill connects to
    heatsink: bool = False                  # KiCad heatsink property (flashing ignores it)
    start_end_only: bool = False            # not valid on pads in KiCad 10.0.8 (warned)
    machined: tuple[str, ...] = ()          # KiCad 10 backdrill / post-machining nodes (warned)

    def __post_init__(self):
        if not self.span_layers:
            self.span_layers = list(self.layers)

    def hole_shape(self):
        """The drilled hole as an exact capsule (round or slot), or None."""
        from .geometry import Capsule, place
        if self.drill is None:
            return None
        w, h = self.drill.w, self.drill.h
        if w == h:
            return Capsule(self.pos, self.pos, w // 2)
        if w > h:
            d = (w - h) / 2
            return Capsule(place((-d, 0), self.pos, self.angle), place((d, 0), self.pos, self.angle), h // 2)
        d = (h - w) / 2
        return Capsule(place((0, -d), self.pos, self.angle), place((0, d), self.pos, self.angle), w // 2)

    @property
    def ident(self) -> str:
        return f"{self.footprint}-{self.number}"


@dataclass
class Track:
    start: Pt
    end: Pt
    width: int
    layer: str
    net: Optional[str]
    locked: bool = False
    uuid: str = ""
    mid: Optional[Pt] = None    # set for arcs


@dataclass
class Via:
    pos: Pt
    size: int
    drill: int
    layers: tuple[str, str]     # (start, end); through vias span F.Cu..B.Cu
    net: Optional[str]
    locked: bool = False
    via_type: str = "through"   # through / blind / buried / micro
    uuid: str = ""
    sizes: dict[str, int] = field(default_factory=dict)   # padstack: layer -> diameter override
    remove_unused_layers: bool = False
    keep_end_layers: bool = False
    zone_layers: tuple[str, ...] = ()       # KiCad's cache: layers a zone fill connects to
    start_end_only: bool = False            # KiCad 10: copper on the start and end layers only
    machined: tuple[str, ...] = ()          # KiCad 10 backdrill / post-machining nodes (warned)
    flashed: Optional[list[str]] = None     # layers with copper now; None = every span layer
    # Source text of the via's children the model does not interpret (capping,
    # covering, plugging, filling, free, teardrops, padstack, machining). The
    # writer copies them verbatim, so a round trip loses nothing; `sizes` and
    # `machined` are read from them and are not written back separately.
    extra: tuple[str, ...] = ()

    def size_on(self, layer: str) -> int:
        return self.sizes.get(layer, self.size)

    @property
    def max_size(self) -> int:
        return max([self.size, *self.sizes.values()])


@dataclass
class KeepoutFlags:
    tracks: bool = False        # True = not allowed
    vias: bool = False
    pads: bool = False
    copperpour: bool = False
    footprints: bool = False

    def any_routing(self) -> bool:
        return self.tracks or self.vias


@dataclass
class Zone:
    net: Optional[str]
    layers: list[str]
    outlines: list[list[Pt]]                 # main outline + extra outlines
    filled: dict[str, list[list[Pt]]] = field(default_factory=dict)   # layer -> polygons
    name: str = ""
    priority: int = 0
    keepout: Optional[KeepoutFlags] = None   # set => rule area
    connect_pads: str = "thermal"            # thermal / yes / no / thru_hole_only
    clearance: int = 0
    min_thickness: int = 0
    thermal_gap: int = 0
    thermal_bridge_width: int = 0
    footprint: Optional[str] = None          # owning footprint, if any
    uuid: str = ""
    outline_sag: int = 0                     # arcs in the outline: true edge up to this far outside
    teardrop: str = ""                       # KiCad 8+ teardrop ("padvia" / "track_end"): copper, not a pour

    @property
    def is_rule_area(self) -> bool:
        return self.keepout is not None

    @property
    def is_pour(self) -> bool:
        """A copper pour: not a rule area and not a teardrop."""
        return self.keepout is None and not self.teardrop


@dataclass
class EdgeShape:
    kind: str                   # line / arc / circle / rect / poly / curve
    pts: list[Pt]               # polyline approximation (closed shapes repeat nothing)
    width: int
    closed: bool = False
    footprint: Optional[str] = None
    sag: int = 0                # how far the true curve may lie outside the polyline (nm)


@dataclass
class CopperGraphic:
    """Copper that is neither pad, track nor zone: shapes and text on copper layers.

    ``shape`` always contains the true copper (arcs widened by their chord
    error; text by a box that encloses every glyph), so it is safe as an obstacle.
    """
    kind: str                   # line / arc / circle / rect / poly / curve / text / textbox
    layer: str
    shape: Shape
    net: Optional[str] = None
    footprint: Optional[str] = None
    exact: bool = True          # False when the shape is an enclosing approximation
    uuid: str = ""


@dataclass
class Footprint:
    ref: str
    lib_id: str
    layer: str
    pos: Pt
    angle: float
    locked: bool = False
    local_clearance: Optional[int] = None
    uuid: str = ""


@dataclass
class Board:
    path: str
    version: int
    copper: list[CopperLayer]
    footprints: list[Footprint] = field(default_factory=list)
    pads: list[Pad] = field(default_factory=list)
    tracks: list[Track] = field(default_factory=list)
    vias: list[Via] = field(default_factory=list)
    zones: list[Zone] = field(default_factory=list)
    edges: list[EdgeShape] = field(default_factory=list)
    graphics: list[CopperGraphic] = field(default_factory=list)
    nets: list[str] = field(default_factory=list)       # sorted, without ""
    max_error: int = 5000
    thickness: int = 1_600_000
    warnings: list[str] = field(default_factory=list)

    @property
    def copper_names(self) -> list[str]:
        return [c.name for c in self.copper]

    def span(self, start: str, end: str) -> list[str]:
        """Copper layers from start to end inclusive, in stack order."""
        names = self.copper_names
        i, j = names.index(start), names.index(end)
        if i > j:
            i, j = j, i
        return names[i:j + 1]

    def pads_by_net(self) -> dict[str, list[Pad]]:
        out: dict[str, list[Pad]] = {}
        for p in self.pads:
            if p.net:
                out.setdefault(p.net, []).append(p)
        return {k: out[k] for k in sorted(out)}

    def zone_nets(self) -> set[str]:
        """Nets that own a copper pour (teardrops do not count)."""
        return {z.net for z in self.zones if z.net and z.is_pour}
