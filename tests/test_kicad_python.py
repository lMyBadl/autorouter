"""tests/kicad_python.py: nothing KiCad's Python does in an unattended run
waits for a click. Each case runs in a child process, so a guard that fails
ends a child (by its own watchdog or a timeout), not this run; on Windows the
children run on a hidden desktop (tests/hidden_desktop.py), so a guard that
fails cannot put a box on the screen, and each case checks that no window
opened."""

import os
import subprocess
import sys
import tempfile
import textwrap
import unittest

from tests import ROOT, hidden_desktop
from autorouter.kicad_cli import kicad_python

PRELUDE = textwrap.dedent(f"""
    import faulthandler, sys, time
    faulthandler.dump_traceback_later(60, exit=True)    # a dialog ends this child, not the run
    sys.path.insert(0, {ROOT!r})
    from tests import hidden_desktop
    if hidden_desktop.WINDOWS and not hidden_desktop.on_hidden_desktop():
        sys.exit("not on the hidden desktop")
    from tests import kicad_python as k
""")

# Two arcs whose copper spans more than 2**31 nm: loading each makes KiCad
# 10.0.9 log "Overflow in rescale" on the main thread and on a worker, and
# assert (found by a probe of random arcs, 2026-12-16).
ARCS = textwrap.dedent("""
    import os, tempfile
    HEAD = ('(kicad_pcb (version 20260206) (generator "pcbnew") (generator_version "10.0")\\n'
            '(layers (0 "F.Cu" signal) (2 "B.Cu" signal) (25 "Edge.Cuts" user))\\n')
    f = lambda v: f"{v / 1e6:.6f}"
    def load_arc(s, m, e):
        d = tempfile.mkdtemp()
        p = os.path.join(d, "a.kicad_pcb")
        with open(p, "w", encoding="utf-8", newline="\\n") as fh:
            fh.write(HEAD + f'(arc (start {f(s[0])} {f(s[1])}) (mid {f(m[0])} {f(m[1])}) (end {f(e[0])} {f(e[1])}) '
                     '(width 0.25) (layer "F.Cu") (uuid "00000000-0000-0000-0000-000000000001"))\\n)\\n')
        return list(pcbnew.LoadBoard(p).GetTracks())[0].GetClass()
    OVERFLOWING = [((-2111312190, 1750858984), (1353170191, -1325415175), (2134893365, 1051333810)),
                   ((881950667, -1488397016), (-116911122, 1970462475), (-1178850088, -1746103279))]
""")


class Child:
    def __init__(self, code, out, windows):
        self.returncode, self.out, self.windows = code, out, windows


def child(python: str, code: str, seconds: float = 120, env: dict = None) -> Child:
    """Run ``code`` after PRELUDE; stdout and stderr come back merged."""
    with tempfile.TemporaryDirectory() as d:
        out = os.path.join(d, "out.txt")
        r = hidden_desktop.run([python, "-c", PRELUDE + textwrap.dedent(code)], seconds, output=out,
                               env=dict(os.environ, **(env or {})))
        with open(out, encoding="utf-8", errors="replace") as f:
            return Child(r.code, f.read(), [(x.title, x.text) for x in r.windows])


def lines(text: str, prefix: str) -> list:
    return [s for s in text.splitlines() if s.startswith(prefix)]


