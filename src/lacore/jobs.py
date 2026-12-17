"""Long-running commands for an agent: start one, go do something else (or wait), come back when it has ended.

`JobManager` starts a command that `commands.CommandPolicy` allows, under a small supervisor (`_jobrunner.py`) that
keeps the output in a size-capped file and writes the exit code when the command ends. Every job is a JSON file
under `directory/jobs`, so a restarted host still knows what it started:

  running   the process (checked by pid AND its start time, so a reused pid is not mistaken for it) is still there
  done      exit code 0                       failed    exit code other than 0, or the lifetime limit was reached
  cancelled stopped on request               lost      the process is gone and left no exit code: the result is
            unknown, so it is never started again

A job is never started a second time by this module, whatever state a restart finds it in.

Tools (`job_tools`) are bound to one task key, so a task sees only its own jobs. `JobManager.pop_finished(key)` hands
a finished job to the task that started it once; `TaskAgent.due()` uses it to wake a task that is waiting.

Ideas: DeepSeek Harness jobs (job id, read output, wait, cancel, completion event) and hermes-agent background
process notifications; written fresh. See docs/GAP_FILL_GUIDE.md G2.
"""
from __future__ import annotations

import contextlib
import json
import os
import secrets
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Callable

from .commands import CommandPolicy
from .memory import _atomic_write, _lock_for, restrict_to_owner
from .redact import redact
from .tools import ToolSpec, _ProcessTree

RUNNER = Path(__file__).resolve().with_name("_jobrunner.py")     # a Path, not a str: it is not model-visible text
OUTPUT_CHARS = 6000
FINISHED = ("done", "failed", "cancelled", "lost")
START_TEXT = ("Start a command in the background that may change something (restart, install, long job) and return at "
              "once with a job id. A person approves each start.")
START_READ_TEXT = "Start a read-only command in the background (a long scan or listing) and return at once with a job id."
STATUS_TEXT = ("Say whether a background job is still running or how it ended (exit code). Check this before trusting "
               "any result of the job.")
OUTPUT_TEXT = "Read the last lines of a background job's output."
CANCEL_TEXT = "Stop a running background job and everything it started. A person approves it."


def process_identity(pid: int) -> str | None:
    """A string that is the same for as long as this exact process lives (pid plus start time); None if it is gone."""
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.OpenProcess.restype = wintypes.HANDLE
        k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
        k.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        k.CloseHandle.argtypes = [wintypes.HANDLE]
        h = k.OpenProcess(0x1000, False, pid)                       # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return None
        try:
            code = wintypes.DWORD()
            if not k.GetExitCodeProcess(h, ctypes.byref(code)) or code.value != 259:     # STILL_ACTIVE
                return None
            ft = [wintypes.FILETIME() for _ in range(4)]
            if not k.GetProcessTimes(h, *[ctypes.byref(x) for x in ft]):
                return None
            return f"{pid}:{(ft[0].dwHighDateTime << 32) | ft[0].dwLowDateTime}"
        finally:
            k.CloseHandle(h)
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8", errors="replace") as f:
            rest = f.read().rsplit(")", 1)[1].split()
        if rest[0] == "Z":
            return None                                             # a zombie has ended
        return f"{pid}:{rest[19]}"                                  # field 22: start time in clock ticks
    except (OSError, IndexError):
        pass
    try:
        os.kill(pid, 0)                                             # no /proc (macOS): the pid alone has to do
        return f"{pid}:"
    except OSError:
        return None


