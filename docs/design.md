# Design notes

Decisions that shape the code, with the measurements behind them. The
milestone plan (M1–M8) is summarised in the README; this file holds what a
reviewer needs to check the code against. KiCad behaviour quoted here was
measured with KiCad 10.0.8 (kicad-cli DRC or pcbnew), unless it says otherwise.

## Rules

### Which clearance applies (`autorouter/rules.py`)

1. If either item is a pad with a clearance override (its own, else its
   footprint's; 0 means none, and a pad's own 0 hides the footprint's), use the
   larger override, floored at the board minimum. Netclasses and custom rules
   are not consulted.
2. Else the last matching custom rule, even below the board minimum.
3. Else the larger of the two items' netclass clearances (a zone's own
   clearance if larger), floored at the board minimum.

The same holds between a via and a pad: the pad's override decides.

**Hole clearance** (copper to another item's drilled hole):

- **Overrides.** KiCad applies an item's override only against a copper item. So:
  - The hole owner's override always counts.
  - The copper item's override counts unless the hole is a bare NPTH hole.
  - An SMD pad's override therefore counts against a via's hole, even on a
    layer where the via has no copper, but not against a bare NPTH hole.
  - The larger override wins, floored at the board's minimum hole clearance.
- **Otherwise** a rule, else the board minimum.
- **Not checked by KiCad:** the hole of an NPTH pad with a copper ring,
  against copper on inner layers. On outer layers the ring's own copper
  clearance decides. The router keeps the hole clearance there anyway, since
  the hole is real.

**Hole-to-hole, edge clearance, track width, via diameter and drill:** a rule,
even below the board minimum, else the board minimum. Overrides play no part.
A rule that sets only a max keeps the board minimum.

**Which layer a rule is matched on.** This differs by constraint, and it
matters for rules limited to a layer:

| Constraint | Rules that apply |
|---|---|
| clearance, hole clearance, track width | those for the layer being checked |
| hole size, hole-to-hole, edge clearance | all, whatever layer they name; the last match wins. A rule for inner layers applies to an F.Cu track's edge clearance. |
| via diameter (one size on all layers) | those for F.Cu only; a rule for inner layers or B.Cu never applies |

**Choosing a via size.** `Rules.via_size` takes the rule's opt, else the
netclass size. It clamps that to the rule's min and max, then widens the
diameter for the board's minimum annular ring. It warns when no size meets
every limit.

**How these values are checked.** Every case is in `tests/drc_probe.py`. It
compares our value with KiCad's DRC at that value and 1 µm past it (under a
minimum, over a maximum). There are 71 synthetic cases, plus 16 more on the
vme-wren and jetson demo rules.

### Rules files (`autorouter/io/kicad_dru.py`)

- **Validity is KiCad's call.** A rules file with any error (syntax, unknown
  property, function, constraint, clause, unit, layer, severity, or no
  `(version 1)`) makes KiCad ignore *every* rule in it. kicad-cli's DRC says
  nothing and exits as usual; the PCB editor reports the error. So the loader
  asks kicad-cli (`kicad_cli.rules_accepted`): a one-track board with the
  board's layer table, the rules file, and a last rule that must fire on that
  track. It fires exactly when KiCad loaded the file.
  - KiCad rejects the file: the run stops.
  - KiCad accepts it: a rule the router cannot read or does not support is
    skipped with a warning (`--strict` makes that fatal).
  - No kicad-cli: a part the router cannot read stops the run.
- **Condition grammar.** KiCad's precedence is not C's. Loosest to tightest:
  `&&`, `||`, comparisons (which do not chain), `!`, `+ -`, `* /`, unary `-`.
  So `a || b && c` is `(a || b) && c`, `!x == y` is `(!x) == y`, and `!0 + 1`
  is `!(0 + 1)`. Lengths take `mm`, `mil` or `in` (case-sensitive); `deg` is a
  plain number; a bare number compared directly with text is an error.
  Strings count as 0 in arithmetic and are false as conditions. 77 cases are
  in `tests/test_rules.py` (`MEASURED_CONDITIONS`), re-measured live by
  `tests/test_kicad_rules.py` with `AUTOROUTER_SLOW=1`.
- Constraint values need a unit (`mm`, `mil`, `in`, optionally as its own
  atom: `(min 0.5 mm)`); `um`, `nm`, `thou`, `mils`, `inch` or no unit make
  KiCad reject the file.

## Obstacles

### Copper text in outline fonts (`autorouter/io/kicad_pcb.py`)

KiCad saves the rendered glyphs with outline-font text (`render_cache`), but its
DRC never uses them: text moved in the file without its cache is checked where
it now is, and a cache moved by 20 mm is ignored, with the font installed or
not (KiCad then substitutes a font). So the obstacle is always the estimate for
the text as it is now (`text_bounds.TTF_ADV` font widths per character, an upper
bound over 20 installed fonts). The saved outlines only check it: if they poke
out of the estimate, the font is wider than measured or the item was changed by
another tool, and the obstacle covers both, with a warning. No cache: a warning
that the box is an unchecked estimate.

### Flashing: pads and vias that remove unused layers

