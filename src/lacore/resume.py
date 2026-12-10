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

from .redact import _walk, redact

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


def drop_orphan_tool_results(messages: list[dict]) -> tuple[list[dict], list[str]]:
    """Return (messages without tool results that answer no call, ids that were dropped). A `tool` message is kept only
    when it directly follows an assistant message (or sibling tool results of it) that made a call with that id.
    Strict chat servers reject an orphan result just as they reject a call with no result; history that was trimmed,
    edited or merged by hand often has them. The input is not modified."""
    out: list[dict] = []
    dropped: list[str] = []
    live: set[str] = set()                     # call ids of the assistant message the next tool results may answer
    for m in messages:
        role = m.get("role")
        if role == "assistant":
            live = set(_call_ids(m))
        elif role == "tool":
            cid = str(m.get("tool_call_id"))
            if cid not in live:
                dropped.append(cid)
                continue
        else:
            live = set()
        out.append(m)
    return out, dropped


def repair_history(messages: list[dict], cause: str = "interrupted") -> tuple[list[dict], list[str]]:
    """Return (messages with synthetic tool results added, ids that were filled). The input is not modified.
    Tool results that answer no call are dropped first (see drop_orphan_tool_results)."""
    messages, _ = drop_orphan_tool_results(messages)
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


def _scrub(state: dict) -> dict:
    """Redact secrets without breaking structure: tool-call arguments stay valid JSON, system turns are left alone
    (rewriting them would change the prompt the loop later compares against), other text goes through redact()."""
    def text(c):
        if isinstance(c, str):
            return redact(c)
        if isinstance(c, list):
            return [{**p, "text": redact(p["text"])} if isinstance(p, dict) and isinstance(p.get("text"), str) else p
                    for p in c]
        return c

    def msg(m):
        if not isinstance(m, dict) or m.get("role") == "system":
            return m
        out = {**m, "content": text(m.get("content"))}
        calls = []
        for tc in m.get("tool_calls") or []:
            fn = dict((tc.get("function") or {})) if isinstance(tc, dict) else {}
            a = fn.get("arguments")
            if isinstance(a, str):
                try:
                    fn["arguments"] = json.dumps(_walk(json.loads(a)), ensure_ascii=False)
                except (ValueError, RecursionError):                 # not JSON, or nested deeper than can be walked
                    fn["arguments"] = redact(a)
            calls.append({**tc, "function": fn} if isinstance(tc, dict) else tc)
        if calls:
            out["tool_calls"] = calls
        return out
    rest = {k: v for k, v in state.items() if k != "messages"}
    try:
        clean_rest = _walk(json.loads(json.dumps(rest, ensure_ascii=False, default=str)))   # by value: strings stay valid JSON
    except RecursionError:
        clean_rest = {"redacted": "state nested too deeply to scrub"}
    return {**clean_rest, "messages": [msg(m) for m in state.get("messages", [])]}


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
        """`step` is informational (the loop iteration); rows are numbered by a per-run sequence.
        True when written. A failure follows on_error: raise, or record in last_error and return False."""
        try:
            text = json.dumps(_scrub(state), ensure_ascii=False, default=str).encode("utf-8", "replace").decode("utf-8")   # a lone surrogate must not lose the checkpoint
            with self._lock, self._conn() as c:
                # the row number is a per-run sequence, NOT the loop iteration: a resumed run starts its own
                # iteration count at 1 and must never overwrite or be pruned below the rows it continues from
                seq = (c.execute("SELECT COALESCE(MAX(step), 0) FROM ckpt WHERE run_id=?", (str(run_id),)).fetchone()[0]) + 1
                c.execute("INSERT INTO ckpt (run_id, step, ts, done, state) VALUES (?,?,?,?,?)",
                          (str(run_id), seq, time.time(), 1 if done else 0, text))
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
