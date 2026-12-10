"""Read-only observers for the host: what changed on this machine since the last look.

lacore's `proactive.Watcher` compares what a `read()` function returns with the previous reading, but it shipped no
reader, so an unattended agent had nothing to look at. These return `{key: value}` dicts for `Watcher(read=...)`. Each
one is read-only, bounded (bytes, lines, seconds) and takes only what the operator passed in: no discovery, no writes.

    watcher = Watcher(path, read=combine(disk_usage(["/", "D:/"]), log_errors("/var/log/app.log"),
                                         port_open([("db1", 5432)])), report=describe_changes)

Values are coarse on purpose (disk usage in 5% steps, the five newest matching log lines) so noise does not look like change.
Stdlib only.
"""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import socket
from typing import Callable, Iterable

__all__ = ["disk_usage", "log_errors", "port_open", "file_changed", "tool_catalog", "combine", "describe_changes"]


def disk_usage(paths: Iterable[str], step: int = 5) -> Callable[[], dict]:
    """{"disk:<path>": "NN% used"} rounded down to `step` percent."""
    paths = list(paths)

    def read() -> dict:
        out = {}
        for p in paths:
            try:
                u = shutil.disk_usage(p)
                out[f"disk:{p}"] = f"{int(u.used * 100 / max(1, u.total)) // step * step}% used"
            except OSError as e:
                out[f"disk:{p}"] = f"unreadable ({type(e).__name__})"
        return out
    return read


def log_errors(path: str, pattern: str = r"(?i)\b(?:error|critical|fatal|exception|traceback)\b", tail_bytes: int = 65536,
               newest: int = 5) -> Callable[[], dict]:
    """{"log:<path>": [the newest matching lines]} from the last `tail_bytes` of the file. Reads, never writes."""
    rx = re.compile(pattern)

    def read() -> dict:
        try:
            size = os.path.getsize(path)
            with open(path, "rb") as f:
                f.seek(max(0, size - tail_bytes))
                text = f.read(tail_bytes).decode("utf-8", "replace")
        except OSError as e:
            return {f"log:{path}": f"unreadable ({type(e).__name__})"}
        hits = [ln.strip()[:300] for ln in text.splitlines() if rx.search(ln)]
        return {f"log:{path}": hits[-newest:]}
    return read


def port_open(targets: Iterable[tuple[str, int]], timeout: float = 2.0) -> Callable[[], dict]:
    """{"port:<host>:<n>": "open" | "closed"}: one TCP connect to each target the operator named."""
    targets = list(targets)

    def read() -> dict:
        out = {}
        for host, port in targets:
            try:
                with socket.create_connection((host, int(port)), timeout=timeout):
                    out[f"port:{host}:{port}"] = "open"
            except OSError:
                out[f"port:{host}:{port}"] = "closed"
        return out
    return read


def file_changed(paths: Iterable[str]) -> Callable[[], dict]:
    """{"file:<path>": short content hash} (first 1 MB), or "missing"."""
    paths = list(paths)

    def read() -> dict:
        out = {}
        for p in paths:
            try:
                with open(p, "rb") as f:
                    out[f"file:{p}"] = hashlib.sha256(f.read(1024 * 1024)).hexdigest()[:12]
            except OSError:
                out[f"file:{p}"] = "missing"
        return out
    return read


def tool_catalog(manager) -> Callable[[], dict]:
    """{"mcp:<tool>": hash of its description}: a tool that appears, disappears or is reworded is a change worth a look
    (compare MCPManager.refresh, which also needs a person to approve a changed tool)."""
    def read() -> dict:
        return {f"mcp:{n}": hashlib.sha256((s.description or "").encode("utf-8", "replace")).hexdigest()[:12]
                for n, s in dict(manager.catalog).items()}
    return read


def combine(*readers: Callable[[], dict]) -> Callable[[], dict]:
    def read() -> dict:
        out: dict = {}
        for r in readers:
            try:
                out.update(r())
            except Exception as e:                     # one broken observer must not blind the others
                out[f"observer:{getattr(r, '__name__', 'read')}"] = f"failed ({type(e).__name__})"
        return out
    return read


def describe_changes(changes: dict) -> str:
    """Plain, deterministic wording of Watcher's {"added", "changed", "removed"} (no model call)."""
    lines = []
    for kind in ("added", "changed"):
        for k, v in (changes.get(kind) or {}).items():
            lines.append(f"{kind}: {k} = {v}")
    lines += [f"removed: {k}" for k in changes.get("removed") or []]
    return "What changed since the last check:" + chr(10) + chr(10).join(lines[:40]) if lines else ""
