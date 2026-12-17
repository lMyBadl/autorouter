"""Thin wrappers around kicad-cli: locate it, upgrade boards, run DRC."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
from typing import Optional

_DEFAULT_PATHS = [
    r"C:\Program Files\KiCad\10.0\bin\kicad-cli.exe",
    "/Applications/KiCad/KiCad.app/Contents/MacOS/kicad-cli",
    "/usr/bin/kicad-cli",
]


class KicadCliError(RuntimeError):
    pass


def find_kicad_cli() -> str:
    env = os.environ.get("KICAD_CLI")
    if env and os.path.exists(env):
        return env
    w = shutil.which("kicad-cli")
    if w:
        return w
    for p in _DEFAULT_PATHS:
        if os.path.exists(p):
            return p
    raise KicadCliError("kicad-cli not found; set KICAD_CLI to its path")


def kicad_python() -> Optional[str]:
    """KiCad's bundled Python (has pcbnew), next to kicad-cli, if present."""
    try:
        d = os.path.dirname(find_kicad_cli())
    except KicadCliError:
        return None
    for name in ("python.exe", "python3", "python"):
        p = os.path.join(d, name)
        if os.path.exists(p):
            return p
    return None


DEFAULT_TIMEOUT = 1800      # seconds; DRC with zone refill on a large board is slow


def _run(args: list[str], ok_codes=(0,), timeout: Optional[float] = DEFAULT_TIMEOUT
         ) -> subprocess.CompletedProcess:
    """Run kicad-cli. Output is decoded as UTF-8 (what kicad-cli writes), with
    undecodable bytes replaced, never with the Windows code page."""
    env = dict(os.environ, PYTHONHASHSEED="0")
    try:
        cp = subprocess.run(args, capture_output=True, text=True, encoding="utf-8",
                            errors="replace", env=env, timeout=timeout)
    except subprocess.TimeoutExpired as e:
        raise KicadCliError(f"{' '.join(args[:3])} timed out after {timeout:.0f} s") from e
    if cp.returncode not in ok_codes:
        raise KicadCliError(f"{' '.join(args[:3])} failed ({cp.returncode}): {cp.stderr.strip() or cp.stdout.strip()}")
    return cp


def version() -> str:
    return _run([find_kicad_cli(), "version"], timeout=60).stdout.strip()


def upgrade(pcb_path: str, timeout: Optional[float] = DEFAULT_TIMEOUT) -> None:
    """Upgrade the board file in place (call it on a copy)."""
    _run([find_kicad_cli(), "pcb", "upgrade", pcb_path], timeout=timeout)


def drc(pcb_path: str, out_json: str, refill_zones: bool = True, save_board: bool = False,
        severity_all: bool = True, timeout: Optional[float] = DEFAULT_TIMEOUT) -> dict:
    """Run DRC; return the parsed JSON report, also left at ``out_json``. It
    may hold only some of the violations of a type, and only some unconnected
    items: see ``capped_types``.

    The report returned is one this call had kicad-cli write: kicad-cli
    writes it to a name of this process and thread, removed first, so a
    report an earlier run left is never read, and the source it gives must
    be this board's file name. Only then does it replace ``out_json``. A
    run that exits as usual without writing a report raises KicadCliError,
    as does a report whose source is another file name; ``out_json`` is then
    left as it was. The file name is all a report says of its board, so the
    check goes no further (the bench's stripped boards share one). (kicad-cli
    10.0.9 gives the file name of the board it was given as the source, with
    or without a folder, for names with spaces, dots and letters outside
    ASCII; it writes ``-o`` as given, whatever the extension.)"""
    tmp = f"{out_json}.{os.getpid()}-{threading.get_ident()}.tmp"
    args = [find_kicad_cli(), "pcb", "drc", "--format", "json", "--units", "mm", "-o", tmp]
    if severity_all:
        args.append("--severity-all")
    if refill_zones:
        args.append("--refill-zones")
    if save_board:
        args.append("--save-board")
    args.append(pcb_path)
    name = os.path.basename(pcb_path)
    try:
        if os.path.exists(tmp):         # left by an earlier process with this id, ended from outside
            os.remove(tmp)
        cp = _run(args, ok_codes=(0, 5), timeout=timeout)
        if not os.path.exists(tmp):
            raise KicadCliError(f"kicad-cli pcb drc exited {cp.returncode} without writing a report "
                                f"for {pcb_path}")
        try:
            with open(tmp, encoding="utf-8") as f:
                rep = json.load(f)
        except ValueError as e:
            raise KicadCliError(f"kicad-cli pcb drc wrote a report for {pcb_path} that is not JSON: {e}") from e
        source = rep.get("source") if isinstance(rep, dict) else None
        if not isinstance(source, str) or os.path.normcase(source) != os.path.normcase(name):
            raise KicadCliError(f"kicad-cli pcb drc wrote a report of {source!r}, not of {name!r}")
        os.replace(tmp, out_json)
    except BaseException:
        if os.path.exists(tmp):
            os.remove(tmp)
        raise
    return rep


