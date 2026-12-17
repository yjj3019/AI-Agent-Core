"""Protection for a read tool that talks to a slow or unreliable outside system.

`guard(spec)` returns a copy of a read tool with four behaviours, the usual ones for such a call:

  * a short cache: the same arguments again within `ttl` seconds get the earlier answer (an answer that found nothing is kept
    only `negative_ttl`, a failure too, so the same failing call is not repeated at once);
  * one flight: identical calls that arrive while one is running wait for it instead of starting more;
  * a circuit breaker: after `fail_threshold` failures in a row the tool answers "temporarily blocked, retry in n s" for
    `open_seconds` without touching the system; then ONE test call goes through, and its result closes or reopens it;
  * a wall-clock bound of its own (`timeout`), so a hung call counts as a failure and the breaker can see it. The call is
    abandoned, not killed (as in ToolRegistry); a second call is not stacked on top of it.

A blocked or remembered failure is raised as `ToolBlocked`, which the registry turns into a failed result, so the recovery
hint (`ToolSpec.alternatives`) follows it as for any failing tool. Only read tools may be guarded: caching or coalescing a
write would be wrong, so anything else is a ValueError. Errors that say "the arguments are wrong" (TypeError, ValueError,
KeyError, PermissionError) are not the system's fault: they are neither cached nor counted.

Numbers are the host's to choose; the defaults are modest. Written fresh from the general pattern (cache, single flight,
circuit breaker with a half-open probe); see docs/GAP_FILL_GUIDE.md G6."""
from __future__ import annotations

import contextvars
import dataclasses
import json
import math
import threading
import time
from collections import OrderedDict
from typing import Callable

from .tools import ToolSpec, _default_empty

CALLER_ERRORS = (TypeError, ValueError, KeyError, PermissionError)

# Text the model reads when a guarded call is refused (the registry turns it into a failed result).
REMEMBERED_FAILURE = "the same call failed a moment ago ({error}); not repeated yet"
STILL_STUCK = "{name}: an earlier identical call is still stuck; not started again"
BREAKER_OPEN = "{name} is temporarily blocked after {fails} failures in a row; retry in {seconds}s, or use another tool"
BEING_TESTED = "{name} is being tested after repeated failures; try again shortly"
ABANDONED = "{name} did not answer within {limit:g}s and was abandoned"


class ToolBlocked(RuntimeError):
    """The call was not made: the tool is blocked after repeated failures, or the same call failed a moment ago."""


class _Flight:
    def __init__(self, started: float):
        self.event = threading.Event()
        self.started = started
        self.value = None
        self.error: BaseException | None = None
        self.timed_out = False                  # the callers gave up and recorded the failure; the worker may still finish
        self.probe = False


