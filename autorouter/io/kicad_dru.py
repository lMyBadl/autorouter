""".kicad_dru custom design rules: full parse, evaluation of a supported subset.

Every rule, constraint or condition the router does not apply produces a
message. Nothing is skipped silently:
- ``warning``: it could change where copper may go, and the router ignores it.
  ``--strict`` turns these into a failure.
- ``note``: it does not affect routing (silkscreen, courtyards, mask, text).
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from typing import Callable, Optional

from .sexpr import Node, SExprError, parse

SUPPORTED = {"clearance", "track_width", "via_diameter", "hole_size", "hole_clearance",
             "hole_to_hole", "edge_clearance", "diff_pair_gap", "skew", "length", "disallow"}
NOT_ROUTING = {"courtyard_clearance", "silk_clearance", "text_height", "text_thickness",
               "solder_mask_expansion", "solder_paste_abs_margin", "solder_paste_rel_margin",
               "bridged_mask", "assertion"}

_UNITS = {"mm": 1_000_000, "mil": 25_400, "mils": 25_400, "in": 25_400_000, "inch": 25_400_000,
          "um": 1_000, "nm": 1, "deg": None}


def parse_value(s: str) -> Optional[int]:
    m = re.fullmatch(r"\s*([-+]?[0-9]*\.?[0-9]+(?:[eE][-+]?[0-9]+)?)\s*([a-zA-Z]*)\s*", str(s))
    if not m:
        return None
    unit = m.group(2).lower() or "mm"
    if unit not in _UNITS or _UNITS[unit] is None:
        return None
    return int(round(float(m.group(1)) * _UNITS[unit]))


@dataclass
class Constraint:
    kind: str
    min: Optional[int] = None
    opt: Optional[int] = None
    max: Optional[int] = None
    disallow: tuple[str, ...] = ()


@dataclass
class Rule:
    name: str
    layer: Optional[str]            # None, "outer", "inner" or a layer name
    condition_text: str
    condition: Optional[Callable]   # (A, B, L) -> bool, None = always
    constraints: list[Constraint]
    severity: str = "error"
    index: int = 0

    def applies_to_layer(self, layer: Optional[str]) -> bool:
        if self.layer is None:
            return True
        if layer is None:
            raise LayerRequired(f"rule {self.name!r} is limited to layer {self.layer!r}; "
                                f"the query must name a layer")
        if self.layer == "outer":
            return layer in ("F.Cu", "B.Cu")
        if self.layer == "inner":
            return layer.startswith("In") and layer.endswith(".Cu")
        return self.layer == layer


@dataclass
class DruResult:
    rules: list[Rule] = field(default_factory=list)
    messages: list[tuple[str, str]] = field(default_factory=list)   # (level, text)

    @property
    def warnings(self) -> list[str]:
        return [t for lvl, t in self.messages if lvl == "warning"]


# ----------------------------------------------------------------- items seen by conditions

@dataclass
class ItemView:
    type: str                       # Pad / Via / Track / Arc / Zone
    net: Optional[str] = None
    netclass: str = "Default"
    netclass_members: tuple[str, ...] = ("Default",)
    layer: Optional[str] = None     # layer under evaluation (a track's own layer)
    footprint: Optional[str] = None
    plated: bool = True
    diff_pair: bool = False         # net has a complementary net on the board
    via_type: str = "through"
    layers: tuple[str, ...] = ()    # every copper layer the item exists on
    # (area-name pattern, "intersects" | "enclosed", layer or None) -> bool, for an
    # item with a position; None for position-free views (planning queries)
    area_test: Optional[Callable[[str, str, Optional[str]], bool]] = None


class Unsupported(Exception):
    pass


class ConditionSyntaxError(Unsupported):
    """The condition does not parse at all (not merely an unsupported feature)."""


class DruError(ValueError):
    """The rules file cannot be used. KiCad refuses to run DRC on such a file,
    and routing without its rules could break them, so the run stops."""


class PositionDependent(Exception):
    """The condition asks where the item is, and the view has no position."""


class LayerRequired(ValueError):
    """A layer-scoped rule was queried without a layer."""


# ----------------------------------------------------------------- condition compiler

_TOK = re.compile(r"\s*(?:(\|\||&&|==|!=|<=|>=|[()!<>.,])|('(?:[^'\\]|\\.)*'|\"(?:[^\"\\]|\\.)*\")"
                  r"|([-+]?[0-9]*\.?[0-9]+[a-zA-Z]*)|([A-Za-z_][A-Za-z_0-9]*))")


def _tokens(s: str):
    pos, out = 0, []
    s = s.strip()
    while pos < len(s):
        m = _TOK.match(s, pos)
        if not m or m.end() == pos:
            raise ConditionSyntaxError(f"cannot parse condition near {s[pos:pos + 15]!r}")
        pos = m.end()
        op, string, num, ident = m.groups()
        if op:
            out.append(("op", op))
        elif string:
            out.append(("str", string[1:-1]))
        elif num:
            out.append(("num", num))
        else:
            out.append(("id", ident))
    return out


def wild_eq(pattern: str, value: Optional[str], ignore_case: bool = True) -> bool:
    """KiCad rule string compare: case-insensitive, with * and ? wildcards."""
    if value is None:
        value = ""
    rx = "".join(".*" if c == "*" else "." if c == "?" else re.escape(c) for c in pattern)
    return re.fullmatch(rx, value, (re.I if ignore_case else 0) | re.S) is not None


class NetclassName(str):
    """A NetClass property value. Measured with kicad-cli DRC (KiCad 10.0.8):
    ``A.NetClass == 'X'`` is true when X matches the effective name ("Fine,Default")
    or any member ("Fine", "Default"), case-insensitively with wildcards, and
    ``!=`` is its negation; ``A.NetClass == B.NetClass`` compares the names."""

    members: tuple = ()

    def __new__(cls, name: str, members=()):
        o = super().__new__(cls, name)
        o.members = tuple(members) or (name,)
        return o

    def matches(self, pattern: str) -> bool:
        return wild_eq(pattern, str(self)) or any(wild_eq(pattern, m) for m in self.members)


_PROPS = {
    "NetClass": lambda it: NetclassName(it.netclass, it.netclass_members),
    "NetName": lambda it: it.net or "",
    "Type": lambda it: it.type,
    "Layer": lambda it: it.layer or "",
}


def _func(name: str, args: list):
    if name == "hasNetclass":
        # case-sensitive, with wildcards (measured: 'fine' misses Fine, 'Fi*' hits)
        return lambda it, L: any(wild_eq(args[0], m, ignore_case=False) for m in it.netclass_members)
    if name == "inDiffPair":
        return lambda it, L: it.diff_pair and wild_eq(args[0] if args else "*", it.net)
    if name == "isPlated":
        return lambda it, L: it.plated
    if name == "memberOfFootprint":
        return lambda it, L: it.footprint is not None and wild_eq(args[0], it.footprint)
    if name == "existsOnLayer":
        # KiCad asks whether the item is on that layer at all, not about the
        # layer currently being checked.
        return lambda it, L: any(wild_eq(args[0], ln) for ln in it.layers)
    if name == "isMicroVia":
        return lambda it, L: it.type == "Via" and it.via_type == "micro"
    if name == "isBlindBuriedVia":
        return lambda it, L: it.type == "Via" and it.via_type in ("blind", "buried")
    if name in ("intersectsArea", "insideArea", "enclosedByArea"):
        # insideArea is KiCad's old name for intersectsArea. Areas are zones and
        # rule areas whose name matches (case-sensitive wildcards) or whose uuid
        # equals the argument; tested on the layer under evaluation.
        mode = "enclosed" if name == "enclosedByArea" else "intersects"

        def area(it, L, pat=args[0] if args else "", mode=mode, name=name):
            if it.area_test is None:
                raise PositionDependent(f"{name}('{pat}')")
            return it.area_test(pat, mode, L)
        return area
    raise Unsupported(f"function {name}()")


class _Parser:
    def __init__(self, toks):
        self.t = toks
        self.i = 0

    def peek(self, k=0):
        return self.t[self.i + k] if self.i + k < len(self.t) else (None, None)

    def take(self, kind=None, val=None):
        tk = self.peek()
        if (kind and tk[0] != kind) or (val and tk[1] != val):
            raise ConditionSyntaxError(f"unexpected token {tk[1]!r}")
        self.i += 1
        return tk

    def parse(self):
        f = self.or_()
        if self.i != len(self.t):
            raise ConditionSyntaxError("trailing tokens in condition")
        return f

    def or_(self):
        f = self.and_()
        while self.peek() == ("op", "||"):
            self.take()
            g = self.and_()
            f = (lambda a, b: lambda *x: a(*x) or b(*x))(f, g)
        return f

    def and_(self):
        f = self.not_()
        while self.peek() == ("op", "&&"):
            self.take()
            g = self.not_()
            f = (lambda a, b: lambda *x: a(*x) and b(*x))(f, g)
        return f

    def not_(self):
        if self.peek() == ("op", "!"):
            self.take()
            f = self.not_()
            return lambda *x: not f(*x)
        return self.cmp()

    def cmp(self):
        left = self.value()
        tk = self.peek()
        if tk[0] == "op" and tk[1] in ("==", "!=", "<", ">", "<=", ">="):
            op = self.take()[1]
            right = self.value()

            def ev(A, B, L, left=left, right=right, op=op):
                lv, rv = left(A, B, L), right(A, B, L)
                if op in ("==", "!="):
                    if isinstance(lv, NetclassName) and isinstance(rv, NetclassName):
                        eq = str(lv) == str(rv)
                    elif isinstance(lv, NetclassName) and isinstance(rv, str):
                        eq = lv.matches(rv)
                    elif isinstance(rv, NetclassName) and isinstance(lv, str):
                        eq = rv.matches(lv)
                    elif isinstance(lv, str) and isinstance(rv, str):
                        eq = wild_eq(rv, lv) or wild_eq(lv, rv)
                    else:
                        eq = lv == rv
                    return eq if op == "==" else not eq
                return {"<": lv < rv, ">": lv > rv, "<=": lv <= rv, ">=": lv >= rv}[op]
            return ev
        return lambda A, B, L, f=left: bool(f(A, B, L))

    def value(self):
        kind, v = self.peek()
        if (kind, v) == ("op", "("):
            self.take()
            f = self.or_()
            self.take("op", ")")
            return f
        if kind == "str":
            self.take()
            return lambda *x, v=v: v
        if kind == "num":
            self.take()
            n = parse_value(v)
            if n is None:
                raise Unsupported(f"value {v!r}")
            return lambda *x, n=n: n
        if kind == "id":
            self.take()
            if v in ("A", "B") and self.peek() == ("op", "."):
                self.take()
                name = self.take("id")[1]
                pick = (lambda A, B: A) if v == "A" else (lambda A, B: B)
                if self.peek() == ("op", "("):
                    self.take()
                    args = []
                    while self.peek() != ("op", ")"):
                        k2, a = self.take()
                        if k2 in (None, "op"):
                            raise ConditionSyntaxError(f"unexpected {a!r} in arguments")
                        if k2 not in ("str", "num"):
                            raise Unsupported(f"argument {a!r}")
                        args.append(a)
                        if self.peek() == ("op", ","):
                            self.take()
                    self.take("op", ")")
                    fn = _func(name, args)
                    return lambda A, B, L, fn=fn, pick=pick: (pick(A, B) is not None
                                                             and fn(pick(A, B), L))
                if name not in _PROPS:
                    raise Unsupported(f"property {v}.{name}")
                prop = _PROPS[name]
                return lambda A, B, L, prop=prop, pick=pick: (prop(pick(A, B))
                                                             if pick(A, B) is not None else None)
            if v == "L":
                return lambda A, B, L: L or ""
            raise Unsupported(f"identifier {v!r}")
        if kind is None:
            raise ConditionSyntaxError("condition ends too early")
        raise ConditionSyntaxError(f"unexpected {v!r}")


def compile_condition(text: str):
    return _Parser(_tokens(text)).parse()


# ----------------------------------------------------------------- file parser

def load_dru(pcb_path: str) -> DruResult:
    p = os.path.splitext(pcb_path)[0] + ".kicad_dru"
    if not os.path.exists(p):
        return DruResult()
    with open(p, encoding="utf-8") as f:
        return parse_dru(f.read())


def strip_comments(text: str) -> str:
    """Blank out comment lines (first non-blank character '#'), as KiCad's
    rules lexer does. Line numbers are kept."""
    return "\n".join("" if ln.lstrip().startswith("#") else ln for ln in text.split("\n"))


def parse_dru(text: str) -> DruResult:
    """Parse a rules file. Raises DruError if the file or a rule's condition
    does not parse; rules or constraints that parse but are not supported are
    skipped with a warning."""
    res = DruResult()
    try:
        root = parse("(dru " + strip_comments(text) + "\n)")
    except SExprError as e:
        raise DruError(f".kicad_dru does not parse ({e}); KiCad will not run DRC on it either. "
                       "Fix the rules file first.") from None
    for i, r in enumerate(root.nodes("rule")):
        name = r.atoms()[0] if r.atoms() else f"rule {i + 1}"
        layer = r.value("layer")
        cond_text = r.value("condition", "") or ""
        cond = None
        if cond_text.strip():
            try:
                cond = compile_condition(cond_text)
            except ConditionSyntaxError as e:
                raise DruError(f"rule {name!r}: condition does not parse ({e}): {cond_text.strip()}; "
                               "KiCad will not run DRC on this file either. Fix the rules file "
                               "first.") from None
            except Unsupported as e:
                res.messages.append(("warning", f"rule {name!r} skipped: condition uses {e} "
                                                f"(not supported): {cond_text.strip()}"))
                continue
        cons = []
        for c in r.nodes("constraint"):
            kind = str(c.atoms()[0]) if c.atoms() else ""
            if kind in NOT_ROUTING:
                res.messages.append(("note", f"rule {name!r}: constraint {kind} does not affect routing"))
                continue
            if kind not in SUPPORTED:
                res.messages.append(("warning", f"rule {name!r}: constraint {kind} is not supported "
                                                f"and is ignored by the router"))
                continue
            if kind == "disallow":
                cons.append(Constraint(kind, disallow=tuple(str(a) for a in c.atoms()[1:])))
                continue
            vals = {}
            for k in ("min", "opt", "max"):
                v = c.value(k)
                if v is not None:
                    pv = parse_value(v)
                    if pv is None:
                        res.messages.append(("warning", f"rule {name!r}: {kind} {k} value {v!r} not understood"))
                    vals[k] = pv
            cons.append(Constraint(kind, **vals))
        for c in r.nodes():
            if c.head not in ("constraint", "condition", "layer", "severity"):
                res.messages.append(("warning", f"rule {name!r}: clause ({c.head} ...) is not supported"))
        if not cons:
            continue
        res.rules.append(Rule(str(name), str(layer) if layer is not None else None, cond_text, cond,
                              cons, str(r.value("severity", "error")), i))
    for n in root.nodes():
        if n.head not in ("version", "rule"):
            res.messages.append(("warning", f"top-level ({n.head} ...) in .kicad_dru is not supported"))
    return res
