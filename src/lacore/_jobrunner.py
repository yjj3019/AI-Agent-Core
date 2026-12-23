"""Supervisor for one background job (see jobs.py). Standalone on purpose: it is started as `python -I <this file>`,
so it imports nothing from lacore. It runs the command with no shell, copies its output into a file that never grows
past `cap` bytes (the newest half is kept when it does), and writes the exit code to a file that appears only when the
command has ended - so a restarted host can tell "finished with code N" from "gone without a trace".

It also enforces the time limit itself: `limit` seconds after it started (monotonic clock) it writes the `.timeout`
marker and the exit file, then stops the command and everything the command started. That does not depend on the host
being alive or on anyone asking for the job's status.

Usage: _jobrunner.py <out> <exit> <cap> <limit seconds, 0 = none> <work folder> <command...>"""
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
        self.job = k.CreateJobObjectW(None, None)

    def adopt(self, proc) -> bool:
        return bool(self.job) and bool(self.k.AssignProcessToJobObject(self.job, int(proc._handle)))

    def resume(self, proc) -> None:
        self.nt.NtResumeProcess(int(proc._handle))

    def kill(self) -> bool:
        return bool(self.job) and bool(self.k.TerminateJobObject(self.job, 1))


def main(argv) -> int:
    out_path, exit_path, cap, limit = argv[0], argv[1], int(argv[2]), float(argv[3])
    workdir, cmd = argv[4], argv[5:]                                # the command runs in `workdir`; this process does not
    marker = os.path.splitext(exit_path)[0] + ".timeout"
    suspended = 0x00000004 if os.name == "nt" else 0               # CREATE_SUSPENDED
    winjob = _WinJob() if os.name == "nt" else None
    try:
        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                cwd=workdir, creationflags=suspended)
    except OSError as e:
        with open(out_path, "ab") as f:
            f.write(f"could not start: {type(e).__name__}\n".encode())
        _write_exit(exit_path, 127)
        return 0
    job_ok = False
    if winjob is not None:
        job_ok = winjob.adopt(proc)
        winjob.resume(proc)                                         # never leave it suspended, whatever the result
        if not job_ok:
            with open(out_path, "ab") as f:
                f.write(b"[supervisor: the command could not be put into a job object; its children may outlive the time limit]\n")

    lock = threading.Lock()
    state = {"over": False}

    def stop_tree() -> None:
        if winjob is not None:
            if not winjob.kill():                                   # no job object: ask Windows for the tree
                subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True, timeout=20)
            proc.kill()
        elif os.getpgrp() == os.getpid():                           # the host made this supervisor a session leader
            os.killpg(os.getpgrp(), signal.SIGKILL)                 # the command, its children and this process
        else:
            proc.kill()

    def on_limit() -> None:
        with lock:
            if state["over"]:
                return
            state["over"] = True
            with open(marker, "w") as f:            # first the evidence, then the stop
                f.write("limit")
            _write_exit(exit_path, TIMED_OUT)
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
    with lock:
        if not state["over"]:
            state["over"] = True
            _write_exit(exit_path, code)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
