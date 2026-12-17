"""Bench harness: strip -> baseline DRC -> route -> DRC -> diff -> metrics.

    python bench/bench.py prepare                 # copy + upgrade demo boards
    python bench/bench.py run [--engines original,roundtrip] [--boards a,b]
    python bench/bench.py text [--boards a,b]     # copper text check on boards with text added

Engines available now:
  original   the board's own (human) routing: the bar for "good"
  roundtrip  original routing re-emitted by our writer (checks the writer)
Later milestones add: native, freerouting.

Results go to bench/out/results.md and results.json; `text` writes
bench/out/text.md and text.json. Run `text` with KiCad's Python to check
each text against its own obstacle (pcbnew), not just against all of them.
Run `run` with KiCad's Python too: KiCad's DRC lists at most 499
unconnected items, and pcbnew counts those past it. The counts are kept in
bench/out/.drc_cache; a board with none there shows them as a lower bound
and its completion as unknown.
"""

from __future__ import annotations

import argparse
import concurrent.futures as cf
import hashlib
import json
import math
import os
import re
import shutil
import sys
import threading
import time
import tomllib
import uuid
from typing import Optional

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

from autorouter import kicad_cli                                  # noqa: E402
from autorouter.io import kicad_dru                                 # noqa: E402
from autorouter.io.kicad_dru import DruError, load_dru             # noqa: E402
from autorouter.io.kicad_pcb import add_routing, read_board, strip_routing  # noqa: E402
from autorouter.io.sexpr import parse                              # noqa: E402
from autorouter.io.kicad_pro import load_project                   # noqa: E402
from autorouter.load import load_checked                           # noqa: E402
from autorouter.metrics import (demand_nets, feasibility_bound, flashing_cost, via_stats,  # noqa: E402
                                wirelength)
from autorouter.rules import Rules                                 # noqa: E402
from autorouter.geometry import Capsule, signed_dist_point_shape    # noqa: E402
from autorouter.text_check import _Holder, plot_copper_text         # noqa: E402

from tests import kicad_python                                    # noqa: E402

try:                                  # KiCad's Python only; its messages and assertions go to stderr
    pcbnew = kicad_python.import_pcbnew()
except ImportError:
    pcbnew = None
# pcbnew's work on one board, at most: past it the run ends with every
# thread's stack (a dialog nothing else catches), as kicad-cli's runs do
PCBNEW_SECONDS = kicad_cli.DEFAULT_TIMEOUT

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


# Values text can show that kicad-cli takes from outside the board's files:
# the date, the time and the git commit of the board's folder (bench/out is
# in a repository). docs/design.md, "Text variables".
_OUTSIDE_VALUES = ("CURRENT_DATE", "CURRENT_TIME", "VCSHASH", "VCSSHORTHASH")


def _cache_key(pcb: str) -> Optional[str]:
    """The cache key of a board's DRC report and unconnected count: KiCad's
    version, the board's, project's and rules' text, and the path as given
    to kicad-cli and pcbnew (copper text can show the file's name and path:
    ${FILENAME}, ${FILEPATH}, ${PROJECTNAME}; the same board under another
    name is drawn otherwise). None, so that nothing is cached, if that text
    names a value from outside the files (``_OUTSIDE_VALUES``): text showing
    it would draw otherwise on another day, at another time or commit."""
    key_src = _read(pcb)
    for ext in (".kicad_pro", ".kicad_dru"):
        p = os.path.splitext(pcb)[0] + ext
        if os.path.exists(p):
            key_src += ext + _read(p)
    if any(v in key_src for v in _OUTSIDE_VALUES):
        return None
    return hashlib.sha1("\0".join((kicad_cli.version(), pcb, key_src)).encode("utf-8")).hexdigest()


def _write_cache(path: str, data) -> None:
    """Write a cache entry whole or not at all: a later run trusts what it
    finds, and a run can be ended at any moment (tests/hidden_desktop.py ends
    one at its first window, with everything it started). Each write goes
    through a temporary file of its own, named for its process and thread,
    so two writers of one entry (two bench runs at once) never mix. A write
    that fails takes its temporary file with it; one ended from outside
    leaves it, under a name no reader opens."""
    tmp = f"{path}.{os.getpid()}-{threading.get_ident()}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.remove(tmp)
        raise


