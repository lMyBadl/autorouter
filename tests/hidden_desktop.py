"""Run a command where no window it opens can reach the screen (Windows).

    python -m tests.hidden_desktop [--seconds N] [--grace G] -- COMMAND ARGS...

A run nobody watches (the KiCad-Python tests, the bench) goes through this
as well as tests/kicad_python.py's guard: KiCad has shown modal boxes from a
script by more than one route (that module's docstring), and the guard
covers the ones measured. Here the command starts on a desktop of its own,
which is never shown; the processes it starts, kicad-cli included, are on it
too (a new process gets its parent process's desktop: measured, 2026-12-16).

- The first window that opens there with a title or text, while the command
  runs or as it ends, is recorded and ends the run at once, which fails. A
  window with neither is looked at again until it has one. A window is not
  closed: closing a box that asks (wxWidgets' Debug Alert: Yes / No /
  Cancel) answers it, Cancel there hides every later assertion in that
  process, and some boxes do not close at all; nothing a run does after a
  box is trusted.
- Ctrl+C here, or the time limit (``--seconds``), ends the run the way
  Ctrl+C ends a command run directly: the command gets a Ctrl+C, so its
  ``finally`` blocks, temporary folders and exit handlers run, and
  ``--grace`` seconds to finish; then what is left is ended. A second Ctrl+C
  here ends it at once.
- The command and everything it starts are in a job, which ends them when
  the run ends and when this process ends, however it ends (its console
  closed, killed). The command is made in the job, by the call that makes
  it, and one the job will not take is not made. A packaged app (``py``
  from the Python install manager, an app execution alias) is refused
  before it runs: the processes one starts leave the job (measured); give
  the program it runs instead.
- A process that leaves the job all the same (a packaged app the command
  starts, and what that starts) fails the run. It is found by the desktop it
  was started on, which every process the command starts has, at the
  watcher's next look (or the last, as the run ends); it is put back in the
  job and named, and ended with the run if it still runs then (the report
  says which finished on their own). Not
  found: one that has ended before a look (nothing is left to end), one
  started on another desktop as well (which is not hidden either), one
  this process cannot open (another user's, or elevated); and ending this
  process does not end one outside the job then (one that left it since the
  last look, or one the job would not take back).
- A command that exits and leaves processes running fails the run: they are
  named, then ended.
- The command inherits its standard handles and nothing else of this
  process's. Its stdout and stderr come out merged on this process's stdout;
  if something outside the job still holds them open once the job has
  ended, the run fails instead of waiting for it.
- AUTOROUTER_HIDDEN_DESKTOP names the desktop, for a child that checks where
  it is (``on_hidden_desktop``) before it does something that may open a
  window.

Exit status: the command's, or 1 if a window opened, time ran out, the
command left processes running, a process left the job or something
outside the job held its output; after Ctrl+C here, Python's for Ctrl+C.
Elsewhere than Windows the command just runs, with the time limit. Windows
needs a 64-bit Python (the desktop is read from each process's memory).
"""

import argparse
import dataclasses
import os
import shutil
import stat
import struct
import subprocess
import sys
import threading
import time
from typing import Optional

WINDOWS = sys.platform == "win32"
_POLL = 0.05                # seconds between the watcher's looks
_HELD_SECONDS = 5.0         # the output still open this long after the job ended: held from outside


@dataclasses.dataclass
class Window:
    seconds: float          # after the start
    pid: int
    thread: int
    cls: str
    title: str
    text: list


@dataclasses.dataclass
class Escape:
    """A process found outside the run's job, on its desktop."""
    pid: int
    image: str
    package: str = ""       # its package's full name if it is a packaged app (py is), else ''
    ended: Optional[bool] = None    # still running as the run ended, so ended then; False: it had finished


@dataclasses.dataclass
class Result:
    code: int
    timed_out: bool
    windows: list           # with a title or text: recorded; the first ends the run, a failure
    ignored: list           # neither (Windows' own input helpers): left alone, looked at again
    left: list = dataclasses.field(default_factory=list)   # (pid, image) the command left running: a failure
    held: bool = False      # something outside the job held the output open after the job ended: a failure
    ctrl_c: str = ""        # how the command took the Ctrl+C a time limit or an interrupt gave it
    escaped: list = dataclasses.field(default_factory=list)  # Escape: found outside the job, a failure

    @property
    def ok(self) -> bool:
        return self.code == 0 and not (self.timed_out or self.windows or self.left or self.held or self.escaped)


class Interrupted(KeyboardInterrupt):
    """Ctrl+C (a KeyboardInterrupt) while ``run`` waited for the command,
    raised once the run has ended; ``result`` says how it ended."""

    def __init__(self, result: Result):
        super().__init__(f"the run was interrupted; the command was {result.ctrl_c}")
        self.result = result


