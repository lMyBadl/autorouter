"""KiCad's Python run unattended (tests and the bench): import pcbnew so that
nothing it does waits for a click.

Three ways KiCad stops a process to wait for someone:

- Log messages. pcbnew.LoadBoard can block forever, using no CPU. KiCad
  reports warnings such as "Font 'Ubuntu Sans' not found; substituting
  'DejaVu Sans Bold'" through wxWidgets' log, and after other boards have
  been loaded in the same process that log shows each warning as a modal
  message box that waits for someone to click OK (measured on KiCad 10.0.8
  with the Feather demo, which uses Ubuntu Sans: a "Message" dialog owned by
  the blocked process, its main thread waiting in the dialog's message
  loop). Loaded first, the same board does not block.
- Assertions. KiCad's builds keep wxWidgets' debug checks, and with no
  application object a failed one is a modal "wxWidgets Debug Alert" (Yes /
  No / Cancel), in a process with no window too. Seen once on KiCad 10.0.9:
  "Overflow converting value 304954015884 to int", from a scratch script
  that read ecc83_pp's board-edge and footprint bounding boxes and merged
  the footprints' boxes through pcbnew's handles to them. Which call
  asserted was not narrowed down, and running those calls again (review 15)
  did not assert; nothing in this repository makes them. An arc whose
  copper crosses 2**31 nm asserts the same way on loading
  (tests/test_kicad_limits.py).
- Log messages from KiCad's worker threads. wxWidgets keeps a message logged
  on any thread but the main one until the main thread flushes the log
  (wxLog::OnLog); a script never does, so wxWidgets flushes them as the
  process ends, after the log target below is gone, into its fallback: one
  "Message" box each (measured on 10.0.9, 2026-12-16: an arc whose copper
  spans more than 2**31 nm logs KiCad's "Overflow in rescale" warning on the
  main thread and again on a worker; a probe that loaded 400 random arcs
  left 13 boxes at its exit).

So ``import_pcbnew`` first makes a wxPython application whose assertion mode
is APP_ASSERT_LOG (and which leaves Ctrl+C to Python: wxPython's default
hands it to the system, which ends the process at once, skipping finally
blocks, cleanup and the exit check below; tests/hidden_desktop.py passes a
Ctrl+C, or its time limit, on to the command as a Ctrl+C), and sends the log
to a target that prints every message to stderr. Measured on 10.0.9: with
it, an assertion is printed and the script carries on; with
APP_ASSERT_EXCEPTION it carries on and reports nothing, which is worse.
``flush`` hands the target what the worker threads left; every check flushes
first, and so does the exit. A worker's message logged after that (by a
later exit handler, or in the interpreter's teardown) can still become a box
as wxWidgets ends, whatever the log target (measured on 10.0.9); nothing
here logs then.

What KiCad computed after an assertion, or after its "Overflow in rescale"
warning (kimath logs it when a 64-bit rescale overflows, and returns 0), is
not trusted: those are ``problems``, and a run that sees one fails.
``no_problems`` raises, the tests fail the test it came in
(tests/__init__.py), and a problem no check saw fails the process at its
exit. Other warnings, such as a missing font, are printed, not counted.

kicad-cli is another process, and none of this reaches it. It shows and
prints nothing for KiCad's assertions: measured on 10.0.9, it loads boards
pcbnew asserts on with no window, no output and exit status 0, and its DRC
reported copper slivers on one that are not there (tests/test_kicad_limits.py).
Its answers are only as good as the board it is given, which is why the
writer keeps all copper within kicad_pcb.COPPER_LIMIT.

``watchdog`` is the backstop for any dialog that none of this covers: past
its time, faulthandler prints every thread's stack and ends the process,
which is a failure, not a freeze. For a run nobody watches, also start it
through tests/hidden_desktop.py, which keeps every window it and its
children open off the screen and ends the run at the first one.
"""

import atexit
import contextlib
import faulthandler
import os
import re
import sys
import time
import warnings

