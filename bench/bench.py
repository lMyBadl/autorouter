"""Bench harness: strip -> baseline DRC -> route -> DRC -> diff -> metrics.

    python bench/bench.py prepare                 # copy + upgrade demo boards
    python bench/bench.py run [--engines original,roundtrip] [--boards a,b]

Engines available now:
  original   the board's own (human) routing: the bar for "good"
  roundtrip  original routing re-emitted by our writer (checks the writer)
Later milestones add: native, freerouting.

Results go to bench/out/results.md and results.json.
"""

from __future__ import annotations

import argparse
import concurrent.futures as cf
import hashlib
import json
import os
import shutil
import sys
import time
import tomllib

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

from autorouter import kicad_cli                                  # noqa: E402
from autorouter.io.kicad_dru import DruError, load_dru             # noqa: E402
from autorouter.io.kicad_pcb import add_routing, read_board, strip_routing  # noqa: E402
from autorouter.io.kicad_pro import load_project                   # noqa: E402
from autorouter.metrics import (demand_nets, feasibility_bound, flashing_cost, via_stats,  # noqa: E402
                                wirelength)
from autorouter.rules import Rules                                 # noqa: E402

BOARDS = os.path.join(HERE, "boards")
OUT = os.path.join(HERE, "out")
CACHE = os.path.join(OUT, ".drc_cache")


def load_config():
    with open(os.path.join(HERE, "bench.toml"), "rb") as f:
        return tomllib.load(f)


def demos_dir() -> str:
    cli = kicad_cli.find_kicad_cli()
    return os.path.normpath(os.path.join(os.path.dirname(cli), "..", "share", "kicad", "demos"))


# ----------------------------------------------------------------- prepare

def prepare(cfg, names=None):
    src_root = demos_dir()
    for name in names or cfg["bench"]["boards"]:
        spec = cfg["boards"][name]
        d = os.path.join(BOARDS, name)
        os.makedirs(d, exist_ok=True)
        pcb = os.path.join(d, name + ".kicad_pcb")
        shutil.copyfile(os.path.join(src_root, spec["pcb"]), pcb)
        shutil.copyfile(os.path.join(src_root, spec["pro"]), os.path.join(d, name + ".kicad_pro"))
        # KiCad finds the rules file by the project's name, not the board's
        # (multichannel_mixer-unrouted.kicad_pcb uses multichannel_mixer.kicad_dru)
        dru = os.path.splitext(os.path.join(src_root, spec["pro"]))[0] + ".kicad_dru"
        if os.path.exists(dru):
            shutil.copyfile(dru, os.path.join(d, name + ".kicad_dru"))
        kicad_cli.upgrade(pcb)
        print(f"prepared {name}")


# ----------------------------------------------------------------- helpers

def _read(p):
    with open(p, encoding="utf-8") as f:
        return f.read()


def _write_board(dst_pcb: str, text: str, src_pcb: str):
    """Write a board plus copies of its project/rules files under the same stem."""
    os.makedirs(os.path.dirname(dst_pcb), exist_ok=True)
    with open(dst_pcb, "w", encoding="utf-8", newline="") as f:
        f.write(text)
    for ext in (".kicad_pro", ".kicad_dru"):
        s = os.path.splitext(src_pcb)[0] + ext
        if os.path.exists(s):
            shutil.copyfile(s, os.path.splitext(dst_pcb)[0] + ext)


def cached_drc(pcb: str) -> dict:
    key_src = _read(pcb)
    for ext in (".kicad_pro", ".kicad_dru"):
        p = os.path.splitext(pcb)[0] + ext
        if os.path.exists(p):
            key_src += ext + _read(p)
    key = hashlib.sha1((kicad_cli.version() + key_src).encode("utf-8")).hexdigest()
    os.makedirs(CACHE, exist_ok=True)
    cp = os.path.join(CACHE, key + ".json")
    if os.path.exists(cp):
        with open(cp, encoding="utf-8") as f:
            return json.load(f)
    rep = kicad_cli.drc(pcb, os.path.splitext(pcb)[0] + ".drc.json", refill_zones=True)
    with open(cp, "w", encoding="utf-8") as f:
        json.dump(rep, f)
    return rep


def item_key(i: dict) -> tuple:
    """A DRC report item: uuid and position. Uuids alone are not unique: the
    Feather's J1 has 16 pairs of pads that share one (an oval and a rect pad,
    1.27 mm apart), and KiCad reports each at its own position."""
    p = i.get("pos") or {}
    return (i.get("uuid", ""), p.get("x"), p.get("y"))


def vkey(v: dict) -> tuple:
    return (v["type"], tuple(sorted(item_key(i) for i in v.get("items", []))))