if WINDOWS:
    import ctypes
    import ctypes.wintypes as w
    import msvcrt

    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _ntdll = ctypes.WinDLL("ntdll")

    class _STARTUPINFOW(ctypes.Structure):
        _fields_ = [("cb", w.DWORD), ("lpReserved", w.LPWSTR), ("lpDesktop", w.LPWSTR), ("lpTitle", w.LPWSTR),
                    ("dwX", w.DWORD), ("dwY", w.DWORD), ("dwXSize", w.DWORD), ("dwYSize", w.DWORD),
                    ("dwXCountChars", w.DWORD), ("dwYCountChars", w.DWORD), ("dwFillAttribute", w.DWORD),
                    ("dwFlags", w.DWORD), ("wShowWindow", w.WORD), ("cbReserved2", w.WORD),
                    ("lpReserved2", ctypes.c_void_p), ("hStdInput", w.HANDLE), ("hStdOutput", w.HANDLE),
                    ("hStdError", w.HANDLE)]

    class _STARTUPINFOEXW(ctypes.Structure):
        _fields_ = [("StartupInfo", _STARTUPINFOW), ("lpAttributeList", ctypes.c_void_p)]

    class _PROCESS_INFORMATION(ctypes.Structure):
        _fields_ = [("hProcess", w.HANDLE), ("hThread", w.HANDLE), ("dwProcessId", w.DWORD),
                    ("dwThreadId", w.DWORD)]

    class _BASIC_LIMITS(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", w.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", w.DWORD),
                    ("Affinity", ctypes.c_size_t), ("PriorityClass", w.DWORD), ("SchedulingClass", w.DWORD)]

    class _EXTENDED_LIMITS(ctypes.Structure):
        _fields_ = [("BasicLimitInformation", _BASIC_LIMITS), ("IoInfo", ctypes.c_uint64 * 6),
                    ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]

    class _PROCESS_IDS(ctypes.Structure):
        _fields_ = [("assigned", w.DWORD), ("listed", w.DWORD), ("ids", ctypes.c_size_t * 1024)]

    class _UNICODE_STRING(ctypes.Structure):
        _fields_ = [("Length", w.USHORT), ("MaximumLength", w.USHORT), ("Buffer", ctypes.c_void_p)]

    class _SYSTEM_PROCESS_INFORMATION(ctypes.Structure):        # its head, as far as the process id
        _fields_ = [("NextEntryOffset", w.ULONG), ("NumberOfThreads", w.ULONG),
                    ("WorkingSetPrivateSize", ctypes.c_int64), ("HardFaultCount", w.ULONG),
                    ("NumberOfThreadsHighWatermark", w.ULONG), ("CycleTime", ctypes.c_uint64),
                    ("CreateTime", ctypes.c_int64), ("UserTime", ctypes.c_int64), ("KernelTime", ctypes.c_int64),
                    ("ImageName", _UNICODE_STRING), ("BasePriority", w.LONG), ("UniqueProcessId", ctypes.c_void_p)]

    class _PROCESS_BASIC_INFORMATION(ctypes.Structure):
        _fields_ = [("ExitStatus", w.LONG), ("PebBaseAddress", ctypes.c_void_p), ("AffinityMask", ctypes.c_size_t),
                    ("BasePriority", w.LONG), ("UniqueProcessId", ctypes.c_size_t),
                    ("InheritedFromUniqueProcessId", ctypes.c_size_t)]

    _WNDENUMPROC = ctypes.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
    _DWORDP = ctypes.POINTER(w.DWORD)
    _INT64P = ctypes.POINTER(ctypes.c_int64)
    for _f, _res, _args in [
        (_user32.CreateDesktopW, w.HANDLE, [w.LPCWSTR, w.LPCWSTR, ctypes.c_void_p, w.DWORD, w.DWORD, ctypes.c_void_p]),
        (_user32.CloseDesktop, w.BOOL, [w.HANDLE]),
        (_user32.SetThreadDesktop, w.BOOL, [w.HANDLE]),
        (_user32.GetThreadDesktop, w.HANDLE, [w.DWORD]),
        (_user32.GetUserObjectInformationW, w.BOOL, [w.HANDLE, ctypes.c_int, ctypes.c_void_p, w.DWORD, _DWORDP]),
        (_user32.EnumDesktopWindows, w.BOOL, [w.HANDLE, _WNDENUMPROC, w.LPARAM]),
        (_user32.EnumChildWindows, w.BOOL, [w.HWND, _WNDENUMPROC, w.LPARAM]),
        (_user32.GetWindowThreadProcessId, w.DWORD, [w.HWND, _DWORDP]),
        (_user32.GetWindowTextW, ctypes.c_int, [w.HWND, w.LPWSTR, ctypes.c_int]),
        (_user32.GetClassNameW, ctypes.c_int, [w.HWND, w.LPWSTR, ctypes.c_int]),
        (_user32.IsWindowVisible, w.BOOL, [w.HWND]),
        (_kernel32.CreateProcessW, w.BOOL, [w.LPCWSTR, w.LPWSTR, ctypes.c_void_p, ctypes.c_void_p, w.BOOL, w.DWORD,
                                            ctypes.c_void_p, w.LPCWSTR, ctypes.POINTER(_STARTUPINFOEXW),
                                            ctypes.POINTER(_PROCESS_INFORMATION)]),
        (_kernel32.InitializeProcThreadAttributeList, w.BOOL, [ctypes.c_void_p, w.DWORD, w.DWORD,
                                                               ctypes.POINTER(ctypes.c_size_t)]),
        (_kernel32.UpdateProcThreadAttribute, w.BOOL, [ctypes.c_void_p, w.DWORD, ctypes.c_size_t, ctypes.c_void_p,
                                                       ctypes.c_size_t, ctypes.c_void_p, ctypes.c_void_p]),
        (_kernel32.DeleteProcThreadAttributeList, None, [ctypes.c_void_p]),
        (_kernel32.CreateJobObjectW, w.HANDLE, [ctypes.c_void_p, w.LPCWSTR]),
        (_kernel32.SetInformationJobObject, w.BOOL, [w.HANDLE, ctypes.c_int, ctypes.c_void_p, w.DWORD]),
        (_kernel32.QueryInformationJobObject, w.BOOL, [w.HANDLE, ctypes.c_int, ctypes.c_void_p, w.DWORD, _DWORDP]),
        (_kernel32.TerminateJobObject, w.BOOL, [w.HANDLE, w.UINT]),
        (_kernel32.OpenProcess, w.HANDLE, [w.DWORD, w.BOOL, w.DWORD]),
        (_kernel32.QueryFullProcessImageNameW, w.BOOL, [w.HANDLE, w.DWORD, w.LPWSTR, _DWORDP]),
        (_kernel32.SetConsoleCtrlHandler, w.BOOL, [ctypes.c_void_p, w.BOOL]),
        (_kernel32.GetPackageFullName, w.LONG, [w.HANDLE, ctypes.POINTER(w.UINT), w.LPWSTR]),
        (_kernel32.ResumeThread, w.DWORD, [w.HANDLE]),
        (_kernel32.CreatePipe, w.BOOL, [ctypes.POINTER(w.HANDLE), ctypes.POINTER(w.HANDLE), ctypes.c_void_p,
                                        w.DWORD]),
        (_kernel32.PeekNamedPipe, w.BOOL, [w.HANDLE, ctypes.c_void_p, w.DWORD, _DWORDP, _DWORDP, _DWORDP]),
        (_kernel32.ReadFile, w.BOOL, [w.HANDLE, ctypes.c_void_p, w.DWORD, _DWORDP, ctypes.c_void_p]),
        (_kernel32.WaitForSingleObject, w.DWORD, [w.HANDLE, w.DWORD]),
        (_kernel32.GetExitCodeProcess, w.BOOL, [w.HANDLE, _DWORDP]),
        (_kernel32.CloseHandle, w.BOOL, [w.HANDLE]),
        (_kernel32.GetCurrentThreadId, w.DWORD, []),
        (_kernel32.GetSystemTimeAsFileTime, None, [_INT64P]),
        (_kernel32.GetProcessTimes, w.BOOL, [w.HANDLE, _INT64P, _INT64P, _INT64P, _INT64P]),
        (_kernel32.IsProcessInJob, w.BOOL, [w.HANDLE, w.HANDLE, ctypes.POINTER(w.BOOL)]),
        (_kernel32.AssignProcessToJobObject, w.BOOL, [w.HANDLE, w.HANDLE]),
        (_kernel32.TerminateProcess, w.BOOL, [w.HANDLE, w.UINT]),
        (_kernel32.ReadProcessMemory, w.BOOL, [w.HANDLE, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t,
                                               ctypes.POINTER(ctypes.c_size_t)]),
        (_ntdll.NtQuerySystemInformation, w.LONG, [ctypes.c_int, ctypes.c_void_p, w.ULONG, ctypes.POINTER(w.ULONG)]),
        (_ntdll.NtQueryInformationProcess, w.LONG, [w.HANDLE, ctypes.c_int, ctypes.c_void_p, w.ULONG,
                                                    ctypes.POINTER(w.ULONG)]),
    ]:
        _f.restype, _f.argtypes = _res, _args

    _GENERIC_ALL = 0x10000000
    _STARTF_USESTDHANDLES = 0x100
    _CREATE_NO_WINDOW = 0x08000000
    _CREATE_SUSPENDED = 0x4
    _CREATE_UNICODE_ENVIRONMENT = 0x400
    _EXTENDED_STARTUPINFO_PRESENT = 0x80000
    _HANDLE_LIST = 0x20002                          # PROC_THREAD_ATTRIBUTE_HANDLE_LIST
    _JOB_LIST = 0x2000D                             # PROC_THREAD_ATTRIBUTE_JOB_LIST (Windows 10 on)
    _JOB_EXTENDED_LIMITS = 9                        # JobObjectExtendedLimitInformation
    _JOB_PROCESS_IDS = 3                            # JobObjectBasicProcessIdList
    _KILL_ON_JOB_CLOSE = 0x2000
    _QUERY_LIMITED = 0x1000                         # PROCESS_QUERY_LIMITED_INFORMATION
    # To read where a process was started, put it in the job and end it:
    # PROCESS_TERMINATE, VM_READ, SET_QUOTA, QUERY_INFORMATION and SYNCHRONIZE.
    _ESCAPE_ACCESS = 0x0001 | 0x0010 | 0x0100 | 0x0400 | 0x00100000
    _SYSTEM_PROCESSES = 5                           # SystemProcessInformation
    _INFO_LENGTH_MISMATCH = 0xC0000004              # STATUS_INFO_LENGTH_MISMATCH
    _SPI_CREATED = _SYSTEM_PROCESS_INFORMATION.CreateTime.offset
    _SPI_PID = _SYSTEM_PROCESS_INFORMATION.UniqueProcessId.offset
    _PEB_PARAMETERS = 0x20                          # PEB.ProcessParameters (64-bit)
    _PARAMETERS_FLAGS = 0x08                        # RTL_USER_PROCESS_PARAMETERS.Flags
    _PARAMETERS_DESKTOP = 0xC0                      # RTL_USER_PROCESS_PARAMETERS.DesktopInfo (64-bit)
    _PARAMETERS_NORMALIZED = 0x1                    # its strings' Buffers are addresses, not offsets
    _ERROR_ACCESS_DENIED = 5
    _ERROR_INSUFFICIENT_BUFFER = 122
    _APPMODEL_ERROR_NO_PACKAGE = 15700
    _WAIT_OBJECT_0 = 0
    _STILL_ACTIVE = 259
    _WAIT_TIMEOUT = 0x102
    _UOI_NAME = 2


