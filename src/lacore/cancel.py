"""Cancellation token that can be linked to parents (a child stops when any parent stops)."""
from __future__ import annotations

import threading
import time


class CancelToken:
    def __init__(self, *parents: "CancelToken | threading.Event | None"):
        self._ev = threading.Event()
        self._parents = [p for p in parents if p is not None]

    def set(self) -> None:
        self._ev.set()

    def is_set(self) -> bool:
        return self._ev.is_set() or any(p.is_set() for p in self._parents)

    def wait(self, timeout: float) -> bool:
        """Sleep up to `timeout`, waking early when cancelled. Returns True if cancelled."""
        end = time.monotonic() + timeout
        while not self.is_set():
            left = end - time.monotonic()
            if left <= 0:
                return False
            self._ev.wait(min(0.05, left))
        return True


import contextvars  # noqa: E402

# (cancel_token, run_budget) of the agent run that is currently executing a tool, so tools such as
# delegate_task can charge the parent's budget and stop with the parent. Set by AgentLoop per tool call.
RUN_CONTEXT: "contextvars.ContextVar[tuple | None]" = contextvars.ContextVar("lacore_run", default=None)
