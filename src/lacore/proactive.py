"""Acting without being asked: schedules, watches on changing state, and suggestions that wait for consent.

The host owns the clock thread (call `Scheduler.tick()` from its own loop, or use `run_forever`). Rules:
  * at most one run per job at a time; a slot is advanced BEFORE the job runs, so a crash cannot replay it;
  * slots missed while the process was down are skipped, not replayed in a burst;
  * every job has a run limit and is paused after repeated failures;
  * quiet hours hold back messages, not work: held messages are delivered after the quiet period;
  * a model with nothing to report answers NO_REPLY and nobody is bothered;
  * the agent may suggest a new recurring job but never creates one itself.
"""
from __future__ import annotations

import hashlib
import json
import re
import sys
import threading
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

from .memory import _atomic_write, _lock_for
from .redact import redact

SILENT = "NO_REPLY"
_SILENT_EDGE = re.compile(r"^[\s*_`>#<\[\]/-]*(?:NO_REPLY|HEARTBEAT_OK)[\s*_`.!<\[\]/-]*|[\s*_`>(\[-]*(?:NO_REPLY|HEARTBEAT_OK)[\s*_`.!)\]-]*$")
HEARTBEAT_PROMPT = (
    "Scheduled check. Look at what you were asked to watch, using your tools. Report only something the user would "
    "want to be interrupted for: new, important and supported by what you just saw. Do not repeat an earlier report. "
    f"If there is nothing, reply exactly {SILENT}.")


def silent(reply: str, ack_chars: int = 12) -> bool:
    """True when the reply means "nothing to say": the token, optionally with a very short acknowledgement."""
    text = (reply or "").strip()
    if not text:
        return True
    rest, n = _SILENT_EDGE.subn("", text)
    rest = rest.strip()
    # Only a very short acknowledgement may sit next to the token. Anything longer, or with "!" or digits in it,
    # might be a warning ("NO_REPLY - db01 is down"), and a wrongly delivered message costs less than a lost alarm.
    return n > 0 and len(rest) <= ack_chars and len(rest.split()) <= 2 and not re.search(r"[0-9!]", rest)


def in_quiet_hours(now: float, start: str, end: str, utc_offset_minutes: int = 540) -> bool:
    """start/end are "HH:MM" local to the given offset (default Korea, +09:00); a window may cross midnight."""
    local = datetime.fromtimestamp(now, timezone(timedelta(minutes=utc_offset_minutes)))
    cur = local.hour * 60 + local.minute

    def mins(v: str) -> int:
        h, m = v.split(":")
        return int(h) * 60 + int(m)
    a, b = mins(start), mins(end)
    if a == b:
        return False
    return a <= cur < b if a < b else cur >= a or cur < b


@dataclass
class Job:
    id: str
    every_seconds: float = 0.0          # 0 = run once at next_at
    next_at: float = 0.0
    max_runs: int = 0                   # 0 = unlimited (only for repeating jobs)
    runs: int = 0
    failures: int = 0
    enabled: bool = True
    note: str = ""


