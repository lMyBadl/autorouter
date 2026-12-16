""".kicad_dru custom design rules: full parse, evaluation of a supported subset.

Whether a rules file is valid is KiCad's call, not ours. ``load_dru`` asks
kicad-cli (``kicad_cli.rules_accepted``), because KiCad 10.0.8 handles a file
with any error by ignoring every rule in it: kicad-cli's DRC says nothing and
the PCB editor reports the error. So:

- KiCad rejects the file: the run stops (``DruError``).
- KiCad accepts it: a rule the router cannot read or does not support is
  skipped with a ``warning`` (``--strict`` makes that a failure). A ``note``
  marks one that does not affect routing (silkscreen, courtyards, mask, text).
- kicad-cli is not available: a part the router cannot read stops the run,
  because nothing can tell whether KiCad would use it.

The condition grammar follows KiCad's, as measured with kicad-cli DRC; see
``_Parser``.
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

# Units KiCad 10.0.8 accepts (measured with kicad-cli; case-sensitive). Anything
# else (um, nm, thou, mils, inch, MM, or no unit at all) makes KiCad reject the
# whole file. Conditions also accept deg, which is a plain number there.
_LENGTH_UNITS = {"mm": 1_000_000, "mil": 25_400, "in": 25_400_000}
_NUMBER = r"[0-9]+(?:\.[0-9]*)?"


def parse_value(s: str) -> Optional[int]:
    """A constraint value in nm: a number and a unit (mm, mil or in), with or
    without a space between them. None if KiCad would not accept it."""
    m = re.fullmatch(r"\s*(" + _NUMBER + r"|\.[0-9]+)\s*([a-zA-Z]*)\s*", str(s))
    if not m or m.group(2) not in _LENGTH_UNITS:
        return None
    return int(round(float(m.group(1)) * _LENGTH_UNITS[m.group(2)]))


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
    # parts the router cannot read at all (file syntax, condition syntax, a
    # value without a known unit); their rules are skipped. load_dru decides,
    # with KiCad's help, whether that stops the run.
    unreadable: list[str] = field(default_factory=list)
    file_unreadable: bool = False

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
    """The rules file cannot be used, and the run stops (see the module notes)."""


class PositionDependent(Exception):
    """The condition asks where the item is, and the view has no position."""


class LayerRequired(ValueError):
    """A layer-scoped rule was queried without a layer."""


# ----------------------------------------------------------------- condition compiler

_TOK = re.compile(r"\s*(?:(\|\||&&|==|!=|<=|>=|[()!<>.,+\-*/])"
                  r"|('(?:[^'\\]|\\.)*')"
                  r"|(" + _NUMBER + r")(?:\s*(mm|mil|in|deg)(?![A-Za-z_0-9]))?"
                  r"|([A-Za-z_][A-Za-z_0-9]*))")


def _tokens(s: str):
    pos, out = 0, []
    s = s.strip()
    while pos < len(s):
        m = _TOK.match(s, pos)
        if not m or m.end() == pos:
            raise ConditionSyntaxError(f"cannot read the condition near {s[pos:pos + 15]!r}")
        pos = m.end()
        op, string, num, unit, ident = m.groups()
        if op:
            out.append(("op", op))
        elif string:
            out.append(("str", string[1:-1]))
        elif num:
            if unit in _LENGTH_UNITS:
                out.append(("num", int(round(float(num) * _LENGTH_UNITS[unit]))))
            else:                       # deg is a plain number; "bare" has no unit at all
                f = float(num)
                out.append(("num" if unit else "bare", int(f) if f.is_integer() else f))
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


def _num(v):
    """A value used as a number. Strings (and missing items) count as 0, which
    is what KiCad does: 'a' + 'b' == 'ab' is false, and a bare string is false."""
    if isinstance(v, bool):
        return int(v)
    return v if isinstance(v, (int, float)) else 0


def _truth(v) -> bool:
    return _num(v) != 0


def _div(a, b):
    a, b = _num(a), _num(b)
    if b == 0:                          # 1 / 0 == 0 is false in KiCad; nothing else probed
        return float("nan") if a == 0 else (float("inf") if a > 0 else float("-inf"))
    return a / b


def _tag(f, kind):
    """Mark a literal or property, for KiCad's compile-time type checks."""
    f.kind = kind
    return f


_ARITH = {"+": lambda a, b: _num(a) + _num(b), "-": lambda a, b: _num(a) - _num(b),
          "*": lambda a, b: _num(a) * _num(b), "/": _div}
_CMP = ("==", "!=", "<", ">", "<=", ">=")


