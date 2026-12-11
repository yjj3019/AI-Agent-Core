"""Side-effect ledger: never run a possibly-already-done write twice.

A tool that changes the outside world (send, write, delete, pay ...) is recorded as IN_FLIGHT *before* it is
called and as DONE or FAILED after. If the process dies, or the tool times out / loses its connection while the
request may already have reached the other side, the entry is UNKNOWN. While an UNKNOWN entry exists, the same
call (same tool, same arguments) is refused until a person reconciles it ("it happened" / "it did not").
Reads are never recorded. The model cannot clear an entry: only `reconcile()` can, and that is host code.

Honest limits: the guard key is tool + canonical arguments, so a call with slightly different arguments is a
different call; an IN_FLIGHT line left by an older process is treated as UNKNOWN (it cannot be proven finished);
the file is append-only JSON lines, fsynced per record, and is not safe for several writer processes at once.
"""
from __future__ import annotations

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
        self._proc = uuid.uuid4().hex[:8]             # tells this process's in-flight entries from an older one's

    # -- storage ------------------------------------------------------------
    def _append(self, rec: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(rec, ensure_ascii=False) + "\n"
        with open(self.path, "a", encoding="utf-8") as f:
            f.write(line)
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass

    def _state(self) -> dict[str, dict]:
        """entry id -> latest record. Unreadable lines are skipped (a torn last line must not lose the rest)."""
        if not self.path.exists():
            return {}
        try:
            st = self.path.stat()
            sig = (st.st_size, st.st_mtime_ns)
        except OSError:
            sig = None
        cached = getattr(self, "_cache", None)
        if sig is not None and cached is not None and cached[0] == sig:       # the file did not change: do not parse it again
            out = {k: dict(v) for k, v in cached[1].items()}
        else:
            out = {}
            for raw in self.path.read_text("utf-8", errors="replace").splitlines():
                try:
                    r = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if isinstance(r, dict) and isinstance(r.get("id"), str):
                    prev = out.get(r["id"], {})
                    out[r["id"]] = {**prev, **r}
            if sig is not None:
                self._cache = (sig, {k: dict(v) for k, v in out.items()})
        for r in out.values():                        # in flight in another process = outcome cannot be known
            if r.get("state") == IN_FLIGHT and r.get("proc") != self._proc:
                r["state"] = UNKNOWN
        return out

    # -- the three calls the registry makes ----------------------------------
    def begin(self, session: str, tool: str, args: dict) -> tuple[str | None, str]:
        """Returns (entry_id, "") to go ahead, or (None, reason) to refuse the call."""
        key = guard_key(tool, args)
        with self._lock:
            for r in self._state().values():
                if r.get("key") == key and r.get("state") == UNKNOWN:
                    return None, (f"refused: an earlier identical {tool} call has an unknown outcome (entry {r['id']}); "
                                  "it may already have happened. Ask the user to check and reconcile it; do not retry.")
            eid = uuid.uuid4().hex[:12]
            self._append({"id": eid, "key": key, "tool": tool, "session": session, "state": IN_FLIGHT,
                          "proc": self._proc, "t": time.time(),
                          "args": redact(json.dumps(args, ensure_ascii=False, default=str))[:300]})
            return eid, ""

    def end(self, entry_id: str, outcome: str) -> None:
        if outcome not in (DONE, FAILED, UNKNOWN):
            raise ValueError("outcome must be done, failed or unknown")
        with self._lock:
            self._append({"id": entry_id, "state": outcome, "t_end": time.time()})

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
