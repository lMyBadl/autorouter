"""Command line: opening old boards, --strict."""

import contextlib
import io
import os
import shutil
import tempfile
import unittest

from tests import ROOT  # noqa: F401
from autorouter.__main__ import main
from autorouter.load import open_board
from autorouter.io.kicad_pcb import MIN_VERSION, board_version

DEMOS = r"C:\Program Files\KiCad\10.0\share\kicad\demos"
SYNTHETIC = os.path.join(os.path.dirname(__file__), "fixtures", "synthetic", "synthetic.kicad_pcb")


def _have_cli():
    try:
        from autorouter.kicad_cli import find_kicad_cli
        find_kicad_cli()
        return True
    except Exception:
        return False


class OpenBoardTests(unittest.TestCase):
    @unittest.skipUnless(_have_cli() and os.path.isdir(DEMOS), "needs kicad-cli and the KiCad demos")
    def test_old_board_upgraded_on_a_copy_that_is_removed(self):
        src = os.path.join(DEMOS, "ecc83", "ecc83-pp.kicad_pcb")
        self.assertLess(board_version(src), MIN_VERSION)
        with contextlib.redirect_stdout(io.StringIO()):
            with open_board(src) as (board, path):
                self.assertNotEqual(os.path.normcase(path), os.path.normcase(src))
                self.assertTrue(os.path.exists(path))
                self.assertTrue(os.path.exists(os.path.splitext(path)[0] + ".kicad_pro"))
                self.assertEqual(board.version, MIN_VERSION)
                tmp = os.path.dirname(path)
        self.assertFalse(os.path.exists(tmp))

    @unittest.skipUnless(os.path.exists(SYNTHETIC), "run tests/fixtures/make_synthetic.py first")
    def test_current_board_read_in_place(self):
        with open_board(SYNTHETIC) as (board, path):
            self.assertEqual(path, SYNTHETIC)


@unittest.skipUnless(os.path.exists(SYNTHETIC), "run tests/fixtures/make_synthetic.py first")
class StrictTests(unittest.TestCase):
    def run_info(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(["info", *args])
        return code, out.getvalue(), err.getvalue()

    def test_clean_board_passes(self):
        self.assertEqual(self.run_info(SYNTHETIC, "--strict")[0], 0)

    def test_board_warning_fails_strict(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "w.kicad_pcb")
            with open(SYNTHETIC, encoding="utf-8") as f:
                text = f.read().rstrip()
            # copper text showing the project's name: its copper changes with the file's name
            text = text[:-1] + ('\t(gr_text "${PROJECTNAME}" (at 10 10 0) (layer "F.Cu") '
                                '(uuid "bbbbbbbb-0000-0000-0000-000000000001") '
                                '(effects (font (size 1 1) (thickness 0.15))))\n)\n')
            with open(p, "w", encoding="utf-8", newline="") as f:
                f.write(text)
            shutil.copyfile(os.path.splitext(SYNTHETIC)[0] + ".kicad_pro", os.path.join(d, "w.kicad_pro"))
            code, out, err = self.run_info(p)
            self.assertEqual(code, 0)
            self.assertIn("warning: copper text '${PROJECTNAME}' shows ${PROJECTNAME}", out)
            code, out, err = self.run_info(p, "--strict")
            self.assertEqual(code, 2)
            self.assertIn("board 1", err)


if __name__ == "__main__":
    unittest.main()