def diff_drc(base: dict, routed: dict, allowlist: set[str]) -> dict:
    """New violations: routed minus base, counted as multisets, so a second
    violation between items KiCad cannot tell apart still counts."""
    left = _count(vkey(v) for v in base["violations"])
    new = []
    for v in routed["violations"]:
        k = vkey(v)
        if left.get(k, 0) > 0:
            left[k] -= 1
        else:
            new.append(v)
    errors = [v for v in new if v["severity"] == "error"]
    warns = [v for v in new if v["severity"] != "error"]
    allowed = [v for v in warns if v["type"] in allowlist]
    bad_warns = [v for v in warns if v["type"] not in allowlist]
    by_type = lambda vs: dict(sorted(_count(v["type"] for v in vs).items()))
    return {"new_errors": len(errors), "new_errors_by_type": by_type(errors),
            "new_warnings": len(bad_warns), "new_warnings_by_type": by_type(bad_warns),
            "allowlisted": by_type(allowed),
            "unconnected_base": len(base["unconnected_items"]),
            "unconnected_routed": len(routed["unconnected_items"])}


def _count(it):
    out = {}
    for x in it:
        out[x] = out.get(x, 0) + 1
    return out


def item_index(board) -> dict:
    """uuid -> [(position in nm, net)] for pads, tracks and vias."""
    out: dict = {}
    for x in [*board.pads, *board.vias]:
        out.setdefault(x.uuid, []).append((x.pos, x.net))
    for t in board.tracks:
        out.setdefault(t.uuid, []).append((t.start, t.net))
    return out


def item_nets(index: dict, i: dict) -> set:
    """Nets a DRC report item may be: by uuid, and by position when items
    share a uuid (all nets at the nearest position, if still ambiguous)."""
    cands = index.get(i.get("uuid"), [])
    if len(cands) <= 1:
        return {n for _, n in cands}
    p = i.get("pos") or {}
    if p.get("x") is None:
        return {n for _, n in cands}
    q = (p["x"] * 1e6, p["y"] * 1e6)
    d = [((c[0] - q[0]) ** 2 + (c[1] - q[1]) ** 2) ** 0.5 for c, _ in cands]
    m = min(d)
    return {n for (_, n), dd in zip(cands, d) if dd <= m + 1_000}


# ----------------------------------------------------------------- engines

def engine_original(src_pcb: str, stripped_text: str) -> str:
    return _read(src_pcb)


def engine_roundtrip(src_pcb: str, stripped_text: str) -> str:
    board, _ = read_board(_read(src_pcb), src_pcb)
    tracks = [t for t in board.tracks if not t.locked]
    vias = [v for v in board.vias if not v.locked]
    return add_routing(stripped_text, tracks, vias, seed=0)


ENGINES = {"original": engine_original, "roundtrip": engine_roundtrip}


# ----------------------------------------------------------------- run

def bench_board(name: str, engines: list[str], cfg, pool) -> list[dict]:
    src = os.path.join(BOARDS, name, name + ".kicad_pcb")
    out_dir = os.path.join(OUT, name)
    src_text = _read(src)
    stripped_text = strip_routing(src_text)
    stripped = os.path.join(out_dir, "stripped.kicad_pcb")
    _write_board(stripped, stripped_text, src)

    sboard, _ = read_board(stripped_text, stripped)
    proj = load_project(src)
    dru = load_dru(src)
    rules = Rules(sboard, proj, dru)
    skip = cfg["bench"].get("skip_netclasses", [])
    t0 = time.time()
    feas = feasibility_bound(sboard, rules, skip_netclasses=skip)
    feas_s = time.time() - t0

    base_f = pool.submit(cached_drc, stripped)
    routed = {}
    for eng in engines:
        t = time.time()
        text = ENGINES[eng](src, stripped_text)
        rt = time.time() - t
        p = os.path.join(out_dir, f"{eng}.kicad_pcb")
        _write_board(p, text, src)
        routed[eng] = (p, text, rt, pool.submit(cached_drc, p))

    base = base_f.result()
    allow = set(cfg["bench"].get("warning_allowlist", []))
    results = []
    for eng, (p, text, rt, fut) in routed.items():
        rep = fut.result()
        d = diff_drc(base, rep, allow)
        rboard, _ = read_board(text, p)
        index = item_index(rboard)
        incomplete = {n for u in rep["unconnected_items"] for i in u["items"] for n in item_nets(index, i)}
        nets = [n for n in demand_nets(rboard, rules, skip) if n not in incomplete]
        wl = wirelength(rboard, nets)
        w = feas.worst
        base_unc = d["unconnected_base"]
        completion = 1.0 if base_unc == 0 else 1 - d["unconnected_routed"] / base_unc
        results.append({
            "board": name, "engine": eng, "layers": len(sboard.copper),
            "completion": round(completion, 4), **d,
            "pass": d["new_errors"] == 0 and d["new_warnings"] == 0,
            "vias": via_stats(rboard),
            "flashing": flashing_cost(rboard),
            "wirelength_ratio": round(wl.ratio, 3) if wl.total_reference else None,
            "wirelength_nets": len(wl.per_net),
            "worst_wirelength": [(n, round(r / 1e6, 2), round(f / 1e6, 2)) for n, r, f in wl.worst(10)],
            "feasibility": {"worst_ratio": round(w.ratio, 3) if w else None,
                            "worst_cut": f"{w.axis}={w.pos_mm:.0f}mm" if w else None,
                            "overflow_cuts": feas.overflow, "cuts": len(feas.cuts),
                            "plane_layers": feas.plane_layers, "demand_nets": feas.demand_nets,
                            "seconds": round(feas_s, 2)},
            "route_seconds": round(rt, 2),
            "dru_messages": dru.messages, "project_warnings": proj.warnings,
            "board_warnings": sboard.warnings,
        })
    return results