def cached_drc(pcb: str) -> dict:
    key = _cache_key(pcb)
    cp = None if key is None else os.path.join(CACHE, key + ".json")
    if cp is not None and os.path.exists(cp):
        with open(cp, encoding="utf-8") as f:
            return json.load(f)
    rep = kicad_cli.drc(pcb, os.path.splitext(pcb)[0] + ".drc.json", refill_zones=True)
    if cp is not None:
        os.makedirs(CACHE, exist_ok=True)
        _write_cache(cp, rep)
    return rep


def unconnected_count(pcb: str, listed: list) -> Optional[dict]:
    """All the board's unconnected items, zones refilled as kicad-cli's DRC
    refills them, counted with pcbnew and checked against the ones DRC
    listed (``pcbnew_unconnected``): {"unconnected": count, "disagree":
    listed items pcbnew does not take as unconnected}. Kept in the DRC
    cache, which KiCad's Python fills and any Python reads; None if it is
    not there and pcbnew is missing.

    kicad-cli's DRC lists at most 499 (``kicad_cli.report_limit``). pcbnew's
    count is the length of that list wherever the list is shorter (every
    report of the bench boards, measured) and goes on past it
    (tests/test_bench.py)."""
    key = _cache_key(pcb)
    cp = None if key is None else os.path.join(CACHE, key + ".unconnected.json")
    if cp is not None and os.path.exists(cp):
        with open(cp, encoding="utf-8") as f:
            got = json.load(f)
        if "disagree" in got:              # older entries hold an unchecked count
            return got
    if pcbnew is None:
        return None
    n, disagree = pcbnew_unconnected(pcb, listed)
    got = {"unconnected": n, "disagree": disagree}
    if cp is not None:
        os.makedirs(CACHE, exist_ok=True)
        _write_cache(cp, got)
    return got


def pcbnew_unconnected(pcb: str, listed: list = ()) -> tuple[int, int]:
    """pcbnew's count of the unconnected items (ratsnest edges shown) once
    the zones are refilled, and how many of the listed ones (DRC's) it does
    not take as unconnected: their two items (pads, tracks, vias, zones,
    copper graphics) must be of one net and not connected (pcbnew's
    GetConnectedItems; items that share a uuid pass if any two of them
    do). Raises if KiCad reports a problem (tests/kicad_python.py)."""
    with kicad_python.watchdog(PCBNEW_SECONDS), kicad_python.no_problems(f"pcbnew's count on {pcb}"):
        return _pcbnew_unconnected(pcb, listed)


def _pcbnew_unconnected(pcb: str, listed) -> tuple[int, int]:
    b = pcbnew.LoadBoard(pcb)
    b.BuildConnectivity()
    pcbnew.ZONE_FILLER(b).Fill(b.Zones())
    b.BuildConnectivity()
    c = b.GetConnectivity()
    c.RecalculateRatsnest()
    by_uuid: dict = {}              # items that can carry a net
    items = [*b.GetTracks(), *b.Zones(), *b.GetDrawings()]
    for fp in b.GetFootprints():
        items += [*fp.Pads(), *fp.GraphicalItems()]
    for it in items:
        if hasattr(it, "GetNetCode"):
            by_uuid.setdefault(it.m_Uuid.AsString(), []).append(it)

    def apart(x, y):
        return (x.GetNetCode() == y.GetNetCode()
                and y.m_Uuid.AsString() not in {i.m_Uuid.AsString() for i in c.GetConnectedItems(x)})
    disagree = 0
    for u in listed:
        ends = [by_uuid.get(i.get("uuid"), []) for i in u.get("items", [])]
        if len(ends) != 2 or not any(apart(x, y) for x in ends[0] for y in ends[1]):
            disagree += 1
    return c.GetUnconnectedCount(True), disagree


def unconnected(pcb: str, report: dict) -> tuple[Optional[int], str]:
    """The board's unconnected items and where the number comes from: the
    DRC report's list when it is shorter than KiCad's limit; else pcbnew's
    count ("pcbnew"), used only if it is at least the list's length and
    pcbnew takes every listed item as unconnected ("pcbnew disagrees"
    otherwise); else None ("capped": the list was cut short and there is no
    count, as pcbnew is missing)."""
    listed = report["unconnected_items"]
    if len(listed) < kicad_cli.report_limit(kicad_cli.UNCONNECTED):
        return len(listed), "drc"
    got = unconnected_count(pcb, listed)
    if got is None:
        return None, "capped"
    if got["unconnected"] < len(listed) or got["disagree"]:
        return None, "pcbnew disagrees"
    return got["unconnected"], "pcbnew"