_ASSERTION = re.compile(r'\): assert ".*" failed in ', re.S)
_OVERFLOW = "Overflow in rescale ("
_problems: list[str] = []
_seen: set = set()      # indices of the problems a check has seen
_log = None
_base: list = []        # [deadline] of the heartbeat, if any
_stack: list = []       # deadlines of the open watchdogs


def _guard():
    """The wxPython application and log target described above, once."""
    global _log
    if _log is not None:
        return
    try:
        import wx  # type: ignore  # KiCad's Python ships wxPython on the same wxWidgets
    except ImportError:  # pragma: no cover
        return

    class Log(wx.Log):
        def DoLogTextAtLevel(self, level, msg):
            sys.stderr.write(msg + "\n")
            sys.stderr.flush()
            if _ASSERTION.search(msg) or _OVERFLOW in msg:
                _problems.append(msg)

    # clearSigInt=False: Ctrl+C stays Python's (a KeyboardInterrupt). By
    # default wxPython hands it to the system, which ends the process on the
    # spot, skipping finally blocks, temporary-directory cleanup and _at_exit;
    # what that default is for, a GUI main loop, never runs here.
    app = wx.GetApp() or wx.App(False, clearSigInt=False)
    app.SetAssertMode(wx.APP_ASSERT_LOG)
    _log = (app, Log())                 # both kept alive for the process
    wx.Log.SetActiveTarget(_log[1])
    atexit.register(_at_exit)


def _at_exit():
    import wx  # type: ignore
    wx.Log.FlushActive()
    late = [p for i, p in enumerate(_problems) if i not in _seen]
    if late:
        sys.stderr.write(f"KiCad reported {len(late)} problem(s) that no check saw; what it computed is not "
                         "trusted:\n" + "\n".join(late) + "\n")
        sys.stderr.flush()
        sys.stdout.flush()
        os._exit(1)


def import_pcbnew():
    """pcbnew, with KiCad's log and assertions sent to stderr, never to a
    dialog; raises ImportError without KiCad's Python."""
    _guard()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        import pcbnew  # type: ignore
    return pcbnew


def flush():
    """Hand the log target the messages KiCad's worker threads left."""
    if _log is not None:
        import wx  # type: ignore
        wx.Log.FlushActive()


def problems() -> list[str]:
    """KiCad's problems (assertions and overflow warnings) in this process
    so far, oldest first."""
    flush()
    return list(_problems)


def take_problems(start: int = 0) -> list[str]:
    """The problems from index ``start`` on that no check has seen yet; they
    count as seen from now."""
    flush()
    new = [i for i in range(start, len(_problems)) if i not in _seen]
    _seen.update(new)
    return [_problems[i] for i in new]


@contextlib.contextmanager
def no_problems(what: str):
    """Raise RuntimeError if KiCad reports a problem inside the block
    (earlier ones are left for their own check, or the exit)."""
    start = len(problems())
    yield
    new = take_problems(start)
    if new:
        raise RuntimeError(f"KiCad reported {len(new)} problem(s) during {what}; "
                           "what it computed is not trusted:\n" + "\n".join(new))


def _arm():
    deadlines = _base + _stack
    if deadlines:
        faulthandler.dump_traceback_later(max(min(deadlines) - time.monotonic(), 0.5), exit=True)
    else:
        faulthandler.cancel_dump_traceback_later()


def heartbeat(seconds: float):
    """End the process unless heartbeat is called again within ``seconds``
    (the tests call it as each test starts and ends)."""
    _base[:] = [time.monotonic() + seconds]
    _arm()


@contextlib.contextmanager
def watchdog(seconds: float):
    """End the process if the block takes longer than ``seconds``
    (faulthandler prints every thread's stack first). Blocks nest, and a
    heartbeat still applies inside one."""
    _stack.append(time.monotonic() + seconds)
    _arm()
    try:
        yield
    finally:
        _stack.pop()
        _arm()