def desktop_name() -> str:
    """The name of the desktop the calling thread is on ('' elsewhere than Windows)."""
    if not WINDOWS:
        return ""
    h = _user32.GetThreadDesktop(_kernel32.GetCurrentThreadId())
    buf = ctypes.create_unicode_buffer(256)
    n = w.DWORD()
    _user32.GetUserObjectInformationW(h, _UOI_NAME, buf, ctypes.sizeof(buf), ctypes.byref(n))
    return buf.value


def on_hidden_desktop() -> bool:
    """Whether this thread is on the desktop ``run`` made for this process."""
    want = os.environ.get("AUTOROUTER_HIDDEN_DESKTOP")
    return bool(want) and desktop_name() == want


def _attributes(pairs: list):
    """A process attribute list holding ``pairs`` of (attribute, ctypes
    array); the arrays must outlive it."""
    size = ctypes.c_size_t()
    _kernel32.InitializeProcThreadAttributeList(None, len(pairs), 0, ctypes.byref(size))
    buf = ctypes.create_string_buffer(size.value)
    if not _kernel32.InitializeProcThreadAttributeList(buf, len(pairs), 0, ctypes.byref(size)):
        raise OSError(ctypes.get_last_error(), "InitializeProcThreadAttributeList failed")
    for attr, value in pairs:
        if not _kernel32.UpdateProcThreadAttribute(buf, 0, attr, value, ctypes.sizeof(value), None, None):
            err = ctypes.get_last_error()
            _kernel32.DeleteProcThreadAttributeList(buf)
            raise OSError(err, "UpdateProcThreadAttribute failed")
    return buf


