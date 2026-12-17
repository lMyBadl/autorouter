# Design notes

Decisions that shape the code, with the measurements behind them. The
milestone plan (M1–M8) is summarised in the README; this file holds what a
reviewer needs to check the code against. KiCad behaviour quoted here was
measured with KiCad 10.0.8 (kicad-cli DRC or pcbnew), unless it says otherwise.

## Rules

### Which clearance applies (`autorouter/rules.py`)

1. A pad's clearance override (its own, else its footprint's; 0 means none,
   and a pad's own 0 hides the footprint's) counts only against a copper item
   (see Pad copper). If one counts, use the larger, floored at the board
   minimum. Netclasses and custom rules are not consulted.
2. Else, if either item is copper of an NPTH pad that is no copper item, the
   larger of the two pads' own overrides (not a footprint's), not floored;
   with none, KiCad checks nothing.
3. Else the last matching custom rule, even below the board minimum.
4. Else the larger of the two items' netclass clearances (a zone's own
   clearance if larger), floored at the board minimum.

`Rules.checked_clearance` gives this, and None where KiCad checks nothing.
`Rules.clearance` gives the same, and where KiCad checks nothing the
clearance two copper items would get, which the router keeps from that
copper anyway, since it is real. Between a via and a pad, the pad's override
decides.

**NPTH copper that KiCad does not count as copper.** An NPTH pad can have
copper on a layer without being a copper item to KiCad's DRC
(`IsOnCopperLayer`; see Pad copper): a circle over a slot, or a padstack
bare on some layers and not others. Steps 1 and 2 give its clearances
(bisected to 1 µm against tracks, vias, SMD and thru-hole pads, and other
NPTH pads; review 10 added the thru-hole pads, vias and NPTH pairs):

- its own override, or its footprint's, floored at the board minimum, even
  when the other pad's is larger, which does not count against it;
- else the other pad's own override (not its footprint's), not floored;
- else none at all, netclasses and custom rules included.

Between two such NPTH pads neither override counts in step 1, so the larger
own override decides, not floored (probe cases D170 to D176: 0.1 mm where
the board minimum is 0.15 mm). Until review 10 `Rules.clearance` floored it
there, as between copper items. An NPTH pad that is a copper item (a ring, a
square over its hole, a circle off its hole) gets the usual clearances, also
against one that is not (D177 to D179).

**Area rules belong to items, not to places.** KiCad evaluates a condition
such as `A.intersectsArea('X')` on the two items of a pair, in both orders, so
the pair gets the area's rule when either item's copper touches the area,
wherever the two meet (probed):

- a track that dips into the area has the area's clearance along its whole
  length, also where it runs outside;
- a pad inside the area imposes the area's clearance on a track that passes
  it outside the area;
- the same holds when only the second item of the pair touches the area.

`Rules.clearance` works on real items, so it already gives this; the router
has to respect it too (see Search).

**Hole clearance** (copper to another item's drilled hole):

- **Overrides.** KiCad applies an item's override only against a copper item. So:
  - The hole owner's override always counts.
  - The copper item's override counts unless the hole's pad is no copper
    item: a bare NPTH hole, or an NPTH pad with a ringless layer (see Pad
    copper).
  - An SMD pad's override therefore counts against a via's hole, even on a
    layer where the via has no copper, but not against those NPTH holes.
  - The larger override wins, floored at the board's minimum hole clearance.
- **Otherwise** a rule, else the board minimum.
- **Checked on every layer, under the pad's own copper too:** a ring (also
  one on F.Cu alone), a square the size of its hole, and copper of an NPTH
  pad that is no copper item. KiCad reports one violation per pair, the first
  check that fails, so where the copper's own clearance is broken as well,
  only that one shows. A hole rule above the ring's copper clearance shows
  the hole check (probe case HX_3, a hole under its ring on In1.Cu). Until
  review 10 this file said KiCad never checks the hole of an NPTH pad with
  rings against inner copper: that was this masking.
- **Racy in KiCad:** the hole of an NPTH pad that is a copper item with
  copper nowhere (written on In7.Cu alone on a 4-layer board), against a pad
  with an override: from one run to the next KiCad reported at that override
  or at less (sampled again in review 10, in batches small enough that no
  other check hides it). Against a track it is steady. `Rules.hole_clearance`
  gives the override.

**Plated holes are copper where their item has none**
(`Rules.barrel_clearance`, found in review 10). A via or thru-hole pad that
removes unused layers has no copper on some layers, but KiCad's DRC still
takes its plated hole as copper there (its shape on that layer is the hole)
and checks it twice: at the copper clearance against that item, rules,
netclasses and the pad's override as usual, and at the hole clearance.
Copper keeps the larger; KiCad reports whichever check fails, so either can
decide. On the synthetic rules that is 0.33 mm from the via-to-track rule,
0.5 mm from a rule, 0.6 mm and 0.8 mm for HV tracks, against a hole
clearance of 0.25 mm (21 probe cases, `plated_hole_suite`: tracks, vias, SMD
and thru-hole pads). Until review 10 Flashing rule 1 kept other nets from
such a hole by the hole clearance alone, so a router following it would
have broken those rules.

**Hole-to-hole, edge clearance, track width, via diameter and drill:** a rule,
even below the board minimum, else the board minimum. Overrides play no part.
A rule that sets only a max keeps the board minimum.

**NPTH holes that are board edges** (`Pad.hole_is_edge`, found in round 9).
KiCad's DRC takes an NPTH pad's hole as a board edge when the drill it
stores is not as wide as high: a slot, and also a round hole written
`(drill 1 1.5)`, whose edge is then the round hole. Copper keeps the edge
clearance from it (a rule's included, matched as for Edge.Cuts) on every
layer, and the pad's own override plays no part there; the hole clearance
is checked as well (with that override), so copper keeps the larger of the
two. A thru-hole pad's slot, `(drill oval 1 1)` and a round hole are not
edges (measured with kicad-cli; probe cases D150 to D157). So a slot keeps
tracks 0.5 mm away on a board whose edge clearance is 0.5 mm, not the
0.25 mm of its hole clearance. Of the NPTH pads in KiCad's demos only
StickHub's 4 by 1.5 mm slot is one.

**Vias of every type** (through, blind, buried, micro; probed for each):

- *Drill:* a rule, else the board minimum drill; for a microvia, the board's
  microvia drill minimum (KiCad reports it as `microvia_drill_out_of_range`).
- *Diameter:* a rule, else the board minimum via diameter; for a microvia, its
  netclass's microvia diameter. KiCad 10.0.8 does not check the board's
  microvia minimum diameter at all: a netclass microvia size below it is the
  minimum, and the netclass size of a through via is not a minimum.

**Which layer a rule is matched on.** This differs by constraint, and it
matters for rules limited to a layer:

| Constraint | Rules that apply |
|---|---|
| clearance, hole clearance, track width | those for the layer being checked |
| hole size, hole-to-hole, edge clearance | all, whatever layer they name; the last match wins (vias of every type). A rule for inner layers applies to an F.Cu track's edge clearance. |
| via diameter (one size on all layers) | those for F.Cu only, for every via type: a rule for inner layers or B.Cu never applies, even to a buried via on inner layers only, and an F.Cu rule applies to a via that does not reach F.Cu |

**Choosing a via size.** `Rules.via_size(net, via_type, span)` takes the
rule's opt, else the netclass size (its microvia sizes for a microvia). It
clamps that to the rule's min and max, then widens the diameter for the
board's minimum annular ring. It warns when no size meets every limit.

**A via's limits depend on its layers.** `min_via_diameter`,
`max_via_diameter`, `min_via_drill` and `max_via_drill` take the via's type
*and* its span (start and end layer), like `via_size`: a rule's condition may
ask which layers the via is on (`A.existsOnLayer('B.Cu')`). Until review 5
they took the type alone and judged every via as through-all: a blind F.Cu to
In1.Cu via got the limits of a rule for vias reaching B.Cu (probe cases HB_2
and VE_2 failed with the span left out).

**How these values are checked.** Every case is in `tests/drc_probe.py`. It
compares our value with KiCad's DRC at that value and 1 µm past it (under a
minimum, over a maximum). There are 92 synthetic cases; 113 on NPTH pads in
every form KiCad treats differently, against tracks, vias, SMD and thru-hole
pads and each other (`npth_suite`); 21 on plated holes where their item has
no copper (`plated_hole_suite`), all on the synthetic rules; and 16 more on
the vme-wren and jetson demo rules. Two things in KiCad's reports shape the
harness:

