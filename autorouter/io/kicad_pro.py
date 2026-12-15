""".kicad_pro reader: netclasses, netclass assignments and patterns, board minimums."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field, fields
from typing import Optional

from ..geometry import mm

_NC_FIELDS = {
    "clearance": "clearance",
    "track_width": "track_width",
    "via_diameter": "via_diameter",
    "via_drill": "via_drill",
    "microvia_diameter": "uvia_diameter",
    "microvia_drill": "uvia_drill",
    "diff_pair_width": "diff_pair_width",
    "diff_pair_gap": "diff_pair_gap",
    "diff_pair_via_gap": "diff_pair_via_gap",
}

# Fields whose absence (in every class a net belongs to) makes KiCad fill them
# from Default and name Default as a member: "USB" becomes "USB,Default".
# Measured on KiCad 10.0.8; diff_pair_via_gap, line style, colours and the
# tuning profile do not count.
NAMING_KEYS = frozenset(("clearance", "track_width", "via_diameter", "via_drill",
                         "microvia_diameter", "microvia_drill", "diff_pair_width",
                         "diff_pair_gap", "wire_width", "bus_width"))


@dataclass
class NetClass:
    name: str
    priority: int = 2147483647
    clearance: Optional[int] = None
    track_width: Optional[int] = None
    via_diameter: Optional[int] = None
    via_drill: Optional[int] = None
    uvia_diameter: Optional[int] = None
    uvia_drill: Optional[int] = None
    diff_pair_width: Optional[int] = None
    diff_pair_gap: Optional[int] = None
    diff_pair_via_gap: Optional[int] = None
    members: tuple[str, ...] = ()       # constituent class names for a merged class
    set_keys: frozenset = NAMING_KEYS   # naming fields the project file sets for this class

    VALUE_FIELDS = ("clearance", "track_width", "via_diameter", "via_drill", "uvia_diameter",
                    "uvia_drill", "diff_pair_width", "diff_pair_gap", "diff_pair_via_gap")


DEFAULT_CLASS = NetClass("Default", 2147483647, clearance=200_000, track_width=200_000,
                         via_diameter=600_000, via_drill=300_000, uvia_diameter=300_000,
                         uvia_drill=100_000, diff_pair_width=200_000, diff_pair_gap=250_000,
                         diff_pair_via_gap=250_000)


@dataclass
class BoardRules:
    min_clearance: int = 0
    min_track_width: int = 0
    min_via_diameter: int = 0
    min_through_hole: int = 0           # min drill
    min_hole_to_hole: int = 250_000
    min_hole_clearance: int = 0
    min_copper_edge_clearance: int = 0
    min_via_annular_width: int = 0
    min_microvia_diameter: int = 0
    min_microvia_drill: int = 0
    max_error: int = 5_000
    allow_blind_buried_vias: bool = False
    allow_microvias: bool = False
    use_height_for_length_calcs: bool = True


@dataclass
class Project:
    path: Optional[str]
    classes: dict[str, NetClass] = field(default_factory=dict)
    assignments: dict[str, list[str]] = field(default_factory=dict)
    patterns: list[tuple[str, str]] = field(default_factory=list)     # (pattern, class)
    rules: BoardRules = field(default_factory=BoardRules)
    warnings: list[str] = field(default_factory=list)
    text_variables: dict[str, str] = field(default_factory=dict)     # ${NAME} -> value, as written

    @property
    def default(self) -> NetClass:
        return self.classes.get("Default", DEFAULT_CLASS)


def project_path_for(pcb_path: str) -> str:
    return os.path.splitext(pcb_path)[0] + ".kicad_pro"


def load_project(pcb_path: str) -> Project:
    p = project_path_for(pcb_path)
    if not os.path.exists(p):
        proj = Project(None, {"Default": DEFAULT_CLASS})
        proj.warnings.append(f"no project file next to the board ({os.path.basename(p)}); using KiCad defaults")
        return proj
    with open(p, encoding="utf-8") as f:
        return parse_project(json.load(f), p)


def parse_project(j: dict, path: Optional[str] = None) -> Project:
    proj = Project(path)
    ns = j.get("net_settings", {}) or {}
    for c in ns.get("classes", []) or []:
        nc = NetClass(c.get("name", ""), int(c.get("priority", 2147483647)),
                      set_keys=frozenset(k for k in NAMING_KEYS if c.get(k) is not None))
        for k, attr in _NC_FIELDS.items():
            v = c.get(k)
            if v is not None:
                setattr(nc, attr, mm(v))
        proj.classes[nc.name] = nc
    if "Default" not in proj.classes:
        proj.classes["Default"] = DEFAULT_CLASS
    else:   # Default must define every field
        d = proj.classes["Default"]
        for attr in NetClass.VALUE_FIELDS:
            if getattr(d, attr) is None:
                setattr(d, attr, getattr(DEFAULT_CLASS, attr))
    for net, cls in (ns.get("netclass_assignments") or {}).items():
        proj.assignments[net] = [cls] if isinstance(cls, str) else list(cls)
    for pat in ns.get("netclass_patterns") or []:
        proj.patterns.append((pat.get("pattern", ""), pat.get("netclass", "")))

    r = (j.get("board", {}) or {}).get("design_settings", {}).get("rules", {}) or {}
    br = proj.rules
    for k in ("min_clearance", "min_track_width", "min_via_diameter", "min_through_hole_diameter",
              "min_hole_to_hole", "min_hole_clearance", "min_copper_edge_clearance",
              "min_via_annular_width", "min_microvia_diameter", "min_microvia_drill", "max_error"):
        if r.get(k) is not None:
            attr = "min_through_hole" if k == "min_through_hole_diameter" else k
            setattr(br, attr, mm(r[k]))
    for k in ("allow_blind_buried_vias", "allow_microvias", "use_height_for_length_calcs"):
        if k in r:
            setattr(br, k, bool(r[k]))
    tv = j.get("text_variables") or {}
    if isinstance(tv, dict):
        proj.text_variables = {str(k): str(v) for k, v in tv.items() if isinstance(v, str)}
    return proj


# ----------------------------------------------------------------- matching

def _wildcard_re(pat: str) -> str:
    out = []
    for ch in pat:
        out.append(".*" if ch == "*" else "." if ch == "?" else re.escape(ch))
    return "".join(out)


def pattern_matches(pattern: str, name: str) -> bool:
    """KiCad's netclass matcher: anchored wildcard OR anchored regex."""
    if re.fullmatch(_wildcard_re(pattern), name, re.S):
        return True
    try:
        return re.fullmatch(pattern, name) is not None
    except re.error:
        return False