def _new_job():
    """A job that ends every process in it when its last handle closes, so
    when this process ends, however it ends. Not inheritable: no child holds
    it open."""
    job = _kernel32.CreateJobObjectW(None, None)
    if not job:
        raise OSError(ctypes.get_last_error(), "CreateJobObjectW failed")
    limits = _EXTENDED_LIMITS()
    limits.BasicLimitInformation.LimitFlags = _KILL_ON_JOB_CLOSE
    if not _kernel32.SetInformationJobObject(job, _JOB_EXTENDED_LIMITS, ctypes.byref(limits), ctypes.sizeof(limits)):
        err = ctypes.get_last_error()
        _kernel32.CloseHandle(job)
        raise OSError(err, "SetInformationJobObject failed")
    return job


# Measured with py from the Python install manager, 2026-12-16: from a
# process py started (or one of its descendants), CreateProcessW with the job
# list fails with access denied; from any other, it makes py, a packaged app,
# in the job, and the python.exe py starts is not in the job. Made by a
# process in the job the usual way (no job list), py is not in it either
# (2026-12-17).
_PACKAGED_WHY = ("the processes a packaged app starts leave a job (py from the Python install manager: the "
                 "python.exe it starts is not in the job), so the run could not keep them in it. The command was not "
                 "run; give the program it runs (for py, the path py -3.14 -c \"import sys; print(sys.executable)\" "
                 "prints)")


def _not_made(program: str, err: int) -> str:
    """Why CreateProcessW made no process for ``program``."""
    path = program if os.path.isabs(program) else shutil.which(program)
    try:
        alias = bool(path) and os.lstat(path).st_reparse_tag == stat.IO_REPARSE_TAG_APPEXECLINK
    except OSError:
        alias = False
    if err == _ERROR_ACCESS_DENIED and alias:
        return f"{program} is an app execution alias ({path}) of a packaged app: {_PACKAGED_WHY}"
    return f"CreateProcessW failed for {program} (so does a job that will not take the command); the command was not run"


def _package(process) -> str:
    """The package full name of a process, '' if it is not a packaged app."""
    n = w.UINT(0)
    err = _kernel32.GetPackageFullName(process, ctypes.byref(n), None)
    if err == _APPMODEL_ERROR_NO_PACKAGE:
        return ""
    if err == _ERROR_INSUFFICIENT_BUFFER:
        buf = ctypes.create_unicode_buffer(n.value)
        err = _kernel32.GetPackageFullName(process, ctypes.byref(n), buf)
        if not err:
            return buf.value
    raise OSError(err, "GetPackageFullName failed; the command was not run")


def _image(process) -> str:
    """The image file name of a process, '' if it cannot be read."""
    buf = ctypes.create_unicode_buffer(1024)
    n = w.DWORD(len(buf))
    return os.path.basename(buf.value) if _kernel32.QueryFullProcessImageNameW(process, 0, buf, ctypes.byref(n)) else ""


def _job_members(job) -> list:
    """(pid, image file name) of each process in ``job``."""
    ids = _PROCESS_IDS()
    if not _kernel32.QueryInformationJobObject(job, _JOB_PROCESS_IDS, ctypes.byref(ids), ctypes.sizeof(ids), None):
        err = ctypes.get_last_error()
        if err != 234:                              # ERROR_MORE_DATA: the first 1024 are listed
            raise OSError(err, "QueryInformationJobObject failed")
    found = []
    for pid in ids.ids[:ids.listed]:
        image = ""
        h = _kernel32.OpenProcess(_QUERY_LIMITED, False, pid)
        if h:
            image = _image(h)
            _kernel32.CloseHandle(h)
        found.append((pid, image))
    return found


def _left_behind(job) -> list:
    """What the command left running in ``job`` once it exited: every
    process but console hosts (conhost.exe serves the command's console and
    is still in the job just after the command exits: measured), each given
    up to a second to finish exiting."""
    give_up = time.monotonic() + 1.0
    while True:
        left = [m for m in _job_members(job) if m[1].lower() != "conhost.exe"]
        if not left or time.monotonic() > give_up:
            return left
        time.sleep(0.05)


def _read(process, address: int, size: int) -> bytes:
    buf = ctypes.create_string_buffer(size)
    got = ctypes.c_size_t()
    if not _kernel32.ReadProcessMemory(process, address, buf, size, ctypes.byref(got)) or got.value != size:
        raise OSError(ctypes.get_last_error(), "ReadProcessMemory failed")
    return buf.raw


def _desktop_of(process) -> str:
    """The desktop a process was started on, as its startup parameters name
    it (DesktopInfo: lpDesktop, or else its maker's own, copied), read from
    its memory; '' for none. 64-bit layout, which a 32-bit process has too."""
    pbi = _PROCESS_BASIC_INFORMATION()
    status = _ntdll.NtQueryInformationProcess(process, 0, ctypes.byref(pbi), ctypes.sizeof(pbi), None)
    if status or not pbi.PebBaseAddress:
        raise OSError(status & 0xFFFFFFFF, "NtQueryInformationProcess failed")
    params = int.from_bytes(_read(process, pbi.PebBaseAddress + _PEB_PARAMETERS, 8), "little")
    if not params:
        raise OSError(0, "no process parameters yet")
    flags = int.from_bytes(_read(process, params + _PARAMETERS_FLAGS, 4), "little")
    desktop = _read(process, params + _PARAMETERS_DESKTOP, 16)
    length, buffer = int.from_bytes(desktop[:2], "little"), int.from_bytes(desktop[8:], "little")
    if not length:
        return ""
    if not flags & _PARAMETERS_NORMALIZED:
        buffer += params                            # not normalized yet: an offset into the parameters
    return _read(process, buffer, length).decode("utf-16-le")