- KiCad reports one violation per pair of items, the first check that fails.
  So a check that another hides is probed with values that break it alone
  (HX_3), and a plated-hole case counts both `clearance` and
  `hole_clearance`, since either check can be the one reported.
- KiCad reports at most 199 violations of a type per run, 499 clearance
  violations and unconnected items, and drops the rest silently
  (`kicad_cli.report_limit`, measured with 150, 520, 600 and 700 of nine
  types). A 150-case scan reached it in review 10 and gave false thresholds,
  so the harness fails when a probed type reaches its limit.
- A type at its limit is no longer tested, so a pair that fails it goes
  to the next type of the same routine that it fails (`kicad_cli.LINKED`,
  from KiCad 10.0's DRC source: copper pairs go to the first of
  `shorting_items`, `clearance` and `hole_clearance` with room; measured
  both steps, review 12). A pair whose test ran just before the limit was
  reached on another thread is dropped instead. So the harness also
  fails when a type linked to a probed one reaches its limit, and the
  bench reads the same reports: see the README's bench pass criterion.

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
  - No kicad-cli: the run stops, even when the router reads every rule. Only
    KiCad can tell a file it uses from one it ignores, and before review 4
    the same board and rules loaded with a warning on a computer with
    kicad-cli but stopped on one without. Now a rules file is used only once
    KiCad has accepted it, on every computer.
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

## Loading a board (`autorouter/load.py`)

`io.kicad_pcb.load_board` is the raw reader; its text obstacles can be
estimates (see Copper text). `load.load_checked` reads the file once and
checks its copper text against KiCad's drawing (`text_check`), which re-reads
the same file only after checking it is the one read (sha1), and marks the
board `text_checked`. The CLI (`open_board`, which also upgrades old formats on
a temporary copy) and the bench take boards from there, and the router (M2)
calls `require_checked`. The check needs kicad-cli only when some copper text
needs drawing; a board whose copper text is all stroke font with strings the
reader works out, or text that draws nothing, is checked without it
(`test_stroke_text_needs_no_kicad_cli`, `test_blank_text_needs_no_kicad_cli`).

## Obstacles

### Pad copper (`kicad_pcb.pad_copper`)

A pad's copper is not always its written copper layers. KiCad 10.0.8 gives
(measured with pcbnew's `IsOnLayer and FlashLayer` for every pad kind
against 18 `(layers ...)` lists on a footprint on each side of a 4-layer
board, and confirmed with a kicad-cli Gerber plot):

| kind | `(layers ...)` | copper |
|---|---|---|
| thru_hole | anything (`F.Cu` alone, `In7.Cu` on a 4-layer board, masks only, empty, none) | every copper layer |
| smd, connect | none | B.Cu (the default set is F.Mask, B.Cu, B.Mask, on a footprint on either side) |
| smd, connect | written | the written copper layers the board has (`In7.Cu` alone: none) |
| np_thru_hole | none | every copper layer, less those where it is bare |
| np_thru_hole | written | the written copper layers the board has, less those where it is bare |

**NPTH pads, per layer** (round 9; KiCad's `FlashLayer`, measured with
pcbnew on 4,096 NPTH pads in every shape, drill, offset, size and padstack
mode on a 4-layer and a 2-layer board: 0 differences). An NPTH pad is bare
on a layer, a hole with no copper, when its shape there has no offset and is
a circle no wider than a round hole, or an oval within an oblong hole in
both directions. Every other shape flashes, even one inside its hole: a
square or rounded rectangle, a circle over a slot, a circle off its hole, an
oval over a narrower slot. With a padstack, each layer goes by its own shape
(`npth_bare`). Before round 9 the reader called a pad bare when its larger
size was within its larger drill, whatever its shape or offset: a square
the size of its hole, which KiCad draws as copper, was no obstacle.

**Copper item** (`Pad.copper_item`, KiCad's `IsOnCopperLayer`, measured on
the same pads: 0 differences). This decides how DRC checks a pad (see
"NPTH copper that KiCad does not count as copper" and Hole clearance). A
thru-hole pad always is one; an SMD or connect pad unless written without
copper. An NPTH pad is one only if it is written with copper (or with no
layers) and no entry of its padstack (the main shape, each layer written,
`Inner` even on a 2-layer board) is ringless: a circle or an oval with no
offset, within the drill as KiCad stores it. KiCad keeps both numbers of
`(drill 1 1.5)`, though the hole is round 1 mm, so a 1 by 1.2 oval over it
is ringless (`npth_copper_item`). So an NPTH pad can have copper and be no
copper item (a circle over a slot; a padstack bare on F.Cu and B.Cu with
inner rings), or be one with copper nowhere (written on In7.Cu alone).

**Gerbers leave out copper DRC checks.** kicad-cli plots an NPTH pad on a
layer only if it flashes there, is a copper item, and is not a circle or
oval exactly the size of its drill (measured on all 4,096: 0 mismatches). A
circle the size of its hole moved off it, or over a slot, is checked by
DRC (as above) but not plotted. The router takes DRC's view: copper is
wherever KiCad flashes it.

`remove_unused_layers` then applies to thru-hole pads (see Flashing). Before
review 8 the reader took the written copper layers for every kind, so a
thru-hole pad written on `F.Cu` alone, or on a layer the board lacks, and an
SMD pad or NPTH ring written with no layers were on too few layers or none: neither
obstacles there nor places their net connects. The pad's number is a separate
question, decided by the written layers alone (see Text variables): a
thru-hole pad written on masks only has no number and copper on every layer.
`PadCopperCrossCheck` holds the reader's copper, outline per layer (it holds
DRC's own shape of the pad), copper item, number and net against pcbnew for
all 216 pads, and its layers against kicad-cli's Gerber flashes; and the
same for 1,050 NPTH pads in every shape, drill, offset and padstack mode
(`test_npth_pads_have_kicads_copper`; the Gerbers by the plot rule above).
`_NPTH_COPPER` in `tests/test_kicad_pcb.py` lists 24 of them, each checked
with pcbnew. No KiCad demo board has such a pad: the rules change none of
the 19,069 pads (78 of them NPTH) of the 19 demo boards KiCad 10.0.8 ships
(upgraded), in copper or copper item.