class JobManager:
    def __init__(self, directory, policy: CommandPolicy, max_jobs: int = 4, lifetime: float = 24 * 3600,
                 max_output: int = 8 << 20, clock: Callable[[], float] = time.time):
        self.dir = Path(directory) / "jobs"
        self.policy, self.max_jobs, self.lifetime = policy, max(1, int(max_jobs)), float(lifetime)
        self.max_output, self.clock = int(max_output), clock
        self._lock = threading.RLock()
        self._procs: dict[str, subprocess.Popen] = {}
        self._trees: dict[str, _ProcessTree] = {}

    # ---- files -------------------------------------------------------------------------------------------------
    def _path(self, job_id: str, suffix: str = ".json") -> Path:
        if not job_id.isalnum() or len(job_id) > 32:
            raise KeyError(job_id)
        return self.dir / f"{job_id}{suffix}"

    def _load(self, job_id: str) -> dict | None:
        try:
            rec = json.loads(self._path(job_id).read_text(encoding="utf-8"))
        except (OSError, ValueError, KeyError):
            return None
        return rec if isinstance(rec, dict) and rec.get("id") == job_id else None

    def _save(self, rec: dict) -> None:
        path = self._path(rec["id"])
        _atomic_write(path, json.dumps(rec, ensure_ascii=False))
        restrict_to_owner(path)

    # ---- state -------------------------------------------------------------------------------------------------
    def _exit_code(self, job_id: str) -> int | None:
        try:
            return int(self._path(job_id, ".exit").read_text(encoding="ascii").strip())
        except (OSError, ValueError):
            return None

    def _finish(self, rec: dict, status: str, exit_code: int | None, reason: str = "") -> None:
        rec.update(status=status, exit_code=exit_code, ended=self.clock(), reason=reason)
        self._save(rec)

    def _refresh(self, rec: dict) -> dict:
        """Bring a running record up to date. Never starts anything."""
        if rec.get("status") != "running":
            return rec
        jid = rec["id"]
        proc = self._procs.get(jid)
        if proc is not None:
            proc.poll()                                             # reaps the supervisor when it has ended
        code = self._exit_code(jid)
        if code is not None:
            self._finish(rec, "done" if code == 0 else "failed", code)
        elif rec.get("identity") is None or process_identity(rec["pid"]) != rec["identity"]:
            code = self._exit_code(jid)                             # it may have ended between the two looks
            if code is not None:
                self._finish(rec, "done" if code == 0 else "failed", code)
            else:
                self._finish(rec, "lost", None, "the process is gone and left no exit code")
        elif self.clock() - float(rec["started"]) > self.lifetime:
            self._kill(rec)
            self._finish(rec, "failed", None, "stopped: the lifetime limit was reached")
        if rec["status"] != "running":
            self._release(jid)
        return rec

    def _release(self, jid: str) -> None:
        """Let go of what this manager holds for a job that is over: reap the supervisor, close the tree handle."""
        proc = self._procs.pop(jid, None)
        if proc is not None:
            with contextlib.suppress(Exception):
                proc.wait(timeout=5)
        if tree := self._trees.pop(jid, None):
            tree.close()

    def _kill(self, rec: dict) -> None:
        tree = self._trees.get(rec["id"])
        if tree is not None:                                        # started by this manager: its own tree handle
            tree.kill()
        elif os.name == "nt":                                       # after a restart: no handle, so ask Windows for the tree
            subprocess.run(["taskkill", "/PID", str(rec["pid"]), "/T", "/F"], capture_output=True, timeout=20)
        else:
            with contextlib.suppress(OSError):
                os.killpg(rec["pid"], 9)                            # the supervisor leads its own session
            with contextlib.suppress(OSError):
                os.kill(rec["pid"], 9)

    # ---- public ------------------------------------------------------------------------------------------------
    def running(self) -> int:
        return sum(1 for r in self._all() if self._refresh(r)["status"] == "running")

    def _all(self) -> list[dict]:
        out = []
        for p in sorted(self.dir.glob("*.json")) if self.dir.exists() else []:
            rec = self._load(p.stem)
            if rec:
                out.append(rec)
        return out

    def start(self, argv, task_key: str = "", readonly: bool | None = None) -> str:
        """Start `argv` if the policy allows it. Raises PermissionError (refused) or RuntimeError (too many jobs)."""
        exe_argv, env, rule = self.policy.prepare(argv, readonly)
        with self._lock:
            self.dir.mkdir(parents=True, exist_ok=True)
            if self.running() >= self.max_jobs:
                raise RuntimeError(f"too many jobs are running ({self.max_jobs}); wait for one to end or cancel it")
            jid = secrets.token_hex(6)
            out_path = self._path(jid, ".out")
            out_path.touch()
            restrict_to_owner(out_path)
            kw = {"start_new_session": True} if os.name != "nt" else {"creationflags": 0x00000200}   # CREATE_NEW_PROCESS_GROUP
            proc = subprocess.Popen([sys.executable, "-I", str(RUNNER), str(out_path), str(self._path(jid, ".exit")),
                                     str(self.max_output), *exe_argv],
                                    shell=False, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL, env=env, cwd=str(self.dir), **kw)
            self._procs[jid] = proc
            self._trees[jid] = _ProcessTree(proc.pid)
            rec = {"id": jid, "task_key": str(task_key), "argv": list(argv), "readonly": rule.readonly, "pid": proc.pid,
                   "identity": process_identity(proc.pid), "started": self.clock(), "status": "running",
                   "exit_code": None, "ended": None, "reason": "", "seen": False}
            self._save(rec)
            return jid

    def status(self, job_id: str, task_key: str | None = None, mark_seen: bool = False) -> dict | None:
        """The record (refreshed), or None. With `task_key`, only that task's own jobs. mark_seen: the reader has now
        looked at a finished job, so it will not wake a waiting task later."""
        with self._lock:
            rec = self._load(job_id) if job_id.isalnum() else None
            if rec is None or (task_key is not None and rec["task_key"] != str(task_key)):
                return None
            rec = self._refresh(rec)
            if mark_seen and rec["status"] in FINISHED and not rec.get("seen"):
                rec["seen"] = True
                self._save(rec)
            return rec

    def output(self, job_id: str, task_key: str | None = None, tail_lines: int = 40) -> str | None:
        rec = self.status(job_id, task_key)
        if rec is None:
            return None
        try:
            with open(self._path(job_id, ".out"), "rb") as f:
                f.seek(0, os.SEEK_END)
                f.seek(max(0, f.tell() - 256 * 1024))
                data = f.read().decode("utf-8", "replace")
        except OSError:
            data = ""
        text = "\n".join(data.splitlines()[-max(1, int(tail_lines)):])
        if len(text) > OUTPUT_CHARS:
            text = "[... cut ...]\n" + text[-OUTPUT_CHARS:]
        return redact(text)

    def cancel(self, job_id: str, task_key: str | None = None) -> bool:
        """Stop a running job (its whole process tree). False if there is no such running job."""
        with self._lock:
            rec = self.status(job_id, task_key)
            if rec is None or rec["status"] != "running":
                return False
            rec.update(status="cancelled", ended=self.clock(), reason="cancelled on request")
            self._save(rec)                                         # first: the supervisor's late exit file must not win
            self._kill(rec)
            self._release(job_id)
            return True

    def pop_finished(self, task_key: str) -> list[dict]:
        """Jobs of this task that have ended and that the task has not looked at. Each is handed out once."""
        out = []
        with self._lock:
            for rec in self._all():
                if rec["task_key"] != str(task_key) or rec.get("seen"):
                    continue
                rec = self._refresh(rec)
                if rec["status"] in FINISHED:
                    rec["seen"] = True
                    self._save(rec)
                    out.append(rec)
        return out