class _Parser:
    """KiCad's condition grammar, as measured with kicad-cli DRC (10.0.8).

    It is not C's. From loosest to tightest:

        &&            a || b && c   is  (a || b) && c
        ||
        == != < > <= >=   do not chain: 1 < 2 == 1 is an error
        !             !x == y  is  (!x) == y,   !0 + 1  is  !(0 + 1)
        + -
        * /
        unary -       - 2 + 3 == 1

    Values: 'strings', numbers with mm / mil / in (lengths, in nm), plain
    numbers (deg is a plain number), A.Prop, A.func(args), L. A string or a
    missing item is false and counts as 0 in arithmetic.
    """

    def __init__(self, toks):
        self.t = toks
        self.i = 0

    def peek(self, k=0):
        return self.t[self.i + k] if self.i + k < len(self.t) else (None, None)

    def take(self, kind=None, val=None):
        tk = self.peek()
        if (kind and tk[0] != kind) or (val and tk[1] != val):
            if tk[0] is None:
                raise ConditionSyntaxError("condition ends too early")
            raise ConditionSyntaxError(f"unexpected {tk[1]!r}")
        self.i += 1
        return tk

    def parse(self):
        f = self.and_()
        if self.i != len(self.t):
            raise ConditionSyntaxError(f"unexpected {self.peek()[1]!r}")
        return lambda A, B, L, f=f: _truth(f(A, B, L))

    def and_(self):
        f = self.or_()
        while self.peek() == ("op", "&&"):
            self.take()
            g = self.or_()
            f = (lambda a, b: lambda *x: _truth(a(*x)) and _truth(b(*x)))(f, g)
        return f

    def or_(self):
        f = self.cmp()
        while self.peek() == ("op", "||"):
            self.take()
            g = self.cmp()
            f = (lambda a, b: lambda *x: _truth(a(*x)) or _truth(b(*x)))(f, g)
        return f

    def cmp(self):
        left = self.add()
        tk = self.peek()
        if not (tk[0] == "op" and tk[1] in _CMP):
            return left
        op = self.take()[1]
        right = self.add()
        nxt = self.peek()
        if nxt[0] == "op" and nxt[1] in _CMP:
            raise ConditionSyntaxError(f"comparisons do not chain ({op} then {nxt[1]})")
        kinds = {getattr(left, "kind", None), getattr(right, "kind", None)}
        if "bare" in kinds and "text" in kinds:
            # measured: 'abc' == 0 and A.NetName < 3 are errors, A.NetName > -1 is not
            raise ConditionSyntaxError(f"compares text with a number without a unit ({op})")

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
                elif isinstance(lv, (int, float)) and isinstance(rv, (int, float)):
                    eq = lv == rv
                else:
                    eq = False
                return eq if op == "==" else not eq
            lv, rv = _num(lv), _num(rv)
            return {"<": lv < rv, ">": lv > rv, "<=": lv <= rv, ">=": lv >= rv}[op]
        return ev

    def add(self):
        f = self.mul()
        while self.peek()[0] == "op" and self.peek()[1] in ("+", "-"):
            op = _ARITH[self.take()[1]]
            g = self.mul()
            f = (lambda a, b, op: lambda *x: op(a(*x), b(*x)))(f, g, op)
        return f

    def mul(self):
        f = self.unary()
        while self.peek()[0] == "op" and self.peek()[1] in ("*", "/"):
            op = _ARITH[self.take()[1]]
            g = self.unary()
            f = (lambda a, b, op: lambda *x: op(a(*x), b(*x)))(f, g, op)
        return f

    def unary(self):
        if self.peek() == ("op", "-"):
            self.take()
            f = self.unary()
            return lambda *x: -_num(f(*x))
        if self.peek() == ("op", "!"):
            self.take()
            f = self.add()                  # ! takes a whole sum: !0 + 1 is !(0 + 1)
            return lambda *x: int(not _truth(f(*x)))
        return self.value()

    def value(self):
        kind, v = self.peek()
        if (kind, v) == ("op", "("):
            self.take()
            f = self.and_()
            self.take("op", ")")
            return f
        if kind == "str":
            self.take()
            return _tag(lambda *x, v=v: v, "text")
        if kind in ("num", "bare"):
            self.take()
            return _tag(lambda *x, v=v: v, kind)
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
                        if k2 != "str":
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
                return _tag(lambda A, B, L, prop=prop, pick=pick: (prop(pick(A, B))
                                                                  if pick(A, B) is not None else None),
                            "text")                 # every supported property is text
            if v == "L":
                return _tag(lambda A, B, L: L or "", "text")
            raise Unsupported(f"identifier {v!r}")
        if kind is None:
            raise ConditionSyntaxError("condition ends too early")
        raise ConditionSyntaxError(f"unexpected {v!r}")


def compile_condition(text: str):
    return _Parser(_tokens(text)).parse()


# ----------------------------------------------------------------- file parser

