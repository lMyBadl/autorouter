# kicad-autorouter

An autorouter for KiCad 10, written in Python + numpy. It runs as a CLI on `.kicad_pcb` files and, later, as a button in the PCB editor (IPC API). There will be two engines: a native grid router with negotiated congestion, and Freerouting for comparison.

The core never imports KiCad's Python modules and runs on any Python 3.11+ (tested on KiCad's bundled 3.11.5 and on 3.14). `pcbnew` is used only in tests, as the reference. It does need KiCad 10's `kicad-cli` wherever the answer depends on KiCad: to decide whether a rules file is valid, to draw the copper text it cannot bound from the file alone (outline fonts, knocked-out text, and text showing a variable it cannot work out, such as another footprint's field or a value that holds a variable) the way KiCad on this computer draws it, to upgrade older boards, and to run DRC. A board that needs one of these stops when `kicad-cli` is missing (set `KICAD_CLI` to its path), so the same board gives the same result on every computer.

New vias the router places will keep copper on every layer, as a new via in KiCad does. Removing unused layers changes the drill and copper data that get manufactured, so it will be a config option (M2), never a default.

## Status: M1 done, twelve rounds of review fixes in (file I/O, rules, bench harness)

| Piece | Where | Checked by |
|---|---|---|
| S-expression parser with source spans | `autorouter/io/sexpr.py` | unit tests |
| `.kicad_pcb` reader: pads (padstacks, chamfered, custom, rotated, B.Cu; copper layers as KiCad gives them: a thru-hole pad on every layer whatever is written, a pad with no layers on KiCad's default set, an NPTH pad only where KiCad flashes its shape, layer by layer, and whether DRC counts it as copper), tracks/arcs, vias (padstacks, every unused-layer mode), zones (teardrops kept apart from pours), rule areas, Edge.Cuts, copper shapes and text (tab stops; text variables resolved in KiCad's order; outline fonts by a measured estimate, checked against KiCad's saved glyphs; text the reader cannot bound checked against kicad-cli's drawing on this computer, each outline held by its own text's obstacle, with no tolerance, in two kicad-cli runs (more where moved text draws otherwise, across the y axis, and further runs where texts stacked on each other there need telling apart: bounded per place, and none for a label pasted on itself); pad data read from the pad KiCad numbers so; text that draws nothing read as such; substituted and non-embedded fonts reported) | `autorouter/io/kicad_pcb.py`, `autorouter/text_check.py`, `autorouter/load.py` | `pcbnew` on 6 demo boards and a synthetic board: pad outlines both ways within 2 µm, flashed layers exactly (also all 4,374 vias of vme-wren, 216 pads written with odd layer lists and 1,050 NPTH pads in every shape, drill, offset and padstack mode, against kicad-cli's Gerbers too; and whether each pad is a copper item to DRC), text inside our boxes (600 random stroke texts with tabs, 300 random outline-font texts, 5 cached outline-font texts), 72 text-variable cases against `GetShownText` (every string the reader works out is KiCad's; every text it calls blank KiCad draws nothing for; every pad numbered as KiCad numbers it: paste-only, NPTH, mask-only and empty-numbered pads); after the check, DRC's own shape of every copper text (`GetEffectiveShape`) inside its own obstacle (matched by uuid) to the nanometre on seven boards (outline fonts far wider than estimated, renamed layers, pad nets, `${FILEPATH}`, fields showing fields, 72 pad labels in two kicad-cli runs, text overflowing only into another text's obstacle, text across the y axis, labels stacked on each other there) and on the 8 bench boards with labels added |
| Splice writer (untouched text stays byte-identical, deterministic UUIDs; vias keep their unused-layer mode, and tracks and vias every field the model does not read, which the writer refuses to copy onto an item that changed); strip takes teardrops with their tracks and tidies groups and tuning patterns | `autorouter/io/kicad_pcb.py` | re-emitting the demos' routing gives identical DRC (vme-wren: except what its tuning patterns change, see below) and reads back every field of every track and via; Feather: 263 teardrops in, 0 after strip |
| Netclasses: assignments + patterns, merged by priority, KiCad's names ("USB,Default") | `autorouter/io/kicad_pro.py` | netclass names match `pcbnew` on every pad |
| Custom rules: full parse with KiCad's condition grammar (its precedence is not C's), supported subset applied (incl. `intersectsArea`), everything else reported. KiCad decides whether a file is valid: kicad-cli is asked, and a file it rejects stops the run (KiCad would silently ignore all of its rules) | `autorouter/io/kicad_dru.py`, `kicad_cli.rules_accepted` | unit tests incl. both DRU files shipped with KiCad; 77 conditions measured with kicad-cli (re-measured live with `AUTOROUTER_SLOW=1`); acceptance checked against what DRC did with 6 files |
| Clearance (vias by pads included; area rules follow the items), hole clearance, hole-to-hole, edge clearance (from Edge.Cuts and from NPTH slots, which KiCad takes as edges), track width, via diameter and drill limits for through, blind, buried and micro vias by layer span, with pad/footprint overrides (and NPTH copper KiCad checks only through them), the plated holes of vias and pads that remove unused layers (DRC checks them as copper too), rules below the board minimum and the layer each rule is matched on | `autorouter/rules.py` | KiCad's DRC, to 1 µm, on 242 cases (synthetic; NPTH pads in every form against tracks, vias, pads and each other; plated holes where their item has no copper; vme-wren and jetson rules) |
| Exact integer predicates (clearance, overlap) | `autorouter/geometry_exact.py` | unit tests, float reference |
| Metrics: feasibility bound (cut lines; capacity never under-estimated: no obstacle kept further than KiCad's DRC asks, rules below the board minimum included, curves allowed for), wirelength ratio, vias; pads told apart by footprint position, number and occurrence (references repeat) | `autorouter/metrics.py` | unit tests (incl. KiCad's tinytapeout demo), bench |
| Bench: strip → baseline DRC → route → DRC → diff | `bench/bench.py` | `bench/out/results.md` |
| Editor plugin | `plugin/` | empty until M6 |

Next: M2 (pin access + clearance fidelity), then M3 (global routing + negotiation + basic pours).

Design decisions, with the KiCad measurements behind them, are in [docs/design.md](docs/design.md).

## Commands

Use KiCad's Python (`C:\Program Files\KiCad\10.0\bin\python.exe`) or any Python 3.11+.

```
python -m autorouter info BOARD.kicad_pcb [--strict]   # what the router sees; old formats upgraded on a temp copy
python bench/bench.py prepare                           # copy + upgrade the demo boards into bench/boards
python bench/bench.py run [--boards a,b] [--engines original,roundtrip]
python bench/bench.py text [--boards a,b]               # copper text check on each board with checked text added
python -m unittest discover -s tests -t .               # pcbnew cross-checks and the DRC probe run only under KiCad's Python
python tests/fixtures/make_synthetic.py                 # (KiCad's Python) rebuild the synthetic test board
```

## Bench pass criterion

Compared with DRC on the stripped board (zones refilled):
- **new errors of any type:** exactly 0
- **new warnings:** 0, except types listed in `warning_allowlist` in `bench/bench.toml`
- **unconnected items:** reported as the completion rate

KiCad's DRC reports at most 199 violations of a type in a run (499 clearance violations and unconnected items) and drops the rest without a word (measured; `kicad_cli.capped_types`). A type at its limit also changes what KiCad reports under the types it tests together with it (`kicad_cli.LINKED`, from KiCad 10.0's DRC source): a pair of copper items goes under the first of `shorting_items`, `clearance` and `hole_clearance` that it fails and that has room, so past 199 shorts the rest come back as `clearance`, and past 499 clearance violations as `hole_clearance` (both measured). Which pairs move, and which few are dropped outright, depends on the order KiCad's threads take them in, so it differs between two boards. The bench never diffs such lists as if they were whole and typed as with no limit: where a type is at its limit in either report, its linked types are compared as one, by the items each violation names. A routed violation the stripped board's report lacks is then:
- **new** if it names an item the stripped board does not have (a track or via the engine added): the stripped board cannot have it, whatever its report holds;
- **not new** if routing cannot change its type (`kicad_cli.ROUTING_FREE`: `silk_overlap` and `courtyards_overlap`, which compare silk with silk and courtyards with courtyards; measured that tracks and vias take no part, unless a custom `silk_clearance` rule may apply off the silk layers, and then `silk_overlap` is diffed like the others). This holds only for an engine that changed nothing but routing, which the bench checks: stripping its board must give the stripped board, byte for byte;
- **unsure** if the stripped board's report may have dropped it (its type or a linked one is at its limit there);
- **new** otherwise: the stripped board's report lists every violation of its type, or of its linked types where those are compared as one.