def rule_facts(pcb: str) -> tuple[frozenset, Optional[set]]:
    """From the board's rules file: the types routing cannot change on it
    (``kicad_cli.ROUTING_FREE``, without silk_overlap where a silk rule may
    apply to copper), and the severities its rules set (None if the file
    does not parse: any)."""
    p = os.path.splitext(pcb)[0] + ".kicad_dru"
    if not os.path.exists(p):
        return kicad_cli.ROUTING_FREE, set()
    text = _read(p)
    free = kicad_cli.ROUTING_FREE
    if kicad_dru.silk_rules_reach_copper(text):
        free = free - {"silk_overlap"}
    return free, kicad_dru.rule_severities(text)


def only_routing(text: str, stripped_text: str) -> bool:
    """Whether an engine's board differs from the stripped board in its
    routing alone: stripping it gives the stripped board. Only then are the
    types routing cannot change the same in both."""
    return strip_routing(text) == stripped_text


def item_key(i: dict) -> tuple:
    """A DRC report item: uuid and position. Uuids alone are not unique: the
    Feather's J1 has 16 pairs of pads that share one (an oval and a rect pad,
    1.27 mm apart), and KiCad reports each at its own position."""
    p = i.get("pos") or {}
    return (i.get("uuid", ""), p.get("x"), p.get("y"))


def vkey(v: dict) -> tuple:
    return (v["type"], tuple(sorted(item_key(i) for i in v.get("items", []))))