def _is_desktop(started_on: str, name: str) -> bool:
    """Whether a process's startup desktop (``WinSta0\\name``, or the name
    alone) is the desktop ``name``; names are not case-sensitive."""
    station, _, desktop = started_on.rpartition("\\")
    return desktop.lower() == name.lower() and station.lower() in ("", "winsta0")


class _Escapes:
    """The processes of a run that are not in its job: started on its
    desktop (every process the command starts is, whatever starts it: a
    process made with no desktop named gets its maker's), made after the
    desktop was, and not in the job. The python.exe that py, a packaged app,
    starts is one: Windows makes it outside every job of py's, and makes py
    outside the job when a process in the job starts it (measured). Each
    one found is put back in the job, so it ends with it, and kept open, so
    it can be ended if that fails and its pid is not reused meanwhile. Both
    the watcher and the end of the run look, so one lock guards it all.

    Looks start once the command is made (``armed``): the job list puts it
    in the job a moment after it is listed (1 to 2 ms, measured), while a
    child of a process in the job is in it from the start (300 of 300). A
    process that has ended is out of its job too (measured), so one that is
    ending, its exit status set, is not counted either."""

    def __init__(self, job, desktop: str, since: int):
        if not desktop:
            raise ValueError("no desktop name: every process started without one would match")
        self.job, self.desktop, self.since = job, desktop, since
        self.armed = False
        self.found, self.handles = [], []       # an Escape and an open handle of each
        self.checked = set()                    # (pid, made) of every process told apart
        self.tries = {}                         # (pid, made): failed reads of where it was started
        self.buf = ctypes.create_string_buffer(1 << 20)
        self.lock = threading.RLock()
        self.closed = False

    def _processes(self) -> list:
        """(pid, when made) of every process now."""
        while True:
            n = w.ULONG()
            status = _ntdll.NtQuerySystemInformation(_SYSTEM_PROCESSES, self.buf, len(self.buf), ctypes.byref(n))
            if not status:
                break
            if status & 0xFFFFFFFF != _INFO_LENGTH_MISMATCH:
                raise OSError(status & 0xFFFFFFFF, "NtQuerySystemInformation failed")
            self.buf = ctypes.create_string_buffer(max(2 * len(self.buf), n.value + 65536))
        found, at = [], 0
        while True:
            step, = struct.unpack_from("<I", self.buf, at)
            made, = struct.unpack_from("<q", self.buf, at + _SPI_CREATED)
            pid, = struct.unpack_from("<Q", self.buf, at + _SPI_PID)
            found.append((pid, made))
            if not step:
                return found
            at += step

    def look(self) -> int:
        """Find the processes that have left the job since the last look;
        how many were found."""
        with self.lock:
            if self.closed or not self.armed:
                return 0
            new = 0
            for key in self._processes():
                if key[1] >= self.since and key not in self.checked and self._check(*key):
                    new += 1
            return new

    def _check(self, pid: int, made: int) -> bool:
        """Tell process ``pid`` apart, if it can be: True if it left the job."""
        key = (pid, made)
        h = _kernel32.OpenProcess(_ESCAPE_ACCESS, False, pid)
        if not h:
            self.checked.add(key)               # gone, or not this user's to open: cannot be told apart
            return False
        keep = False
        try:
            times = [ctypes.c_int64() for _ in range(4)]
            if not _kernel32.GetProcessTimes(h, *(ctypes.byref(t) for t in times)) or times[0].value != made:
                self.checked.add(key)           # gone, its pid already another's (seen at a later look)
                return False
            inside, status = w.BOOL(), w.DWORD()
            if not _kernel32.IsProcessInJob(h, self.job, ctypes.byref(inside)) or inside.value:
                self.checked.add(key)
                return False
            # Out of the job because it is ending? Its exit status is set
            # before it leaves the job. (One that ends with status 259 is
            # taken as still running until it has ended.)
            if (not _kernel32.GetExitCodeProcess(h, ctypes.byref(status)) or status.value != _STILL_ACTIVE
                    or _kernel32.WaitForSingleObject(h, 0) == _WAIT_OBJECT_0):
                self.checked.add(key)
                return False
            try:
                started_on = _desktop_of(h)
            except OSError:
                self.tries[key] = self.tries.get(key, 0) + 1
                if self.tries[key] >= 20 or _kernel32.WaitForSingleObject(h, 0) == _WAIT_OBJECT_0:
                    self.checked.add(key)       # ended, or never readable: nothing to tell it by
                return False
            self.checked.add(key)
            if not _is_desktop(started_on, self.desktop):
                return False
            _kernel32.AssignProcessToJobObject(self.job, h)  # back in the job; if not, ended by the handle
            try:
                package = _package(h)
            except OSError:
                package = ""
            self.found.append(Escape(pid, _image(h), package))
            self.handles.append(h)
            keep = True
            return True
        finally:
            if not keep:
                _kernel32.CloseHandle(h)

    def settle(self) -> None:
        """Note, of each process found and not noted yet, whether it still
        runs, as the run is about to end it, or has finished on its own."""
        with self.lock:
            for escape, h in zip(self.found, self.handles):
                if escape.ended is None:
                    escape.ended = _kernel32.WaitForSingleObject(h, 0) != _WAIT_OBJECT_0

    def end(self) -> None:
        """End every process found outside the job, then look again for
        any they made meanwhile, until a look finds none (bounded); wait a
        little for them to go, so they no longer hold the output."""
        with self.lock:
            for _ in range(10):
                self.settle()
                for h in self.handles:
                    _kernel32.TerminateProcess(h, 1)
                if not self.look():
                    break
            self.settle()
            for h in self.handles:
                _kernel32.TerminateProcess(h, 1)
            give_up = time.monotonic() + 5
            for h in self.handles:
                _kernel32.WaitForSingleObject(h, max(0, int((give_up - time.monotonic()) * 1000)))

    def close(self) -> None:
        """No more looks; every process found is ended (one a late look
        found after ``end``, too) and let go."""
        with self.lock:
            self.settle()
            self.closed = True
            for h in self.handles:
                _kernel32.TerminateProcess(h, 1)
                _kernel32.CloseHandle(h)
            self.handles = []