# KiCad 10.0.8's DRC reports at most this many violations of one type in a
# run, and drops the rest without a word (in the report, the exit code or the
# output). Measured with kicad-cli on boards with 150, 600 and 700 of each:
# hole_clearance, hole_to_hole, track_width, track_dangling, via_dangling,
# courtyards_overlap and silk_overlap stop at 199; clearance and the
# unconnected items at 499. KiCad's DRC sets these limits per violation code.
REPORT_LIMIT = 199
REPORT_LIMITS = {"clearance": 499, "unconnected_items": 499}
UNCONNECTED = "unconnected_items"     # the report's list of unconnected items, as a type


def report_limit(vtype: str) -> int:
    """How many violations of this type KiCad's DRC reports at most in a run.
    A type not measured is taken to have the usual limit: if its real limit
    is higher, a complete list of 199 or more is taken as cut short, which
    only costs an answer, never gives a wrong one."""
    return REPORT_LIMITS.get(vtype, REPORT_LIMIT)


def capped_types(report: dict) -> dict[str, int]:
    """The types a DRC report may hold only some of, with the count it holds:
    those that reached ``report_limit``. The unconnected items count as the
    type ``UNCONNECTED``. A type with exactly its limit is listed too: the
    report cannot tell a complete list from a cut one."""
    counts: dict[str, int] = {}
    for v in report.get("violations", []):
        t = v.get("type")
        counts[t] = counts.get(t, 0) + 1
    counts[UNCONNECTED] = len(report.get("unconnected_items", []))
    return {t: n for t, n in sorted(counts.items()) if n >= report_limit(t)}


# KiCad tests some types in one routine, and a type at its limit changes what
# that routine reports under the others (KiCad 10.0's DRC source, pcbnew/drc;
# measured where marked):
# - a pair of copper items is reported under the first of shorting_items,
#   clearance and hole_clearance that it fails and whose limit has room
#   (measured: past 199 shorts, the rest come back as clearance; past 499
#   clearance violations, as hole_clearance); tracks_crossing is tested only
#   while shorting_items or clearance has room, and the passes over tracks
#   and zones are skipped once several of these types are at their limits;
# - a footprint's pads are tested for padstack, padstack_invalid and
#   through_hole_pad_without_hole together, skipped once padstack and
#   through_hole_pad_without_hole are both at their limits.
# A test checks its type's limit before it runs, and KiCad checks it again
# when it reports, dropping the violation if another thread used the last
# place in between: such a pair is then not tested for the later types
# either (measured: of 151 pairs past the clearance limit, 146 to 149 came
# back as hole_clearance).
LINKED = (frozenset({"shorting_items", "clearance", "hole_clearance", "tracks_crossing", "zones_intersect"}),
          frozenset({"padstack", "padstack_invalid", "through_hole_pad_without_hole"}))

