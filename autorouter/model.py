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
    label: str = ""     # the user's name for it (KiCad shows it for ${LAYER}); "" = name


@dataclass
class Drill:
    w: int              # == h for round holes
    h: int
    plated: bool
    oblong: bool = False    # written (drill oval ...): KiCad's oblong drill shape, even when w == h

    @property
    def round(self) -> bool:
        return self.w == self.h


@dataclass
class Pad:
    footprint: str              # reference designator, e.g. "U3"
    number: str                 # as KiCad loads it: "" for NPTH and copperless pads (kicad_pcb.pad_number)
    kind: str                   # smd / thru_hole / np_thru_hole / connect
    net: Optional[str]
    pos: Pt                     # absolute hole/anchor position
    angle: float                # absolute orientation (already includes the footprint's)
    layers: list[str]           # copper layers where KiCad flashes copper now (kicad_pcb.pad_copper)
    shapes: dict[str, Shape]    # copper layer -> absolute shape (for every span layer)
    drill: Optional[Drill] = None
    local_clearance: Optional[int] = None   # pad override, else footprint override
    pad_clearance: Optional[int] = None     # the pad's own override alone (0: written 0)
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
    # Identity. References repeat (KiCad's tinytapeout demo has 130 footprints
    # named STITCH1), numbers repeat within a footprint, and uuids can repeat
    # (Feather J1), so a pad is its footprint's position in the file, its
    # number, and which pad of that number it is in the footprint.
    fp_index: int = -1
    occurrence: int = 0
    # How far ``shapes`` may reach beyond the pad's true copper (nm): curved
    # pieces of custom pads are chords grown by their sag; None: not known
    # (a shape read as its bounding rectangle).
    excess: Optional[int] = 0
    # KiCad's PAD::IsOnCopperLayer, which decides whether another item's
    # clearance override applies against this pad (Rules.copper_item). False
    # for an NPTH pad with a layer that has no ring (kicad_pcb.npth_copper_item)
    # even where it has copper, and for a pad written with no copper layer.
    copper_item: bool = True
    # KiCad's DRC takes the hole as a board edge, kept the edge clearance from
    # copper (Rules.edge_clearance): an NPTH pad whose drill, as KiCad stores
    # it, is not as wide as high (kicad_pcb.npth_hole_is_edge). The edge is
    # the hole (hole_shape).
    hole_is_edge: bool = False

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
    def key(self) -> tuple[int, str, int]:
        """Unique per pad on a board (see fp_index)."""
        return (self.fp_index, self.number, self.occurrence)

    @property
    def ident(self) -> str:
        """For messages: reference, number and where the pad is, as a user
        finds it in the editor ("U3 pad 1 at (12.70, 30.48) mm"). Not an
        identity: two pads may share all three; ``key`` tells them apart."""
        ref = self.footprint or "(no reference)"
        return f"{ref} pad {self.number or '(no number)'} at ({self.pos[0] / 1e6:.2f}, {self.pos[1] / 1e6:.2f}) mm"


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
    # Source text of children the model does not interpret (fields of a later
    # KiCad, for instance). Copied back verbatim, and only onto an unchanged
    # item: see Via.extra.
    extra: tuple[str, ...] = ()
    read_as: Optional[tuple] = field(default=None, repr=False, compare=False)

    def modeled(self) -> tuple:
        """What the writer writes from the model (all but the uuid)."""
        return (self.start, self.end, self.mid, self.width, self.layer, self.net, self.locked)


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
    # `machined` are read from them and are not written back separately. Some
    # depend on the rest (a padstack repeats the size per layer), so the writer
    # copies them only onto a via whose modeled fields are still those it was
    # read with (`read_as`), and refuses to write a changed via that has them.
    extra: tuple[str, ...] = ()
    read_as: Optional[tuple] = field(default=None, repr=False, compare=False)

    def size_on(self, layer: str) -> int:
        return self.sizes.get(layer, self.size)

    @property
    def max_size(self) -> int:
        return max([self.size, *self.sizes.values()])

    def modeled(self) -> tuple:
        """What the writer writes from the model, plus what it reads from
        ``extra`` (all but the uuid and the derived ``flashed``)."""
        return (self.pos, self.size, self.drill, self.layers, self.net, self.locked,
                self.via_type, tuple(sorted(self.sizes.items())), self.remove_unused_layers,
                self.keep_end_layers, self.zone_layers, self.start_end_only, self.machined)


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
    error; text by a box that encloses every glyph), so it is safe as an
    obstacle. ``excess`` says how far it may reach beyond the true copper:
    twice the chord error for curves, None (not known) for text.
    """
    kind: str                   # line / arc / circle / rect / poly / curve / text / textbox
    layer: str
    shape: Shape
    net: Optional[str] = None
    footprint: Optional[str] = None
    exact: bool = True          # False when the shape is an enclosing approximation
    uuid: str = ""
    font: str = ""              # text: the outline font's face name; "" for KiCad's stroke font
    knockout: bool = False      # text: drawn as a filled box with the glyphs cut out
    text: str = ""              # text: what it says (variables expanded), for messages
    src: int = -1               # text: offset of its node in the file read (text_check finds it by this)
    # text: reader warnings that only say the obstacle is unverified (an
    # unexpanded variable, no saved outlines); text_check draws such text and
    # removes them once KiCad's drawing has checked it
    unchecked: tuple[str, ...] = ()
    excess: Optional[int] = 0   # how far ``shape`` may reach beyond the copper; None: not known

    def __post_init__(self):
        if self.kind in ("text", "textbox"):
            self.excess = None          # an estimate, or KiCad's drawing's hull: not known

    @property
    def plots_as_regions(self) -> bool:
        """KiCad draws this text as filled outlines (outline font, or knocked
        out), whose extent depends on the fonts of the computer drawing it.
        Stroke-font text is drawn as lines from KiCad's own font."""
        return self.kind in ("text", "textbox") and (bool(self.font) or self.knockout)

    @property
    def string_known(self) -> bool:
        """Text: the reader worked out the string KiCad shows (no variable or
        text expression is left in it)."""
        return "${" not in self.text and "@{" not in self.text

    @property
    def needs_drawing(self) -> bool:
        """Text whose obstacle only KiCad's drawing can confirm: it plots as
        regions, or the reader's estimate carries a caveat (a variable it
        could not expand, no saved outlines to compare)."""
        return self.kind in ("text", "textbox") and (self.plots_as_regions or bool(self.unchecked))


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
    # copper text the reader found to draw nothing (offsets of its nodes in the
    # file read): read, and no obstacle (text_bounds.draws_nothing)
    blank_texts: list[int] = field(default_factory=list)
    nets: list[str] = field(default_factory=list)       # sorted, without ""
    max_error: int = 5000
    thickness: int = 1_600_000
    warnings: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)      # caveats; --strict does not count them
    source_sha1: str = ""       # of the file text read: text_check reads the same file again
    shown_path: str = ""        # the path text variables show (${FILENAME}, ${FILEPATH}); "" = path
    text_checked: bool = False  # copper text checked against KiCad's drawing (autorouter.load)
    text_runs: int = 0          # kicad-cli runs the check took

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