### Copper text (`autorouter/io/kicad_pcb.py`, `autorouter/text_check.py`)

Copper text is copper: DRC keeps tracks clear of what KiCad draws for it. The
reader builds a box per text from KiCad's stroke-font metrics, checked against
pcbnew (600 random texts with tabs, markup, all justifications). Two kinds of
text cannot be bounded from the file alone, and for them the box is only a
start: KiCad draws them on this computer and the obstacle holds what it draws
(`CopperGraphic.needs_drawing`).

**Text whose extent depends on fonts here.** KiCad's DRC draws outline-font
text from the font it finds on the computer that runs it: one embedded in the
board, else one installed there. Where the font is missing it substitutes
another and logs "Font 'X' not found; substituting 'Y'" (in KiCad's language:
41 translations). The glyphs saved with the text (`render_cache`) show the font
of the computer that saved the board, and DRC never uses them: text moved in
the file without its cache is checked where it now is, and a cache moved by 20
mm is ignored. Knocked-out text (stroke font too) is drawn as filled regions.
The reader's box for these is `text_bounds.TTF_ADV` font widths per
character (a bound measured on 20 fonts installed here), grown to the saved
outlines when they poke out, with a warning.

**Text whose string the reader cannot work out.** A variable it does not
take (see "Text variables"), or a text expression (`@{...}`). Its box is for
the string as written, and KiCad may draw it at any length: on the test's
hard board `${A}`, a field whose value holds `${LAYER}`, is drawn 40
characters long, 14 mm either side of its anchor.

**Text that draws nothing** (`text_bounds.draws_nothing`; DRC's own shape of
each character, pcbnew's `GetEffectiveShape`, measured plain, bold and
italic): in the stroke font, text made only of space, tab, newline, NUL,
U+00A0, U+2000-U+200B, U+2028, U+2029, U+202F, U+205F, U+3000 and U+FEFF
(`STROKE_BLANK`). Python's whitespace is not the measure: the stroke font
draws a glyph for CR, VT, FF, U+001C-U+001F, NEL and U+1680. In an outline
font only tabs and newlines draw nothing everywhere (a space draws in
Marlett, and U+00A0 also in Wingdings and Webdings, of 48 fonts tried).
Knocked-out text always draws its box, even empty. The reader expands the
text first (`${COMMENT5}` unset, `${DRC_ERROR}`, a pad with no net all show
""), records blank text as read (`Board.blank_texts`) and makes no obstacle
for it; text whose string it cannot work out is never blank.
`tests/test_pcbnew_crosscheck.py` `test_blank_as_kicad_draws_it` holds the
sets against DRC's shape, and `TextVariableCrossCheck` holds that everything
the reader calls blank KiCad draws nothing for.

**KiCad's drawing** (`text_check.check_board_text`, run by `load_checked`).
kicad-cli plots, as Gerber, copies of the board that hold the texts being
drawn and nothing else on copper but the footprints' pads, shrunk to 10 µm
dots (`run_copy`). Text can show a pad's data (`${NET_NAME(1)}`), which KiCad
takes from the first pad it gives that number (see "Text variables"), so the
pads stay, keeping what decides their number: an NPTH pad stays NPTH with its
layers (the dot the size of its drill), and a pad written without copper keeps
its layers (as SMD: KiCad puts a thru-hole pad on every copper layer whatever
is written, see Pad copper). KiCad numbers neither and draws no copper for
either (measured). Every other pad is a dot on F.Cu with its number as
written, even an empty one (pic_programmer has two such thru-hole pads; the
bench found that round 7's first draft took them for unnumbered, so off
copper, and kicad-cli drew two flashes more than the copy counted). The dots
are flashes, which text never is: each drawing's flashes on F.Cu must be
exactly the dots (else the run stops), and are then left out.