def _describe(rec: dict) -> str:
    state = rec["status"] + (f", exit code {rec['exit_code']}" if rec.get("exit_code") is not None else "")
    note = f" ({rec['reason']})" if rec.get("reason") else ""
    return f"job {rec['id']}: {state}{note}; command: {' '.join(rec['argv'])[:200]}"


def job_tools(jobs: JobManager, task_key: str = "") -> list[ToolSpec]:
    """Tools bound to one task: job_start (needs approval) / job_start_read, job_status, job_output, job_cancel."""
    argv_schema = {"type": "object", "properties": {"argv": {"type": "array", "items": {"type": "string"}, "minItems": 1,
                                                            "maxItems": jobs.policy.max_args}},
                   "required": ["argv"], "additionalProperties": False}
    id_schema = {"type": "object", "properties": {"job_id": {"type": "string", "pattern": "^[0-9a-f]{12}$"}},
                 "required": ["job_id"], "additionalProperties": False}
    tools: list[ToolSpec] = []

    def start(readonly: bool):
        def fn(argv):
            return f"started job {jobs.start(argv, task_key, readonly)}; check it with job_status, read it with job_output"
        return fn

    def status(job_id):
        rec = jobs.status(job_id, task_key, mark_seen=True)
        return _describe(rec) if rec else f"no job {job_id} in this task"

    def output(job_id, tail_lines=40):
        text = jobs.output(job_id, task_key, tail_lines)
        return f"[last {tail_lines} lines]\n{text}" if text is not None else f"no job {job_id} in this task"

    def cancel(job_id):
        return f"job {job_id} stopped" if jobs.cancel(job_id, task_key) else f"no running job {job_id} in this task"
    pol = jobs.policy
    if any(not r.readonly for r in pol.rules):
        tools.append(ToolSpec("job_start", START_TEXT, argv_schema, start(False), readonly=False, kind="exec"))
    if any(r.readonly for r in pol.rules):
        tools.append(ToolSpec("job_start_read", START_READ_TEXT, argv_schema, start(True), kind="read"))
    tools += [
        ToolSpec("job_status", STATUS_TEXT, id_schema, status, kind="read"),
        ToolSpec("job_output", OUTPUT_TEXT,
                 {"type": "object", "properties": {**id_schema["properties"],
                                                   "tail_lines": {"type": "integer", "minimum": 1, "maximum": 200}},
                  "required": ["job_id"], "additionalProperties": False}, output, kind="read"),
        ToolSpec("job_cancel", CANCEL_TEXT, id_schema, cancel, readonly=False, kind="write"),
    ]
    return tools