@unittest.skipUnless(kicad_python(), "needs KiCad's Python")
class ProblemTests(unittest.TestCase):
    def test_a_kicad_assertion_is_logged_not_shown(self):
        """KiROUND past an int asserts in kimathLogOverflow, the alert seen on
        2026-12-16; under the guard it is printed and kept, KiCad clamps the
        value, and no_problems raises."""
        r = child(kicad_python(), """
            pcbnew = k.import_pcbnew()
            ok = pcbnew.KiROUND(2.5, 3.5)
            print("fine", ok.x, ok.y, len(k.problems()), flush=True)
            v = pcbnew.KiROUND(304954015884.0, 0.0)
            print("clamped", v.x, len(k.problems()), flush=True)
            k.take_problems()
            try:
                with k.no_problems("a test"):
                    pcbnew.KiROUND(-304954015884.0, 0.0)
            except RuntimeError as e:
                print("raised", str(e).splitlines()[0], flush=True)
        """)
        self.assertEqual(r.returncode, 0, r.out[-2000:])
        self.assertEqual(lines(r.out, "fine") + lines(r.out, "clamped") + lines(r.out, "raised"), [
            "fine 3 4 0", "clamped 2147483647 1",
            "raised KiCad reported 1 problem(s) during a test; what it computed is not trusted:"])
        self.assertEqual(r.out.count("Overflow converting value"), 2, r.out)
        self.assertEqual(r.windows, [])

    def test_a_worker_threads_messages_are_checked_not_shown(self):
        """The arcs log the overflow on a worker thread too; with no flush,
        wxWidgets showed those copies as boxes at the exit. Now no_problems
        counts them, and nothing opens."""
        r = child(kicad_python(), "pcbnew = k.import_pcbnew()\n" + ARCS + textwrap.dedent("""
            for arc in OVERFLOWING:
                try:
                    with k.no_problems("an arc"):
                        kind = load_arc(*arc)
                except RuntimeError as e:
                    msgs = str(e).split("\\n", 1)[1]
                    print("raised", kind, msgs.count("Overflow in rescale ("), flush=True)
            print("left", len(k.take_problems()), flush=True)
        """))
        self.assertEqual(r.returncode, 0, r.out[-2000:])
        self.assertEqual(lines(r.out, "raised"), ["raised PCB_ARC 2", "raised PCB_ARC 2"])
        self.assertEqual(lines(r.out, "left"), ["left 0"])
        self.assertEqual(r.windows, [])

    def test_a_problem_no_check_saw_fails_the_exit(self):
        r = child(kicad_python(), "pcbnew = k.import_pcbnew()\n" + ARCS + textwrap.dedent("""
            load_arc(*OVERFLOWING[0])
            with k.no_problems("a later block"):      # not this block's, and not dropped by it
                pass
            print("loaded", flush=True)
        """))
        self.assertEqual(r.returncode, 1, r.out[-2000:])
        self.assertIn("loaded", r.out)
        self.assertIn("problem(s) that no check saw", r.out)
        self.assertEqual(r.windows, [])

    def test_ctrl_c_stays_pythons(self):
        """wxPython's application would hand Ctrl+C to the system, which ends
        the process on the spot; under the guard it stays Python's, so an
        interrupted run runs its finally blocks, its exit handlers and the
        guard's exit check (a problem no check saw still fails the exit)."""
        r = child(kicad_python(), "pcbnew = k.import_pcbnew()\n" + ARCS + textwrap.dedent("""
            import _thread, atexit, signal, threading
            print("handler", signal.getsignal(signal.SIGINT) is signal.default_int_handler, flush=True)
            atexit.register(lambda: print("exit handler ran", flush=True))
            load_arc(*OVERFLOWING[0])                   # a problem no check sees
            threading.Timer(0.5, _thread.interrupt_main).start()
            try:
                for _ in range(300):                    # an interrupt lands between short sleeps
                    time.sleep(0.1)
                print("not interrupted", flush=True)
            finally:
                print("finally ran", flush=True)
        """))
        self.assertIn("handler True", r.out)
        self.assertNotIn("not interrupted", r.out)
        self.assertIn("finally ran", r.out)
        self.assertIn("KeyboardInterrupt", r.out)
        self.assertIn("exit handler ran", r.out)
        self.assertIn("problem(s) that no check saw", r.out)
        self.assertEqual(r.returncode, 1, r.out[-2000:])
        self.assertEqual(r.windows, [])

    def test_other_warnings_are_printed_not_counted(self):
        """A missing font is a warning KiCad gives on the Feather demo; it
        is not a problem (and a worker thread's warning is no box)."""
        r = child(kicad_python(), """
            import threading, wx
            pcbnew = k.import_pcbnew()
            wx.LogWarning("Font 'Ubuntu Sans' not found; substituting 'DejaVu Sans Bold'.")
            t = threading.Thread(target=wx.LogWarning, args=("from a worker",))
            t.start(); t.join()
            print("problems", len(k.problems()), flush=True)
        """)
        self.assertEqual(r.returncode, 0, r.out[-2000:])
        self.assertEqual(lines(r.out, "problems"), ["problems 0"])
        self.assertIn("Font 'Ubuntu Sans' not found", r.out)
        self.assertIn("from a worker", r.out)
        self.assertEqual(r.windows, [])

    def test_a_workers_message_left_at_the_exit_is_printed_not_shown(self):
        r = child(kicad_python(), """
            import threading, wx
            pcbnew = k.import_pcbnew()
            t = threading.Thread(target=wx.LogWarning, args=("left by a worker",))
            t.start(); t.join()
            print("done", flush=True)
        """)
        self.assertEqual(r.returncode, 0, r.out[-2000:])
        self.assertIn("left by a worker", r.out)
        self.assertEqual(r.windows, [])

    def test_a_message_logged_after_the_exit_handler_still_shows(self):
        """The limit the module's docstring gives: a worker's message logged
        by a later exit handler becomes a box as wxWidgets ends, whatever the
        log target; the hidden desktop keeps it off the screen, records it and
        ends the run."""
        r = child(kicad_python(), """
            import atexit, threading, wx
            def teardown():                     # runs after the guard's handler, registered later
                t = threading.Thread(target=wx.LogWarning, args=("logged in the teardown",))
                t.start(); t.join()
            atexit.register(teardown)
            pcbnew = k.import_pcbnew()
            print("done", flush=True)
        """)
        self.assertIn("done", r.out)
        self.assertEqual([(t, [x.split(": ", 1)[-1] for x in text]) for t, text in r.windows],
                         [("Message", ["OK", "Warning: logged in the teardown"])])
        self.assertNotEqual(r.returncode, 0)