def diff_drc(base: dict, routed: dict, allowlist: set[str], base_uuids: Optional[set] = None,
             free: frozenset = frozenset(), rule_severities: Optional[set] = frozenset()) -> dict:
    """New violations: routed minus base, counted as multisets, so a second
    violation between items KiCad cannot tell apart still counts.

    KiCad's DRC reports at most a limit of each type and drops the rest, and
    a type at its limit moves violations to the types linked to it or drops
    them (``kicad_cli.cut_types``); which ones depends on the order KiCad's
    threads take them in, so it can differ between two boards. Where a type
    is cut short in either report, its linked types are compared as one, by
    the items each violation names: KiCad's choice among them is no longer
    the board's. A routed violation the base lacks is then:

    - new, if it names an item the stripped board does not have (its uuid
      is not in ``base_uuids``): the base cannot hold it;
    - old, if routing cannot change its type (``free``, from
      ``kicad_cli.ROUTING_FREE`` for a board whose engine changed nothing
      but tracks, vias and zone fills) and the type is at its limit in both
      reports: the two boards have the same ones, of which KiCad may list
      others. Where it is at its limit in one report only, the counts show
      that routing changed it after all, so it is compared like any other
      type (``free_changed`` lists the routing-free types whose reports
      differ: evidence against the measurement);
    - unsure, if the base may have dropped it (its type is cut short there);
    - new otherwise: the base lists every violation of its type, or of its
      linked types where they are compared as one.

    Where the routed report is cut short, it may hold more new ones
    (``at_least``), and a violation listed under a linked type may be one
    KiCad would list under another (that might be allowlisted). A type
    that may fail the board is one not allowlisted, or one whose
    violations may be errors: KiCad gives every violation of a type the
    same severity unless a rule sets one (``rule_severities``, None: not
    known). ``pass`` is False when a new violation fails the board whatever
    type KiCad would list it under, None when one may, and True when none
    can."""
    unc = kicad_cli.UNCONNECTED
    cb, cr = kicad_cli.cut_types(base) - {unc}, kicad_cli.cut_types(routed) - {unc}
    # a type routing cannot change has the same violations on both boards, so
    # KiCad lists as many of it in each: all of them, or its limit. Only at
    # its limit in both may the ones listed differ (review 13)
    exempt = free & set(kicad_cli.capped_types(base)) & set(kicad_cli.capped_types(routed))

    def key(v):            # linked types cut short in either report count as one
        t, items = vkey(v)
        return (kicad_cli.linked(t) if t in cb | cr else t), items
    left = _count(key(v) for v in base["violations"])
    new, unsure = [], []
    for v in routed["violations"]:
        t, k = v["type"], key(v)
        if left.get(k, 0) > 0:
            left[k] -= 1
        elif base_uuids is not None and any(i.get("uuid") and i["uuid"] not in base_uuids
                                            for i in v.get("items", [])):
            new.append(v)
        elif t in exempt:
            continue
        elif t in cb:
            unsure.append(v)
        else:
            new.append(v)

    def severities(t):     # the severities a violation of type t may have
        if rule_severities is None:
            return {"error", "warning"}
        s = {v["severity"] for v in (*base["violations"], *routed["violations"]) if v["type"] == t}
        return (s or {"error", "warning"}) | set(rule_severities)

    def may_fail(t):
        return t not in allowlist or "error" in severities(t)

    def others(v):         # other types KiCad may list v under with no limit reached
        return kicad_cli.linked(v["type"]) - {v["type"]} if v["type"] in cr else set()

    def fails_as_listed(v):
        return v["severity"] == "error" or v["type"] not in allowlist

    def fails(v):          # fails the board, whatever type KiCad would list it under
        return fails_as_listed(v) and not (others(v) & allowlist)
    # the types KiCad may list a new one under but did not are cut short in
    # the routed report, so among these
    hidden = sorted(cr - exempt)
    errors = [v for v in new if v["severity"] == "error"]
    warns = [v for v in new if v["severity"] != "error"]
    allowed = [v for v in warns if v["type"] in allowlist]
    bad_warns = [v for v in warns if v["type"] not in allowlist]
    by_type = lambda vs: dict(sorted(_count(v["type"] for v in vs).items()))
    nb = _count(v["type"] for v in base["violations"])
    nr = _count(v["type"] for v in routed["violations"])
    capped = set(kicad_cli.capped_types(base)) | set(kicad_cli.capped_types(routed))
    # routing-free types whose two reports differ, in what they list or in
    # how many: the boards differ in nothing but routing, so routing did it
    # (an unsure one of such a type comes with a count that differs)
    changed = free & ({v["type"] for v in new} | {t for t in free if nb.get(t, 0) != nr.get(t, 0)})
    if any(fails(v) for v in new):
        verdict = False
    elif any(fails_as_listed(v) for v in new + unsure) or any(may_fail(t) for t in hidden):
        verdict = None
    else:
        verdict = True
    return {"new_errors": len(errors), "new_errors_by_type": by_type(errors),
            "new_warnings": len(bad_warns), "new_warnings_by_type": by_type(bad_warns),
            "allowlisted": by_type(allowed),
            "unsure_errors_by_type": by_type(v for v in unsure if v["severity"] == "error"),
            "unsure_warnings_by_type": by_type(v for v in unsure if v["severity"] != "error"),
            "capped": {t: [nb.get(t, 0), nr.get(t, 0)] for t in sorted(capped - {unc})},
            "cut": {"base": sorted(cb), "routed": sorted(cr)},
            "routing_free": sorted(exempt),
            "free_changed": sorted(changed),
            "at_least": hidden,
            "more_errors": any("error" in severities(t) for t in hidden),
            "more_warnings": any(severities(t) - {"error"} for t in hidden),
            "pass": verdict,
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
    # the raw reader: only the board's tracks and vias are used, to check the writer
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

    # The board the engines route, as the router sees it: copper text checked
    # against KiCad's drawing (autorouter.load), arcs at the project's max_error.
    t0 = time.time()
    sboard = load_checked(stripped)
    load_s = time.time() - t0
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
    base_uuids = set(re.findall(r'\(uuid\s+"([^"]*)"\)', stripped_text))
    free, sevs = rule_facts(src)
    # KiCad lists at most 499 unconnected items; past that, pcbnew counts them
    base_unc, base_src = unconnected(stripped, base)
    results = []
    for eng, (p, text, rt, fut) in routed.items():
        rep = fut.result()
        routing_only = only_routing(text, stripped_text)
        d = diff_drc(base, rep, allow, base_uuids, free if routing_only else frozenset(), sevs)
        d["routing_only"] = routing_only
        d["unconnected_base"], d["unconnected_base_from"] = base_unc, base_src
        d["unconnected_routed"], d["unconnected_routed_from"] = unconnected(p, rep)
        # routed copper for the metrics below (no obstacles involved): the raw reader
        rboard, _ = read_board(text, p)
        index = item_index(rboard)
        if d["unconnected_routed_from"] == "drc":
            incomplete = {n for u in rep["unconnected_items"] for i in u["items"] for n in item_nets(index, i)}
            nets = [n for n in demand_nets(rboard, rules, skip) if n not in incomplete]
            wl = wirelength(rboard, nets)
        else:           # the list of unconnected items was cut short: which nets are done is not known
            wl = None
        w = feas.worst
        unc_b, unc_r = d["unconnected_base"], d["unconnected_routed"]
        completion = None if unc_b is None or unc_r is None else 1.0 if unc_b == 0 else 1 - unc_r / unc_b
        results.append({
            "board": name, "engine": eng, "layers": len(sboard.copper),
            "completion": None if completion is None else round(completion, 4), **d,
            "vias": via_stats(rboard),
            "flashing": flashing_cost(rboard),
            "wirelength_ratio": round(wl.ratio, 3) if wl and wl.total_reference else None,
            "wirelength_nets": len(wl.per_net) if wl else None,
            "worst_wirelength": [(n, round(r / 1e6, 2), round(f / 1e6, 2)) for n, r, f in wl.worst(10)] if wl else [],
            "feasibility": {"worst_ratio": round(w.ratio, 3) if w else None,
                            "worst_cut": f"{w.axis}={w.pos_mm:.0f}mm" if w else None,
                            "overflow_cuts": feas.overflow, "cuts": len(feas.cuts),
                            "plane_layers": feas.plane_layers, "demand_nets": feas.demand_nets,
                            "seconds": round(feas_s, 2)},
            "route_seconds": round(rt, 2),
            "load": {"seconds": round(load_s, 2), "text_runs": sboard.text_runs},
            "dru_messages": dru.messages, "project_warnings": proj.warnings,
            "board_warnings": sboard.warnings, "board_notes": sboard.notes,
        })
    return results


# ----------------------------------------------------------------- copper text

_AR_LONG = "${PROJECTNAME} / ${PROJECTNAME} / ${PROJECTNAME}"


def with_text(text: str) -> str:
    """The board with copper text added that only KiCad's drawing can check
    (no demo board has any copper text): on the footprint with the most
    pads that have a net, a label per pad number showing its net (Arial, at
    the pad, 1.5 mm off it); below the footprint, on its layer, a
    knocked-out label showing the project's name and revision, two stroke
    texts the reader cannot work out (a cross-reference to the footprint's
    value, and a project variable that holds others: AR_LONG, see
    with_project, which KiCad draws longer than the reader's estimate), and
    well clear of them (its estimate is wide: its text may overflow) an
    Arial text box showing the same cross-reference."""
    root = parse(text)
    fp = max(root.nodes("footprint"), key=lambda f: sum(1 for p in f.nodes("pad") if p.get("net") is not None))
    layer = str(fp.value("layer"))
    mirror = " mirror" if layer == "B.Cu" else ""
    ref = next(str(c.atoms()[1]) for c in fp.nodes("property") if c.atoms()[:1] == ["Reference"])
    ids = (str(uuid.uuid5(uuid.NAMESPACE_URL, f"autorouter/bench/text/{k}")) for k in range(10_000))
    font = '(font (face "Arial") (size {0} {0}) (thickness 0.1))'
    labels, seen = [], set()
    for p in fp.nodes("pad"):
        num = str(p.atoms()[0])
        if p.get("net") is None or num in seen:
            continue
        seen.add(num)
        x, y = (float(v) for v in p.get("at").atoms()[:2])
        labels.append(f'\t\t(fp_text user "${{NET_NAME({num})}}" (at {x:g} {y - 1.5:g} 90) (layer "{layer}") '
                      f'(uuid "{next(ids)}") (effects {font.format(0.6)} (justify left{mirror})))\n')
    fx, fy = (float(v) for v in fp.get("at").atoms()[:2])
    just = f" (justify{mirror})" if mirror else ""
    board = [
        f'(gr_text "${{PROJECTNAME}} rev ${{REVISION}}" (at {fx:g} {fy + 14:g} 0) (layer "{layer}" knockout) '
        f'(uuid "{next(ids)}") (effects {font.format(1.5)}{just}))',
        f'(gr_text "${{{ref}:VALUE}}" (at {fx:g} {fy + 18:g} 0) (layer "{layer}") (uuid "{next(ids)}") '
        f'(effects (font (size 1 1) (thickness 0.15)){just}))',
        f'(gr_text "${{AR_LONG}}" (at {fx:g} {fy + 21:g} 0) (layer "{layer}") (uuid "{next(ids)}") '
        f'(effects (font (size 1 1) (thickness 0.15)){just}))',
        f'(gr_text_box "${{{ref}:VALUE}} on ${{LAYER}}" (start {fx - 8:g} {fy + 45:g}) (end {fx + 8:g} {fy + 51:g}) '
        f'(margins 1 1 1 1) (layer "{layer}") (uuid "{next(ids)}") (effects {font.format(1)} '
        f'(justify left{mirror})) (border yes) (stroke (width 0.1) (type solid)))',
    ]
    s, e = fp.span
    fp_text = text[s:e - 1].rstrip() + "\n" + "".join(labels) + "\t)"
    out = text[:s] + fp_text + text[e:]
    close = out.rstrip().rindex(")")
    return out[:close] + "".join(f"\t{b}\n" for b in board) + out[close:]


def with_project(pro_text: str) -> str:
    """The project with AR_LONG added: a text variable that holds others."""
    data = json.loads(pro_text)
    data.setdefault("text_variables", {})["AR_LONG"] = _AR_LONG
    return json.dumps(data, indent=2)


def _drc_points(item, layer) -> list:
    """DRC's own shape of a text (pcbnew's GetEffectiveShape): its corners
    (as polygons inside it by at most 5 nm) and points every 20 um along
    its edges."""
    ps = pcbnew.SHAPE_POLY_SET()
    item.GetEffectiveShape(layer).TransformToPolygon(ps, 5, pcbnew.ERROR_INSIDE)
    pts = []
    for i in range(ps.OutlineCount()):
        o = ps.COutline(i)
        ring = [(o.CPoint(j).x, o.CPoint(j).y) for j in range(o.PointCount())]
        for (x0, y0), (x1, y1) in zip(ring, ring[1:] + ring[:1]):
            n = max(1, int(math.hypot(x1 - x0, y1 - y0) // 20_000))
            pts += [(x0 + (x1 - x0) * k / n, y0 + (y1 - y0) * k / n) for k in range(n)]
    return pts


def own_shapes(path: str, texts: list) -> dict:
    """Each copper text against its own obstacle, matched by uuid: how many
    texts pcbnew draws something for ("texts"), how many of those DRC's
    shape reaches beyond their own obstacle ("not_own"; "worst_nm": the
    farthest, 0 if none; "no item" if a text has none of its own), and
    how many share their uuid with another text ("shared": those are held
    to their uuid's obstacles together). None without pcbnew. A point a
    convex part of the obstacle holds is in it (_Holder, quick); the others
    are measured against the whole obstacle. Raises if KiCad reports a problem
    (tests/kicad_python.py)."""
    if pcbnew is None:
        return None
    with kicad_python.watchdog(PCBNEW_SECONDS), kicad_python.no_problems(f"pcbnew's text shapes on {path}"):
        return _own_shapes(path, texts)


def _own_shapes(path: str, texts: list) -> dict:
    ours: dict = {}
    for g in texts:
        ours.setdefault(g.uuid, []).append(g)
    kb = pcbnew.LoadBoard(os.path.abspath(path))
    items = list(kb.GetDrawings())
    for fp in kb.GetFootprints():
        items += list(fp.GraphicalItems()) + list(fp.GetFields())
    seen = not_own = shared = 0
    worst = 0.0
    for it in items:
        layer = it.GetLayer()
        if not isinstance(it, (pcbnew.PCB_TEXT, pcbnew.PCB_TEXTBOX)) or not pcbnew.IsCopperLayer(layer):
            continue
        if isinstance(it, pcbnew.PCB_TEXT) and not it.IsVisible():
            continue
        pts = _drc_points(it, layer)
        if not pts:
            continue
        mine = ours.get(it.m_Uuid.AsString(), [])
        shared += len(mine) > 1
        h = _Holder(g.shape for g in mine)
        out = [q for q in pts if not h.holds(Capsule(q, q, 0))]
        d = max((min(signed_dist_point_shape(q, g.shape) for g in mine) if mine else math.inf for q in out),
                default=0.0)
        worst = max(worst, d)
        not_own += d > 0
        seen += 1
    del kb
    return {"texts": seen, "not_own": not_own, "shared": shared,
            "worst_nm": round(worst) if worst != math.inf else "no item"}


def bench_text(name: str) -> dict:
    """Copper text check on the board with text added (with_text): how
    long it takes, how many kicad-cli runs, whether the obstacles hold
    KiCad's drawing of every copper text in place, to the nanometre, and
    (with pcbnew) whether each text's own obstacle holds DRC's shape of
    that text."""
    src = os.path.join(BOARDS, name, name + ".kicad_pcb")
    p = os.path.join(OUT, name, "text.kicad_pcb")
    _write_board(p, with_text(_read(src)), src)
    pro = os.path.splitext(src)[0] + ".kicad_pro"
    with open(os.path.splitext(p)[0] + ".kicad_pro", "w", encoding="utf-8") as f:
        f.write(with_project(_read(pro) if os.path.exists(pro) else "{}"))
    t0 = time.time()
    b = load_checked(p)
    secs = time.time() - t0
    texts = [g for g in b.graphics if g.kind in ("text", "textbox") and g.src >= 0]
    layers = sorted({g.layer for g in texts}, key=b.copper_names.index)
    plot = plot_copper_text(p, layers)
    outlines = unheld = 0
    for ln in layers:
        h = _Holder(g.shape for g in texts if g.layer == ln)
        for c in plot.outlines[ln]:
            outlines += 1
            unheld += not all(h.holds(q) for q in c)
    return {"board": name, "copper_texts": len(texts), "drawn": sum(g.needs_drawing for g in texts),
            "unknown": sum(not g.string_known for g in texts), "blank": len(b.blank_texts),
            "runs": b.text_runs, "seconds": round(secs, 2), "outlines": outlines, "unheld": unheld,
            "own": own_shapes(p, texts),
            "widened": sorted(w.split(": KiCad")[0] for w in b.warnings if "beyond the router's estimate" in w),
            "warnings": len(b.warnings)}


def write_text_report(rows: list[dict]):
    os.makedirs(OUT, exist_ok=True)
    with open(os.path.join(OUT, "text.json"), "w", encoding="utf-8") as f:
        json.dump(rows, f, indent=1)
    lines = ["| board | copper texts | drawn by KiCad | not worked out | kicad-cli runs | seconds | "
             "outlines in place | held | each by its own text | widened |",
             "|---|---|---|---|---|---|---|---|---|---|"]
    for r in rows:
        lines.append(f"| {r['board']} | {r['copper_texts']} | {r['drawn']} | {r['unknown']} | {r['runs']} | "
                     f"{r['seconds']} | {r['outlines']} | {'all' if not r['unheld'] else 'NO: ' + str(r['unheld'])} | "
                     f"{_fmt_own(r['own'])} | {len(r['widened'])} |")
    with open(os.path.join(OUT, "text.md"), "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    print("\n".join(lines))


def write_report(rows: list[dict]):
    os.makedirs(OUT, exist_ok=True)
    with open(os.path.join(OUT, "results.json"), "w", encoding="utf-8") as f:
        json.dump(rows, f, indent=1)
    lines = ["| board | engine | Cu | completion | unconnected (stripped→routed) | new errors | "
             "new warnings | allowlisted | at KiCad's report limit (stripped→routed) | vias | "
             "wirelength ratio | feasibility worst (cut) | overflow cuts | pass |",
             "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for r in rows:
        fe = r["feasibility"]
        wl = (f"{r['wirelength_ratio'] if r['wirelength_ratio'] is not None else '-'} ({r['wirelength_nets']} nets)"
              if r["wirelength_nets"] is not None else "- (unconnected list cut short)")
        lines.append(
            f"| {r['board']} | {r['engine']} | {r['layers']} | "
            f"{'-' if r['completion'] is None else format(r['completion'], '.1%')} | "
            f"{_fmt_unc(r, 'base')}→{_fmt_unc(r, 'routed')} | "
            f"{_fmt_new(r['new_errors'], r['new_errors_by_type'], r['at_least'], r['more_errors'], r['unsure_errors_by_type'])} | "
            f"{_fmt_new(r['new_warnings'], r['new_warnings_by_type'], r['at_least'], r['more_warnings'], r['unsure_warnings_by_type'])} | "
            f"{_fmt_types(r['allowlisted']) or '-'} | "
            f"{_fmt_capped(r)} | {r['vias']['total']} | "
            f"{wl} | {fe['worst_ratio']} ({fe['worst_cut']}) | "
            f"{fe['overflow_cuts']}/{fe['cuts']} | {_fmt_pass(r['pass'])} |")
    limit = kicad_cli.report_limit(kicad_cli.UNCONNECTED)
    counted, seen = [], set()           # counts pcbnew made; each stripped board once
    for r in rows:
        for key, who in (("base", "stripped"), ("routed", r["engine"])):
            src = r[f"unconnected_{key}_from"]
            if src not in ("drc", "capped") and (key == "routed" or r["board"] not in seen):
                n = r[f"unconnected_{key}"]
                counted.append(f"{r['board']} {who}: {n if src == 'pcbnew' else 'not used, ' + src}")
        seen.add(r["board"])
    changed = [f"{r['board']} {r['engine']}" for r in rows if not r["routing_only"]]
    free_changed = [f"{r['board']} {r['engine']}: {', '.join(r['free_changed'])}"
                    for r in rows if r["free_changed"]]
    linked = "; ".join(", ".join(sorted(g)) for g in kicad_cli.LINKED)
    flash = [f"{r['board']}: {r['flashing']['unflashed']}/{r['flashing']['conditional']} without copper; "
             f"blanket rule +{r['flashing']['blanket_mm2']} mm², pour rule +{r['flashing']['pour_mm2']} mm²"
             for r in rows if r["engine"] == "original" and r["flashing"]["conditional"]]
    notes = ["", f"KiCad's DRC reports at most {kicad_cli.REPORT_LIMIT} violations of a type in a run "
             f"({limit} clearance violations and unconnected items) and drops the rest; a type at its "
             f"limit also moves violations to, or drops them from, the types KiCad tests with it ({linked}), "
             "so where one is cut short in either report, its linked types are compared as one, by the "
             "items each violation names. A routed violation the stripped board's report lacks is new if "
             "it names an item the stripped board does not have; not new if routing cannot change its "
             f"type (routing-free: {', '.join(sorted(kicad_cli.ROUTING_FREE))}, unless the rules bring "
             "silk against copper) and it is at its limit in both reports; unsure if the stripped "
             "board's report may have dropped it; new otherwise. ≥: the routed report may hold more. "
             "Engines that changed more than routing (routing-free types diffed like the others): "
             + ("; ".join(changed) or "none")
             + ". Routing-free types whose two reports differ, in the ones listed or their count, "
             "which routing should not cause (diffed like the others): " + ("; ".join(free_changed) or "none")
             + ". Unconnected items past the limit, counted with pcbnew where it takes every listed "
             "one as unconnected (≥ where there is no count): " + ("; ".join(counted) or "none"),
             "", "Remove-unused-layers pads and vias, (item, layer) pairs (docs/design.md, Flashing): "
             + ("; ".join(flash) or "none on these boards"),
             "", "Copper text checked against kicad-cli's drawing on loading (runs, seconds to load): " + "; ".join(
                 f"{r['board']}: {r['load']['text_runs']}, {r['load']['seconds']} s"
                 for r in rows if r["engine"] == rows[0]["engine"]),
             "", "Plane layers excluded from cut capacity: " + "; ".join(
        f"{r['board']}: {', '.join(r['feasibility']['plane_layers']) or 'none'}"
        for r in rows if r["engine"] == rows[0]["engine"])]
    with open(os.path.join(OUT, "results.md"), "w", encoding="utf-8") as f:
        f.write("\n".join(lines + notes) + "\n")
    print("\n".join(lines + notes))


def _fmt_own(own) -> str:
    if own is None:
        return "not checked (needs pcbnew)"
    s = f"all {own['texts']}" if not own["not_own"] else f"NO: {own['not_own']} of {own['texts']}"
    return s + (f" ({own['shared']} sharing a uuid)" if own["shared"] else "")


def _fmt_types(d: dict) -> str:
    return "(" + ", ".join(f"{k}: {v}" for k, v in d.items()) + ")" if d else ""


def _fmt_new(n: int, by_type: dict, at_least: list, more: bool, unsure: dict) -> str:
    """A count of new violations: ≥ where the routed report may hold more
    (of a type cut short in it), then the unsure ones."""
    ge = lambda t: "≥" if t in at_least else ""
    total = ("≥" if more else "") + str(n)
    s = total + (" (" + ", ".join(f"{t}: {ge(t)}{c}" for t, c in by_type.items()) + ")" if by_type else "")
    return s + (f" + {sum(unsure.values())} unsure {_fmt_types(unsure)}" if unsure else "")


def _fmt_capped(r: dict) -> str:
    """The types at KiCad's limit in either report, stripped→routed; those
    left undiffed, as routing cannot change them, marked."""
    free = set(r["routing_free"])
    return ", ".join(f"{t}: {b}→{n}" + (" (routing-free)" if t in free else "")
                     for t, (b, n) in r["capped"].items()) or "-"


def _fmt_unc(r: dict, key: str) -> str:
    n = r["unconnected_" + key]
    return f"≥{kicad_cli.report_limit(kicad_cli.UNCONNECTED)}" if n is None else str(n)


def _fmt_pass(p) -> str:
    return "yes" if p else "unknown" if p is None else "NO"


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["prepare", "run", "text"])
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
        if a.cmd == "text":
            rows = []
            for b in boards:
                rows.append(bench_text(b))
                print(f"{b}: {rows[-1]['seconds']}s, {rows[-1]['runs']} runs", flush=True)
            write_text_report(rows)
            return 0 if all(not r["unheld"] and not (r["own"] or {}).get("not_own") for r in rows) else 1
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