# Types whose tests read no tracks, vias or zone fills, so routing cannot
# change them. silk_overlap compares silk with silk under KiCad's own rule;
# a custom silk_clearance rule that applies off the silk layers brings in
# copper too (measured: such a rule with no layer clause reports a track and
# a via under a silk line, one limited to F.SilkS does not; see
# kicad_dru.silk_rules_reach_copper). courtyards_overlap compares footprints'
# courtyards (measured: tracks and vias across a courtyard give none, with or
# without a courtyard_clearance rule).
ROUTING_FREE = frozenset({"silk_overlap", "courtyards_overlap"})


def linked(vtype: str) -> frozenset:
    """The types KiCad tests together with this one (``LINKED``), itself
    included."""
    for group in LINKED:
        if vtype in group:
            return group
    return frozenset({vtype})


def cut_types(report: dict) -> set[str]:
    """The types a DRC report may hold only some of, or may hold violations
    of that KiCad would list under another type with room to spare: those at
    their limit (``capped_types``) and the types linked to them."""
    out: set[str] = set()
    for t in capped_types(report):
        out |= linked(t)
    return out


# ----------------------------------------------------------------- does KiCad accept a rules file?

PROBE_NAME = "__autorouter_rules_probe__"
_accepted_cache: dict[str, bool] = {}


def _layers_node_text(pcb_text: str) -> str:
    """The board's top-level ``(layers ...)`` node, as text (layer names,
    including user-renamed ones, are what a rules file's ``(layer ...)``
    clauses are checked against)."""
    from .io.sexpr import _TOKEN
    depth, start = 0, None
    for m in _TOKEN.finditer(pcb_text):
        tok = m.group()
        if tok == "(":
            depth += 1
            if depth == 2 and start is None and pcb_text.startswith("(layers", m.start()):
                start = m.start()
        elif tok == ")":
            depth -= 1
            if start is not None and depth == 1:
                return pcb_text[start:m.end()]
    raise KicadCliError("board has no (layers ...) section")


def rules_accepted(pcb_path: str, dru_text: str, timeout: Optional[float] = 120) -> bool:
    """Whether KiCad accepts this rules file for this board.

    Measured with KiCad 10.0.8: when a rules file has any error (syntax, an
    unknown property, function, constraint, clause, unit or layer name...),
    ``kicad-cli pcb drc`` ignores every rule in it, prints nothing and exits
    as usual; the PCB editor reports the error instead. So we ask kicad-cli
    directly: a one-track board with this board's layer table, the rules file
    plus a last rule that must fire on that track. The rule fires exactly
    when KiCad loaded the file.

    Raises KicadCliError if kicad-cli is not available or fails.
    """
    import hashlib
    import tempfile
    with open(pcb_path, encoding="utf-8") as f:
        layers = _layers_node_text(f.read())
    key = hashlib.sha256((layers + "\0" + dru_text).encode("utf-8")).hexdigest()
    if key in _accepted_cache:
        return _accepted_cache[key]
    board = ("(kicad_pcb (version 20260206) (generator \"autorouter\")\n" + layers + "\n"
             f"(segment (start 0 0) (end 1 0) (width 0.1) (layer \"F.Cu\") (net \"{PROBE_NAME}\")"
             " (uuid \"00000000-0000-0000-0000-000000000001\"))\n)\n")
    sentinel = (f"\n(rule \"{PROBE_NAME}\" (constraint track_width (min 10mm)) "
                f"(condition \"A.NetName == '{PROBE_NAME}'\"))\n")
    with tempfile.TemporaryDirectory(prefix="autorouter-rules-") as tmp:
        stem = os.path.join(tmp, "probe")
        with open(stem + ".kicad_pcb", "w", encoding="utf-8", newline="\n") as f:
            f.write(board)
        with open(stem + ".kicad_pro", "w", encoding="utf-8", newline="\n") as f:
            f.write("{}\n")
        with open(stem + ".kicad_dru", "w", encoding="utf-8", newline="\n") as f:
            f.write(dru_text + sentinel)
        rep = drc(stem + ".kicad_pcb", stem + ".json", refill_zones=False, timeout=timeout)
    ok = any(v.get("type") == "track_width" and PROBE_NAME in v.get("description", "")
             for v in rep.get("violations", []))
    _accepted_cache[key] = ok
    return ok