# Run by a helper process: a process can be on one console only, so this one
# keeps its own and the helper attaches to the command's. Ctrl+C reaches the
# command because run() turns it on in this process first: a process made
# with it off (as Git Bash leaves it) inherits it off and never sees the
# event (measured, 2026-12-16).
_CTRL_C = """
import ctypes, sys
k = ctypes.WinDLL("kernel32", use_last_error=True)
k.FreeConsole()
if not k.AttachConsole(int(sys.argv[1])):
    sys.exit("AttachConsole: error %d" % ctypes.get_last_error())
k.SetConsoleCtrlHandler(None, True)                 # not this process
if not k.GenerateConsoleCtrlEvent(0, 0):            # CTRL_C_EVENT, to every process on that console
    sys.exit("GenerateConsoleCtrlEvent: error %d" % ctypes.get_last_error())
"""


def _give_ctrl_c(pid: int) -> str:
    """Give a Ctrl+C to every process on the console of process ``pid``:
    '' if given, else why not."""
    try:
        p = subprocess.run([sys.executable, "-I", "-c", _CTRL_C, str(pid)], stdin=subprocess.DEVNULL,
                           capture_output=True, text=True, creationflags=_CREATE_NO_WINDOW, timeout=60)
    except (OSError, subprocess.SubprocessError) as e:
        return str(e)
    return "" if p.returncode == 0 else (p.stderr.strip() or f"exit status {p.returncode}")


_count = [0]
_count_lock = threading.Lock()


def _desktop_name() -> str:
    """A desktop name no other run of this process has: two runs at once
    (from two threads) must not share one. CreateDesktopW opens a desktop
    that has the name already, and each run's look takes the processes on
    its desktop but outside its job for ones that left it, so it would end
    the other run's."""
    with _count_lock:
        _count[0] += 1
        return f"autorouter-{os.getpid()}-{_count[0]}"