def write_report(rows: list[dict]):
    os.makedirs(OUT, exist_ok=True)
    with open(os.path.join(OUT, "results.json"), "w", encoding="utf-8") as f:
        json.dump(rows, f, indent=1)
    lines = ["| board | engine | Cu | completion | unconnected (stripped→routed) | new errors | "
             "new warnings | allowlisted | vias | wirelength ratio | feasibility worst (cut) | "
             "overflow cuts | pass |",
             "|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for r in rows:
        fe = r["feasibility"]
        lines.append(
            f"| {r['board']} | {r['engine']} | {r['layers']} | {r['completion']:.1%} | "
            f"{r['unconnected_base']}→{r['unconnected_routed']} | {r['new_errors']} "
            f"{_fmt_types(r['new_errors_by_type'])} | {r['new_warnings']} {_fmt_types(r['new_warnings_by_type'])} | "
            f"{_fmt_types(r['allowlisted']) or '-'} | {r['vias']['total']} | "
            f"{r['wirelength_ratio'] if r['wirelength_ratio'] is not None else '-'} "
            f"({r['wirelength_nets']} nets) | {fe['worst_ratio']} ({fe['worst_cut']}) | "
            f"{fe['overflow_cuts']}/{fe['cuts']} | {'yes' if r['pass'] else 'NO'} |")
    flash = [f"{r['board']}: {r['flashing']['unflashed']}/{r['flashing']['conditional']} without copper; "
             f"blanket rule +{r['flashing']['blanket_mm2']} mm², pour rule +{r['flashing']['pour_mm2']} mm²"
             for r in rows if r["engine"] == "original" and r["flashing"]["conditional"]]
    notes = ["", "Remove-unused-layers pads and vias, (item, layer) pairs (docs/design.md, Flashing): "
             + ("; ".join(flash) or "none on these boards"),
             "", "Plane layers excluded from cut capacity: " + "; ".join(
        f"{r['board']}: {', '.join(r['feasibility']['plane_layers']) or 'none'}"
        for r in rows if r["engine"] == rows[0]["engine"])]
    with open(os.path.join(OUT, "results.md"), "w", encoding="utf-8") as f:
        f.write("\n".join(lines + notes) + "\n")
    print("\n".join(lines + notes))


def _fmt_types(d: dict) -> str:
    return "(" + ", ".join(f"{k}: {v}" for k, v in d.items()) + ")" if d else ""


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["prepare", "run"])
    ap.add_argument("--engines", default="original,roundtrip")
    ap.add_argument("--boards", default="")
    a = ap.parse_args(argv)
    # The report has characters (→, ²) a Windows console's code page may lack;
    # results.md is UTF-8 either way, the console copy just shows "?" for them.
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    cfg = load_config()
    boards = [b for b in (a.boards.split(",") if a.boards else cfg["bench"]["boards"]) if b]
    try:
        if a.cmd == "prepare":
            prepare(cfg, boards)
            return 0
    except kicad_cli.KicadCliError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    engines = [e for e in a.engines.split(",") if e]
    rows, failed = [], []
    with cf.ThreadPoolExecutor(max_workers=cfg["bench"].get("parallel_drc", 3)) as pool:
        for b in boards:
            t = time.time()
            try:
                rows.extend(bench_board(b, engines, cfg, pool))
            except (DruError, kicad_cli.KicadCliError) as e:
                print(f"error: {b}: {e}", file=sys.stderr, flush=True)
                failed.append(b)
                continue
            print(f"{b}: {time.time() - t:.1f}s", flush=True)
    if rows:
        write_report(rows)
    if failed:
        print(f"not benched: {', '.join(failed)}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