def effective_netclass(proj: Project, net: Optional[str]) -> NetClass:
    """Resolve a net's netclass the way KiCad 9+ does.

    All classes from explicit assignments and matching patterns are merged by
    priority (lower number wins, then name); unset fields come from Default.
    The name is KiCad's: members joined by commas, with ",Default" added when
    some field in NAMING_KEYS is set by none of them ("USB,Default"). DRU
    conditions such as A.NetClass == 'USB' compare against this name.
    """
    default = proj.default
    if not net:
        return default
    names: list[str] = []
    for n in proj.assignments.get(net, []):
        if n in proj.classes and n not in names:
            names.append(n)
    for pat, cls in proj.patterns:
        if cls in proj.classes and cls not in names and pattern_matches(pat, net):
            names.append(cls)
    if not names:
        return default
    classes = sorted((proj.classes[n] for n in names), key=lambda c: (c.priority, c.name))
    if len(classes) == 1 and classes[0].name == "Default":
        return default
    members = [c.name for c in classes]
    if NAMING_KEYS - frozenset().union(*(c.set_keys for c in classes)):
        members.append("Default")        # KiCad fills the gaps from Default and says so
    merged = NetClass(",".join(members), classes[0].priority, members=tuple(members))
    for attr in NetClass.VALUE_FIELDS:
        val = None
        for c in classes:
            if getattr(c, attr) is not None:
                val = getattr(c, attr)
                break
        setattr(merged, attr, val if val is not None else getattr(default, attr))
    return merged
