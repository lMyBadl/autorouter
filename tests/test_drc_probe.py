"""Our clearance(a, b) against KiCad's own DRC, to 1 um (see tests/drc_probe.py).

Needs KiCad's Python (pcbnew) and kicad-cli; the vme-wren and jetson suites
also need KiCad's demos, whose netclasses and rules files they use as shipped.
"""

import os
import tempfile
import unittest

from tests import drc_probe

DEMOS = r"C:\Program Files\KiCad\10.0\share\kicad\demos"

try:
    from tests.kicad_python import import_pcbnew
    import_pcbnew()
    from autorouter.kicad_cli import find_kicad_cli
    find_kicad_cli()
    HAVE_KICAD = True
except Exception:  # pragma: no cover - pcbnew or kicad-cli missing
    HAVE_KICAD = False


@unittest.skipUnless(HAVE_KICAD, "needs KiCad's Python (pcbnew) and kicad-cli")
class DrcProbe(unittest.TestCase):
    def check(self, suite):
        from autorouter.io.kicad_dru import DruError
        with tempfile.TemporaryDirectory() as work:
            try:
                results = drc_probe.run(suite, work)
            except DruError as e:
                self.fail(f"{suite.name}: {e}")
        def ok(r):
            want = r.pair.expect
            return r.at == 0 and (r.under == want if want is not None else r.under >= 1)
        bad = [f"{r.pair.kind} {r.pair.layer} {r.pair.net_a}-{r.pair.net_b} ({r.pair.note}): "
               f"ours {r.clearance} nm, KiCad violations at it {r.at}, 1 um past it {r.under}"
               for r in results if not ok(r)]
        self.assertEqual(bad, [], suite.name)
        self.assertEqual([r.others for r in results if r.others], [], "violations between pairs")

    def test_synthetic_rules(self):
        self.check(drc_probe.synthetic_suite())

    def test_npth_copper(self):
        self.check(drc_probe.npth_suite())

    def test_plated_holes_where_their_item_has_no_copper(self):
        self.check(drc_probe.plated_hole_suite())

    @unittest.skipUnless(os.path.isdir(os.path.join(DEMOS, "vme-wren")), "KiCad demos not installed")
    def test_vme_wren_rules(self):
        self.check(drc_probe.demo_suite("vme", DEMOS))

    @unittest.skipUnless(os.path.isdir(os.path.join(DEMOS, "jetson-agx-thor-baseboard")),
                         "KiCad demos not installed")
    def test_jetson_rules(self):
        self.check(drc_probe.demo_suite("jetson", DEMOS))


if __name__ == "__main__":
    unittest.main()