def run(cmd: list, seconds: float, output: Optional[str] = None, cwd: Optional[str] = None,
        env: Optional[dict] = None, grace: float = 30.0) -> Result:
    """Run ``cmd`` on a new hidden desktop; its stdout and stderr go, merged,
    to the file ``output`` or else to this process's stdout. The first window
    with a title or text ends the run. At the time limit, or Ctrl+C here,
    the command gets a Ctrl+C and ``grace`` seconds to finish; Ctrl+C then
    raises ``Interrupted``, with the result. However this function is left,
    the command and everything it started end with it (what left the job
    too, if found). Ctrl+C is turned on in this process
    (SetConsoleCtrlHandler), as the command inherits it."""
    if not WINDOWS:
        out = open(output, "wb") if output else None
        try:
            p = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                               timeout=seconds, cwd=cwd, env=env)
            return Result(p.returncode, False, [], [])
        except subprocess.TimeoutExpired:
            return Result(1, True, [], [])
        finally:
            if out:
                out.close()
    if ctypes.sizeof(ctypes.c_void_p) != 8:
        raise OSError("tests/hidden_desktop.py needs a 64-bit Python on Windows: it reads where other processes "
                      "were started from their memory; the command was not run")
    name = _desktop_name()
    begun = ctypes.c_int64()
    _kernel32.GetSystemTimeAsFileTime(ctypes.byref(begun))      # a process on the desktop is made after this
    hdesk = _user32.CreateDesktopW(name, None, None, 0, _GENERIC_ALL, None)
    if not hdesk:
        raise OSError(ctypes.get_last_error(), "CreateDesktopW failed")
    job = info = hw = null = reader = watcher = escapes = None
    lists = []
    done, stop, ready = threading.Event(), threading.Event(), threading.Event()
    # The read end of the command's output, and the file it goes to: the
    # relay's once it takes them (it closes them), else closed here.
    own, lock = {}, threading.Lock()
    try:
        job = _new_job()
        escapes = _Escapes(job, name, begun.value - 10_000_000)     # a second's margin
        windows, ignored, seen, quiet, failed, broke = [], [], set(), set(), [], []
        t0 = time.monotonic()

        def watch():
            joined = False
            try:
                joined = _user32.SetThreadDesktop(hdesk)    # a thread with no windows can move
                if not joined:
                    failed.append(ctypes.get_last_error())
            finally:
                ready.set()
            if not joined:
                return

            def text(hwnd, fn):
                buf = ctypes.create_unicode_buffer(4096)
                fn(hwnd, buf, 4096)
                return buf.value

            @_WNDENUMPROC
            def each(hwnd, _):
                if hwnd in seen or not _user32.IsWindowVisible(hwnd):
                    return True
                pid = w.DWORD()
                tid = _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                texts = []

                @_WNDENUMPROC
                def child(c, _):
                    t = text(c, _user32.GetWindowTextW)
                    if t:
                        texts.append(t)
                    return True
                _user32.EnumChildWindows(hwnd, child, 0)
                win = Window(round(time.monotonic() - t0, 2), pid.value, tid, text(hwnd, _user32.GetClassNameW),
                             text(hwnd, _user32.GetWindowTextW), texts)
                if win.title or win.text:
                    seen.add(hwnd)
                    windows.append(win)
                elif hwnd not in quiet:                     # listed once, looked at again each time
                    quiet.add(hwnd)
                    ignored.append(win)
                return True

            try:
                while True:
                    last = done.is_set()                    # the command has ended: one more look
                    _user32.EnumDesktopWindows(hdesk, each, 0)
                    if windows:
                        # Not closed: a box that asks (Yes / No / Cancel) would
                        # be answered, and one may not close at all. Nothing
                        # the run does after a box is trusted, so it ends here.
                        escapes.settle()
                        _kernel32.TerminateJobObject(job, 1)
                        escapes.end()
                        return
                    escapes.look()
                    if last:
                        return
                    done.wait(_POLL)
            except BaseException as e:                      # no more looks: the run cannot go on unwatched
                broke.append(e)
                escapes.settle()
                _kernel32.TerminateJobObject(job, 1)

        # The watcher is on the desktop before the command is made, or the
        # command is not made.
        watcher = threading.Thread(target=watch, name="hidden_desktop watcher", daemon=True)
        watcher.start()
        ready.wait()
        if failed:
            raise OSError(failed[0], "the watcher could not join the hidden desktop (SetThreadDesktop); the "
                                     "command was not run")

        r, wr = w.HANDLE(), w.HANDLE()
        if not _kernel32.CreatePipe(ctypes.byref(r), ctypes.byref(wr), None, 0):
            raise OSError(ctypes.get_last_error(), "CreatePipe failed")
        own["pipe"], hw = r.value, wr.value
        null = open(os.devnull, "rb")
        if output:
            own["file"] = open(output, "wb")
        hn = msvcrt.get_osfhandle(null.fileno())
        os.set_handle_inheritable(hw, True)
        os.set_handle_inheritable(hn, True)
        e = dict(os.environ if env is None else env, AUTOROUTER_HIDDEN_DESKTOP=name)
        block = "".join(f"{k}={v}\0" for k, v in sorted(e.items(), key=lambda kv: kv[0].upper())) + "\0"
        # The command inherits these two handles and no other: not this
        # process's own stdout, say, which a process left behind would hold
        # open for whoever reads it (as subprocess does with close_fds). And
        # it is made in the job: never outside it, not even between two calls
        # (a Ctrl+C there, or this process killed, would leave it out). A job
        # that will not take it fails the call, and no process is made
        # (measured: error 1816, with an active-process limit reached).
        inherit = (w.HANDLE * 2)(hw, hn)
        jobs = (w.HANDLE * 1)(job)
        lists.append(_attributes([(_HANDLE_LIST, inherit), (_JOB_LIST, jobs)]))
        desk = ctypes.create_unicode_buffer(f"WinSta0\\{name}")      # alive until the calls return
        line = ctypes.create_unicode_buffer(subprocess.list2cmdline(cmd))
        envbuf = ctypes.create_unicode_buffer(block, len(block))
        flags = _CREATE_NO_WINDOW | _CREATE_UNICODE_ENVIRONMENT | _EXTENDED_STARTUPINFO_PRESENT | _CREATE_SUSPENDED

        si = _STARTUPINFOEXW(_STARTUPINFOW(cb=ctypes.sizeof(_STARTUPINFOEXW), lpDesktop=ctypes.cast(desk, w.LPWSTR),
                                           dwFlags=_STARTF_USESTDHANDLES, hStdInput=hn, hStdOutput=hw, hStdError=hw),
                             ctypes.addressof(lists[0]))
        _kernel32.SetConsoleCtrlHandler(None, False)        # Ctrl+C on: the command inherits it
        info = _PROCESS_INFORMATION()
        if not _kernel32.CreateProcessW(None, line, None, None, True, flags, envbuf, cwd, ctypes.byref(si),
                                        ctypes.byref(info)):
            err = ctypes.get_last_error()
            info = None
            raise OSError(err, _not_made(cmd[0], err))
        escapes.armed = True                                # in the job now: look for what is not
        # Made suspended, in the job: a packaged app is refused before it
        # runs (the job ends it), anything else is let run.
        package = _package(info.hProcess)
        if package:
            raise OSError(f"{cmd[0]} is a packaged app ({package}): {_PACKAGED_WHY}")
        if _kernel32.ResumeThread(info.hThread) == 0xFFFFFFFF:
            raise OSError(ctypes.get_last_error(), "ResumeThread failed; the command was not run")
        _kernel32.CloseHandle(hw)
        hw = None
        deadline = time.monotonic() + seconds
        since = [None]          # when the relay last found the output empty and still open

        def relay():
            with lock:
                pipe, out = own.pop("pipe", None), own.pop("file", None)
            try:
                dest = out or sys.stdout.buffer
                buf = ctypes.create_string_buffer(65536)
                got, avail = w.DWORD(), w.DWORD()
                # Never a read that waits: one would hold up whoever ends the
                # run (a pipe end cannot be closed under it), and a reader
                # that waits cannot tell an output still open from a
                # destination that is slow to take it.
                while pipe is not None and not stop.is_set():
                    if not _kernel32.PeekNamedPipe(pipe, None, 0, None, ctypes.byref(avail), None):
                        return                              # every writer gone, all of it read
                    if not avail.value:
                        if since[0] is None:
                            since[0] = time.monotonic()
                        stop.wait(0.01)
                        continue
                    since[0] = None
                    if not _kernel32.ReadFile(pipe, buf, min(avail.value, len(buf)), ctypes.byref(got), None):
                        return
                    dest.write(ctypes.string_at(buf, got.value))
                    dest.flush()
            finally:
                if pipe is not None:
                    _kernel32.CloseHandle(pipe)
                if out:
                    out.close()

        reader = threading.Thread(target=relay, name="hidden_desktop relay", daemon=True)
        reader.start()

        def exited(until: float) -> bool:
            while _kernel32.WaitForSingleObject(info.hProcess, 100) == _WAIT_TIMEOUT:
                if time.monotonic() > until:
                    return False
            return True

        timed_out = interrupted = False
        ctrl_c = ""
        try:
            timed_out = not exited(deadline)
        except KeyboardInterrupt:
            interrupted = True
        if (timed_out or interrupted) and windows:
            ctrl_c = "ended at the first window"
        elif timed_out or interrupted:
            # As Ctrl+C would end the command run directly: it gets one, and
            # the grace to finish (its finally blocks, temporary folders and
            # exit handlers). The watcher keeps watching: a window still
            # ends the run at once.
            try:
                why = _give_ctrl_c(info.dwProcessId)
                if why:
                    ctrl_c = f"not given a Ctrl+C ({why}): ended at once"
                elif exited(time.monotonic() + grace):
                    # The watcher records a window before it ends the job.
                    ctrl_c = "given a Ctrl+C: ended at the first window" if windows else "given a Ctrl+C: it finished"
                else:
                    ctrl_c = f"given a Ctrl+C: ended after {grace:g} s"
            except KeyboardInterrupt:
                interrupted = True
                ctrl_c = "ended at a second Ctrl+C"
        done.set()
        watcher.join(5)                                     # its last look: what is open now, what left the job
        if broke:
            raise OSError(f"the watcher failed ({broke[0]!r}); the run was ended")
        finished = _kernel32.WaitForSingleObject(info.hProcess, 0) == _WAIT_OBJECT_0
        left = _left_behind(job) if finished and not windows else []
        escapes.settle()                                    # which of those found still run, to be ended
        _kernel32.TerminateJobObject(job, 1)                # what is left, if anything
        escapes.end()                                       # and what left the job, and what that made
        _kernel32.WaitForSingleObject(info.hProcess, 5000)
        # Every writer in the job is gone: the relay reads what is left and
        # ends. An output still open after that is held from outside the job.
        ended, held = time.monotonic(), False
        while reader.is_alive():
            reader.join(0.05)
            quiet_since = since[0]
            if quiet_since is not None and time.monotonic() - max(quiet_since, ended) >= _HELD_SECONDS:
                held = True
                break
        stop.set()
        code = w.DWORD()
        _kernel32.GetExitCodeProcess(info.hProcess, ctypes.byref(code))
        escaped = [dataclasses.replace(e) for e in escapes.found]
        result = Result(1 if timed_out or windows or left or held or escaped else code.value, timed_out, windows,
                        ignored, left, held, ctrl_c, escaped)
        if interrupted:
            raise Interrupted(result)
        return result
    finally:
        if escapes is not None:
            escapes.settle()
        if job:
            _kernel32.TerminateJobObject(job, 1)            # left early: end the command first
        if escapes is not None:
            try:
                escapes.end()                               # and what left the job
            except OSError:
                pass                                        # no look: those found are ended all the same
        done.set()
        if watcher is not None and watcher.is_alive():
            watcher.join(5)                                 # before its desktop and job handles close
        if info is not None and info.hProcess:
            _kernel32.WaitForSingleObject(info.hProcess, 5000)
        if reader is not None and reader.is_alive() and not stop.is_set():
            reader.join(5)                                  # left early: what the command wrote, to its end
        stop.set()                                          # the relay stops, and closes what it took
        if hw is not None:
            _kernel32.CloseHandle(hw)
        with lock:                                          # what the relay has not taken
            pipe, out = own.pop("pipe", None), own.pop("file", None)
        if pipe is not None:
            _kernel32.CloseHandle(pipe)
        for f in (out, null):
            if f:
                f.close()
        if info is not None and info.hProcess:
            _kernel32.CloseHandle(info.hProcess)
            _kernel32.CloseHandle(info.hThread)
        if escapes is not None:
            escapes.close()
        if job:
            _kernel32.CloseHandle(job)
        for attrs in lists:
            _kernel32.DeleteProcThreadAttributeList(attrs)
        _user32.CloseDesktop(hdesk)