def guard(spec: ToolSpec, ttl: float = 600.0, fail_threshold: int = 3, open_seconds: float = 60.0,
          negative_ttl: float = 60.0, timeout: float | None = None, max_entries: int = 256,
          clock: Callable[[], float] = time.monotonic) -> ToolSpec:
    """A copy of `spec` with cache, single flight, circuit breaker and its own time bound. See the module text."""
    if spec.kind != "read" or not spec.readonly or spec.resolve is not None:
        raise ValueError(f"only read tools can be guarded, and {spec.name!r} is not one (kind {spec.kind!r})")
    if fail_threshold < 1 or ttl < 0 or negative_ttl < 0 or open_seconds < 0 or max_entries < 1:
        raise ValueError("guard numbers must not be negative, and fail_threshold must be at least 1")
    limit = float(timeout if timeout is not None else (spec.timeout if spec.timeout else 30.0))
    lock = threading.Lock()
    cache: "OrderedDict[str, tuple[float, bool, object]]" = OrderedDict()      # key -> (expires, is_error, value or message)
    flights: dict[str, _Flight] = {}
    st = {"fails": 0, "open_until": 0.0, "probing": False, "hits": 0, "calls": 0, "joined": 0, "blocked": 0}

    def remember(key: str, ttl_: float, is_error: bool, value, now: float) -> None:
        if ttl_ <= 0:
            return
        cache[key] = (now + ttl_, is_error, value)
        cache.move_to_end(key)
        while len(cache) > max_entries:
            cache.popitem(last=False)

    def blocked_msg() -> str:
        return BREAKER_OPEN.format(name=spec.name, fails=st["fails"], seconds=max(1, math.ceil(st["open_until"] - clock())))

    def record_failure(key: str, err: BaseException, flight: _Flight, now: float) -> None:
        """Under `lock`. Counts a failure of the system itself and decides whether the breaker opens."""
        st["fails"] += 1
        if flight.probe or st["fails"] >= fail_threshold:
            st["open_until"] = now + open_seconds
        if flight.probe:
            st["probing"] = False
        remember(key, negative_ttl, True, f"{type(err).__name__}: {err}"[:300], now)

    def record_success(key: str, value, flight: _Flight, now: float) -> None:
        st["fails"], st["open_until"] = 0, 0.0
        if flight.probe:
            st["probing"] = False
        try:
            empty = (spec.is_empty or _default_empty)(value if isinstance(value, str) else json.dumps(value, default=str))
        except Exception:
            empty = False
        remember(key, negative_ttl if empty else ttl, False, value, now)

    def work(key: str, flight: _Flight, args: dict, ctx: contextvars.Context) -> None:
        try:
            value, error = ctx.run(lambda: spec.fn(**args)), None
        except BaseException as e:               # noqa: BLE001 - handed to the waiting callers
            value, error = None, e
        with lock:
            flight.value, flight.error = value, error
            if not flight.timed_out:               # callers that gave up already recorded the outcome
                now = clock()
                if error is None:
                    record_success(key, value, flight, now)
                elif isinstance(error, CALLER_ERRORS):
                    if flight.probe:
                        st["probing"] = False       # not the system's fault: let the next call be the test
                else:
                    record_failure(key, error, flight, now)
            if flights.get(key) is flight:
                del flights[key]
        flight.event.set()

    def guarded(**args):
        try:
            key = json.dumps(args, sort_keys=True, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            return spec.fn(**args)                    # arguments that cannot be keyed are simply not guarded
        with lock:
            now = clock()
            st["calls"] += 1
            hit = cache.get(key)
            if hit is not None and hit[0] > now:
                st["hits"] += 1
                cache.move_to_end(key)
                if hit[1]:
                    raise ToolBlocked(REMEMBERED_FAILURE.format(error=hit[2]))
                return hit[2]
            if hit is not None:
                del cache[key]
            flight = flights.get(key)
            joining = flight is not None
            if joining and flight.timed_out:
                st["blocked"] += 1
                raise ToolBlocked(STILL_STUCK.format(name=spec.name))
            if not joining:
                if st["open_until"] > now:
                    st["blocked"] += 1
                    raise ToolBlocked(blocked_msg())
                probe = False
                if st["open_until"] > 0.0:            # the open time is over: exactly one call tests the system
                    if st["probing"]:
                        st["blocked"] += 1
                        raise ToolBlocked(BEING_TESTED.format(name=spec.name))
                    st["probing"] = probe = True
                flight = flights[key] = _Flight(now)
                flight.probe = probe
            else:
                st["joined"] += 1
        if not joining:
            threading.Thread(target=work, args=(key, flight, args, contextvars.copy_context()), daemon=True,
                             name=f"guard:{spec.name}").start()
        waited = max(0.0, limit - (clock() - flight.started))
        if not flight.event.wait(waited):
            with lock:
                if not flight.event.is_set() and not flight.timed_out:
                    flight.timed_out = True
                    err = TimeoutError(ABANDONED.format(name=spec.name, limit=limit))
                    record_failure(key, err, flight, clock())
                elif flight.event.is_set():
                    pass
            if not flight.event.is_set():
                raise TimeoutError(f"{spec.name} did not answer within {limit:g}s and was abandoned")
        if flight.error is not None:
            raise flight.error
        return flight.value

    def stats() -> dict:
        with lock:
            return {k: st[k] for k in ("calls", "hits", "joined", "blocked", "fails")} | {
                "open": st["open_until"] > clock(), "cached": len(cache)}

    guarded.stats = stats                              # type: ignore[attr-defined]
    # retries=0: a failure is remembered and counted here, so the registry's own retry would only repeat it at once.
    # timeout: the registry's bound sits just outside ours, so ours is the one that fires (and is counted).
    return dataclasses.replace(spec, fn=guarded, retries=0, timeout=limit + 5.0)
