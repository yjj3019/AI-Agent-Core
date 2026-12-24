"""Shared by the tests that check what is really stopped: a command with a child, and a Windows without job objects."""
import contextlib
import ctypes
import os
import shutil
import subprocess
import sys
import tempfile
import time
from unittest import mock

from lacore.jobs import process_identity

TREE = ("import os, subprocess, sys, time\n"
        "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        "with open(sys.argv[1] + '.tmp', 'w') as f:\n    f.write(f'{os.getpid()} {p.pid}')\n"
        "os.replace(sys.argv[1] + '.tmp', sys.argv[1])\n"
        "while len(sys.argv) > 2:\n    sys.stdout.write('x' * 1000)\n    sys.stdout.flush()\n    time.sleep(0.001)\n"
        "time.sleep(60)\n")


def start_child_and_hang(pidfile):
    """The same as TREE, as an isolated tool."""
    p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    with open(pidfile + ".tmp", "w") as f:
        f.write(f"{os.getpid()} {p.pid}")
    os.replace(pidfile + ".tmp", pidfile)
    time.sleep(60)


def until(fn, seconds=20.0):
    end = time.monotonic() + seconds
    while not (got := fn()) and time.monotonic() < end:
        time.sleep(0.05)
    return got


def pids(pidfile):
    """[the command, its child], once both are running."""
    if not until(lambda: os.path.exists(pidfile)):
        raise AssertionError("the command never started its child")
    with open(pidfile) as f:
        return [int(x) for x in f.read().split()]


def all_gone(ids, seconds=15.0):
    return bool(until(lambda: all(process_identity(p) is None for p in ids), seconds))


def marks(ids):
    """What `end` needs to know a process again: its pid alone may belong to another program by then."""
    return [(p, process_identity(p)) for p in ids]


def end(marked):
    """Clean up after a test that failed: only processes the test itself started, never one that reuses their pid."""
    for p, identity in marked:
        if identity is not None and process_identity(p) == identity:
            with contextlib.suppress(OSError):
                os.kill(p, 9)


def own_temp(test, prefix):
    """A folder for this test in which the code under test also makes its temporary folders. Call it first in setUp: cleanups
    run in reverse, so the processes the test started are ended before the folder is removed. The test fails if it stays."""
    d = tempfile.mkdtemp(prefix=prefix)

    def remove():
        shutil.rmtree(d, ignore_errors=True)                # Windows keeps the files of an ended process for a moment
        return not os.path.exists(d)
    test.addCleanup(lambda: test.assertTrue(until(remove), "the test leaves its temporary folder behind"))
    patch = mock.patch.object(tempfile, "tempdir", d)
    patch.start()
    test.addCleanup(patch.stop)
    return d


@contextlib.contextmanager
def windows_call_fails(name):
    """One kernel32 function (AssignProcessToJobObject, TerminateJobObject) reports failure and does nothing."""
    real = ctypes.WinDLL

    class Fails:
        def __call__(self, *a):
            return 0

    def dll(lib, *a, **k):
        d = real(lib, *a, **k)
        if lib == "kernel32":
            setattr(d, name, Fails())
        return d
    with mock.patch.object(ctypes, "WinDLL", dll):
        yield
