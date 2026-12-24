"""Long-running commands for an agent: start one, go do something else (or wait), come back when it has ended.

`JobManager` starts a command that `commands.CommandPolicy` allows, under a small supervisor (`_jobrunner.py`) that
keeps the output in a size-capped file and writes the exit code when the command ends. Every job is a JSON file
under `directory/jobs`, so a restarted host still knows what it started:

  running   the process (checked by pid AND its start time, so a reused pid is not mistaken for it) is still there
  done      exit code 0                       failed    exit code other than 0, or the lifetime limit was reached
  cancelled stopped on request               lost      the process is gone and left no exit code: the result is
            unknown, so it is never started again

A job is never started a second time by this module, whatever state a restart finds it in.

Stopping: a job is recorded as cancelled only when its supervisor is seen to be gone. If it is still there the job stays
`running` (that is what it is), the reason says the stop is not confirmed, its time limit still applies and the cancel
can be asked for again. If the supervisor is gone but stopping what it started reported an error, the job is `lost`.
The request itself is saved before the stop is tried (`cancel_requested`, the time of the request; the status stays
`running`), so it is still known when the host dies half-way; a job that then ends in another way says so in its reason.

Output that could not be saved (a full disk) is dropped: the command, its time limit and its exit code are not affected,
and the reason and `output` say that something is missing.

Time limit: `lifetime` (seconds, default 24 h) is a constructor argument of `JobManager`; no settings file changes it.
The supervisor enforces it itself, from the moment it starts, whether or not anyone asks about the job. (A rule's
`CommandRule.max_runtime` is the limit of a command that runs to its end inside one call; it is not used for jobs.)

Work folder: every job runs in a folder of its own made with `tempfile.mkdtemp` (owner only), outside the state folder.
When the job ends an empty folder is removed (tried for up to `commands.CLEAN_WAIT` seconds, because Windows keeps the folder
of a process that was just stopped in use for a moment); one that still holds files is kept and its location and file count are
written to the job record (`leftover`). One without files that could not be removed (in use, or it holds empty
subfolders) is recorded as `busy`. Nothing is removed silently: both kinds go only through `clean_workdir`, and are recorded
as removed only when they are really gone. `kept_folders` says how many there are and how much they hold.
A path-shaped argument that points into the jobs
folder is refused at start. That is a check on arguments, not a sandbox: an allowed program that builds a path itself
is not stopped by it.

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
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Callable

from .commands import CommandPolicy, until_gone
from .memory import _atomic_write, _lock_for, restrict_to_owner
from .redact import redact
from .tools import TREE_KILLED, TREE_REACHED, TREE_UNSURE, ToolSpec, _ProcessTree, _taskkill

RUNNER = Path(__file__).resolve().with_name("_jobrunner.py")     # a Path, not a str: it is not model-visible text
OUTPUT_CHARS = 6000
FINISHED = ("done", "failed", "cancelled", "lost")
CANCEL_UNSURE = f"cancel requested; {TREE_UNSURE}"
OUTPUT_PARTIAL = "some of its output could not be saved and is missing"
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


def _resume_process(proc: subprocess.Popen) -> bool:
    """Let a process that was created suspended run (Windows). False: it is still suspended."""
    import ctypes
    from ctypes import wintypes
    nt = ctypes.WinDLL("ntdll")
    nt.NtResumeProcess.argtypes = [wintypes.HANDLE]
    nt.NtResumeProcess.restype = ctypes.c_long
    return nt.NtResumeProcess(int(proc._handle)) >= 0               # NTSTATUS: negative is a failure


def _measure(path: str) -> "tuple[int, int, int]":
    """(files, their bytes, entries that could not be looked at) under a folder, as it is now. Links are not followed; a
    link to a folder is not a file. Bytes are the files' lengths, not what they take on the disk."""
    files = size = unreadable = 0
    todo = [path]
    while todo:
        try:
            with os.scandir(todo.pop()) as it:
                names = [e.path for e in it]
        except OSError:
            unreadable += 1
            continue
        for name in names:
            try:
                st = os.lstat(name)
            except OSError:
                unreadable += 1
                continue
            link = stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)
            if not link and stat.S_ISDIR(st.st_mode):
                todo.append(name)
            elif not (link and os.path.isdir(name)):
                files, size = files + 1, size + st.st_size
    return files, size, unreadable


