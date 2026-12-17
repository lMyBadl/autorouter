"""tests/hidden_desktop.py: a run's windows stay off the screen and end it,
a Ctrl+C or the time limit lets the command finish as a Ctrl+C would, and
nothing it started outlives the run, a process that left its job included.
The children check that they are on the hidden desktop before they open
anything, so a launcher that failed cannot show a box either."""

import _thread
import contextlib
import ctypes
import io
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from unittest import mock

from tests import ROOT, hidden_desktop

CHECK = textwrap.dedent(f"""
    import os, sys
    sys.path.insert(0, {ROOT!r})
    from tests import hidden_desktop as h
    if not h.on_hidden_desktop():
        sys.exit("not on the hidden desktop: " + h.desktop_name())
""")


def run(code: str, seconds: float = 60, grace: float = 30):
    with tempfile.TemporaryDirectory() as d:
        out = os.path.join(d, "out.txt")
        r = hidden_desktop.run([sys.executable, "-c", CHECK + textwrap.dedent(code)], seconds, output=out,
                               grace=grace)
        with open(out, encoding="utf-8", errors="replace") as f:
            return r, f.read()


# A command that starts a child, writes "its pid, the child's pid" to the file
# in argv, and waits; given a Ctrl+C, it says so as it ends.
TWO_PROCESSES = """
    import os, subprocess, time
    p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)"])
    with open(sys.argv[1] + ".tmp", "w") as f:
        f.write(f"{os.getpid()} {p.pid}")
    os.replace(sys.argv[1] + ".tmp", sys.argv[1])
    try:
        time.sleep(300)
    finally:
        print("cleaned up", flush=True)
"""

# A command that leaves a child running and writes the child's pid to the
# file in argv.
LEAVES_A_CHILD = """
    import subprocess
    p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)"])
    with open(sys.argv[1], "w") as f:
        f.write(str(p.pid))
"""


# A command that starts a child outside the run's job, as a packaged app's
# processes are made (here by breakaway, which ``breakaway`` lets the job
# allow), writes the child's pid to the file in argv, and waits the seconds
# in argv[2].
LEAVES_THE_JOB = """
    import subprocess, time
    p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)"],
                         creationflags=0x01000000)              # CREATE_BREAKAWAY_FROM_JOB
    with open(sys.argv[1] + ".tmp", "w") as f:
        f.write(str(p.pid))
    os.replace(sys.argv[1] + ".tmp", sys.argv[1])
    time.sleep(float(sys.argv[2]))
"""


def breakaway():
    """The run's job lets a process leave it (JOB_OBJECT_LIMIT_BREAKAWAY_OK):
    how a test makes what a packaged app's processes do, without one."""
    return mock.patch.object(hidden_desktop, "_KILL_ON_JOB_CLOSE", hidden_desktop._KILL_ON_JOB_CLOSE | 0x800)


def escapes(r) -> list:
    """(pid, image, package, ended) of each process the run found outside its job."""
    return [(e.pid, e.image, e.package, e.ended) for e in r.escaped]


def wait_for(path: str, seconds: float = 60) -> list:
    t0 = time.monotonic()
    while not os.path.exists(path):
        if time.monotonic() - t0 > seconds:
            raise AssertionError(f"{path} never appeared")
        time.sleep(0.1)
    with open(path) as f:
        return [int(x) for x in f.read().split()]


def gone(pids: list, seconds: float = 10) -> bool:
    t0 = time.monotonic()
    while any(alive(p) for p in pids):
        if time.monotonic() - t0 > seconds:
            return False
        time.sleep(0.1)
    return True


def alive(pid: int) -> bool:
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.OpenProcess.restype = ctypes.c_void_p
    h = k.OpenProcess(0x1000, False, pid)           # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return False
    code = ctypes.c_ulong()
    k.GetExitCodeProcess(ctypes.c_void_p(h), ctypes.byref(code))
    k.CloseHandle(ctypes.c_void_p(h))
    return code.value == 259                        # STILL_ACTIVE


def ctrl_c_off() -> None:
    """Turn Ctrl+C off in this process, as Git Bash starts its processes: a
    process made with it off inherits it off and never sees one (measured),
    so this checks that run turns it on before it makes the command."""
    hidden_desktop._kernel32.SetConsoleCtrlHandler(None, True)


def threads_left() -> list:
    """The launcher's watcher and relay threads still running."""
    return [t.name for t in threading.enumerate() if t.name.startswith("hidden_desktop ")]


def py_alias() -> None:
    """Skip the test unless py is an app execution alias (of the Python
    install manager, a packaged app) here."""
    py = shutil.which("py")
    if not py or os.lstat(py).st_reparse_tag != stat.IO_REPARSE_TAG_APPEXECLINK:
        raise unittest.SkipTest("py is not an app execution alias here")


def end(pid: int) -> None:
    """End a process a failing test left behind (one this test made)."""
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.OpenProcess.restype = ctypes.c_void_p
    h = k.OpenProcess(0x1, False, pid)              # PROCESS_TERMINATE
    if h:
        k.TerminateProcess(ctypes.c_void_p(h), 1)
        k.CloseHandle(ctypes.c_void_p(h))