*What must hold.* The obstacles must hold DRC's own shape of every text,
which lies within kicad-cli's drawing of it to 1 nm (measured: stroke,
outline-font, knocked-out text and text boxes, rotated and on flipped
footprints). The Gerber is read exactly: apertures as decimal fractions, so a
straight draw is a capsule of the pen's radius rounded up to the nanometre
(an arc's is grown by its chord sag and 1 nm). Every outline is grown by
`_SLACK` = 10 nm, and nothing else is tolerated: an outline fits an obstacle
only when every primitive of it (a draw's capsule, a region's polygon) lies
in one convex part of the obstacle, with no allowance (`test_no_tolerance`;
round 5 accepted 2 µm). `TextShapeCrossCheck` holds the claim with pcbnew:
after the check, every copper text's own obstacle holds DRC's shape of it
(its polygons and points every 20 µm along their edges), worst distance ≤ 0,
each text matched to its item by uuid, on six boards: the synthetic one, the
same with every outline-font estimate far too narrow, the hard board, two
connectors' rows of pad labels, the shadow board (below) and texts across
the y axis. Round 6's check fails it twice: on the shadow board `${NESTED}`
reaches 28.9 mm beyond its own obstacle, and on the hard board, whose
paste-only and NPTH pads round 6 made numbered dots, the copy reads another
pad's net for `${NET_NAME(1)}`. With `_SLACK` = 0 it fails on the narrow
board, though only by float rounding (3e-9 nm): the 1 nm the slack covers
was measured, not found by this test.

*Per copper layer* (`_LayerCheck`; each kicad-cli run draws the next group
of every layer that has one). Each outline must fit its own text's obstacle,
not just some text's: a custom rule may match one text and not another, and
the router takes a text's obstacle as that text's copper.

1. The layer's texts are drawn in place, together: the drawing DRC sees.
   With one text on the layer, or nothing drawn, every outline is that
   text's.
2. With more, they are drawn again in one run, text k (in file order) moved
   along x by (k + 1) s, away from the y axis (by the middle of its
   obstacle): board text by its coordinates, footprint text by a copy of its
   footprint that shows only it. The copy holds only the pads the text can
   read (`pad_numbers_read`): when all it shows of pads is pad data with
   written numbers (`${NET_NAME(17)}`), the pads KiCad numbers so, in file
   order; otherwise all. KiCad draws text moved within its quadrant exactly
   as in place, moved (below), so each outline of this drawing is an
   outline in place moved by its text's move. Outlines are compared exactly
   as KiCad wrote them (`parse_gerber`'s keys: the outline's Gerber
   operations from its first point, its aperture by definition, and that
   point), so a translated outline has the same shape at the translated
   point. The step s, about 1 µm (`_STEPS`: primes from 1009 to 1049 nm), is
   chosen after the first run so that no two outlines in place of one shape
   at one height lie a multiple of s apart within 2ns, the most two moves
   differ by (`move_step`): then a moved outline is the move of at most one
   outline in place by one text's move, which names the text. The pairing
   must be exact and complete (`owners_by_move`): every moved outline the
   move of exactly one outline position in place, and each position paired
   as often as it is drawn; else none of it counts.
3. If it is not (KiCad drew some moved text otherwise: across an axis), the
   layer's n texts are numbered and drawn in place, one run per bit of the
   largest number (as many as n has), run j holding those whose number has
   bit j (`RunOwners`). An outline drawn once at its place in step 1 is the
   text's whose number the runs that drew it spell. The numbers follow the
   order of the texts' obstacle boxes, as a Gray code (`run_numbers`): texts
   next to each other in it get numbers one bit apart. Identical outlines that several texts drew at
   one place (a label pasted twice on itself; texts that share their first
   letters there) are told apart below. An outline whose counts no texts'
   numbers fit, and every outline if a run drew anything step 1 does not
   have, is no text's.
4. A text whose outlines do not fit its obstacle gets their convex hull
   added to it, with a warning naming the text. Outlines no text was found
   for become obstacles of their own, with a warning, and the layer's texts
   keep the reader's caveats. None are expected: KiCad draws each text on
   its own, the same in every run, and steps 2 and 3 both tell apart texts
   that drew one outline at one place.

*Stacked outlines in the numbered runs.* The c copies at one place are told
apart bit by bit, low bits first. At bit j they fall into classes by their
numbers' bits below j, each class's count known, and run j's count there is
how many of them have bit j. That settles each class's share when one class
is left unsettled, or when the count leaves no choice: none or all of the
rest have the bit, or no number from 1 to n fits a class with (or without)
it, given the bits every copy or no copy at the place has. Where a place
has two or more classes left, a further run draws the texts whose number
has bit j and whose lower bits are those of chosen classes, at most one
unsettled class of any place; its count there, less the settled classes'
shares, is that class's. A measured share the class cannot hold, or a count
at a place that its settled classes do not give, makes the place no text's.

*What further runs cost.* Each is a kicad-cli run (about 10 s on vme-wren).
Each settles a class of at least one place (the first open place always has
one drawn), so the runs end, and they are bounded per place: at a bit where
its copies' numbers all agree the count leaves no choice, and at a bit where
they differ the place needs at most one fewer runs than it has classes. So
two texts' copies take at most one further run per bit where their numbers
differ, less one, and c copies at most (c − 1)(b − 1) for numbers of b bits.
A layer takes at most the sum over its places; places share runs where they
can (a run holds a class of every open place it can). That bound is not
small: layers of up to 900 texts with up to 60 places, each holding up to
six copies by random texts, took up to 49 further runs
(`test_runs_tell_many_stacks_apart`, which checks the bound on 300 such
layers). Real stacks are not random: a label pasted on itself has the same
box twice, labels that share their first letters the same left end, so they
are next to each other in box order and their numbers differ in one bit,
which takes no further run (`test_labels_on_labels_take_no_further_run`: 40
random layers of labels with such pairs, none; numbered in file order, over
30 of them took some). Review 9 found the bound left out of round 8's notes,
which gave only the two-text case. Round 7 credited a place only where every
run drew all or none of its copies, so a label pasted twice became strays:
obstacles with no text, which kept the layer's caveats and widened neither
text (review 8). `test_runs_tell_stacked_outlines_apart` checks every way up
to three copies at each of two places can come from up to 7 texts (over
25,000 layouts) and the bound for two texts' copies;
`test_runs_tell_many_stacks_apart` random layers of up to 900 texts with up
to six copies at a place; `test_counts_that_do_not_add_up` drawings whose
counts do not fit; `test_stacked_labels_across_the_axis` the axis board with
TWICE pasted on itself and AB1 on AB2 (seven places with two copies; no
further run, where file order took two), each text's obstacle holding what
it draws alone.

Moves stay within a quadrant because KiCad draws text moved there exactly as
in place, moved; across an axis it does not (measured with kicad-cli 10.0.8
on every kind of copper text: moves that keep every coordinate's sign gave
the same outlines to the nanometre; moves across an axis moved corners by 1
or 2 nm, rounding half away from zero, and up to 8 nm where KiCad cuts
outlines). `test_moves_tell_each_outlines_text` holds this on the synthetic
board at the check's moves and at moves up to 400 mm longer, and checks that
the pairing gives each text exactly the outlines it draws alone. Even so the
obstacles do not rest on the moves: a pairing that is not exact and
complete counts for nothing, and the numbered runs need only that KiCad
draws a text in place the same whatever else it draws. Texts across the y
axis (Arial, Georgia, stroke font) fail the pairing and are told apart by
the numbered runs, each held by its own obstacle
(`test_text_across_the_axis_is_told_by_runs`).

Round 5 credited outlines by where they lay, so `${A}`'s outer letters,
beyond where that looked, became strays or widened another text. Round 6
credited them to their texts only when the drawing in place did not fit, and
that asked whether *some* text's obstacle held each outline: a text drawn
beyond its estimate only inside another text's obstacle counted as checked,
was not widened, and lost its caveat. NEAR on the hard board passed only
because `${A}` also has letters outside NEAR. The shadow board
(`_shadow_board`) has `${NESTED}` drawn far beyond its estimate wholly inside
an Arial text box, as board text on F.Cu and as footprint text on a flipped
footprint on B.Cu; each is now widened by its own outlines and holds what it
draws alone, and the text boxes are not widened
(`test_overflow_inside_another_texts_obstacle`; round 6 widens nothing there).
The hard board's test checks whose outlines are whose
(`test_hard_text_is_credited_to_its_own_text`): the texts widened are exactly
the five whose strings the reader cannot work out (`${A}` and four showing
`${NESTED}`), each by its own outlines, with one warning each; NEAR keeps
its estimate; nothing is a stray; and each text's obstacle holds what it
draws alone.

Copper text the reader made no item for (none is expected: a safety net) is
drawn after the layer's other runs, in place, each outline an obstacle of its
own, with a warning. The reader's caveats about a text ("no render cache",
"unknown variable") are removed once KiCad's drawing has checked it.

*Runs* (`Board.text_runs`): none if no copper text needs drawing and the
reader made an item for all of it; else the most any layer takes: one for
its texts in place, one more if it has two or more and they draw anything,
plus one per bit of their count if the pairing fails (and further runs where
texts drew one outline at one place, with the cost above), plus one if the reader made no
item for some of its text (`test_text_the_reader_did_not_read`: 3). So they
depend neither on how close texts are nor, unless the pairing fails, on how
many: 72 outline-font pad labels 1.27 mm apart on two connectors take
two runs (`test_a_row_of_pad_labels_takes_two_runs`). Round 6 drew the moved
texts of its steps 3 and 4 alone when their slots failed, one run each (about
72 more on that row), more than its report said.

