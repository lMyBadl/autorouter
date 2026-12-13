"""Our clearance(a, b) against KiCad's own DRC, to 1 um (see tests/drc_probe.py).

Needs KiCad's Python (pcbnew) and kicad-cli; the vme-wren and jetson suites
also need KiCad's demos, whose netclasses and rules files they use as shipped.
"""

import os
import tempfile
import unittest
import warnings

from tests import drc_probe

DEMOS = r"C:\Program Files\KiCad\10.0\share\kicad\demos"

try:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        import pcbnew  # type: ignore  # noqa: F401
    from autorouter.kicad_cli import find_kicad_cli
    find_kicad_cli()
    HAVE_KICAD = True
except Exception:  # pragma: no cover - pcbnew or kicad-cli missing
    HAVE_KICAD = False


@unittest.skipUnless(HAVE_KICAD, "needs KiCad's Python (pcbnew) and kicad-cli")
class DrcProbe(unittest.TestCase):
    def check(self, suite):
        with tempfile.TemporaryDirectory() as work:
            results = drc_probe.run(suite, work)
        bad = [f"{r.pair.kind} {r.pair.layer} {r.pair.net_a}-{r.pair.net_b} ({r.pair.note}): "
               f"ours {r.clearance} nm, KiCad violations at it {r.at}, 1 um under {r.under}"
               for r in results if (r.at, r.under) != (0, 1)]
        self.assertEqual(bad, [], suite.name)
        self.assertEqual([r.others for r in results if r.others], [], "violations between pairs")

    def test_synthetic_rules(self):
        self.check(drc_probe.synthetic_suite())

    @unittest.skipUnless(os.path.isdir(os.path.join(DEMOS, "vme-wren")), "KiCad demos not installed")
    def test_vme_wren_rules(self):
        self.check(drc_probe.demo_suite("vme", DEMOS))

    @unittest.skipUnless(os.path.isdir(os.path.join(DEMOS, "jetson-agx-thor-baseboard")),
                         "KiCad demos not installed")
    def test_jetson_rules(self):
        self.check(drc_probe.demo_suite("jetson", DEMOS))


if __name__ == "__main__":
    unittest.main()
