"""Command line.

    python -m autorouter info BOARD.kicad_pcb [--strict]

``route`` arrives with the native engine (M2/M3).
"""

from __future__ import annotations

import argparse
import os
import sys

from . import kicad_cli
from .io.kicad_dru import DruError, load_dru
from .io.kicad_pro import load_project
from .load import open_board
from .metrics import feasibility_bound
from .rules import Rules


def cmd_info(a) -> int:
    with open_board(a.board) as (board, path):
        return _info(a, board, path)


def _info(a, board, path) -> int:
    proj = load_project(path)
    dru = load_dru(path)
    rules = Rules(board, proj, dru)
    print(f"{os.path.basename(a.board)}: format {board.version}, copper {', '.join(board.copper_names)}")
    print(f"  {len(board.footprints)} footprints, {len(board.pads)} pads, {len(board.nets)} nets, "
          f"{len(board.tracks)} tracks, {len(board.vias)} vias")
    zones = [z for z in board.zones if z.is_pour]
    print(f"  zones: " + (", ".join(f"{z.net}@{'/'.join(z.layers)}" for z in zones) or "none"))
    teardrops = [z for z in board.zones if z.teardrop]
    if teardrops:
        print(f"  teardrops: {len(teardrops)} (copper, not pours)")
    areas = [z for z in board.zones if z.is_rule_area]
    blocking = [z for z in areas if z.keepout.any_routing()]
    print(f"  rule areas: {len(areas)} ({len(blocking)} block tracks or vias)")
    br = proj.rules
    print(f"  board minimums: clearance {br.min_clearance / 1e6:g} mm, track {br.min_track_width / 1e6:g} mm, "
          f"via {br.min_via_diameter / 1e6:g}/{br.min_through_hole / 1e6:g} mm, "
          f"hole-to-hole {br.min_hole_to_hole / 1e6:g} mm, edge {br.min_copper_edge_clearance / 1e6:g} mm")
    used: dict[str, int] = {}
    for n in board.nets:
        nc = rules.netclass(n).name
        used[nc] = used.get(nc, 0) + 1
    for name, count in sorted(used.items()):
        nc = rules.netclass(next(n for n in board.nets if rules.netclass(n).name == name))
        print(f"  netclass {name}: {count} nets, track {nc.track_width / 1e6:g} mm, "
              f"clearance {nc.clearance / 1e6:g} mm, via {nc.via_diameter / 1e6:g}/{nc.via_drill / 1e6:g} mm")
    if rules.diff_pairs:
        print(f"  diff pairs: {len(rules.diff_pairs) // 2}")
    for w in board.warnings + proj.warnings:
        print(f"  warning: {w}")
    for n in board.notes:
        print(f"  note: {n}")
    for lvl, msg in dru.messages:
        print(f"  {lvl}: {msg}")
    feas = feasibility_bound(board, rules)
    w = feas.worst
    if w:
        print(f"  feasibility: worst cut {w.axis}={w.pos_mm:.0f} mm, demand/capacity {w.ratio:.2f}; "
              f"{feas.overflow} of {len(feas.cuts)} cuts over capacity"
              + (f" (plane layers excluded: {', '.join(feas.plane_layers)})" if feas.plane_layers else ""))
    runtime = [m for lvl, m in rules.messages if lvl == "warning"]
    for m in runtime:
        print(f"  warning: {m}")
    if a.strict:
        counts = {"board": len(board.warnings), "project": len(proj.warnings),
                  "rules file": len(dru.warnings), "rule evaluation": len(runtime)}
        if any(counts.values()):
            print("strict: warnings present (" + ", ".join(f"{k} {v}" for k, v in counts.items() if v)
                  + ")", file=sys.stderr)
            return 2
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m autorouter")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("info", help="load a board and print what the router sees")
    p.add_argument("board")
    p.add_argument("--strict", action="store_true",
                   help="exit 2 on any warning (board, project, rules file or rule evaluation)")
    a = ap.parse_args(argv)
    try:
        return {"info": cmd_info}[a.cmd](a)
    except (DruError, kicad_cli.KicadCliError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
