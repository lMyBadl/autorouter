# kicad-autorouter

An autorouter for KiCad 10, written in Python + numpy. It runs as a CLI on `.kicad_pcb` files and, later, as a button in the PCB editor (IPC API). There will be two engines: a native grid router with negotiated congestion, and Freerouting for comparison.

The core never imports KiCad. It runs on any Python 3.11+ (tested on KiCad's bundled 3.11.5 and on 3.14). `pcbnew` is used only in tests, as the reference.

## Status: M1 done, two rounds of review fixes in (file I/O, rules, bench harness)

| Piece | Where | Checked by |
|---|---|---|
| S-expression parser with source spans | `autorouter/io/sexpr.py` | unit tests |
| `.kicad_pcb` reader: pads (padstacks, chamfered, custom, rotated, B.Cu), tracks/arcs, vias (padstacks, every unused-layer mode), zones (teardrops kept apart from pours), rule areas, Edge.Cuts, copper shapes and text (tab stops; outline fonts from KiCad's saved glyphs) | `autorouter/io/kicad_pcb.py` | `pcbnew` on 6 demo boards and a synthetic board: pad outlines both ways within 2 µm, flashed layers exactly (also all 4,374 vias of vme-wren), text inside our boxes (600 random stroke texts with tabs, 300 random outline-font texts, 5 cached outline-font texts) |
| Splice writer (untouched text stays byte-identical, deterministic UUIDs); strip takes teardrops with their tracks and tidies groups and tuning patterns | `autorouter/io/kicad_pcb.py` | re-emitting the demos' routing gives identical DRC; Feather: 263 teardrops in, 0 after strip |
| Netclasses: assignments + patterns, merged by priority, KiCad's names ("USB,Default") | `autorouter/io/kicad_pro.py` | netclass names match `pcbnew` on every pad |
| Custom rules: full parse, supported subset applied (incl. `intersectsArea`), everything else reported; a file or condition that does not parse stops the run | `autorouter/io/kicad_dru.py` | unit tests incl. both DRU files shipped with KiCad |
| Clearance, hole clearance, hole-to-hole, edge clearance and track width, with pad/footprint overrides and rules below the board minimum | `autorouter/rules.py` | KiCad's DRC, to 1 µm, on 63 cases (synthetic, vme-wren and jetson rules) |
| Exact integer predicates (clearance, overlap) | `autorouter/geometry_exact.py` | unit tests, float reference |
| Metrics: feasibility bound (cut lines), wirelength ratio, vias | `autorouter/metrics.py` | unit tests, bench |
| Bench: strip → baseline DRC → route → DRC → diff | `bench/bench.py` | `bench/out/results.md` |
| Editor plugin | `plugin/` | empty until M6 |

Next: M2 (pin access + clearance fidelity), then M3 (global routing + negotiation + basic pours).

## Commands

Use KiCad's Python (`C:\Program Files\KiCad\10.0\bin\python.exe`) or any Python 3.11+.

```
python -m autorouter info BOARD.kicad_pcb [--strict]   # what the router sees; old formats upgraded on a temp copy
python bench/bench.py prepare                           # copy + upgrade the demo boards into bench/boards
python bench/bench.py run [--boards a,b] [--engines original,roundtrip]
python -m unittest discover -s tests -t .               # pcbnew cross-checks and the DRC probe run only under KiCad's Python
python tests/fixtures/make_synthetic.py                 # (KiCad's Python) rebuild the synthetic test board
```

## Bench pass criterion

Compared with DRC on the stripped board (zones refilled):
- **new errors of any type:** exactly 0
- **new warnings:** 0, except types listed in `warning_allowlist` in `bench/bench.toml`
- **unconnected items:** reported as the completion rate

The `original` and `roundtrip` rows for `multichannel_mixer_unrouted` and `feather` fail because of errors already in the demos.

`multichannel_mixer_unrouted`: KiCad's demo ships with a partly routed B.Cu track (net `Net-(IC5B-IN-)`) that sits 0.200–0.225 mm from RV13, RV14 and C34 pads, but the board minimum clearance is 0.3 mm. Those 3 clearance errors belong to the demo, not to the reader or writer: the roundtrip row matches the original row exactly.

`feather` (RoyalBlue54L Feather, 8 layers, 263 teardrops): the demo has 183 vias with `(drill 0.00001)` (`drill_out_of_range`) and 3 USB_DIFF clearance errors in its own routing. It is not in the `pcbnew` cross-check: `pcbnew.LoadBoard` (KiCad 10.0.8) often blocks on it, waiting with no CPU use. Run it by hand with `AUTOROUTER_CROSSCHECK_ONLY=feather`.
