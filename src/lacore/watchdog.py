"""Stop a run that makes no progress, without stopping one that is merely long.

`RunBudget.max_seconds` is wall time: a job that keeps working for an hour and a job that hung after one minute look
the same to it. An idle watchdog measures the time since the last sign of life instead. A sign of life is a model
request starting or finishing, a streamed chunk arriving, or a tool call starting or finishing. When nothing happens for `idle_seconds` the run's
cancel token is set; the loop then stops at its next step with stop reason "cancelled" and `tripped` is True.

Limit, stated plainly: this only sets a token. A model request or a tool call that is blocked inside the operating
system is not interrupted by it; it ends when its own timeout fires (streaming reads do see the token). Stdlib only.
"""
from __future__ import annotations

import dataclasses
import threading
import time
from typing import Callable

from .cancel import CancelToken

__all__ = ["IdleWatchdog"]


class IdleWatchdog:
    def __init__(self, idle_seconds: float, cancel: CancelToken | None = None, clock: Callable[[], float] = time.monotonic,
                 poll: float | None = None):
        self.idle_seconds = float(idle_seconds)
        self.cancel = cancel if cancel is not None else CancelToken()
        self.clock = clock
        self.poll = poll if poll is not None else max(0.05, min(5.0, self.idle_seconds / 4))
        self.tripped = False
        self._last = clock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def touch(self) -> None:
        self._last = self.clock()

    def idle(self) -> float:
        return self.clock() - self._last

    def __enter__(self) -> "IdleWatchdog":
        if self.idle_seconds > 0:
            self.touch()
            self._thread = threading.Thread(target=self._watch, name="idle-watchdog", daemon=True)
            self._thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=1.0)

    def _watch(self) -> None:
        while not self._stop.wait(self.poll):
            if self.idle() >= self.idle_seconds:
                self.tripped = True
                self.cancel.set()
                return

    # -- instruments: each wraps something so that using it is a sign of life ---------------------------
    def router(self, router, stream_progress: bool = False):
        """A router whose chat() touches the watchdog before and after the request, and on every streamed piece when the
        caller streams. stream_progress=True makes the requests stream (a touch-only on_delta) so that a model that is
        writing counts as alive and idle_seconds can be much shorter than the request timeout. Everything else is forwarded."""
        wd = self

        class _Stamped:
            def __getattr__(self, name):
                return getattr(router, name)

            def chat(self, *a, **kw):
                wd.touch()
                inner = kw.get("on_delta")
                if inner is not None or stream_progress:
                    def delta(piece, _inner=inner):
                        wd.touch()
                        if _inner is not None:
                            _inner(piece)
                    # A listener nobody reads, or one that holds its text, must not stop a retry or a failover.
                    delta.holds = inner is None or getattr(inner, "holds", False)
                    if getattr(inner, "drop", None) is not None:
                        delta.drop = inner.drop
                    delta.progress = wd.touch          # thinking and tool arguments count, not only answer text
                    kw["on_delta"] = delta
                try:
                    return router.chat(*a, **kw)
                finally:
                    wd.touch()
        return _Stamped()

    def registry(self, reg):
        """A copy of the registry whose tools touch the watchdog around each call (isolated tools are left alone: their
        function runs in another process)."""
        out = reg.derive()
        for name in list(out.names()):
            spec = out.get(name)
            if spec is None or spec.isolate:
                continue
            out.unregister(name)
            out.register(dataclasses.replace(spec, fn=self._stamp(spec.fn)))
        return out

    def _stamp(self, fn):
        wd = self

        def call(*a, **kw):
            wd.touch()
            try:
                return fn(*a, **kw)
            finally:
                wd.touch()
        call.__name__ = getattr(fn, "__name__", "tool")
        return call