`bench.py text` adds checked text to each bench board (none of the demos has
any: their copper text is all stroke font the reader works out): a row of `${NET_NAME(n)}` labels in Arial on the footprint with
the most netted pads, a knocked-out `${PROJECTNAME} rev ${REVISION}`, a
cross-reference to that footprint's value, a project variable `${AR_LONG}`
that holds `${PROJECTNAME}` three times, and an Arial text box showing the
cross-reference. Each board takes 2 runs (in place, then moved: the pairing
held on every layer of every board, so moves were tried on real boards'
texts, not just the synthetic board's), every outline is held, each text's
own obstacle holds DRC's shape of it (pcbnew, by uuid, when run with KiCad's
Python), and `${AR_LONG}` (plus the cross-reference, on the four boards where
the value is longer than the token) is widened by its own outlines. The
check takes 1 to 3 s a board, and 21 s on vme-wren (803 copper texts, 784
of them labels on one 784-pad footprint; round 6 took 15 s in 4 runs). The
moved run copies that footprint once per label; with every copy holding all
784 pads it took 35 s (about 600,000 pad dots for kicad-cli to load and
draw as flashes, and for the check to read back), so each copy now holds
only the pads its label reads. The bench's pcbnew check imports pcbnew
through `tests/kicad_python.import_pcbnew`, which sends wxWidgets' log to
stderr: otherwise pcbnew's message about a missing font (Ubuntu Sans, on
feather) waits on a dialog. `bench/out/text.md` has the table.

**The copy must read as the board does.** The hard board's test compares the
checked obstacles with kicad-cli's drawing of the board file itself; its
texts that show `${NESTED}` (which the reader does not take) beside
`${FILEPATH}`, `${PROJECTNAME}` and a pad's net are drawn from the copy, so
it fails when any of the first four points below is undone (each tried in
round 6, the pads again in round 7), and errors without the fifth:

- It is saved under the board's name next to a copy of its project, so
  `${FILENAME}`, `${PROJECTNAME}` and project variables read the same.
- `${FILEPATH}` and the stand-ins below are written out as the values the
  reader took (`pin_variables`), in the copy's text, fields, title block and
  board properties (not inside a footprint with a field of that name, whose
  field KiCad shows there) and in the project copy's variables.
- Footprint fields that are not being drawn are hidden, not moved off
  their layer: other text may show a field, and a variable in a field's
  value is expanded on the field's own layer (`${LAYER}`); a hidden field
  keeps its value.
- Pads stay, as dots, keeping their number, net, pin function and type,
  and what decides whether KiCad numbers them: without them, KiCad draws
  `${NET_NAME(1)}` as a shorter, different string, and with every pad a
  numbered dot on copper (round 6) a paste-only or NPTH pad that comes
  before the copper pad of its number gives its net instead (the hard board
  has one of each; `test_the_copy_reads_pads_as_the_board_does` compares the
  copy's drawing with the board's on a board of every such pad).
- kicad-cli names each Gerber after the layer's user name ("Top Side"), so
  the files are found by the job file's copper position (`Copper,L1,Top`).

A font KiCad substitutes here for copper text is a warning (the board's
designer sees other copper); outline fonts the board does not embed are a
note, which `--strict` does not count: the result holds where DRC draws the
text the same way.

**Text variables** (`kicad_pcb`, "text variables"; measured with pcbnew's
`GetShownText` and kicad-cli's drawing, every candidate name in KiCad's
libraries tried as a field and as a board property). Names match exactly, case
included: `${title}`, `${myfield}` and `${value}` stay as written. The first
source that has a name gives its value:

| Order | Source | Names |
|---|---|---|
| 1 | the text itself | `LAYER`: its layer's user name ("Top Side", or "F.Cu") |
| 2 | its footprint's own | `REFERENCE`, `VALUE`, `FOOTPRINT_LIBRARY`, `FOOTPRINT_NAME`, the DRC/ERC markers (empty), a pad's data (below) |
| 3 | its footprint's fields | by exact name: a field `FILENAME` beats the file name |
| 4 | the board's own | `FILENAME`, `FILEPATH`, `PROJECTNAME`, `CURRENT_DATE`, `CURRENT_TIME_*`, `VCSHASH` (40 hex digits; "no hash" outside git), `VCSSHORTHASH` (8), `VARIANT`, `VARIANT_DESC`, the DRC/ERC markers, the title block's names (empty when unset) |
| 5 | the project's text variables | kicad-cli's `--define-var` overrides them |
| 6 | the board's `(property ...)` entries | a project variable of the same name wins |

