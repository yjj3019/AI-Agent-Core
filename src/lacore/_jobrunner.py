"""Supervisor for one background job (see jobs.py). Standalone on purpose: it is started as `python -I <this file>`,
so it imports nothing from lacore. It runs the command with no shell, copies its output into a file that never grows
past `cap` bytes (the newest half is kept when it does), and writes the exit code to a file that appears only when the
command has ended - so a restarted host can tell "finished with code N" from "gone without a trace".

It also enforces the time limit itself: `limit` seconds after it started (monotonic clock) it writes the `.timeout`
marker and the exit file, then stops the command and everything the command started, also when neither file could be
written. That does not depend on the host being alive or on anyone asking for the job's status.

Usage: _jobrunner.py <out> <exit> <cap> <limit seconds, 0 = none> <work folder> <command...>"""
import contextlib
import os
import signal
import subprocess
import sys
import threading
import time

TIMED_OUT = 124                                                     # the exit file's content when the limit stopped it


def _write_exit(exit_path: str, code: int) -> None:
    tmp = exit_path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)      # owner only, like the other job files
    with os.fdopen(fd, "w") as f:
        f.write(str(code))
    os.replace(tmp, exit_path)


class _Outcome:
    """Which of the two ends gets recorded: the command's own, or the time limit. The first one wins and the other
    changes nothing, so a job that ended well can never be turned into a timed-out one, nor the other way round."""

    def __init__(self, exit_path: str):
        self.exit_path = exit_path
        self.marker = os.path.splitext(exit_path)[0] + ".timeout"
        self.lock, self.over = threading.Lock(), False

    def finish(self, code: int) -> bool:
        with self.lock:
            if self.over:
                return False
            self.over = True
            _write_exit(self.exit_path, code)
            return True

    def time_out(self) -> bool:
        with self.lock:
            if self.over:
                return False
            self.over = True
            # First the evidence, then (the caller) the stop. Neither file may stand in the way of the stop: with a full
            # disk the record is poorer (the host may read the job as lost), but the command does not run on.
            with contextlib.suppress(OSError):
                with open(self.marker, "w") as f:
                    f.write("limit")
            with contextlib.suppress(OSError):
                _write_exit(self.exit_path, TIMED_OUT)
            return True


def _start_failed(out_path: str, outcome: _Outcome, why: str) -> None:
    with open(out_path, "ab") as f:
        f.write(f"could not start: {why}\n".encode())
    outcome.finish(127)


class _WinJob:
    """A Job Object that holds the command and whatever it starts. The command is created suspended, put into the job,
    and only then resumed, so it cannot start a child before the job knows it."""

    def __init__(self):
        import ctypes
        from ctypes import wintypes
        self.k = k = ctypes.WinDLL("kernel32", use_last_error=True)
        self.nt = ctypes.WinDLL("ntdll")
        k.CreateJobObjectW.restype = wintypes.HANDLE
        k.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        k.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        k.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
        self.nt.NtResumeProcess.argtypes = [wintypes.HANDLE]
        self.nt.NtResumeProcess.restype = ctypes.c_long
        self.job = k.CreateJobObjectW(None, None)

    def adopt(self, proc) -> bool:
        return bool(self.job) and bool(self.k.AssignProcessToJobObject(self.job, int(proc._handle)))

    def resume(self, proc) -> bool:
        return self.nt.NtResumeProcess(int(proc._handle)) >= 0       # NTSTATUS: negative is a failure

    def kill(self) -> bool:
        return bool(self.job) and bool(self.k.TerminateJobObject(self.job, 1))


def main(argv) -> int:
    out_path, exit_path, cap, limit = argv[0], argv[1], int(argv[2]), float(argv[3])
    workdir, cmd = argv[4], argv[5:]                                # the command runs in `workdir`; this process does not
    outcome = _Outcome(exit_path)
    suspended = 0x00000004 if os.name == "nt" else 0               # CREATE_SUSPENDED
    winjob = _WinJob() if os.name == "nt" else None
    try:
        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                cwd=workdir, creationflags=suspended)
    except OSError as e:
        _start_failed(out_path, outcome, type(e).__name__)
        return 0
    job_ok = False
    if winjob is not None:
        try:
            job_ok = winjob.adopt(proc)
            resumed = winjob.resume(proc)
        except Exception:
            resumed = False
        if not resumed:                                             # never leave a suspended process behind
            proc.kill()
            proc.wait()
            _start_failed(out_path, outcome, "the process could not be resumed")
            return 0
        if not job_ok:
            with open(out_path, "ab") as f:
                f.write(b"[supervisor: the command could not be put into a job object; at the time limit its tree is stopped "
                        b"with taskkill, which cannot reach a child whose parent has already ended]\n")

    def stop_tree() -> None:
        if winjob is not None:
            try:
                # an empty job object "terminates" successfully, so whether the command is in it has to be asked first
                if not (job_ok and winjob.kill()):
                    subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True, timeout=20)
            finally:
                proc.kill()
        elif os.getpgrp() == os.getpid():                           # the host made this supervisor a session leader
            os.killpg(os.getpgrp(), signal.SIGKILL)                 # the command, its children and this process
        else:
            proc.kill()

    def on_limit() -> None:
        if outcome.time_out():
            stop_tree()

    timer = None
    if limit > 0:
        timer = threading.Timer(limit, on_limit)
        timer.daemon = True
        timer.start()

    written = os.path.getsize(out_path) if os.path.exists(out_path) else 0
    f = open(out_path, "ab")
    try:
        while True:
            chunk = proc.stdout.read1(65536)
            if not chunk:
                break
            f.write(chunk)
            f.flush()
            written += len(chunk)
            if written > cap:
                try:
                    f.close()
                    with open(out_path, "rb") as r:
                        keep = r.read()[-(cap // 2):]
                    with open(out_path, "wb") as w:
                        w.write(keep)
                    written = len(keep)
                except OSError:
                    pass                                            # a reader holds it (Windows): rotate on the next chunk
                f = open(out_path, "ab")
    finally:
        f.close()
    code = proc.wait()
    if timer is not None:
        timer.cancel()
    outcome.finish(code)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
