"""Interrupted work: repair a history that stops in the middle of a tool turn, and checkpoint a run step by step.

repair_history(): a conversation saved while tool calls were running (crash, cancel, timeout) has assistant
`tool_calls` with no matching tool result; strict chat servers reject that. Each missing result is filled with a
synthetic one that says WHY nothing was recorded and that the call may or may not have had an effect.

CheckpointStore: one SQLite row per step of a run, written after every tool batch. What happens when a write
fails is an explicit setting (on_error="ignore" keeps the run going and remembers the error; "raise" stops it).
Nothing here is wired in by default: AgentLoop(checkpoint=..., repair_history=...) are opt-in.
"""
from __future__ import annotations

import contextlib
import json
import sqlite3
import threading
import time
from pathlib import Path

from .redact import redact_json_text

CAUSES = {
    "interrupted": "The run was interrupted before this tool call finished, so no result was recorded.",
    "cancelled": "The run was cancelled before this tool call finished, so no result was recorded.",
    "timeout": "The run hit a time limit before this tool call finished, so no result was recorded.",
    "crash": "The process stopped before this tool call finished, so no result was recorded.",
}
_AFTER = (" The call may or may not have taken effect. Check the current state before repeating it; "
          "do not assume it succeeded or failed.")


def _call_ids(m: dict) -> list[str]:
    return [str(tc.get("id")) for tc in (m.get("tool_calls") or []) if isinstance(tc, dict) and tc.get("id")]


def repair_history(messages: list[dict], cause: str = "interrupted") -> tuple[list[dict], list[str]]:
    """Return (messages with synthetic tool results added, ids that were filled). The input is not modified."""
    note = CAUSES.get(cause, CAUSES["interrupted"]) + _AFTER
    out: list[dict] = []
    filled: list[str] = []
    i, n = 0, len(messages)
    while i < n:
        m = messages[i]
        out.append(m)
        i += 1
        if m.get("role") != "assistant" or not _call_ids(m):
            continue
        answered = set()
        while i < n and messages[i].get("role") == "tool":      # the results that did get recorded
            out.append(messages[i])
            answered.add(str(messages[i].get("tool_call_id")))
            i += 1
        for tc in m["tool_calls"]:
            cid = str(tc.get("id")) if isinstance(tc, dict) else ""
            if cid and cid not in answered:
                name = (tc.get("function") or {}).get("name")
                out.append({"role": "tool", "tool_call_id": cid, "name": name, "content": note})
                filled.append(cid)
    return out, filled


class CheckpointStore:
    """Thread-safe SQLite store: (run_id, step) -> JSON state. Secrets are redacted before they reach the disk."""

    def __init__(self, path, on_error: str = "ignore", keep_steps: int = 5):
        if on_error not in ("ignore", "raise"):
            raise ValueError("on_error must be 'ignore' or 'raise'")
        self.path, self.on_error, self.keep_steps = Path(path), on_error, max(1, int(keep_steps))
        self.last_error: str | None = None
        self._lock = threading.Lock()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._conn() as c:
            c.execute("CREATE TABLE IF NOT EXISTS ckpt (run_id TEXT NOT NULL, step INTEGER NOT NULL, ts REAL NOT NULL, "
                      "done INTEGER NOT NULL DEFAULT 0, state TEXT NOT NULL, PRIMARY KEY (run_id, step))")

    @contextlib.contextmanager
    def _conn(self):
        """Commit on success, roll back on error, and always close (an open handle blocks deleting the file on Windows)."""
        c = sqlite3.connect(str(self.path), timeout=10)
        try:
            with c:
                yield c
        finally:
            c.close()

    def save(self, run_id: str, step: int, state: dict, done: bool = False) -> bool:
        """True when written. A failure follows on_error: raise, or record in last_error and return False."""
        try:
            text = redact_json_text(json.dumps(state, ensure_ascii=False, default=str))
            with self._lock, self._conn() as c:
                c.execute("INSERT OR REPLACE INTO ckpt (run_id, step, ts, done, state) VALUES (?,?,?,?,?)",
                          (str(run_id), int(step), time.time(), 1 if done else 0, text))
                c.execute("DELETE FROM ckpt WHERE run_id=? AND step <= "
                          "(SELECT MAX(step) FROM ckpt WHERE run_id=?) - ?", (str(run_id), str(run_id), self.keep_steps))
            self.last_error = None
            return True
        except Exception as e:
            self.last_error = f"{type(e).__name__}: {e}"[:300]
            if self.on_error == "raise":
                raise
            return False

    def latest(self, run_id: str) -> dict | None:
        """{"step", "ts", "done", "state"} of the newest checkpoint, or None."""
        with self._lock, self._conn() as c:
            row = c.execute("SELECT step, ts, done, state FROM ckpt WHERE run_id=? ORDER BY step DESC LIMIT 1",
                            (str(run_id),)).fetchone()
        if not row:
            return None
        try:
            state = json.loads(row[3])
        except ValueError:
            return None
        return {"step": row[0], "ts": row[1], "done": bool(row[2]), "state": state}

    def runs(self) -> list[str]:
        with self._lock, self._conn() as c:
            return [r[0] for r in c.execute("SELECT DISTINCT run_id FROM ckpt ORDER BY run_id")]

    def delete(self, run_id: str) -> None:
        with self._lock, self._conn() as c:
            c.execute("DELETE FROM ckpt WHERE run_id=?", (str(run_id),))