@unittest.skipUnless(hidden_desktop.WINDOWS, "Windows only")
class HiddenDesktopTests(unittest.TestCase):
    def tearDown(self):
        self.assertEqual(threads_left(), [])            # every run's watcher and relay have ended

    def test_output_and_exit_status(self):
        r, out = run("""
            print("to stdout", flush=True)
            print("to stderr", file=sys.stderr, flush=True)
            sys.exit(7)
        """)
        self.assertEqual((r.code, r.timed_out, r.windows, r.left, r.held), (7, False, [], [], False), out)
        self.assertIn("to stdout", out)
        self.assertIn("to stderr", out)

    def test_a_window_ends_the_run(self):
        """A box that asks Yes / No (one closing cannot answer) is recorded,
        not answered: the run ends there and fails."""
        t0 = time.monotonic()
        r, out = run("""
            import ctypes
            print("before", flush=True)
            print("box returned", ctypes.windll.user32.MessageBoxW(None, "a test box", "Box title", 0x4), flush=True)
            sys.exit(0)
        """)
        self.assertLess(time.monotonic() - t0, 30)
        self.assertIn("before", out)
        self.assertNotIn("box returned", out)             # not answered: the child never carried on
        self.assertEqual([(x.title, x.text[-1]) for x in r.windows], [("Box title", "a test box")])
        self.assertEqual((r.code, r.timed_out, r.ok), (1, False, False))

    def test_a_window_given_its_title_later_ends_the_run(self):
        """A visible window with no title or text yet is looked at again:
        the run ends once it has a title."""
        t0 = time.monotonic()
        r, out = run("""
            import ctypes, ctypes.wintypes as w, time
            u = ctypes.windll.user32
            u.CreateWindowExW.restype = w.HWND
            u.CreateWindowExW.argtypes = [w.DWORD, w.LPCWSTR, w.LPCWSTR, w.DWORD, ctypes.c_int, ctypes.c_int,
                                          ctypes.c_int, ctypes.c_int, w.HWND, w.HMENU, w.HINSTANCE, w.LPVOID]
            u.SetWindowTextW.argtypes = [w.HWND, w.LPCWSTR]
            hwnd = u.CreateWindowExW(0, "STATIC", None, 0x90000000, 0, 0, 100, 100, None, None, None, None)
            print("made", bool(hwnd), flush=True)
            time.sleep(1)                               # seen with no title or text first
            u.SetWindowTextW(hwnd, "Late title")
            time.sleep(60)
            print("not ended", flush=True)
        """)
        self.assertLess(time.monotonic() - t0, 30)
        self.assertIn("made True", out)
        self.assertNotIn("not ended", out)
        self.assertEqual([x.title for x in r.windows], ["Late title"])
        self.assertIn("Static", [x.cls for x in r.ignored])
        self.assertEqual(r.code, 1)

    def test_a_window_open_as_the_command_ends_fails_the_run(self):
        """The command exits 0 once its child's box is up. The watcher's
        regular looks are an hour apart here, so only its last look, after
        the command ended, can see the box."""
        box = CHECK + "import ctypes; ctypes.windll.user32.MessageBoxW(None, 'late', 'Late box', 0)"
        with mock.patch.object(hidden_desktop, "_POLL", 3600):
            r, out = run(f"""
                import ctypes, subprocess, time
                subprocess.Popen([sys.executable, "-c", {box!r}])
                t0 = time.monotonic()
                while not ctypes.windll.user32.FindWindowW(None, "Late box"):
                    if time.monotonic() - t0 > 30:
                        sys.exit("no box")
                    time.sleep(0.005)
                print("box up", flush=True)
            """)
        self.assertIn("box up", out)
        self.assertEqual([(x.title, x.text[-1]) for x in r.windows], [("Late box", "late")])
        self.assertEqual((r.code, r.ok), (1, False))

    def test_the_command_inherits_only_its_own_handles(self):
        """Not, say, a pipe of the launcher's that is inheritable (its own
        stdout, captured by a parent): a process that outlived the run would
        hold it open, and the parent would wait for its end forever."""
        import msvcrt
        r_fd, w_fd = os.pipe()
        try:
            os.set_inheritable(w_fd, True)
            h = msvcrt.get_osfhandle(w_fd)
            r, out = run(f"""
                import msvcrt
                try:
                    os.write(msvcrt.open_osfhandle({h}, 0), b"leaked")
                    print("wrote", flush=True)
                except OSError:
                    print("not inherited", flush=True)
            """)
            self.assertEqual(r.code, 0, out)
            self.assertIn("not inherited", out)
        finally:
            os.close(w_fd)
        try:
            self.assertEqual(os.read(r_fd, 100), b"")        # nobody else holds it: the end at once
        finally:
            os.close(r_fd)

    def test_children_are_on_the_same_desktop(self):
        r, out = run("""
            import subprocess
            code = "import sys; sys.path.insert(0, sys.argv[1]); from tests import hidden_desktop as h; print(h.on_hidden_desktop())"
            print("child:", subprocess.run([sys.executable, "-c", code, sys.path[0]], capture_output=True,
                                           text=True).stdout.strip(), flush=True)
        """)
        self.assertEqual(r.code, 0, out)
        self.assertIn("child: True", out)

    def test_the_time_limit_gives_the_command_a_ctrl_c(self):
        """Its child, on its console, gets one too; both finish."""
        ctrl_c_off()
        with tempfile.TemporaryDirectory() as d:
            pidfile = os.path.join(d, "pids")
            r, out = run(f"""
                import subprocess, time
                p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
                with open({pidfile!r}, "w") as f:
                    f.write(f"{{os.getpid()}} {{p.pid}}")
                try:
                    time.sleep(120)
                finally:
                    print("cleaned up", flush=True)
            """, seconds=3)
            self.assertTrue(r.timed_out, out)
            self.assertEqual((r.code, r.ctrl_c, r.left), (1, "given a Ctrl+C: it finished", []))
            self.assertIn("KeyboardInterrupt", out)
            self.assertIn("cleaned up", out)
            self.assertTrue(gone(wait_for(pidfile)))

    def test_a_window_in_the_grace_ends_the_run_there(self):
        """The command opens a box as it takes the time limit's Ctrl+C: the
        run ends at the box, not at the grace's end, and says so."""
        ctrl_c_off()
        t0 = time.monotonic()
        r, out = run("""
            import ctypes, time
            try:
                time.sleep(120)
            except KeyboardInterrupt:
                print("took the Ctrl+C", flush=True)
                ctypes.windll.user32.MessageBoxW(None, "in the grace", "Grace box", 0)
                print("box returned", flush=True)
        """, seconds=2, grace=60)
        self.assertLess(time.monotonic() - t0, 30)
        self.assertIn("took the Ctrl+C", out)
        self.assertNotIn("box returned", out)
        self.assertEqual([x.title for x in r.windows], ["Grace box"])
        self.assertEqual((r.code, r.timed_out, r.ctrl_c), (1, True, "given a Ctrl+C: ended at the first window"))

    def test_a_command_that_ignores_ctrl_c_is_ended_after_the_grace(self):
        with tempfile.TemporaryDirectory() as d:
            pidfile = os.path.join(d, "pid")
            t0 = time.monotonic()
            r, out = run(f"""
                import signal, time
                signal.signal(signal.SIGINT, signal.SIG_IGN)
                with open({pidfile!r}, "w") as f:
                    f.write(str(os.getpid()))
                time.sleep(300)
            """, seconds=2, grace=2)
            self.assertLess(time.monotonic() - t0, 20)
            self.assertTrue(r.timed_out, out)
            self.assertEqual(r.ctrl_c, "given a Ctrl+C: ended after 2 s")
            self.assertTrue(gone(wait_for(pidfile)))

    def test_a_command_with_no_console_is_ended_at_once(self):
        """A GUI program (pythonw) has no console to give a Ctrl+C on."""
        pythonw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
        if not os.path.exists(pythonw):
            self.skipTest("no pythonw.exe beside " + sys.executable)
        t0 = time.monotonic()
        r = hidden_desktop.run([pythonw, "-c", CHECK + "import time; time.sleep(300)"], 2, grace=60)
        self.assertLess(time.monotonic() - t0, 30)
        self.assertTrue(r.timed_out)
        self.assertTrue(r.ctrl_c.startswith("not given a Ctrl+C (AttachConsole"), r.ctrl_c)

    def test_ctrl_c_here_lets_the_command_finish(self):
        """Ctrl+C (here, the KeyboardInterrupt it raises) while the command
        runs: the command and its child get a Ctrl+C and finish, then run
        raises Interrupted. Python handles Ctrl+C here as in any run (under
        KiCad's Python too: tests/kicad_python.py's guard keeps it so)."""
        self.assertIs(signal.getsignal(signal.SIGINT), signal.default_int_handler)
        ctrl_c_off()
        with tempfile.TemporaryDirectory() as d:
            pidfile, out = os.path.join(d, "pids"), os.path.join(d, "out.txt")

            def interrupt():
                wait_for(pidfile)
                _thread.interrupt_main()
            threading.Thread(target=interrupt, daemon=True).start()
            with self.assertRaises(hidden_desktop.Interrupted) as cm:
                hidden_desktop.run([sys.executable, "-c", CHECK + textwrap.dedent(TWO_PROCESSES), pidfile], 120,
                                   output=out)
            self.assertEqual(cm.exception.result.ctrl_c, "given a Ctrl+C: it finished")
            self.assertEqual(cm.exception.result.left, [])
            with open(out) as f:
                self.assertIn("cleaned up", f.read())
            self.assertTrue(gone(wait_for(pidfile)))

    def test_a_second_ctrl_c_ends_the_run_at_once(self):
        """The command takes the first Ctrl+C and carries on; a second one
        here, in its grace, ends it without waiting for the grace to run
        out. The second is sent only once the command has the first."""
        with tempfile.TemporaryDirectory() as d:
            pidfile, seen = os.path.join(d, "pid"), os.path.join(d, "seen")

            def interrupt_twice():
                wait_for(pidfile)
                _thread.interrupt_main()
                t0 = time.monotonic()
                while not os.path.exists(seen):
                    if time.monotonic() - t0 > 30:
                        return
                    time.sleep(0.05)
                _thread.interrupt_main()
            threading.Thread(target=interrupt_twice, daemon=True).start()
            t0 = time.monotonic()
            with self.assertRaises(hidden_desktop.Interrupted) as cm:
                hidden_desktop.run([sys.executable, "-c", CHECK + textwrap.dedent(f"""
                    import signal, time
                    signal.signal(signal.SIGINT, lambda *_: open({seen!r}, "w").close())
                    with open({pidfile!r}, "w") as f:
                        f.write(str(os.getpid()))
                    time.sleep(300)
                """)], 120, output=os.path.join(d, "out.txt"), grace=60)
            self.assertLess(time.monotonic() - t0, 30)
            self.assertEqual(cm.exception.result.ctrl_c, "ended at a second Ctrl+C")
            self.assertTrue(gone(wait_for(pidfile)))

    def test_children_left_behind_fail_the_run(self):
        """The command exits 0 and leaves a child running: the child is
        named and ended, and the run fails."""
        with tempfile.TemporaryDirectory() as d:
            pidfile = os.path.join(d, "pid")
            r = hidden_desktop.run([sys.executable, "-c", CHECK + textwrap.dedent(LEAVES_A_CHILD), pidfile], 60,
                                   output=os.path.join(d, "out.txt"))
            child = wait_for(pidfile)
            self.assertEqual((r.code, r.ok, r.left), (1, False, [(child[0], os.path.basename(sys.executable))]))
            self.assertFalse(r.held)            # the child, holding the output, was ended with the run
            self.assertTrue(gone(child))

    def test_the_launcher_ending_ends_the_command_and_its_children(self):
        """The launcher killed (as a parent's timeout does), so no code of its
        own runs: the job ends with its last handle."""
        with tempfile.TemporaryDirectory() as d:
            pidfile = os.path.join(d, "pids")
            p = subprocess.Popen([sys.executable, "-m", "tests.hidden_desktop", "--seconds", "120", "--",
                                  sys.executable, "-c", CHECK + textwrap.dedent(TWO_PROCESSES), pidfile],
                                 cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                pids = wait_for(pidfile)
            finally:
                p.kill()
                p.wait(30)
            self.assertTrue(gone(pids), pids)

    def test_a_command_the_job_will_not_take_is_not_run(self):
        """Here a job that takes no process (JOB_OBJECT_LIMIT_ACTIVE_PROCESS,
        at 0): Windows refuses to make the command, so nothing runs."""
        with tempfile.TemporaryDirectory() as d:
            marker = os.path.join(d, "ran")
            with mock.patch.object(hidden_desktop, "_KILL_ON_JOB_CLOSE", hidden_desktop._KILL_ON_JOB_CLOSE | 0x8):
                with self.assertRaisesRegex(OSError, "not run") as cm:
                    hidden_desktop.run([sys.executable, "-c", f"open({marker!r}, 'w').close()"], 60)
            self.assertEqual(cm.exception.errno, 1816)          # ERROR_NOT_ENOUGH_QUOTA: the job's refusal
            time.sleep(1)
            self.assertFalse(os.path.exists(marker))

    def test_ctrl_c_as_the_command_is_made(self):
        """A KeyboardInterrupt the moment CreateProcessW returns: the command
        is already in the job (made there), so it ends with the run, and the
        launcher does not wait on it."""
        real = hidden_desktop._kernel32.CreateProcessW
        pids = []

        def then_ctrl_c(*args):
            self.assertTrue(real(*args))
            pids.append(args[-1]._obj.dwProcessId)              # the PROCESS_INFORMATION it filled
            self.addCleanup(end, pids[0])
            raise KeyboardInterrupt
        with tempfile.TemporaryDirectory() as d:
            t0 = time.monotonic()
            with mock.patch.object(hidden_desktop._kernel32, "CreateProcessW", side_effect=then_ctrl_c):
                with self.assertRaises(KeyboardInterrupt):
                    hidden_desktop.run([sys.executable, "-c", "import time; time.sleep(300)"], 120,
                                       output=os.path.join(d, "out.txt"))
            self.assertLess(time.monotonic() - t0, 4)
            self.assertEqual(len(pids), 1)
            self.assertTrue(pids[0] and gone(pids), pids)

    def test_an_app_execution_alias_is_refused(self):
        """py from the Python install manager, a packaged app: from a
        process py started (or its descendants) Windows will not make it in
        a job (access denied); from any other it makes it, and the launcher
        refuses it before it runs, as the python.exe it would start is not in
        the job (both measured)."""
        py_alias()
        real = hidden_desktop._kernel32.CreateProcessW
        pids = []

        def made(*args):
            ok = real(*args)
            if ok:                                              # made, to be refused: it must be gone after
                pids.append(args[-1]._obj.dwProcessId)
                self.addCleanup(end, pids[0])
            return ok
        with tempfile.TemporaryDirectory() as d:
            marker = os.path.join(d, "ran")
            with mock.patch.object(hidden_desktop._kernel32, "CreateProcessW", side_effect=made):
                with self.assertRaisesRegex(OSError, r"py is (an app execution alias .* of )?a packaged app.*The "
                                                     r"command was not run; give the program it runs"):
                    hidden_desktop.run(["py", "-c", f"open({marker!r}, 'w').close()"], 60)
            self.assertTrue(gone(pids), pids)
            time.sleep(1)
            self.assertFalse(os.path.exists(marker))

    def test_a_packaged_app_is_refused_before_it_runs(self):
        """Whatever started this process: a command Windows reports as a
        packaged app (here python itself, reported so) is made suspended in
        the job and ended there, so not one of its instructions runs."""
        real = hidden_desktop._kernel32.CreateProcessW
        pids = []

        def made(*args):
            ok = real(*args)
            pids.append(args[-1]._obj.dwProcessId)
            self.addCleanup(end, pids[0])
            return ok

        def packaged(process, n, buf):
            name = "Some.App_1.0.0.0_x64__0123456789abc"
            if buf is None:
                time.sleep(2)               # a command already running would write its marker now
                n._obj.value = len(name) + 1
                return hidden_desktop._ERROR_INSUFFICIENT_BUFFER
            buf.value = name
            return 0
        with tempfile.TemporaryDirectory() as d:
            marker = os.path.join(d, "ran")
            with mock.patch.object(hidden_desktop._kernel32, "CreateProcessW", side_effect=made), \
                    mock.patch.object(hidden_desktop._kernel32, "GetPackageFullName", side_effect=packaged):
                with self.assertRaisesRegex(OSError, r"is a packaged app \(Some\.App_1\.0\.0\.0_x64__0123456789abc\): "
                                                     r"the processes a packaged app starts leave a job"):
                    hidden_desktop.run([sys.executable, "-c", f"open({marker!r}, 'w').close()"], 60)
            self.assertEqual(len(pids), 1)
            self.assertTrue(gone(pids), pids)
            self.assertFalse(os.path.exists(marker))

    def test_a_process_that_leaves_the_job_fails_the_run(self):
        """Found while the command runs, by the desktop it was started on:
        put back in the job (so the command left it running), named, ended
        with the run, and the run fails. Ending a job takes a moment; here
        it is waited out, so the report is seen to say "ended" of what still
        ran before the job was ended, not of what still ran after."""
        real = hidden_desktop._kernel32.TerminateJobObject

        def and_wait(job, code):
            done = real(job, code)
            time.sleep(0.5)
            return done
        with tempfile.TemporaryDirectory() as d:
            pidfile = os.path.join(d, "pid")
            with breakaway(), mock.patch.object(hidden_desktop._kernel32, "TerminateJobObject", side_effect=and_wait):
                r = hidden_desktop.run([sys.executable, "-c", CHECK + textwrap.dedent(LEAVES_THE_JOB), pidfile, "2"],
                                       60, output=os.path.join(d, "out.txt"))
            child = wait_for(pidfile)
            self.addCleanup(end, child[0])
            image = os.path.basename(sys.executable)
            self.assertEqual((r.code, r.ok, escapes(r), r.left),
                             (1, False, [(child[0], image, "", True)], [(child[0], image)]))
            self.assertFalse(r.held)            # the child, holding the output, was ended before that was looked at
            self.assertTrue(gone(child))

    def test_a_process_that_leaves_the_job_as_the_command_ends_is_found(self):
        """The watcher's regular looks are an hour apart here: the one after
        the command ended finds the child."""
        with tempfile.TemporaryDirectory() as d:
            pidfile = os.path.join(d, "pid")
            with breakaway(), mock.patch.object(hidden_desktop, "_POLL", 3600):
                r = hidden_desktop.run([sys.executable, "-c", CHECK + textwrap.dedent(LEAVES_THE_JOB), pidfile, "0"],
                                       60, output=os.path.join(d, "out.txt"))
            child = wait_for(pidfile)
            self.addCleanup(end, child[0])
            self.assertEqual((r.code, escapes(r)), (1, [(child[0], os.path.basename(sys.executable), "", True)]))
            self.assertTrue(gone(child))

    def test_a_process_outside_the_job_that_finishes_is_reported_so(self):
        """Put back in the job, the child finishes before the command does:
        the run fails all the same, and the report does not say it was
        ended."""
        with tempfile.TemporaryDirectory() as d:
            pidfile = os.path.join(d, "pid")
            with breakaway():
                r = hidden_desktop.run([sys.executable, "-c", CHECK + textwrap.dedent(f"""
                    import subprocess, time
                    p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(1)"],
                                         creationflags=0x01000000)    # CREATE_BREAKAWAY_FROM_JOB
                    with open({pidfile!r}, "w") as f:
                        f.write(str(p.pid))
                    time.sleep(3)
                """)], 60, output=os.path.join(d, "out.txt"))
            child = wait_for(pidfile)
            self.assertEqual((r.code, escapes(r), r.left), (1, [(child[0], os.path.basename(sys.executable), "", False)],
                                                            []))
            said = io.StringIO()
            with contextlib.redirect_stderr(said):
                hidden_desktop._report(r, 60)
            self.assertIn(f"process {child[0]} ({os.path.basename(sys.executable)}) was outside the job, on the "
                          f"run's desktop; it finished on its own", said.getvalue())
            self.assertNotIn("packaged app", said.getvalue())

    def test_a_process_on_another_desktop_is_left_alone(self):
        """A process this test starts while a run goes on, outside the run's
        job and on this test's own desktop, is no business of the run's:
        the run finds nothing, and the process outlives it. (Another run's,
        on its own hidden desktop, likewise.)"""
        with tempfile.TemporaryDirectory() as d:
            started, other = os.path.join(d, "started"), os.path.join(d, "other")
            mine, theirs = [], []

            def start_one():                    # once the run's command runs
                wait_for(started)
                mine.append(subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)"]))
            starter = threading.Thread(target=start_one, daemon=True)
            starter.start()
            beside = threading.Thread(target=lambda: theirs.append(hidden_desktop.run(
                [sys.executable, "-c", CHECK + f"import time; open({other!r}, 'w').close(); time.sleep(3)"], 60,
                output=os.path.join(d, "other.txt"))), daemon=True)
            beside.start()
            r, out = run(f"""
                import time
                open({started!r}, "w").close()
                t0 = time.monotonic()
                while not os.path.exists({other!r}) and time.monotonic() - t0 < 30:
                    time.sleep(0.05)
                time.sleep(1)
            """)
            starter.join(60)
            beside.join(60)
            self.assertEqual(len(mine), 1)
            self.addCleanup(mine[0].wait, 30)               # after it is ended (cleanups run last first)
            self.addCleanup(end, mine[0].pid)
            self.assertEqual((r.code, r.escaped), (0, []), out)
            self.assertTrue(alive(mine[0].pid))
            self.assertEqual([(x.code, x.escaped) for x in theirs], [(0, [])])

    def test_runs_at_once_get_desktops_of_their_own(self):
        """A run's desktop name is taken under a lock, so runs started from
        two threads at once never share a desktop (each would take the
        other's processes for ones that left its job): a name waits while
        the lock is held, and names taken from many threads at once differ."""
        names = []
        with hidden_desktop._count_lock:
            waiting = threading.Thread(target=lambda: names.append(hidden_desktop._desktop_name()), daemon=True)
            waiting.start()
            waiting.join(0.5)
            self.assertTrue(waiting.is_alive())         # held up by the lock
            self.assertEqual(names, [])
        waiting.join(30)
        self.assertEqual(len(names), 1)
        go = threading.Barrier(8)

        def take():
            go.wait(30)
            for _ in range(200):
                names.append(hidden_desktop._desktop_name())
        takers = [threading.Thread(target=take, daemon=True) for _ in range(8)]
        for t in takers:
            t.start()
        for t in takers:
            t.join(60)
        self.assertEqual(len(names), 1 + 8 * 200)
        self.assertEqual(len(set(names)), len(names))
        self.assertTrue(all(n.startswith(f"autorouter-{os.getpid()}-") for n in names))

    def test_what_a_process_outside_the_job_starts_is_found_after_it_ends(self):
        """The child that left the job starts a grandchild and ends before
        any look: the grandchild, whose parent is gone, is found all the
        same, by its desktop."""
        grandchild = textwrap.dedent("""
            import os, subprocess, sys
            p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)"])
            with open(sys.argv[1] + ".tmp", "w") as f:
                f.write(str(p.pid))
            os.replace(sys.argv[1] + ".tmp", sys.argv[1])
        """)
        with tempfile.TemporaryDirectory() as d:
            pidfile = os.path.join(d, "pid")
            with breakaway(), mock.patch.object(hidden_desktop, "_POLL", 3600):
                r = hidden_desktop.run([sys.executable, "-c", CHECK + textwrap.dedent(f"""
                    import subprocess
                    p = subprocess.Popen([sys.executable, "-c", {grandchild!r}, {pidfile!r}],
                                         creationflags=0x01000000)    # CREATE_BREAKAWAY_FROM_JOB
                    p.wait()
                """)], 60, output=os.path.join(d, "out.txt"))
            pids = wait_for(pidfile)
            self.addCleanup(end, pids[0])
            self.assertEqual((r.code, escapes(r)), (1, [(pids[0], os.path.basename(sys.executable), "", True)]))
            self.assertTrue(gone(pids))

    def test_a_process_the_job_will_not_take_back_is_ended(self):
        with tempfile.TemporaryDirectory() as d:
            pidfile = os.path.join(d, "pid")
            with breakaway(), mock.patch.object(hidden_desktop._kernel32, "AssignProcessToJobObject", return_value=0):
                r = hidden_desktop.run([sys.executable, "-c", CHECK + textwrap.dedent(LEAVES_THE_JOB), pidfile, "2"],
                                       60, output=os.path.join(d, "out.txt"))
            child = wait_for(pidfile)
            self.addCleanup(end, child[0])
            self.assertEqual((r.code, escapes(r), r.left, r.held),
                             (1, [(child[0], os.path.basename(sys.executable), "", True)], [], False))
            self.assertTrue(gone(child))

    def test_the_launcher_ending_ends_a_process_put_back_in_the_job(self):
        """The launcher killed a second after the child left the job: by then
        the child is back in it, so it ends with the job's last handle."""
        with tempfile.TemporaryDirectory() as d:
            pidfile = os.path.join(d, "pid")
            launcher = textwrap.dedent(f"""
                import sys
                sys.path.insert(0, {ROOT!r})
                from unittest import mock
                from tests import hidden_desktop as h
                with mock.patch.object(h, "_KILL_ON_JOB_CLOSE", h._KILL_ON_JOB_CLOSE | 0x800):
                    h.run([sys.executable, "-c", {CHECK + textwrap.dedent(LEAVES_THE_JOB)!r}, {pidfile!r}, "300"], 120)
            """)
            p = subprocess.Popen([sys.executable, "-c", launcher], cwd=ROOT, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL)
            try:
                child = wait_for(pidfile)
                self.addCleanup(end, child[0])
                time.sleep(1)                   # twenty looks
            finally:
                p.kill()
                p.wait(30)
            self.assertTrue(gone(child), child)

    def test_a_packaged_app_the_command_starts_is_found(self):
        """py, started by the command the usual way: py and the python.exe it
        starts are both made outside the job (measured); both are found,
        ended, and fail the run."""
        py_alias()
        with tempfile.TemporaryDirectory() as d:
            pidfile, pyfile = os.path.join(d, "pid"), os.path.join(d, "py")
            child = ("import os, sys, time; open(sys.argv[1] + '.tmp', 'w').write(str(os.getpid())); "
                     "os.replace(sys.argv[1] + '.tmp', sys.argv[1]); time.sleep(300)")
            r, out = run(f"""
                import subprocess, time
                p = subprocess.Popen(["py", "-c", {child!r}, {pidfile!r}])
                with open({pyfile!r}, "w") as f:
                    f.write(str(p.pid))
                t0 = time.monotonic()
                while not os.path.exists({pidfile!r}) and time.monotonic() - t0 < 60:
                    time.sleep(0.05)
                time.sleep(1)
            """)
            pids = wait_for(pyfile, 1) + wait_for(pidfile, 1)
            for pid in pids:
                self.addCleanup(end, pid)
            self.assertEqual(r.code, 1, out)
            self.assertEqual(sorted(e.pid for e in r.escaped), sorted(pids), r.escaped)
            self.assertTrue(all(e.ended for e in r.escaped), r.escaped)         # both still running at the end
            packaged = {e.pid: e.package for e in r.escaped}
            self.assertTrue(packaged[pids[0]].startswith("PythonSoftwareFoundation."), packaged)  # py.exe
            self.assertEqual(packaged[pids[1]], "")                           # the python.exe py starts
            self.assertIn((pids[0], "py.exe"), [(e.pid, e.image) for e in r.escaped])
            self.assertTrue(gone(pids), pids)

    def test_a_watcher_that_fails_ends_the_run(self):
        """A look for processes outside the job that fails: the run cannot go
        on unwatched, so it ends there, and says so."""
        real = hidden_desktop._Escapes.look
        with tempfile.TemporaryDirectory() as d:
            pidfile = os.path.join(d, "pid")

            def fails_once_running(escapes):
                if os.path.exists(pidfile) and not getattr(escapes, "failed_once", False):
                    escapes.failed_once = True
                    raise OSError(5, "made to fail")
                return real(escapes)
            t0 = time.monotonic()
            with mock.patch.object(hidden_desktop._Escapes, "look", fails_once_running):
                with self.assertRaisesRegex(OSError, "the watcher failed .*made to fail.*the run was ended"):
                    hidden_desktop.run([sys.executable, "-c", CHECK + textwrap.dedent(f"""
                        import time
                        with open({pidfile!r} + ".tmp", "w") as f:
                            f.write(str(os.getpid()))
                        os.replace({pidfile!r} + ".tmp", {pidfile!r})
                        time.sleep(300)
                    """)], 120, output=os.path.join(d, "out.txt"))
            self.assertLess(time.monotonic() - t0, 30)
            self.assertTrue(gone(wait_for(pidfile)))

    def test_only_a_running_process_outside_the_job_counts(self):
        """The look by itself, with this test's two children taken as on the
        run's desktop (every other process is read as it is), both running
        and out of the job. One has its exit status set, as a process that
        leaves its job by ending has (measured; set here, as a process is
        listed only for a moment while it ends, and one that has ended is
        not listed): it is not counted. The other is, and is ended."""
        k = hidden_desktop._kernel32
        mine = ctypes.WinDLL("kernel32", use_last_error=True)
        mine.GetProcessId.restype, mine.GetProcessId.argtypes = ctypes.c_ulong, [ctypes.c_void_p]
        job = hidden_desktop._new_job()
        self.addCleanup(k.CloseHandle, job)
        since = ctypes.c_int64()
        k.GetSystemTimeAsFileTime(ctypes.byref(since))
        ending, running = (subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)"]) for _ in range(2))
        for p in (ending, running):
            self.addCleanup(p.wait, 30)                 # after it is ended (cleanups run last first)
            self.addCleanup(end, p.pid)
        real_desktop, real_status = hidden_desktop._desktop_of, k.GetExitCodeProcess

        def ours_here(h):
            return "WinSta0\\here" if mine.GetProcessId(h) in (ending.pid, running.pid) else real_desktop(h)

        def status(h, code):
            if mine.GetProcessId(h) == ending.pid:
                code._obj.value = 0                     # its exit status, set
                return 1
            return real_status(h, code)
        escapes = hidden_desktop._Escapes(job, "here", since.value - 10_000_000)
        escapes.armed = True
        with mock.patch.object(hidden_desktop, "_desktop_of", side_effect=ours_here), \
                mock.patch.object(k, "GetExitCodeProcess", side_effect=status):
            try:
                escapes.look()
                found = list(escapes.found)
                escapes.end()
            finally:
                escapes.close()
        self.assertEqual([(e.pid, e.image, e.ended) for e in found], [(running.pid, os.path.basename(sys.executable),
                                                                       True)])
        self.assertTrue(alive(ending.pid))              # not counted, so not ended
        self.assertTrue(gone([running.pid]))
        with self.assertRaisesRegex(ValueError, "no desktop name"):
            hidden_desktop._Escapes(job, "", since.value)

    def test_where_a_process_was_started_is_read_from_it(self):
        """A child started with no desktop named has its maker's, read from
        its memory; a 32-bit one's (WOW64) too."""
        k = hidden_desktop._kernel32
        own = hidden_desktop._desktop_of(ctypes.c_void_p(-1))      # this process (GetCurrentProcess)
        self.assertTrue(own)
        wow = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "SysWOW64", "findstr.exe")
        for cmd in ([sys.executable, "-c", "import sys; sys.stdin.read()"], [wow, "x"]):
            if not os.path.exists(cmd[0]):
                continue
            with self.subTest(cmd[0]):
                p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                     creationflags=hidden_desktop._CREATE_NO_WINDOW)
                try:
                    h = k.OpenProcess(hidden_desktop._ESCAPE_ACCESS, False, p.pid)
                    self.assertTrue(h)
                    try:
                        self.assertEqual(hidden_desktop._desktop_of(h), own)
                    finally:
                        k.CloseHandle(h)
                finally:
                    p.stdin.close()
                    p.wait(30)
        same = hidden_desktop._is_desktop
        self.assertEqual([same(x, "autorouter-1-2") for x in ("WinSta0\\autorouter-1-2", "winsta0\\AUTOROUTER-1-2",
                                                              "autorouter-1-2", "WinSta0\\autorouter-1-20",
                                                              "Other\\autorouter-1-2", "WinSta0\\Default", "")],
                         [True, True, True, False, False, False, False])

    def test_a_watcher_that_cannot_join_the_desktop_runs_nothing(self):
        with tempfile.TemporaryDirectory() as d:
            marker = os.path.join(d, "ran")
            def refused(h):
                time.sleep(0.5)                 # slow to fail: the command must still wait for it
                return 0
            with mock.patch.object(hidden_desktop._user32, "SetThreadDesktop", side_effect=refused):
                with self.assertRaisesRegex(OSError, "could not join the hidden desktop.*not run"):
                    hidden_desktop.run([sys.executable, "-c", f"open({marker!r}, 'w').close()"], 60)
            time.sleep(1)
            self.assertFalse(os.path.exists(marker))

    def test_the_watcher_is_stopped_before_its_desktop_closes(self):
        """run left early (here for a command the job will not take) while
        the watcher is in the middle of a look: the look ends before the
        desktop is closed, so the watcher never acts on a handle value
        Windows may have given to something else."""
        real_look, real_close = hidden_desktop._user32.EnumDesktopWindows, hidden_desktop._user32.CloseDesktop
        closed, late = [], []

        def slow_look(*args):
            time.sleep(0.3)
            if closed:
                late.append(args[0])
            return real_look(*args)

        def close(h):
            closed.append(h)
            return real_close(h)
        with mock.patch.object(hidden_desktop._user32, "EnumDesktopWindows", slow_look), \
                mock.patch.object(hidden_desktop._user32, "CloseDesktop", close), \
                mock.patch.object(hidden_desktop, "_KILL_ON_JOB_CLOSE", hidden_desktop._KILL_ON_JOB_CLOSE | 0x8):
            with self.assertRaisesRegex(OSError, "not run"):
                hidden_desktop.run([sys.executable, "-c", "pass"], 60)
        self.assertEqual((len(closed), late), (1, []))

    def test_output_held_outside_the_job_fails_the_run(self):
        """Something outside the job (here this process, handed a copy of the
        command's stdout) holds the output open after the job has ended: the
        run fails rather than wait for it, and keeps what the command said."""
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        code = CHECK + textwrap.dedent(f"""
            import ctypes, msvcrt
            k = ctypes.WinDLL("kernel32", use_last_error=True)
            k.OpenProcess.restype = k.GetCurrentProcess.restype = ctypes.c_void_p
            k.DuplicateHandle.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
                                          ctypes.POINTER(ctypes.c_void_p), ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
            there = k.OpenProcess(0x40, False, {os.getpid()})              # PROCESS_DUP_HANDLE
            held = ctypes.c_void_p()
            assert k.DuplicateHandle(k.GetCurrentProcess(), msvcrt.get_osfhandle(1), there, ctypes.byref(held),
                                     0, False, 2)                         # DUPLICATE_SAME_ACCESS
            with open(sys.argv[1], "w") as f:
                f.write(str(held.value))
            print("said this", flush=True)
            sys.exit(4)
        """)
        with tempfile.TemporaryDirectory() as d:
            side, out = os.path.join(d, "held"), os.path.join(d, "out.txt")
            t0 = time.monotonic()
            try:
                with mock.patch.object(hidden_desktop, "_HELD_SECONDS", 1):
                    r = hidden_desktop.run([sys.executable, "-c", code, side], 60, output=out)
                self.assertLess(time.monotonic() - t0, 30)
            finally:
                if os.path.exists(side):
                    with open(side) as f:
                        k.CloseHandle(ctypes.c_void_p(int(f.read())))
            self.assertEqual((r.held, r.code, r.ok), (True, 1, False))
            for _ in range(100):                            # the relay stops at its next look
                if not threads_left():
                    break
                time.sleep(0.05)
            with open(out) as f:
                self.assertIn("said this", f.read())

    def test_a_slow_destination_is_not_a_held_output(self):
        """The relay busy writing to where the output goes (a console paused
        by a selection, a slow reader) for longer than the held-output
        time: waited for, not taken for an output held open."""
        class Slow:
            def __init__(self):
                self.buffer, self.got = self, []

            def write(self, b):
                time.sleep(2.5)
                self.got.append(b)

            def flush(self):
                pass
        with mock.patch.object(hidden_desktop, "_HELD_SECONDS", 1), mock.patch.object(sys, "stdout", Slow()) as slow:
            r = hidden_desktop.run([sys.executable, "-c", CHECK + "print('slow output')"], 60)
        self.assertEqual((r.held, r.code), (False, 0))
        self.assertIn(b"slow output", b"".join(slow.got))

    def test_the_command_line(self):
        p = subprocess.run([sys.executable, "-m", "tests.hidden_desktop", "--seconds", "60", "--",
                            sys.executable, "-c", CHECK + "print('ran'); sys.exit(3)"],
                           capture_output=True, text=True, cwd=ROOT, timeout=120)
        self.assertEqual(p.returncode, 3, p.stderr)
        self.assertIn("ran", p.stdout)
        p = subprocess.run([sys.executable, "-m", "tests.hidden_desktop", "--", sys.executable, "-c",
                            CHECK + "import ctypes; ctypes.windll.user32.MessageBoxW(None, 'x', 'Y', 0)"],
                           capture_output=True, text=True, cwd=ROOT, timeout=120)
        self.assertEqual(p.returncode, 1)
        self.assertIn("'Y' ['OK', 'x']", p.stderr)
        self.assertIn("ended the run at the first window; it fails", p.stderr)
        with tempfile.TemporaryDirectory() as d:
            p = subprocess.run([sys.executable, "-m", "tests.hidden_desktop", "--", sys.executable, "-c",
                                CHECK + textwrap.dedent(LEAVES_A_CHILD), os.path.join(d, "pid")],
                               capture_output=True, text=True, cwd=ROOT, timeout=120)
            self.assertEqual(p.returncode, 1, p.stderr)
            self.assertRegex(p.stderr, r"left process \d+ \(python(w)?\.exe\) running; ended it")
            self.assertIn("the command left processes running; it fails", p.stderr)
        p = subprocess.run([sys.executable, "-m", "tests.hidden_desktop", "--seconds", "2", "--grace", "5", "--",
                            sys.executable, "-c", CHECK + "import time; time.sleep(60)"],
                           capture_output=True, text=True, cwd=ROOT, timeout=120)
        self.assertEqual(p.returncode, 1, p.stderr)
        self.assertIn("time ran out after 2 s; the command was given a Ctrl+C: it finished; it fails", p.stderr)
        said = io.StringIO()
        E = hidden_desktop.Escape
        with mock.patch.object(hidden_desktop, "run", return_value=hidden_desktop.Result(
                1, False, [], [], escaped=[E(123, "py.exe", "Some.App_1.0_x64__abc", True), E(456, "", "", False)])), \
                contextlib.redirect_stderr(said):
            self.assertEqual(hidden_desktop.main(["--", "py", "-c", "pass"]), 1)
        self.assertEqual(said.getvalue().splitlines(), [
            "hidden_desktop: process 123 (py.exe, packaged app Some.App_1.0_x64__abc) was outside the job, on the "
            "run's desktop; ended it",
            "hidden_desktop: process 456 (unknown) was outside the job, on the run's desktop; it finished on its own",
            "hidden_desktop: processes left the job; it fails",
            "hidden_desktop: a packaged app (py.exe) has its processes made outside any job: give the program it "
            "runs instead"])


if __name__ == "__main__":
    unittest.main()