class JobManager:
    def __init__(self, directory, policy: CommandPolicy, max_jobs: int = 4, lifetime: float = 24 * 3600,
                 max_output: int = 8 << 20, clock: Callable[[], float] = time.time, workdir_root=None):
        self.dir = Path(directory) / "jobs"
        self.workdir_root = None if workdir_root is None else str(workdir_root)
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
        asked = "cancel requested" if rec.get("cancel_requested") and status != "cancelled" else ""     # it ended after that, or by it
        partial = OUTPUT_PARTIAL if self._path(rec["id"], ".partial").exists() else ""
        rec.update(status=status, exit_code=exit_code, ended=self.clock(), reason="; ".join(x for x in (asked, reason, partial) if x))
        self._save(rec)

    def _finish_with_code(self, rec: dict, code: int) -> None:
        if self._path(rec["id"], ".timeout").exists():              # the supervisor stopped it at the time limit
            self._finish(rec, "failed", None, "stopped: the lifetime limit was reached")
        else:
            self._finish(rec, "done" if code == 0 else "failed", code)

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
            self._finish_with_code(rec, code)
        elif rec.get("identity") is None or process_identity(rec["pid"]) != rec["identity"]:
            code = self._exit_code(jid)                             # it may have ended between the two looks
            if code is not None:
                self._finish_with_code(rec, code)
            else:
                self._finish(rec, "lost", None, "the process is gone and left no exit code")
        elif self.clock() - float(rec["started"]) > self.lifetime:
            how, gone = self._stop(rec)
            if gone:
                self._finish(rec, "failed", None, "stopped: the lifetime limit was reached" if how == TREE_KILLED
                             else f"the lifetime limit was reached; {how}")
            else:                                                   # still there: say so, and try again at the next look
                rec["reason"] = f"the lifetime limit was reached; {how}"
                self._save(rec)
        if rec["status"] != "running":
            self._settle_workdir(rec)
            self._save(rec)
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

    def _kill(self, rec: dict) -> str:
        """Stop the job's process tree; says how sure that is (see tools._ProcessTree.kill)."""
        tree = self._trees.get(rec["id"])
        if tree is not None:                                        # started by this manager: its own tree handle
            return tree.kill()
        if os.name == "nt":                                         # after a restart: no handle, so ask Windows for the tree
            return _taskkill(rec["pid"])
        how = TREE_KILLED
        try:
            os.killpg(rec["pid"], 9)                                # the supervisor leads its own session
        except OSError:
            how = TREE_UNSURE                                       # no such group, or not ours: only the process itself
        with contextlib.suppress(OSError):
            os.kill(rec["pid"], 9)
        return how

    def _stop(self, rec: dict, wait: float = 5.0) -> "tuple[str, bool]":
        """(how sure the stop is, the supervisor is gone). A supervisor that survives is left alone on purpose: it is
        what still enforces the job's time limit."""
        how, proc = self._kill(rec), self._procs.get(rec["id"])
        end = time.monotonic() + wait
        while True:
            if proc is not None:
                proc.poll()                                         # reaps it, so that it does not look alive
            if process_identity(rec["pid"]) != rec["identity"]:
                return how, True
            if time.monotonic() >= end:
                return TREE_UNSURE, False
            time.sleep(0.02)

    # ---- work folder -------------------------------------------------------------------------------------------
    def _screen_args(self, argv, workdir: str) -> None:
        """Refuse a path-shaped argument (or the value of `--x=value`) that points into the jobs folder, whatever the
        way it is written: absolute, relative to the job's folder, with `..`, or through a link."""
        guard = os.path.normcase(os.path.realpath(self.dir))
        for arg in list(argv)[1:]:
            parts = [arg]
            if "=" in arg:
                parts.append(arg.split("=", 1)[1])
            for part in parts:
                if not part or not (os.sep in part or "/" in part or "\\" in part or part == ".." or os.path.isabs(part)):
                    continue                                        # not shaped like a path: "--level=3", "1.5", "-v"
                target = os.path.normcase(os.path.realpath(os.path.join(workdir, part)))
                try:
                    inside = os.path.commonpath([target, guard]) == guard
                except ValueError:                                  # another drive
                    inside = False
                if inside:
                    raise PermissionError("an argument points into the folder where the job files are kept")

    def _make_workdir(self, jid: str) -> str:
        path = tempfile.mkdtemp(prefix=f"lacore-job-{jid}-", dir=self.workdir_root)     # mode 0700 on POSIX
        if os.name == "nt" and os.environ.get("USERNAME"):          # owner only, and what the job creates inside inherits it
            with contextlib.suppress(Exception):
                subprocess.run(["icacls", path, "/inheritance:r", "/grant:r", f"{os.environ['USERNAME']}:(OI)(CI)F"],
                               capture_output=True, timeout=15, check=False)
        return path

    def _settle_workdir(self, rec: dict) -> None:
        """When a job is over: remove its folder if it is empty; keep it, and say where and how many files, if not."""
        path = rec.get("workdir")
        if not path or rec.get("workdir_state"):
            return
        try:
            names = os.listdir(path)
        except OSError:
            rec["workdir_state"] = "gone"
            return
        if not names and until_gone(lambda: os.rmdir(path), path):  # a command that was just stopped holds it for a moment
            rec["workdir_state"] = "removed"
            return
        count = sum(len(f) for _, _, f in os.walk(path))
        rec["workdir_state"] = "kept" if count else "busy"
        rec["leftover"] = {"path": path, "files": count}

    def clean_workdir(self, job_id: str, task_key: str | None = None) -> bool:
        """Remove the work folder (`kept` or `busy`) of a finished job, on request. The record says what was removed. False:
        there is nothing to remove, or something in it could not be removed - then its state stays and it can be asked
        for again."""
        with self._lock:
            rec = self.status(job_id, task_key)
            if rec is None or rec["status"] not in FINISHED or rec.get("workdir_state") not in ("kept", "busy"):
                return False
            left = rec.get("leftover") or {}
            path = left.get("path", "")
            before = sum(len(f) for _, _, f in os.walk(path))       # counted now: files may have come after the job ended
            until_gone(lambda: shutil.rmtree(path, ignore_errors=True), path)
            still_there = os.path.lexists(path)
            files = sum(len(f) for _, _, f in os.walk(path)) if still_there else 0
            removed = left.get("removed_files", 0) + max(0, before - files)
            rec["leftover"] = {"path": path, "files": files, "removed_files": removed}
            if not still_there:
                rec["workdir_state"] = "removed"
            self._save(rec)
            return not still_there

    def kept_folders(self, task_key: str | None = None) -> dict:
        """The work folders of finished jobs that are still on the disk, measured now; removes nothing. Both kinds count:
        `kept` (files were left in it) and `busy` (no files, but not removed: in use, or it holds empty subfolders). With
        `task_key`, only that task's.

        folders, busy (of those), files, bytes; unreadable: entries that could not be looked at - when it is not 0 the totals
        are a lower bound; gone: folders the records still name but that are no longer there (not in the totals);
        jobs: [{id, state, path, files, bytes, unreadable}], the largest first."""
        with self._lock:
            recs = [self._refresh(r) for r in self._all() if task_key is None or r["task_key"] == str(task_key)]
        rows, gone = [], 0
        for rec in recs:                                            # without the lock: a large folder takes a while
            if rec.get("workdir_state") not in ("kept", "busy"):
                continue
            path = (rec.get("leftover") or {}).get("path") or rec["workdir"]
            if not os.path.lexists(path):
                gone += 1
                continue
            files, size, unreadable = _measure(path)
            rows.append({"id": rec["id"], "state": rec["workdir_state"], "path": path, "files": files, "bytes": size,
                         "unreadable": unreadable})
        rows.sort(key=lambda r: (-r["bytes"], r["id"]))
        return {"folders": len(rows), "busy": sum(r["state"] == "busy" for r in rows), "files": sum(r["files"] for r in rows),
                "bytes": sum(r["bytes"] for r in rows), "unreadable": sum(r["unreadable"] for r in rows), "gone": gone, "jobs": rows}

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
            workdir = self._make_workdir(jid)
            try:
                self._screen_args(argv, workdir)
            except PermissionError:
                shutil.rmtree(workdir, ignore_errors=True)
                raise
            out_path = self._path(jid, ".out")
            out_path.touch()
            restrict_to_owner(out_path)
            # Windows: the supervisor is created suspended, put into the host's job object, then resumed, so that
            # nothing it starts can be missed by the job object.
            kw = ({"start_new_session": True} if os.name != "nt" else {"creationflags": 0x00000200 | 0x00000004})
            proc = tree = None
            try:
                proc = subprocess.Popen([sys.executable, "-I", str(RUNNER), str(out_path), str(self._path(jid, ".exit")),
                                         str(self.max_output), f"{self.lifetime:.3f}", workdir, *exe_argv],
                                        shell=False, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                        stderr=subprocess.DEVNULL, env=env, cwd=str(self.dir), **kw)
                tree = _ProcessTree(proc.pid)
                if os.name == "nt" and not _resume_process(proc):
                    raise RuntimeError("could not start the job: its supervisor could not be resumed")
            except BaseException:
                if proc is not None:                                # still suspended or unaccounted for: end it
                    proc.kill()
                    with contextlib.suppress(Exception):
                        proc.wait(timeout=5)
                if tree is not None:
                    tree.close()
                shutil.rmtree(workdir, ignore_errors=True)
                out_path.unlink(missing_ok=True)
                raise
            self._procs[jid] = proc
            self._trees[jid] = tree
            rec = {"id": jid, "task_key": str(task_key), "argv": list(argv), "readonly": rule.readonly, "pid": proc.pid,
                   "identity": process_identity(proc.pid), "started": self.clock(), "status": "running",
                   "exit_code": None, "ended": None, "reason": "", "seen": False,
                   "workdir": workdir, "deadline": self.clock() + self.lifetime}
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
        if self._path(job_id, ".partial").exists():
            text = f"[{OUTPUT_PARTIAL}]\n{text}"
        return redact(text)

    def cancel(self, job_id: str, task_key: str | None = None) -> bool:
        """Stop a running job (its whole process tree). False if there is no such running job, or if the stop could not
        be confirmed; the record's status and reason then say which (see the module text)."""
        with self._lock:
            rec = self.status(job_id, task_key)
            if rec is None or rec["status"] != "running":
                return False
            rec["cancel_requested"], rec["reason"] = self.clock(), "cancel requested"
            with contextlib.suppress(OSError):                      # a full disk must not stand in the way of the stop
                self._save(rec)
            how, gone = self._stop(rec)
            if not gone:
                rec["reason"] = CANCEL_UNSURE
                self._save(rec)
                return False
            if how == TREE_UNSURE:
                self._finish(rec, "lost", None, TREE_UNSURE)
            else:                                                   # a late exit file changes nothing: the record is final
                self._finish(rec, "cancelled", None, "cancelled on request" + (f"; {how}" if how == TREE_REACHED else ""))
            self._release(job_id)
            self._settle_workdir(rec)
            self._save(rec)
            return rec["status"] == "cancelled"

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
    left = rec.get("leftover") or {}
    if left.get("files"):
        note += f" [{left['files']} file(s) left in {left['path']}]"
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
        stopped = jobs.cancel(job_id, task_key)
        rec = jobs.status(job_id, task_key)
        if stopped:
            return f"job {job_id} stopped" + (f" ({TREE_REACHED})" if TREE_REACHED in rec["reason"] else "")
        if rec and rec["reason"].startswith(CANCEL_UNSURE):                  # an error, but one after which asking again is right
            raise RuntimeError(f"job {job_id}: {CANCEL_UNSURE}; its status is {rec['status']!r}")
        return f"no running job {job_id} in this task"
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