def _report(r: Result, seconds: float) -> None:
    for win in r.windows:
        print(f"hidden_desktop: a window opened at {win.seconds} s (process {win.pid}, thread {win.thread}, "
              f"class {win.cls}): {win.title!r} {win.text!r}", file=sys.stderr)
    if r.windows:
        print("hidden_desktop: ended the run at the first window; it fails", file=sys.stderr)
    if r.timed_out:
        print(f"hidden_desktop: time ran out after {seconds:g} s; the command was {r.ctrl_c}; it fails",
              file=sys.stderr)
    for pid, image in r.left:
        print(f"hidden_desktop: the command left process {pid} ({image or 'unknown'}) running; ended it",
              file=sys.stderr)
    if r.left:
        print("hidden_desktop: the command left processes running; it fails", file=sys.stderr)
    for e in r.escaped:
        what = e.image or "unknown"
        if e.package:
            what += f", packaged app {e.package}"
        print(f"hidden_desktop: process {e.pid} ({what}) was outside the job, on the run's desktop; "
              f"{'ended it' if e.ended else 'it finished on its own'}", file=sys.stderr)
    if r.escaped:
        packaged = sorted({e.image or e.package for e in r.escaped if e.package})
        print("hidden_desktop: processes left the job; it fails", file=sys.stderr)
        if packaged:
            print(f"hidden_desktop: a packaged app ({', '.join(packaged)}) has its processes made outside any job: "
                  f"give the program it runs instead", file=sys.stderr)
    if r.held:
        print(f"hidden_desktop: something outside the job still held the command's output open "
              f"{_HELD_SECONDS:g} s after the job ended; it fails", file=sys.stderr)


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if "--" not in argv:
        print(__doc__, file=sys.stderr)
        return 2
    i = argv.index("--")
    ap = argparse.ArgumentParser(prog="python -m tests.hidden_desktop")
    ap.add_argument("--seconds", type=float, default=4 * 3600,
                    help="the time limit; then the command gets a Ctrl+C and the grace to finish")
    ap.add_argument("--grace", type=float, default=30,
                    help="seconds the command has to finish after a Ctrl+C (here, or at the time limit)")
    args = ap.parse_args(argv[:i])
    try:
        r = run(argv[i + 1:], args.seconds, grace=args.grace)
    except Interrupted as e:
        _report(e.result, args.seconds)
        print(f"hidden_desktop: interrupted; the command was {e.result.ctrl_c}", file=sys.stderr)
        return 0xC000013A if WINDOWS else 130          # as Python exits on Ctrl+C
    _report(r, args.seconds)
    return r.code


if __name__ == "__main__":
    sys.exit(main())
