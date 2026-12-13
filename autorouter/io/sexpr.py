"""Tolerant S-expression reader/printer for KiCad files.

Design:
- Bare atoms (symbols and numbers) are ``Sym`` (a ``str`` subclass); quoted
  strings are plain ``str``. This keeps the distinction needed to print a node
  back the way KiCad wrote it.
- Every list is a ``Node`` (a ``list`` subclass) whose first element is its head
  symbol. Each node records ``span = (start, end)``, its character offsets in
  the source text, so a writer can splice the original text byte-for-byte and
  only touch what it changes.
"""

from __future__ import annotations

import re
from typing import Iterator

__all__ = ["Sym", "Node", "parse", "dumps", "quote", "SExprError"]


class SExprError(ValueError):
    pass


class Sym(str):
    """A bare (unquoted) atom: symbol or number, kept as text."""

    __slots__ = ()


class Node(list):
    """``[head, *children]`` with a source span."""

    __slots__ = ("span",)

    def __init__(self, *args):
        super().__init__(*args)
        self.span: tuple[int, int] | None = None

    @property
    def head(self) -> str:
        return self[0] if self and isinstance(self[0], str) else ""

    def nodes(self, head: str | None = None) -> Iterator["Node"]:
        """Child nodes, optionally only those with the given head."""
        for c in self[1:]:
            if isinstance(c, Node) and (head is None or c.head == head):
                yield c

    def get(self, head: str) -> "Node | None":
        for c in self.nodes(head):
            return c
        return None

    def atoms(self) -> list[str]:
        """Non-node children after the head."""
        return [c for c in self[1:] if not isinstance(c, Node)]

    def value(self, head: str, default=None, index: int = 0):
        """First atom (or atom ``index``) of the first child with ``head``."""
        n = self.get(head)
        if n is None:
            return default
        a = n.atoms()
        return a[index] if len(a) > index else default

    def flag(self, head: str) -> bool:
        """True for ``(head yes)`` or a bare (unquoted) ``head`` atom."""
        n = self.get(head)
        if n is not None:
            a = n.atoms()
            return not a or a[0] in ("yes", "true")
        return any(isinstance(a, Sym) and a == head for a in self.atoms())


_TOKEN = re.compile(r'\(|\)|"(?:[^"\\]|\\.)*"|[^\s()"]+', re.S)
_UNESCAPE = re.compile(r"\\(.)", re.S)
_ESC_MAP = {"n": "\n", "t": "\t", "r": "\r"}


def _unescape(s: str) -> str:
    return _UNESCAPE.sub(lambda m: _ESC_MAP.get(m.group(1), m.group(1)), s)


def parse(text: str) -> Node:
    """Parse ``text``, which must hold exactly one top-level expression
    (anything but whitespace after it raises SExprError)."""
    stack: list[Node] = []
    root: Node | None = None
    for m in _TOKEN.finditer(text):
        tok = m.group()
        if tok == "(":
            n = Node()
            n.span = (m.start(), -1)
            if stack:
                stack[-1].append(n)
            stack.append(n)
        elif tok == ")":
            if not stack:
                raise SExprError(f"unbalanced ')' at offset {m.start()}")
            n = stack.pop()
            n.span = (n.span[0], m.end())
            if not stack:
                root = n
                rest = text[m.end():]
                if rest.strip():
                    off = m.end() + (len(rest) - len(rest.lstrip()))
                    raise SExprError(f"unexpected content after the expression at offset {off}: "
                                     f"{text[off:off + 30]!r}")
                break
        else:
            if not stack:
                raise SExprError(f"atom outside expression at offset {m.start()}")
            if tok[0] == '"':
                stack[-1].append(_unescape(tok[1:-1]))
            else:
                stack[-1].append(Sym(tok))
    if stack:
        raise SExprError("unexpected end of input: unclosed '('")
    if root is None:
        raise SExprError("no expression found")
    return root


def quote(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n") + '"'


def _atom(a) -> str:
    if isinstance(a, Sym):
        return str(a)
    if isinstance(a, str):
        return quote(a)
    if isinstance(a, bool):
        return "yes" if a else "no"
    if isinstance(a, float):
        return fmt_mm(a)
    return str(a)


def fmt_mm(v: float) -> str:
    """Format a millimetre value like KiCad: up to 6 decimals, no trailing zeros."""
    s = f"{v:.6f}".rstrip("0").rstrip(".")
    return "0" if s in ("-0", "") else s


def dumps(node, indent: int = 0) -> str:
    """Print a node KiCad-style: one child list per line, tab indented.

    Short lists made only of atoms stay on one line.
    """
    if not isinstance(node, list):
        return _atom(node)
    pad = "\t" * indent
    if all(not isinstance(c, list) for c in node):
        return pad + "(" + " ".join(_atom(c) for c in node) + ")"
    head_atoms = []
    i = 0
    while i < len(node) and not isinstance(node[i], list):
        head_atoms.append(_atom(node[i]))
        i += 1
    lines = [pad + "(" + " ".join(head_atoms)]
    for c in node[i:]:
        if isinstance(c, list):
            lines.append(dumps(c, indent + 1))
        else:
            lines.append("\t" * (indent + 1) + _atom(c))
    lines.append(pad + ")")
    return "\n".join(lines)