**What KiCad does** (the reader's `_resolve_flashing`, checked against pcbnew on
all 4,374 vias of vme-wren). With "remove unused layers", a pad or via keeps
copper on a span layer L (other than kept end layers) only if

- L is in KiCad's zone-connection cache (a zone fill connected it at the last
  refill), or
- same-net copper on L overlaps its **drilled hole** strictly. Copper that only
  crosses where the annulus would be does not count. Two such vias connect only
  through their holes.

**Rule for M2.**

1. *Fixed shape for other nets on L:* the full pad or via if it has copper on L
   now (recomputed after stripping, from what remains), or if a same-net pour
   on L covers it, since the refill will connect it. Otherwise only the hole,
   kept away by the hole clearance.
2. *While routing, exactly:* when net N's path reaches the hole of one of its
   own unflashed pads or vias on L, that item gains its copper on L. That copper
   joins N's occupancy the way a pin-access stub does: precomputed conflict
   positions per (class, shape) for the full shape on L, counted as overuse
   while that path is chosen, and checked exactly against fixed obstacles. If
   the full shape on L would break a fixed obstacle of another net, the path may
   not enter that hole on L. A* pays the congestion of those positions when it
   enters the hole.
3. *Router vias* are written with "remove unused layers", so they are the same
   case: copper on the layers where their own net's path connects, and where a
   same-net pour covers them.
4. *Commit (Phase B/C):* cleanup can change where copper meets a hole, so the
   commit recomputes flashing for the net's pads and vias from its final copper
   (the reader's function), and the exact check uses those shapes.
5. *Check:* on every routed board, flashing recomputed from the output must equal
   what the router assumed, and DRC must pass.

**The writer keeps the mode.** `via_text` writes each via's unused-layer
mode and zone-layer list from the model. It copies every child the model does
not interpret verbatim (`Via.extra`): capping, covering, plugging, filling,
free, teardrop settings, padstack.

Until review 3 it wrote neither, so every rewritten via had copper on every
layer. Adding vme-wren to the bench caught it: the roundtrip row's 4,370 vias
gained copper on up to 10 inner layers. That gave 15 new clearance errors and
2 shorts against tracks that had passed beside their holes. The round-trip
tests now compare every field of every track and via. They cover the synthetic
board, Feather and stickhub, plus vme-wren with `AUTOROUTER_SLOW=1`.

**Why not the simpler rules.** The review-2 proposal was "full copper on every
layer where its net could connect". For a routable net that is every layer, so
every such pad and via would count as fully flashed. `metrics.flashing_cost`
measures both rules on vme-wren's own routing:

| | (via, layer) pairs | copper put back |
|---|---|---|
| copper depends on connections | 43,700 | |
| no copper now | 34,871 | |
| blanket rule (all of those) | 34,871 | 6,691 mm² |
| pour rule (same-net pour covers it) | 0 | 0 mm² |

The bench reports `flashing_cost` for every row; vme-wren is in the bench for
this. Recomputing at commit time alone (hole-only obstacles, rip-up when a pad
grows) was the other option; tracking it in the search costs nothing extra
where nothing connects, and never has to undo a committed net.

## Search

- **Exact predicates in the inner loop.** The integer predicates in
  `geometry_exact.py` use Python integers, because squared cross products reach
  about 10³⁶, past int64. Vectorised checks use a float64 pre-filter: a step is
  accepted or rejected on the float distance only when it is more than ε from
  the threshold (ε an error bound for coordinates up to 2³¹ nm); steps inside
  that band go to the exact check. Phase A's key-point maps compare squared
  half-cell distances, which fit in int64.
- **Area rules depend on position.** Rules such as `intersectsArea` change the
  clearance by where the copper is. Masks are built per (class, shape, region),
  a region being a rule area some rule mentions, plus the rest of the board; a
  step that crosses a region boundary is checked against the stricter one.

## Diff pairs and length tuning (M7, M8)

**Tuning patterns change DRC.** A KiCad tuning pattern is a `(generated (type
tuning_pattern) …)` node that lists its tracks by uuid. KiCad's DRC uses it
when it measures a diff pair's uncoupled length. vme-wren has 89 of them on its
DDR4 nets. Deleting only those nodes, every track kept, raised four pairs'
uncoupled length above the 5 mm limit:

| pair | with tuning patterns | without |
|---|---|---|
| DQS0 | 6.69 mm | 11.40 mm |
| DQS1 | 5 mm or less | 11.10 mm |
| DQS2 | 5 mm or less | 7.60 mm |
| CK | 5 mm or less | 14.48 mm |

The strip removes a tuning pattern with its tracks, so the bench's roundtrip
row on vme-wren shows exactly this difference. For M7/M8:

- Meanders the router adds should be written as tuning patterns, so that KiCad
  measures them as it does its own.
- Which fields of the node KiCad's DRC reads is still to be measured.

## Identity

- **Pads are not unique by uuid.** Feather's J1 has an oval and a rect pad "1"
  that share one uuid. Pads are keyed by (footprint, number, occurrence), and
  DRC reports are matched by uuid *and* position (`bench/bench.py`).
- **Test boards are reproducible.** `tests/fixtures/make_synthetic.py` gives
  every item a uuid derived from what it is, so rebuilding the board changes
  only what changed.