A routed report at a limit may hold more new violations (≥). The verdict is "NO" when a new violation fails the board whatever linked type KiCad would list it under, "unknown" when one may (an unsure one, or one the routed report may have dropped), and "yes" when none can. A type may fail the board unless it is an allowlisted warning; KiCad gives every violation of a type the same severity unless a rule sets one, so where the rules set severities, the ones KiCad dropped may be errors. The probe harness refuses a report where a type linked to a probed one is at its limit.

Unconnected items past 499 are counted with pcbnew, zones refilled as DRC refills them (the count equals DRC's list on all 22 bench reports under the limit, and goes on past it: stripped `video` has 1,345, stripped `vme_wren` 4,651, where DRC lists 499 for each). The count is used only if it is at least the length of DRC's list and pcbnew takes every listed item as unconnected (its two items of one net, not connected), and it is kept in the DRC cache, so a later run without KiCad's Python reads it. Where there is no count, they show as ≥499 and the completion as unknown. A routed board past the limit gets no wirelength ratio, since which nets are done is not known.

Until review 11 the bench took those lists as whole: the stripped `video` and `vme_wren` boards showed 499 unconnected items, and `vme_wren`'s 199 `silk_overlap` warnings, at the limit on every board, were diffed. Review 11's fix stopped diffing them, which left `vme_wren` unable to pass whatever an engine did (review 12); they no longer count, as routing cannot change them. The verdicts did not change, since both engines finish every net and leave the silkscreen alone.

The `original` and `roundtrip` rows for `multichannel_mixer_unrouted`, `feather` and `vme_wren` fail because of errors already in the demos. `vme_wren` also has 199 `silk_overlap` warnings, at KiCad's limit on every board; routing cannot change them, so they do not count.

`multichannel_mixer_unrouted`: KiCad's demo ships with a partly routed B.Cu track (net `Net-(IC5B-IN-)`) that sits 0.200–0.225 mm from RV13, RV14 and C34 pads, but the board minimum clearance is 0.3 mm. Those 3 clearance errors belong to the demo, not to the reader or writer: the roundtrip row matches the original row exactly.

`feather` (RoyalBlue54L Feather, 8 layers, 263 teardrops): the demo has 183 vias with `(drill 0.00001)` (`drill_out_of_range`) and 3 USB_DIFF clearance errors in its own routing. It uses the Ubuntu Sans font: where that is not installed, KiCad logs a font substitution, which `pcbnew.LoadBoard` turned into a modal message box (once other boards had loaded) and then waited on for a click. The tests send wxWidgets' log to stderr (`tests/kicad_python.py`), and the Feather is in the `pcbnew` cross-check.

`vme_wren` (12 copper layers, 4,374 vias that remove unused layers; DRC with zone refill takes about 2.5 minutes): the demo's routing misses its own DDR4 length rules by up to 1.3 mm (34 `length_out_of_range` errors). The roundtrip row matches the original except for 3 more `diff_pair_uncoupled_length_too_long` warnings. Stripping removes the board's 89 tuning patterns along with their tracks, and without them KiCad measures longer uncoupled lengths on four DDR4 pairs (DQS0–2, CK). Removing only the tuning patterns from the original, every track kept, gives the same warnings with the same lengths. The bench also reports what the flashing rules for M2 cost on this board (docs/design.md, Flashing).
