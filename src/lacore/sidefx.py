"""Side-effect ledger: never run a possibly-already-done write twice.

A tool that changes the outside world (send, write, delete, pay ...) is recorded as IN_FLIGHT *before* it is
called and as DONE or FAILED after. If the process dies, or the tool raises TimeoutError or an error marked
outcome_unknown (any other exception counts as FAILED, so a tool that loses its connection must mark it) while the
request may already have reached the other side, the entry is UNKNOWN. While an UNKNOWN entry exists, the same
call (same tool, same arguments) is refused until a person reconciles it ("it happened" / "it did not").
Reads are never recorded. The model cannot clear an entry: only `reconcile()` can, and that is host code.

A call is also refused while an identical one is still running, and every write is refused while the file holds a
line that cannot be read (it might be the record that blocks the next call): see damaged() and accept_damage().

Honest limits: the guard key is tool + canonical arguments, so a call with slightly different arguments is a
different call, and two identical calls that are meant to run at the same time cannot both run; an IN_FLIGHT line
left by an older process is treated as UNKNOWN (it cannot be proven finished); the file is append-only (only a half-written last line is cut off) JSON lines,
fsynced per record, and is not safe for several writer processes at once.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import threading
import time
import uuid
from pathlib import Path

from .memory import _lock_for
from .redact import redact

IN_FLIGHT, DONE, FAILED, UNKNOWN, CLEARED = "in_flight", "done", "failed", "unknown", "cleared"
_PROC = uuid.uuid4().hex[:8]        # one per process, so a second ledger object does not mistake a running call for a dead one
_LOST: dict[str, dict[str, str]] = {}   # per file: outcomes whose record could not be written, shared by every object


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:24]


def _printable(text: str) -> str:
    return text.encode("utf-8", "backslashreplace").decode("utf-8")   # a lone surrogate breaks the alert


def guard_key(tool: str, args: dict) -> str:
    try:
        body = json.dumps(args, sort_keys=True, ensure_ascii=True, default=str)
    except (TypeError, ValueError, RecursionError):
        body = repr(args)
    return hashlib.sha256(f"{tool}\0{body}".encode("utf-8", "replace")).hexdigest()[:24]


class SideEffectLedger:
    def __init__(self, path):
        self.path = Path(path)
        self._lock = _lock_for(self.path)
        self._proc = _PROC                            # tells this process's in-flight entries from an older one's
        self._cached_bad: list[int] = []               # damaged lines of the cached parse
        self._lost = _LOST.setdefault(os.path.abspath(self.path), {})   # entry id -> real outcome

    # -- storage ------------------------------------------------------------
    def _drop_torn_tail(self) -> str:
        """Cut off the unterminated last piece a write that never finished has left (such a record never took effect),
        in one step, so that a crash here leaves nothing new behind. Returns what to write before the next record."""
        try:
            data = self.path.read_bytes()
        except FileNotFoundError:
            return ""
        end = data.rfind(b"\n") + 1
        if end == len(data):
            return ""
        try:
            json.loads(data[end:].decode("utf-8"))
            return "\n"                               # a whole record that only lacks its newline: keep it
        except (ValueError, RecursionError):
            os.truncate(self.path, end)
            return ""

    def _append(self, rec: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(rec, ensure_ascii=False) + "\n"
        line = self._drop_torn_tail() + line
        with open(self.path, "a", encoding="utf-8", errors="backslashreplace") as f:
            f.write(line)
            f.flush()
            os.fsync(f.fileno())                      # not on disk means not recorded: the caller must hear of it

    def _parse(self) -> tuple[dict[str, dict], list[int]]:
        """(entry id -> latest record, numbers of the damaged lines). Records are separated by "\\n" only: the other
        Unicode line breaks can appear inside a JSON string."""
        parts = self.path.read_bytes().decode("utf-8", errors="replace").split("\n")
        out: dict[str, dict] = {}
        bad: list[tuple[int, str]] = []
        known: set[str] = set()                       # damage a person has accepted ("line number:digest")
        for n, raw in enumerate(parts, 1):
            raw = raw.rstrip("\r")
            if not raw.strip():
                continue
            try:
                r = json.loads(raw)
            except (ValueError, RecursionError):
                if n < len(parts):                    # an unterminated last piece is an unfinished write: harmless
                    bad.append((n, f"{n}:{_digest(raw)}"))
                continue
            if isinstance(r, dict) and isinstance(r.get("id"), str):
                out[r["id"]] = {**out.get(r["id"], {}), **r}
            elif isinstance(r, dict) and isinstance(r.get("accepted"), list):
                known.update(x for x in r["accepted"] if isinstance(x, str))
            else:
                bad.append((n, f"{n}:{_digest(raw)}"))
        return out, [n for n, h in bad if h not in known]

    def _read(self) -> tuple[dict[str, dict], list[int]]:
        if not self.path.exists():
            out, bad = {}, []
        else:
            try:
                st = self.path.stat()
                sig = (st.st_size, st.st_mtime_ns)
            except OSError:
                sig = None
            cached = getattr(self, "_cache", None)
            if sig is not None and cached is not None and cached[0] == sig:       # the file did not change: do not parse it again
                out, bad = {k: dict(v) for k, v in cached[1].items()}, list(self._cached_bad)
            else:
                out, bad = self._parse()
                if sig is not None:
                    self._cache, self._cached_bad = (sig, {k: dict(v) for k, v in out.items()}), list(bad)
        for eid, r in out.items():
            if eid in self._lost:
                r["state"] = self._lost[eid]
            elif r.get("state") == IN_FLIGHT and r.get("proc") != self._proc:   # another process: cannot be known
                r["state"] = UNKNOWN
        return out, bad

    def _state(self) -> dict[str, dict]:
        return self._read()[0]

    # -- the three calls the registry makes ----------------------------------
    def begin(self, session: str, tool: str, args: dict) -> tuple[str | None, str]:
        """Returns (entry_id, "") to go ahead, or (None, reason) to refuse the call."""
        key = guard_key(tool, args)
        with self._lock:
            state, bad = self._read()
            if bad:
                return None, (f"refused: the side-effect ledger {self.path} has unreadable line(s) {bad[:10]}, which may "
                              "record an earlier call. Ask the user to check the file and accept_damage().")
            for r in state.values():
                if r.get("key") == key and r.get("state") == IN_FLIGHT:
                    return None, f"refused: an identical {tool} call is still running (entry {r['id']}); do not retry."
                if r.get("key") == key and r.get("state") == UNKNOWN:
                    return None, (f"refused: an earlier identical {tool} call has an unknown outcome (entry {r['id']}); "
                                  "it may already have happened. Ask the user to check and reconcile it; do not retry.")
            eid = uuid.uuid4().hex[:12]
            try:
                self._append({"id": eid, "key": key, "tool": tool, "session": session, "state": IN_FLIGHT,
                              "proc": self._proc, "t": time.time(),
                              "args": _printable(redact(json.dumps(args, ensure_ascii=False, default=str))[:300])})
            except BaseException:                     # an interrupt too: the tool will not run
                self._lost[eid] = CLEARED             # the call is not made, so a half-written record must not block it
                with contextlib.suppress(OSError):
                    self._append({"id": eid, "state": CLEARED})
                raise
            return eid, ""

    def end(self, entry_id: str, outcome: str) -> None:
        if outcome not in (DONE, FAILED, UNKNOWN):
            raise ValueError("outcome must be done, failed or unknown")
        with self._lock:
            try:
                self._append({"id": entry_id, "state": outcome, "t_end": time.time()})
            except OSError:
                self._lost[entry_id] = outcome        # this process still knows; a later one reads "unknown"
                raise

    # -- operator side --------------------------------------------------------
    def unknown(self) -> list[dict]:
        with self._lock:
            return [r for r in self._state().values() if r.get("state") == UNKNOWN]

    def reconcile(self, entry_id: str, happened: bool, note: str = "") -> None:
        """A person looked at the outside world. happened=True records DONE, False records CLEARED (safe to retry)."""
        with self._lock:
            cur = self._state().get(entry_id)
            if cur is None or cur.get("state") != UNKNOWN:
                raise KeyError(f"no unknown entry {entry_id}")
            self._append({"id": entry_id, "state": DONE if happened else CLEARED, "note": redact(note)[:300],
                          "t_reconciled": time.time()})
            self._lost.pop(entry_id, None)

    def damaged(self) -> list[int]:
        """Numbers of the lines that cannot be read. While there are any, every write is refused."""
        with self._lock:
            return self._read()[1]

    def accept_damage(self, note: str = "", lines: list[int] | None = None) -> int:
        """A person has read the damaged lines and checked the outside world. The lines stay in the file."""
        with self._lock:
            bad = set(self.damaged())
            if lines is not None:
                bad &= set(lines)                     # only what the person was shown
            if not bad:
                return 0
            parts = self.path.read_bytes().decode("utf-8", errors="replace").split("\n")
            self._append({"accepted": [f"{n}:{_digest(parts[n - 1].rstrip(chr(13)))}" for n in sorted(bad)],
                          "note": redact(note)[:300], "t": time.time()})
            return len(bad)