class Scheduler:
    def __init__(self, state_path, clock: Callable[[], float] = time.time, max_failures: int = 3,
                 min_interval: float = 60.0, quiet: tuple[str, str] | None = None, utc_offset_minutes: int = 540,
                 deliver: Callable[[str, str], None] | None = None):
        self.path, self.clock = Path(state_path), clock
        self.max_failures, self.min_interval = max_failures, min_interval
        self.quiet, self.offset, self.deliver = quiet, utc_offset_minutes, deliver
        self._fns: dict[str, Callable[[], "str | None"]] = {}
        self._running: set[str] = set()
        self._lock = _lock_for(self.path)

    def _load(self) -> dict:
        if not self.path.exists():
            return {"jobs": {}, "held": []}
        data = json.loads(self.path.read_text("utf-8"))
        return {"jobs": data.get("jobs", {}), "held": data.get("held", [])}

    def _save(self, data: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write(self.path, json.dumps(data, ensure_ascii=False, indent=1))

    def add(self, job_id: str, fn: Callable[[], "str | None"], *, every: float = 0.0, at: float | None = None,
            max_runs: int = 0, note: str = "") -> None:
        """Register a job. Calling again after a restart keeps its saved schedule and counters."""
        if every and every < self.min_interval:
            raise ValueError(f"the shortest interval is {self.min_interval:g} seconds")
        if not every and at is None:
            raise ValueError("give every= or at=")
        self._fns[job_id] = fn
        with self._lock:
            data = self._load()
            old = data["jobs"].get(job_id)
            if old is None or old.get("every_seconds") != every:
                data["jobs"][job_id] = asdict(Job(job_id, every, at if at is not None else self.clock() + every,
                                                  max_runs if every else 1, note=note))
                self._save(data)

    def set_enabled(self, job_id: str, enabled: bool) -> None:
        with self._lock:
            data = self._load()
            data["jobs"][job_id].update(enabled=enabled, failures=0)
            self._save(data)

    def jobs(self) -> list[dict]:
        with self._lock:
            return list(self._load()["jobs"].values())

    def tick(self, release: bool = True) -> list[tuple[str, str]]:
        """Run what is due; returns [(job_id, message)] for messages released now.
        release=False leaves held messages in the store (for a loop that has nowhere to deliver them)."""
        now = self.clock()
        due = []
        with self._lock:
            data = self._load()
            for jid, j in data["jobs"].items():
                if jid not in self._fns or not j["enabled"] or j["next_at"] > now or jid in self._running:
                    continue
                j["runs"] += 1
                if j["every_seconds"]:
                    missed = int((now - j["next_at"]) // j["every_seconds"]) + 1
                    j["next_at"] += missed * j["every_seconds"]
                if not j["every_seconds"] or (j["max_runs"] and j["runs"] >= j["max_runs"]):
                    j["enabled"] = False
                due.append(jid)
                self._running.add(jid)
            try:
                if due:
                    self._save(data)
            except BaseException:
                for jid in due:                          # claimed but never run: do not wedge the job
                    self._running.discard(jid)
                raise
        try:
            self._run_due(due)
        finally:
            for jid in due:                              # an error in the bookkeeping must not skip a job forever
                self._running.discard(jid)
        if not release:
            return []
        return self._release(now)

    def held(self) -> list[tuple[str, str]]:
        """Messages waiting to be delivered (what tick(release=False) leaves in the store)."""
        with self._lock:
            return [tuple(m) for m in self._load()["held"]]

    def _run_due(self, due: list[str]) -> None:
        first_error: BaseException | None = None
        for jid in due:
            try:
                self._run_one(jid)
            except Exception as e:                       # one job's bookkeeping must not skip the others
                first_error = first_error or e
        if first_error is not None:
            raise first_error

    def _run_one(self, jid: str) -> None:
        failed, reply = False, None
        try:
            reply = self._fns[jid]()
        except Exception as e:
            failed, reply = True, f"scheduled job failed: {type(e).__name__}"
        finally:
            self._running.discard(jid)
        with self._lock:
            data = self._load()
            j = data["jobs"].get(jid)
            if j is None:
                return
            j["failures"] = j["failures"] + 1 if failed else 0
            if failed and j["failures"] >= self.max_failures:
                j["enabled"] = False
                reply = f"scheduled job paused after {j['failures']} failures in a row"
            elif failed:
                reply = None                          # one hiccup is not worth an interruption
            if reply is not None and not silent(str(reply)):
                data["held"].append([jid, redact(str(reply))[:4000]])
                data["held"] = data["held"][-100:]
            self._save(data)

    def _release(self, now: float) -> list[tuple[str, str]]:
        messages: list[tuple[str, str]] = []
        if not (self.quiet and in_quiet_hours(now, *self.quiet, utc_offset_minutes=self.offset)):
            with self._lock:
                data = self._load()
                messages = [tuple(m) for m in data["held"]]
                if messages:
                    data["held"] = []
                    self._save(data)
            for jid, text in messages:
                if self.deliver:
                    try:
                        self.deliver(jid, text)
                    except Exception:
                        with self._lock:                  # keep what could not be delivered
                            data = self._load()
                            data["held"].append([jid, text])
                            self._save(data)
        return messages

    def run_forever(self, stop: threading.Event, interval: float = 5.0,
                    on_error: Callable[[BaseException], None] | None = None) -> None:
        delay, failing = interval, None
        while not stop.is_set():
            try:
                self.tick(release=self.deliver is not None)   # without a deliver hook, keep held messages
                delay, failing = interval, None
            except Exception as e:                       # a corrupt file or a locked replace must not kill the loop
                delay = min(max(delay, interval) * 2, max(300.0, interval))
                try:
                    if on_error is not None:
                        on_error(e)
                    elif failing is None:                # say it once per streak instead of failing silently forever
                        print(f"scheduler: tick failed ({type(e).__name__}); retrying with backoff", file=sys.stderr)
                except Exception:
                    pass
                failing = e
            stop.wait(delay)


class Watcher:
    """Turns "has it changed?" into a job: `read()` returns {key: state}; `report(changes)` words the message
    (for example by asking a model). Nothing is reported for the first reading, which only sets the baseline."""

    def __init__(self, state_path, read: Callable[[], dict], report: Callable[[dict], "str | None"]):
        self.path, self.read, self.report = Path(state_path), read, report

    def __call__(self) -> "str | None":
        values = {str(k): v for k, v in self.read().items()}
        current = {k: hashlib.sha256(json.dumps(v, sort_keys=True, default=str).encode()).hexdigest()
                   for k, v in values.items()}
        old = json.loads(self.path.read_text("utf-8")) if self.path.exists() else None
        reply = None
        if old is not None:
            changes = {"added": {k: values[k] for k in current if k not in old},
                       "changed": {k: values[k] for k in current if k in old and old[k] != current[k]},
                       "removed": [k for k in old if k not in current]}
            if any(changes.values()):
                reply = self.report(changes)              # an exception here keeps the old baseline: retried next time
        self.path.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write(self.path, json.dumps(current))
        return reply


class Suggestions:
    """Ideas for recurring work. They only ever become jobs when a person accepts them."""

    def __init__(self, path, max_pending: int = 5):
        self.path, self.max_pending = Path(path), max_pending
        self._lock = _lock_for(self.path)

    def _load(self) -> list[dict]:
        return json.loads(self.path.read_text("utf-8")) if self.path.exists() else []

    def offer(self, key: str, title: str, detail: str = "") -> bool:
        """False when already suggested (even if declined) or when the queue is full."""
        with self._lock:
            rows = self._load()
            if any(r["key"] == key for r in rows) or sum(r["state"] == "pending" for r in rows) >= self.max_pending:
                return False
            rows.append({"key": key[:120], "title": redact(title)[:200], "detail": redact(detail)[:1000], "state": "pending"})
            self.path.parent.mkdir(parents=True, exist_ok=True)
            _atomic_write(self.path, json.dumps(rows, ensure_ascii=False, indent=1))
            return True

    def pending(self) -> list[dict]:
        with self._lock:
            return [r for r in self._load() if r["state"] == "pending"]

    def decide(self, key: str, accept: bool) -> dict:
        with self._lock:
            rows = self._load()
            row = next(r for r in rows if r["key"] == key and r["state"] == "pending")
            row["state"] = "accepted" if accept else "declined"
            _atomic_write(self.path, json.dumps(rows, ensure_ascii=False, indent=1))
            return row