class WatchdogTests(unittest.TestCase):
    def test_a_stuck_block_ends_the_process(self):
        r = child(sys.executable, """
            with k.watchdog(1):
                time.sleep(30)
            print("not reached")
        """, seconds=60)
        self.assertNotEqual(r.returncode, 0)
        self.assertNotIn("not reached", r.out)
        self.assertIn("Timeout", r.out)
        self.assertIn("in <module>", r.out)               # where it was stuck, from the stack

    def test_blocks_nest(self):
        """Leaving an inner block re-arms the outer one, not nothing, and a
        heartbeat applies inside a block."""
        r = child(sys.executable, """
            faulthandler.cancel_dump_traceback_later()
            with k.watchdog(30):
                with k.watchdog(1):
                    pass
                time.sleep(2)
                print("outer still armed", flush=True)
            k.heartbeat(1)
            with k.watchdog(30):
                time.sleep(30)
            print("not reached")
        """, seconds=60)
        self.assertEqual(lines(r.out, "outer") + lines(r.out, "not"), ["outer still armed"])
        self.assertIn("Timeout", r.out)


class TestRunGuardTests(unittest.TestCase):
    """tests/__init__.py, under `python -m unittest`."""

    def run_tests(self, body: str, seconds: float = 120) -> subprocess.CompletedProcess:
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "test_fake.py"), "w", encoding="utf-8") as f:
                f.write(f"import sys, time, unittest\nsys.path.insert(0, {ROOT!r})  # KiCad's Python ignores PYTHONPATH\n"
                        "import tests\nfrom tests import kicad_python as k\n"
                        "A = 'x.cpp(1): assert \"c\" failed in f(): m'\n" + textwrap.dedent(body))
            return subprocess.run([sys.executable, "-m", "unittest", "discover", "-s", d, "-t", d, "-v"],
                                  capture_output=True, text=True, encoding="utf-8", errors="replace",
                                  timeout=120, cwd=d,
                                  env=dict(os.environ, AUTOROUTER_TEST_SECONDS=str(seconds)))

    def test_a_problem_fails_the_test_it_came_in(self):
        r = self.run_tests("""
            class T(unittest.TestCase):
                def test_a(self):
                    k._problems.append(A)
                def test_b(self):
                    pass

            class U(unittest.TestCase):
                @classmethod
                def setUpClass(cls):
                    k._problems.append(A)
                def test_c(self):
                    pass
        """)
        self.assertIn("FAILED (failures=2)", r.stderr)
        self.assertIn("test_a (test_fake.T.test_a) ... FAIL", r.stderr)
        self.assertIn("test_b (test_fake.T.test_b) ... ok", r.stderr)
        self.assertIn("test_c (test_fake.U.test_c) ... FAIL", r.stderr)
        self.assertEqual(r.stderr.count("KiCad reported 1 problem(s)"), 2)

    def test_a_test_that_waits_ends_the_run(self):
        r = self.run_tests("""
            class T(unittest.TestCase):
                def test_waits(self):
                    time.sleep(60)
        """, seconds=2)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("Timeout", r.stderr)
        self.assertIn(" in test_waits", r.stderr)


if __name__ == "__main__":
    unittest.main()