def load_dru(pcb_path: str, checker="kicad") -> DruResult:
    """Read the board's rules file, if any, and check it with KiCad.

    ``checker(pcb_path, text) -> bool`` says whether KiCad accepts the file
    (default: ``kicad_cli.rules_accepted``); it may raise KicadCliError when
    it cannot tell. ``checker=None`` skips the check: unreadable parts are then
    only listed in ``unreadable``, and their rules skipped (tests only).

    A rules file is used only once KiCad has accepted it. KiCad ignores every
    rule of a file it rejects, and nothing short of asking KiCad tells such a
    file apart from one it accepts, so without kicad-cli the load stops, even
    if the router reads every rule: the result is then the same on every
    computer.
    """
    p = os.path.splitext(pcb_path)[0] + ".kicad_dru"
    if not os.path.exists(p):
        return DruResult()
    with open(p, encoding="utf-8") as f:
        text = f.read()
    res = parse_dru(text)
    if checker is None:
        return res
    from .. import kicad_cli
    if checker == "kicad":
        checker = kicad_cli.rules_accepted
    name = os.path.basename(p)
    found = "; ".join(res.unreadable[:3]) + ("; ..." if len(res.unreadable) > 3 else "")
    try:
        accepted = checker(pcb_path, text)
        why = ""
    except kicad_cli.KicadCliError as e:
        accepted, why = None, str(e)
    if accepted is False:
        hint = (f"The router's parser found: {found}." if found else
                "The router's parser found nothing wrong; in KiCad, Board Setup > Custom Rules > "
                "Check Rule Syntax shows the error.")
        raise DruError(f"KiCad rejects {name}. With such a file, kicad-cli's DRC ignores every rule "
                       f"in it without saying so, and the PCB editor reports the error. Fix the "
                       f"file first. {hint}")
    if accepted is None:
        raise DruError(f"could not ask KiCad whether {name} is valid ({why}). KiCad ignores every "
                       "rule of a file it rejects, so the router uses a rules file only once "
                       "kicad-cli has accepted it. Set KICAD_CLI to kicad-cli's path.")
    if res.file_unreadable:
        raise DruError(f"KiCad accepts {name}, but the router cannot read it at all ({found}).")
    for u in res.unreadable:
        res.messages.append(("warning", f"{u}: KiCad accepts this, but the router cannot read it "
                                        "and skips the rule"))
    return res


def strip_comments(text: str) -> str:
    """Blank out comment lines (first non-blank character '#'), as KiCad's
    rules lexer does. Line numbers are kept."""
    return "\n".join("" if ln.lstrip().startswith("#") else ln for ln in text.split("\n"))


def _constraint_value(c: Node, key: str):
    """(text, nm) of a constraint's min/opt/max. KiCad also accepts the unit
    as a separate atom: (min 0.5 mm)."""
    n = c.get(key)
    if n is None:
        return None, None
    text = " ".join(str(a) for a in n.atoms())
    return text, parse_value(text)


SILK_LAYERS = {"F.SilkS", "B.SilkS", "F.Silkscreen", "B.Silkscreen"}


def _rules(text: str):
    """The file's (rule ...) nodes; None if it does not parse."""
    try:
        return list(parse("(dru " + strip_comments(text) + "\n)").nodes("rule"))
    except SExprError:
        return None


def rule_severities(text: str) -> Optional[set[str]]:
    """The severities the file's rules set for their violations, whatever
    their constraints (a violation of a rule with none takes the board's
    severity for its type); None if the file does not parse."""
    rules = _rules(text)
    if rules is None:
        return None
    return {str(r.value("severity")) for r in rules if r.value("severity") is not None}


def silk_rules_reach_copper(text: str) -> bool:
    """Whether a silk_clearance rule may apply to a layer other than a silk
    layer: KiCad then tests silk against the copper there, tracks and vias
    included (measured). Only a rule limited to F.SilkS or B.SilkS by its
    (layer ...) clause cannot; a file that does not parse may."""
    rules = _rules(text)
    if rules is None:
        return True
    return any(str(r.value("layer")) not in SILK_LAYERS for r in rules
               if any([str(a) for a in c.atoms()[:1]] == ["silk_clearance"] for c in r.nodes("constraint")))


def parse_dru(text: str) -> DruResult:
    """Parse a rules file. Never raises for the file's content: what cannot be
    read is listed in ``unreadable`` (see load_dru), what is not supported
    becomes a warning, and in both cases the rule is skipped."""
    res = DruResult()
    try:
        root = parse("(dru " + strip_comments(text) + "\n)")
    except SExprError as e:
        res.unreadable.append(f"the file does not parse ({e})")
        res.file_unreadable = True
        return res
    if root.get("version") is None:
        res.unreadable.append("no (version 1) line")
    for i, r in enumerate(root.nodes("rule")):
        name = r.atoms()[0] if r.atoms() else f"rule {i + 1}"
        layer = r.value("layer")
        cond_text = r.value("condition", "") or ""
        cond = None
        if cond_text.strip():
            try:
                cond = compile_condition(cond_text)
            except ConditionSyntaxError as e:
                res.unreadable.append(f"rule {name!r}: condition {cond_text.strip()!r}: {e}")
                continue
            except Unsupported as e:
                res.messages.append(("warning", f"rule {name!r} skipped: condition uses {e} "
                                                f"(not supported): {cond_text.strip()}"))
                continue
        cons = []
        bad_value = False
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
                vt, pv = _constraint_value(c, k)
                if vt is None:
                    continue
                if pv is None:
                    res.unreadable.append(f"rule {name!r}: {kind} {k} {vt!r} has no unit "
                                          "KiCad accepts (mm, mil or in)")
                    bad_value = True
                vals[k] = pv
            cons.append(Constraint(kind, **vals))
        if bad_value:
            continue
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