A pad's data (`text_bounds.pad_value`, measured with pcbnew):
`${NET_NAME(n)}`, `${SHORT_NET_NAME(n)}` (the part after the net's last `/`),
`${PIN_NAME(n)}` (the pin function) and `${NET_CLASS(n)}`. The pad number is
the text between the first `(` and the last `)`, matched exactly against the
numbers as KiCad loads them (`kicad_pcb.pad_number`); the first pad with that
number gives its net as written in the file, and a pad with no net shows "".
With no such pad KiCad looks further down the sources. KiCad clears the
number of an NPTH pad and of a pad whose `(layers ...)` names no copper layer
(a paste-only segment numbered like the exposed pad it belongs to, a mask
opening, a thru-hole pad written with masks only), so text never shows their
data, except `${NET_NAME()}`, which shows the first pad with no number (as it
does a pad written with an empty one). Any copper layer name counts, even
one the board lacks (`In7.Cu` on a 4-layer board), and a pad with no
`(layers ...)` gets KiCad's default set (F.Mask, B.Cu, B.Mask) and keeps its
number; its net stays on a pad whose number goes (all measured with pcbnew
10.0.8). The number goes by the written layers, the copper by Pad copper
above. `TextVariableCrossCheck` holds the reader's number for every pad
against pcbnew's, on a board with each of these cases.

A value holding a variable is expanded again in its own context (a field's
`${LAYER}` is the field's layer; a project variable's is the text's), at most
6 levels deep; an unresolved cross-reference shows as `<Unresolved: U9:value>`.
The reader takes all six sources and a pad's data, except `NET_CLASS(n)`
(KiCad's merged netclass name), `VARIANT*`, `CURRENT_TIME_LOCALE`,
cross-references (`${U1:VALUE}`) and any value that holds a variable; text
using those, or a name no source gives, is drawn. It takes sources 5 and 6
only when given the project's variables: `read_board_file` reads the project
file beside the board, as KiCad does (a board without one has none), and
`read_board` without them leaves every name the board does not give itself
to KiCad. kicad-cli's `--define-var` is not used, so the check sees the
project's values; DRC run with `--define-var` may draw other text.
`tests/test_pcbnew_crosscheck.py` `TextVariableCrossCheck` holds the
invariant on 66 cases (35 the reader works out, 21 left to KiCad, 10 blank):
whenever the reader works out a string, it is KiCad's; whenever it does not,
the text is drawn; what it calls blank KiCad draws nothing for.

Values that change while the board does not:

- `VCSHASH`, `VCSSHORTHASH`, `CURRENT_DATE` and `CURRENT_TIME_HH_MM_SS` take
  a stand-in at least as wide in the stroke font as any value they take
  (zeros; digits are its widest hex characters, and all equally wide), so the
  obstacle holds every commit and every day. pcbnew's Python shows "no hash"
  even in a repository; kicad-cli shows the commit.
- `FILENAME`, `FILEPATH` and `PROJECTNAME` are read for where the board is,
  with a warning: they change when it is saved under another name or
  elsewhere. kicad-cli's `${FILEPATH}` is the path it was given, relative or
  not. `CURRENT_TIME_LOCALE` is drawn as now, with the same warning.
- `read_board(..., shown_path=)` reads a copy for the place it stands for:
  `open_board` uses it for an upgraded temporary copy, and M2 must use it for
  its output file, whose name differs from the input's. M2 also has to write
  the output's project file (netclasses, rules and text variables live
  there).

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
   which DRC still takes as copper: kept away by the larger of the copper
   and the hole clearance (`Rules.barrel_clearance`; see Rules).
2. *While routing, exactly:* when net N's path reaches the hole of one of its
   own unflashed pads or vias on L, that item gains its copper on L. That copper
   joins N's occupancy the way a pin-access stub does: precomputed conflict
   positions per (class, shape) for the full shape on L, counted as overuse
   while that path is chosen, and checked exactly against fixed obstacles. If
   the full shape on L would break a fixed obstacle of another net, the path may
   not enter that hole on L. A* pays the congestion of those positions when it
   enters the hole.
3. *Router vias* keep copper on every layer by default, as a new via in KiCad
   does (pcbnew's new `PCB_VIA` starts with "keep all", and a via without the
   field keeps all). Removing unused layers changes the drill and copper data
   that get manufactured, so it is a config choice for the M2 router
   (`via_unused_layers`: keep, remove, or remove but keep the end layers), not
   a default. With removal, router vias are the same case as rule 2: copper on
   the layers where their own net's path connects, and where a same-net pour
   covers them.
4. *Commit (Phase B/C):* cleanup can change where copper meets a hole, so the
   commit recomputes flashing for the net's pads and vias from its final copper
   (the reader's function), and the exact check uses those shapes.
5. *Check:* on every routed board, flashing recomputed from the output must equal
   what the router assumed, and DRC must pass.

**The writer keeps the mode.** `via_text` writes each via's unused-layer
mode and zone-layer list from the model. It copies every child the model does
not interpret verbatim (`Via.extra`): capping, covering, plugging, filling,
free, teardrop settings, padstack. Tracks and arcs keep theirs the same way
(`Track.extra`), for fields a later KiCad adds.

Some of those children restate what the model holds: a padstack repeats the
via's size per layer. So they are copied only onto an item whose modeled
fields are still those it was read with (`read_as`); writing a changed via or
track that has them raises an error naming the item and the fields. The
router never edits an item it read: it removes items and writes new ones,
which have no such fields.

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

## Feasibility bound (`autorouter/metrics.py`)

The bench reports, per 1 mm cut line, the nets that must cross it against how
many tracks fit across it. The claim, when demand exceeds capacity, is that no
router can finish the board, so capacity must never be under-estimated: no
obstacle may block more of a line than its copper grown by its gap.

- **Gaps** (`metrics.layer_obstacles`). Each is at most what KiCad keeps any
  new track or via from that obstacle:
  - copper items: the lowest clearance between two copper items
    (`Rules.lowest_clearance`: overrides and netclasses floored at the board
    minimum, rules not);
  - copper of an NPTH pad that is no copper item: its own override, floored
    (`Rules.npth_copper_clearance`), and no obstacle without one, as KiCad
    then checks it against no track or via;
  - an NPTH hole: the lowest hole clearance, a rule's included
    (`Rules.lowest_hole_clearance`), on every layer where its pad has no
    copper, and on every layer for a pad that is no copper item;
  - a plated hole where its item has no copper: the larger of that and the
    lowest clearance (see Plated holes);
  - the board edge: the lowest edge clearance, a rule's included
    (`Rules.lowest_edge_clearance`).

  Until review 10 holes and the edge had the board minimums, more than a
  rule below them asks, and NPTH copper that is no copper item had the
  lowest clearance, which KiCad does not ask of it (it may ask less or
  nothing). `test_no_obstacle_blocks_more_than_kicad_checks` builds each
  kind of obstacle and checks its gap against `Rules`.
- Curves are approximated by chords or circumscribed polygons that can reach
  past the copper by up to their sag. Each obstacle carries that `excess`
  (`Pad.excess`, `CopperGraphic.excess`; an arc track's chords lie up to one
  sag inside the arc) and blocks with its gap reduced by `excess` plus 2 nm of
  rounding; one whose gap would go negative is left out.
- An obstacle whose excess is not known is left out: text (its obstacle is a
  box or an estimate, not its copper) and pads with a shape the reader only
  approximates.
- Leaving copper out only raises capacity, so the bound stays a bound.
  `tests/test_metrics.py` `ObstacleExcessTests` checks an arc track blocks
  nothing beyond its band.

## Search

- **Exact predicates in the inner loop.** The integer predicates in
  `geometry_exact.py` use Python integers, because squared cross products reach
  about 10³⁶, past int64. Vectorised checks use a float64 pre-filter: a step is
  accepted or rejected on the float distance only when it is more than ε from
  the threshold (ε an error bound for coordinates up to 2³¹ nm); steps inside
  that band go to the exact check. Phase A's key-point maps compare squared
  half-cell distances, which fit in int64.
- **Area rules follow the items (review 4).** An item is "in" an area when its
  copper touches it, and a pair gets the area's rule when either item is in
  it, wherever they meet (see Rules). So area membership is a tag on items,
  not a region of the board:
  - *Fixed obstacles* carry the areas their copper touches. A fixed
    obstacle's mask against a routing shape is grown by the pair's clearance,
    which depends on both sides' tags.
  - *Routed copper:* a step's tags are the areas its own copper touches (per
    shape, the area grown by the shape's half-width). Masks and Phase A's
    key-point maps are kept per (class, shape, tag set), only for the tag sets
    that occur (most boards have no area rule, or one); A* reads the mask
    for the step's own tags, and each key point records its tags, so two
    nets' key points are judged by both sides' tags.
  - *Commit:* a cleaned-up segment takes the tags of its whole shape, so a
    long segment that dips into an area would carry the area's clearance
    along its whole length. Cleanup splits segments where they enter an area,
    with the split point at least half a width outside, so the outside piece
    does not touch the area; the exact check uses each segment's own tags.
  - The probe has both cases (a track that dips in, a pad inside with the
    track outside) and the case where only the second item touches the area.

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

## Writing a board: KiCad's coordinate limits

KiCad keeps coordinates as 32-bit integers of nanometres and does most of its
arithmetic on them unchecked. Measured on 10.0.9 (reviews 14 and 15),
with `pcbnew.LoadBoard` under the guard below and with kicad-cli's DRC, both
on the hidden desktop; `tests/test_kicad_limits.py` checks each against the
KiCad installed:

- A value past ±(2³¹ − 11) nm (`kicad_pcb.COORD_LIMIT`) is read as that value.
- **A track or via whose copper crosses 2³¹ loads with nothing reported, but
  its bounding box wraps around** (a 0.25 mm track ending at 2³¹ − 11: a box
  from −2,147,358,658 to 2,143,358,637, which does not hold its end). With
  nets fixed by pads, kicad-cli's DRC then misses a via shorted to a track
  on each side of each axis, on +x and +y reports a clearance error between
  two pads about 1.4 mm apart, and exits 0. The review of round 14 predicted
  this from KiCad's plain integer bounding boxes; loading alone had shown
  nothing.
- An arc whose copper, rounded ends included, crosses 2³¹, or that spans
  more than 2³¹ − 1, is read as an arc, but pcbnew asserts "Overflow
  converting value … to int" and logs "Overflow in rescale" (an arc of radius
  0.15 mm and width 0.25 mm centred within 0.1 µm of the limit; a half circle
  of radius 1,074 mm at the origin, where 1,073 mm is clean). kicad-cli loads
  such a board with no window, no output and exit status 0, and its DRC found
  4 copper slivers on the 1,074 mm half circle (none at 1,073 mm): kicad-cli
  gives no sign of KiCad's assertions.
- An arc is read as a straight segment if its points are on a line (or its
  mid point is one of its ends), or if its centre, as KiCad works it out in
  floating point, is past about ±(2³¹ − 100): to 1 nm, the last centre kept is
  2³¹ − 101 on +y, −(2³¹ − 100) on −y and −x, and on +x 2³¹ − 99 for radii of
  50 nm to 5 mm and 2³¹ − 104 for 0.5 m.

The router's numbers are Python integers, so nothing stops it drawing past
these, and KiCad's answers past them are wrong without a sign. **The writer
(`track_text`, `via_text`, so `add_routing` and every command that writes a
board) keeps every item's copper within ±`COPPER_LIMIT` = ±(2³⁰ − 1) nm,
about ±1.07 m**, and refuses the item, naming it, otherwise. An item's copper
is a segment's ends, a via's centre or an arc's whole circle (which holds
the arc), grown by half its width, or half the larger of a via's size and
drill, rounded up as KiCad rounds a width; an arc's points must also not be
on a line (`arc_fits`, exact: integers, the centre as a fraction). The limit
is not KiCad's edge less a measured margin: within it, the sum or difference
of any two such values (a box's size, a coordinate grown by a clearance up to
the limit) fits 32 bits, so no arithmetic of that kind can wrap, and it holds
the arc conditions above (a diameter at most 2³¹ − 2, a centre far inside
KiCad's bound). Measured: at the limit, on each side of each axis, pcbnew
gives every item a box that holds it and kicad-cli's DRC finds exactly what it
finds at the origin. It refuses only copper more than about a metre from the
origin. The editor plugin (M6) will send the same numbers through the IPC
API, and is to apply the same check first.

Items read from a board and written back unchanged keep the fields the
model does not read (a via's padstack sizes per layer) verbatim; those are
not checked, as KiCad wrote them. Reading does not check the limit yet:
kicad-cli's answers about a board with copper past it (its text check, its
DRC) are as untrustworthy as the board, so loading is to refuse such a board
(an M2 task).

## Running KiCad's Python unattended

KiCad's Python stops a script to wait for a click in three ways, all through
wxWidgets (`tests/kicad_python.py` has the details):

- a log message (a missing font) shown as a modal "Message" box, once other
  boards have been loaded in the process (10.0.8, the Feather demo);
- a failed assertion shown as a "wxWidgets Debug Alert" (10.0.9);
- a message logged on one of KiCad's worker threads, which wxWidgets holds
  until the main thread flushes the log and otherwise shows, one box each,
  as the process ends (10.0.9: KiCad logs each overflow warning and assertion
  on the main thread and again on a worker; a probe that loaded 400 random
  arcs left 13 boxes at its exit).

The guard makes a wxPython application that logs assertions, sends the log
to stderr, and flushes the workers' messages before every check and at the
exit; with that, the workers' copies reach the guard and no box appears
(`tests/test_kicad_python.py`). An assertion or an "Overflow in rescale"
warning is a problem, and whatever KiCad computed in the same call is not
trusted, so the check it came in fails (`no_problems`, and each test under
`python -m unittest`), and a process that exits with one that no check saw
exits with status 1. The application leaves Ctrl+C to Python
(`clearSigInt=False`): wxPython's default hands it to Windows, which ends the
process at once, skipping `finally` blocks, temporary-directory cleanup and
that exit check (so it was from round 14 until review 15 found it). A
worker's message logged after the guard's exit handler still becomes a box
(measured with a later exit handler: the log target, logging switched off or
no handler made no difference); nothing in the repository logs then.

kicad-cli is another process, and the guard does not reach it. It gives no
sign of KiCad's assertions (above), so the bench caches whatever report it
writes; what keeps those reports sound is what kicad-cli is given: KiCad's
own demos, and boards the writer wrote. A report is read only from a file
the call had kicad-cli write, and only if the source it gives is the file
name of the board it was asked about (`kicad_cli.drc`); that name is all a
report says of its board. Until review 15 it was read from
`<board>.drc.json`, so a run that exited as usual without writing a report
would have returned, and the bench cached under the new board's key, the
last run's. The key holds KiCad's version, the board's, project's and rules'
text and the path kicad-cli is given, since copper text can show the file's
name; a board whose files name the date, the time or the git commit is not
cached, since text showing them draws otherwise later.

So a run nobody watches also goes through `tests/hidden_desktop.py`, which
starts the command on a desktop of its own that is never shown. Windows gives
a new process its parent process's desktop, not the one its parent's thread
is on (measured), so the desktop is set when the process is made, and
kicad-cli and every other process the command starts are on it too.
wxWidgets and pcbnew work there as on the screen.

- **The first window ends the run.** A window that opens there with a title
  or text is recorded, and the command and everything it started are ended
  at once; the run fails. A window with neither (Windows' own input helpers)
  is looked at again each time until it has one: review 15 found that one
  given its title after it first showed was never looked at again. The
  watcher takes one more look after the command ends, before it ends what is
  left, so a box still open then fails the run too. Until review 15 the
  launcher closed each window and let the run go on, but closing a box that
  asks answers it (a Debug Alert closed is Cancel, which hides every later
  assertion in that process), a Yes / No box does not close at all, and what
  a run computes after a box is not trusted: a kicad-cli report written
  after one would have been cached and reused by later runs. The bench also
  writes each cache entry whole or not at all (a temporary file, then a
  rename; a write that fails removes its temporary file), so a run ended in
  the middle of one leaves none. The watcher is on the desktop before the
  command is made, or nothing is made: a watcher that cannot join it raises
  an error (until review 15 that showed as a window opening at 0.0 s).
- **Ctrl+C ends the run as it ends a command run directly.** Ctrl+C at the
  launcher, or the time limit (`--seconds`), gives the command a Ctrl+C and
  `--grace` seconds (30) to finish, so its `finally` blocks, temporary
  folders and the guard's exit check run; the job then ends what is left,
  and a second Ctrl+C ends it at once. The command has a console of its own
  (it is made with no window), and a process can be on one console only, so
  a helper process attaches to the command's and sends the event there.
  Measured: a process made with Ctrl+C turned off inherits it off and never
  sees the event (Git Bash starts its processes so), so the launcher turns
  it on in itself before it makes the command; with it on, a Python command
  raised KeyboardInterrupt, ran its `finally` blocks and exit handlers and
  exited 0 in 0.1 s. A command with no console (`pythonw`) is ended at once,
  as are all of them at the first window, in the grace too; the run then
  says it ended at the window (review 15's last version said the command had
  finished). Until review 15 Ctrl+C at the launcher ended the job at once,
  which skipped the command's cleanup.
- **Nothing in the job outlives the launcher.** The command and its
  processes are in a job object that ends them when its last handle closes,
  and only the launcher holds one: they end when the run ends and when the
  launcher process ends however it ends (its console closed, killed by a
  parent's timeout). A process that leaves the job is another matter
  (below). The command is made in the job, by the call that makes it
  (`PROC_THREAD_ATTRIBUTE_JOB_LIST`), so it is never outside it (suspended,
  until it is known not to be a packaged app). Review 15's first launcher
  made it suspended and then put it in the job, and a Ctrl+C between the two
  calls, or the launcher killed there, would have left a suspended process
  outside the job for good; a test now interrupts the launcher as the call
  returns. A job that will not take the command fails the call, and nothing
  is made (measured: error 1816, with an active-process limit reached).
- **Packaged apps are refused before they run.** `py` from the Python
  install manager is an app execution alias of a packaged app. Measured:
  from a process `py` started, or any of its descendants, Windows will not
  make it with the job list (access denied); from any other it makes it in
  the job, but the `python.exe` it starts is not in the job. The launcher
  makes the command suspended, in the job, asks Windows whether it is a
  packaged app (`GetPackageFullName`) and refuses one before it runs an
  instruction, naming the program to give instead; anything else is then let
  run. Review 15's first fix went by the access denied error alone, which
  only a process `py` started gets: the mutant run, started otherwise, found
  it.
- **Processes that leave the job are found by their desktop.** A packaged
  app the command starts leaves the job as well: started the usual way by a
  process in the job, `py` is made outside it, and so is the `python.exe` it
  starts (measured). The final review of round 15 found that the left behind
  check listed only the job's processes, so these went unseen, held the
  output and outlived the run. Every process the command starts is on the
  run's desktop, whatever starts it (a process made with no desktop named
  gets its maker's; `py` and its `python.exe` were on it), and the desktop a
  process was started on is in its startup parameters (`DesktopInfo`). So at
  each look the watcher lists the processes made since the desktop was
  (`NtQuerySystemInformation`, about 1.5 ms) and reads that of each new one
  not in the job: one on the run's desktop is put back in the job
  (`AssignProcessToJobObject`; measured to work for `py` and its
  `python.exe`, whose own children are then in the job), named, and fails
  the run, and the launcher keeps it open, so it ends at the end even if the
  job did not take it. The report says which still ran then and were ended,
  and which had finished on their own (round 16: it said "ended" of every
  one, though one back in the job can run to its end, as the outer
  launcher's `py` did), and it advises giving the program a packaged app
  runs only when one of them is a packaged app (its package is read when it
  is found): Windows may start other processes for the command, its crash
  reporter say, which is not measured. Ending them looks again until a look
  finds none, as one may start another meanwhile. Two things look like an
  escape and are not, both measured: the command is listed 1 to 2 ms before
  the job list has put it in the job (a child of a process in the job is in
  it from the start, 300 of 300), so looks start once the command is made;
  and a process that has ended is out of its job, so one whose exit status
  is set is not counted (needed 4 times in 40 runs that made 2,000
  short-lived processes; no escape was reported). Not found: a process that
  ends before a look (nothing is left to end), one started on another
  desktop as well (not hidden either), one the launcher cannot open (another
  user's, elevated). And between leaving the job and the next look (50 ms) a
  process is outside it, so ending the launcher then does not end it, nor
  one the job would not take back (none has been seen). The tests make an
  escape with a job that allows breakaway, and run the real `py` where it is
  an alias. The desktop is read at its 64-bit offsets, which a 32-bit
  process has too (tested with a SysWOW64 program), so the launcher needs a
  64-bit Python.
- **The desktop match is all that keeps a look off other programs.** Each
  look opens every process of the user's made since the run began that is
  not in the job; whether one is put in the job, and ended with the run,
  comes down to comparing its startup desktop with the run's
  (`_is_desktop`). A regression there that matched every desktop would end
  every program the user starts during a run (an editor, a browser), so a
  mutant that does it is never run as it is. What covers the comparison: a
  table of names (station, case, a name one character longer), a test that a
  process the test starts during a run, on its own desktop, outlives the run
  and is not reported, as are another run's beside it, a refusal of an empty
  desktop name (which every process started without one would match), and
  round 16's mutants of the comparison (every desktop matching, the station
  alone, the first 11 characters), run with a net: the copy under test may
  act only on processes whose command line holds the copy's path or the
  tests' marker, and records any other it would have taken, so the tests
  fail and nothing else is touched. The name compared is the run's own: the
  launcher's pid and a count taken under a lock. Without the lock (until the
  final review of round 16), runs started from two threads at once could
  take one name; `CreateDesktopW` opens a desktop that has the name, so
  they would share it, and each would take the other's processes for ones
  that left its job. A test holds the lock to see a name wait for it, and
  takes 1,600 names from eight threads at once.
- **Processes left behind fail the run.** A command that exits while
  processes it started still run fails the run: each is named, then ended.
  Console hosts do not count (`conhost.exe` serves the command's console and
  is still in the job just after the command exits: 99 times in 100,
  measured), and a process gets a second to finish exiting. Until review 15
  they were ended without a word.
- **The output is read without waiting.** The relay never makes a read that
  waits: it looks at what the pipe holds and reads only that. A read that
  waits would hold up whoever ends the run (a pipe end cannot be closed
  under it: mutants that let processes outlive the job had hung the
  launcher in its cleanup, on a close the C runtime holds until the pending
  read returns), and it could not tell an output still open with nothing
  coming from a destination slow to take what came (a console paused by a
  selection, a slow reader, a slow disk). So the run waits for a slow
  destination, and only an output still open and idle 5 s after the job
  ended is held from outside the job: the run fails (`Result.held`), its
  windows and exit status kept. Until review 15 a 5-second wait for the
  relay gave that cause for a slow destination too, and its error replaced
  the result.
- **Only the standard handles are inherited.** The command inherits its
  standard handles and no other handle of the launcher's (an explicit list,
  as Python's `subprocess` passes): an earlier mutant, which left a refused
  command suspended, showed why, as the suspended process held the pipes of
  the launcher's caller open and the caller waited for their end until its
  own time limit. The watcher is stopped before the desktop and job handles
  close, so it never acts on a handle value Windows has given to the next
  run.

## Identity

- **Messages name pads by place.** `Pad.ident` is "U1 pad 3 at (12.70, 8.89)
  mm" (the reference, or "(no reference)"): what a user can find in the
  editor. It is not an identity: two pads can share it.
- **Pads are not unique by uuid, reference or number.** Feather's J1 has an
  oval and a rect pad "1" that share one uuid; KiCad's tinytapeout demo has 130
  footprints named STITCH1. `Pad.key` is (footprint's position in the file,
  number, which pad of that number in the footprint), and `metrics.demand_nets`
  counts a net's pads by it. DRC reports are matched by uuid *and* position
  (`bench/bench.py`).
- **Test boards are reproducible.** `tests/fixtures/make_synthetic.py` gives
  every item a uuid derived from what it is, so rebuilding the board changes
  only what changed.
