import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

BOARDS = os.path.join(ROOT, "bench", "boards")
TARGETS = ["ecc83_pp", "pic_programmer", "multichannel_mixer_unrouted", "stickhub", "video", "coldfire",
           "feather"]

# No test may wait for a click (tests/kicad_python.py): each test, with the
# class set-up before it, has this long, or the run ends with every thread's
# stack; and a KiCad problem (an assertion or an overflow warning) fails the
# test it came in (or after, if it came in a class set-up).
TEST_SECONDS = float(os.environ.get("AUTOROUTER_TEST_SECONDS", 1200))


def board_path(name: str) -> str:
    return os.path.join(BOARDS, name, name + ".kicad_pcb")


def _install_guard():
    from tests import kicad_python
    run = unittest.TestCase.run

    def guarded_run(self, result=None):
        kicad_python.heartbeat(TEST_SECONDS)
        try:
            return run(self, result)
        finally:
            kicad_python.heartbeat(TEST_SECONDS)
            new = kicad_python.take_problems()
            if new and result is not None:
                try:
                    raise AssertionError(f"KiCad reported {len(new)} problem(s):\n" + "\n".join(new))
                except AssertionError:
                    result.addFailure(self, sys.exc_info())

    unittest.TestCase.run = guarded_run
    kicad_python.heartbeat(TEST_SECONDS)


# Only under `python -m unittest`: the bench and the fixture builder import
# tests.kicad_python too, and keep their own watchdogs.
if getattr(getattr(sys.modules.get("__main__"), "__spec__", None), "name", "") == "unittest.__main__":
    _install_guard()
