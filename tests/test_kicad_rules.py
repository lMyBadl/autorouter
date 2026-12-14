"""Rules files against kicad-cli itself (KiCad 10.0.8).

KiCad ignores every rule of a rules file it rejects, and kicad-cli's DRC says
nothing about it, so whether a file is valid has to be asked of KiCad; see
``kicad_cli.rules_accepted``. These tests check that check, and (opt-in, about
two minutes: AUTOROUTER_SLOW=1) re-measure the condition grammar table that
tests/test_rules.py uses.
"""

import json
import os
import tempfile
import unittest

from tests import ROOT  # noqa: F401
from autorouter import kicad_cli
from autorouter.io.kicad_dru import DruError, load_dru

try:
    kicad_cli.find_kicad_cli()
    HAVE_CLI = True
except kicad_cli.KicadCliError:  # pragma: no cover
    HAVE_CLI = False

# Two parallel 0.2 mm tracks on /A and /B, 0.3 mm apart; inner layer In1 named "GND_plane".
BOARD = """(kicad_pcb (version 20260206) (generator "test")
  (layers (0 "F.Cu" signal) (4 "In1.Cu" power "GND_plane") (6 "In2.Cu" signal) (2 "B.Cu" signal)
          (25 "Edge.Cuts" user))
  (segment (start 10 10) (end 20 10) (width 0.2) (layer "F.Cu") (net "/A") (uuid "00000000-0000-0000-0000-00000000000a"))
  (segment (start 10 10.5) (end 20 10.5) (width 0.2) (layer "F.Cu") (net "/B") (uuid "00000000-0000-0000-0000-00000000000b"))
)
"""
OK_RULE = '(rule ok (constraint clearance (min 0.5mm)) (condition "A.NetName == \'/A\'"))\n'


def _write(d, dru):
    with open(os.path.join(d, "b.kicad_pcb"), "w", encoding="utf-8", newline="\n") as f:
        f.write(BOARD)
    with open(os.path.join(d, "b.kicad_pro"), "w", encoding="utf-8") as f:
        f.write("{}\n")
    with open(os.path.join(d, "b.kicad_dru"), "w", encoding="utf-8", newline="\n") as f:
        f.write(dru)
    return os.path.join(d, "b.kicad_pcb")


@unittest.skipUnless(HAVE_CLI, "needs kicad-cli")
class RulesAccepted(unittest.TestCase):
    CASES = [
        ("arithmetic", "(version 1)\n" + OK_RULE.replace("A.NetName == '/A'", "2 + 3 * 4 == 14"), True),
        ("renamed layer", "(version 1)\n(rule l (layer \"GND_plane\") (constraint clearance (min 1mm)))\n"
         + OK_RULE, True),
        ("dangling &&", "(version 1)\n" + OK_RULE.replace("== '/A'", "== '/A' &&"), False),
        ("unknown unit", "(version 1)\n(rule u (constraint clearance (min 500um)))\n" + OK_RULE, False),
        ("no version", OK_RULE, False),
        ("unknown severity", "(version 1)\n(rule s (severity bogus) (constraint clearance (min 1mm)))\n"
         + OK_RULE, False),
    ]

    def test_matches_kicad(self):
        for name, dru, accepted in self.CASES:
            with self.subTest(name), tempfile.TemporaryDirectory() as d:
                path = _write(d, dru)
                self.assertEqual(kicad_cli.rules_accepted(path, dru), accepted)
                # and the check agrees with what DRC actually did with the file
                rep = kicad_cli.drc(path, os.path.join(d, "r.json"), refill_zones=False)
                applied = any(v["type"] == "clearance" and "'ok'" in v["description"]
                              for v in rep["violations"])
                self.assertEqual(applied, accepted)
                if not accepted:
                    with self.assertRaises(DruError):
                        load_dru(path)


@unittest.skipUnless(HAVE_CLI and os.environ.get("AUTOROUTER_SLOW"), "set AUTOROUTER_SLOW=1 (about 2 minutes)")
class ConditionGrammarLive(unittest.TestCase):
    def test_table_matches_kicad(self):
        from tests.test_rules import DruTests
        bad = []
        for cond, nets in DruTests.MEASURED_CONDITIONS:
            dru = ("(version 1)\n(rule w (constraint track_width (min 0.3mm)) (condition \"%s\"))\n"
                   "(rule sentinel (constraint clearance (min 0.5mm)))\n" % cond)
            with tempfile.TemporaryDirectory() as d:
                path = _write(d, dru)
                kicad_cli.drc(path, os.path.join(d, "r.json"), refill_zones=False)
                with open(os.path.join(d, "r.json"), encoding="utf-8") as f:
                    rep = json.load(f)
            loaded = any(v["type"] == "clearance" for v in rep["violations"])
            got = sorted(v["items"][0]["description"].split("[")[1].split("]")[0]
                         for v in rep["violations"] if v["type"] == "track_width") if loaded else None
            if got != nets:
                bad.append((cond, nets, got))
        self.assertEqual(bad, [])


if __name__ == "__main__":
    unittest.main()
