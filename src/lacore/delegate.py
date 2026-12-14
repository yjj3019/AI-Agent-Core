"""Subagents: isolated child runs, parallel fan-out, adaptive concurrency.

Design rules
  * A child starts with a fresh context and returns only its final text (+ usage), so a long
    investigation never bloats the parent's window.
  * Children get a restricted tool set, never inherited wholesale: read-only tools only, an optional
    allow-list that can only narrow down the tree (never widen), and the delegate tool only while the
    depth budget remains.
  * Each subtask picks its own tier (simple ones are *down*-shifted to cheap models). Both the starting
    tier and any escalation are held to `child_max_tier`.
  * Concurrency slots are held only for the duration of one LLM call - never while a parent waits for
    its children - so nested delegation cannot deadlock. Waiting is bounded and cancellable.
  * Concurrency adapts to the local server: it halves on overload signals and grows slowly.
"""
from __future__ import annotations

import asyncio
import threading
import time
import weakref
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Callable

from .budget import RunBudget
from .cancel import RUN_CONTEXT, CancelToken
from .client import Router
from .errors import LLMError, Reason
from .policy import PolicyGate
from .routing import TIERS, AdaptiveAgent, ModelSelector
from .tools import ToolRegistry, ToolSpec

_OVERLOAD = {Reason.RATE_LIMIT, Reason.OVERLOADED, Reason.TIMEOUT}
MAX_TASK_CHARS = 8000


class AdaptiveLimiter:
    """AIMD concurrency limiter (own implementation): +1 after `limit` successes, halve on overload
    (at most once per `cooldown` seconds, so a burst of 429s counts as one event)."""

    def __init__(self, initial: int = 4, minimum: int = 1, maximum: int = 8, cooldown: float = 1.0):
        self.limit, self.min, self.max = max(minimum, min(initial, maximum)), minimum, maximum
        self.cooldown, self._last_shrink = cooldown, 0.0
        self._inflight, self._ok = 0, 0
        self._cv = threading.Condition()

    def acquire(self, cancel: "CancelToken | None" = None, timeout: float | None = 300.0) -> None:
        end = None if timeout is None else time.monotonic() + timeout
        with self._cv:
            while self._inflight >= self.limit:
                if cancel is not None and cancel.is_set():
                    raise LLMError(Reason.TIMEOUT, "cancelled while waiting for a concurrency slot")
                if end is not None and time.monotonic() >= end:
                    raise LLMError(Reason.TIMEOUT, "timed out waiting for a concurrency slot")
                self._cv.wait(0.2)
            self._inflight += 1

    def _shrink(self) -> None:           # caller holds the lock
        now = time.monotonic()
        if now - self._last_shrink >= self.cooldown:
            self.limit, self._ok, self._last_shrink = max(self.min, self.limit // 2), 0, now

    def note_overload(self, _reason=None) -> None:
        """Early signal from the client's retry loop (before the call finally fails)."""
        with self._cv:
            self._shrink()

    def release(self, overloaded: bool = False) -> None:
        with self._cv:
            self._inflight -= 1
            if overloaded:
                self._shrink()
            else:
                self._ok += 1
                if self._ok >= self.limit and self.limit < self.max:
                    self.limit, self._ok = self.limit + 1, 0
            self._cv.notify_all()


class LimitedRouter:
    """Router facade that takes a concurrency slot around each LLM call only."""

    def __init__(self, router: Router, limiter: AdaptiveLimiter, cancel: CancelToken | None = None):
        self._router, self._limiter, self._cancel = router, limiter, cancel

    def __getattr__(self, name):          # catalog, chain, client, usage, role_map ...
        return getattr(self._router, name)

    def chat(self, role, messages, tools=None, **kw):
        self._limiter.acquire(self._cancel)
        overloaded = False
        try:
            return self._router.chat(role, messages, tools, **kw)
        except LLMError as e:
            overloaded = e.reason in _OVERLOAD
            raise
        finally:
            self._limiter.release(overloaded)


@dataclass
class SubTask:
    task: str
    tools: tuple[str, ...] | None = None     # allow-list of tool names; None = all read-only tools
    hint: str | None = None                  # force a tier
    system: str | None = None
    max_iterations: int = 12


@dataclass
class SubResult:
    task: str
    final: str
    stop_reason: str
    tiers: list[str]
    usage: dict
    seconds: float = 0.0

    @property
    def ok(self) -> bool:
        return self.stop_reason == "done" or (self.stop_reason == "tools_disabled_ignored" and bool(self.final.strip()))


_HOOK_LOCK = threading.Lock()                    # overload_hooks is shared by every Delegator on a client


class Delegator:
    def __init__(self, router: Router, registry: ToolRegistry | None = None, gate: PolicyGate | None = None,
                 selector: ModelSelector | None = None, max_concurrent: int = 4, max_depth: int = 1,
                 max_subtasks: int = 8, child_max_tier: str = "reasoning", deadline_s: float | None = None,
                 max_escalations: int = 1, limits: RunBudget | None = None):
        self.router, self.registry = router, registry or ToolRegistry()
        self.gate = gate or PolicyGate()
        self.selector = selector or ModelSelector()
        self.limiter = AdaptiveLimiter(initial=max_concurrent, maximum=max(max_concurrent, 1))
        client = getattr(router, "client", None)
        if client is not None and hasattr(client, "overload_hooks"):
            ref, hooks = weakref.ref(self.limiter), client.overload_hooks

            def hook(reason=None, _ref=ref, _hooks=hooks):          # weak: a dropped Delegator must not leak
                lim = _ref()
                if lim is None:
                    with _HOOK_LOCK:
                        try:
                            _hooks.remove(hook)
                        except ValueError:
                            pass
                    return
                lim.note_overload(reason)
            with _HOOK_LOCK:
                hooks.append(hook)                                  # react to 429s before calls fail

            def _drop(h=hook, hs=hooks):
                with _HOOK_LOCK:
                    if h in hs:
                        hs.remove(h)
            weakref.finalize(self.limiter, _drop)                   # and never leak
        self.max_depth, self.max_subtasks = max_depth, max_subtasks
        self.child_max_tier, self.deadline_s, self.max_escalations = child_max_tier, deadline_s, max_escalations
        self.limits = limits

    # -- child construction ---------------------------------------------
    def _visible(self, allowed: tuple[str, ...] | None) -> list[str]:
        names = []
        for n in self.registry.names():
            spec = self.registry.get(n)
            if n.startswith("mcp_") and not n.startswith("mcp__"):
                continue        # deferred-MCP meta tools reach a whole catalog: children never get them
                                # (register the MCP tools non-deferred if subagents need them)
            if spec and spec.readonly and n != "delegate_task" and (allowed is None or n in allowed):
                names.append(n)
        return names

    def _child_registry(self, st: SubTask, depth: int, session: str,
                        cancel: CancelToken | None = None, allowed: tuple[str, ...] | None = None,
                        gate: PolicyGate | None = None) -> ToolRegistry:
        """`allowed` is what the parent itself may use; a subtask can only narrow it."""
        names = self._visible(allowed)
        if st.tools is not None:
            names = [n for n in names if n in st.tools]
        reg = ToolRegistry()                                   # read-only: allow_mutating stays False
        for n in names:
            reg.register(self.registry.get(n))
        if depth + 1 < self.max_depth:                          # orchestrator child; leaves cannot delegate
            reg.register(self.tool(session, depth + 1, cancel=cancel, allowed=tuple(names), gate=gate))
        return reg

    def run_one(self, st: SubTask, session: str = "default", depth: int = 0, index: int = 0,
                cancel: CancelToken | None = None, allowed: tuple[str, ...] | None = None,
                limits: RunBudget | None = None, gate: PolicyGate | None = None) -> SubResult:
        t0 = time.monotonic()
        if cancel is not None and cancel.is_set():
            return SubResult(st.task, "", "cancelled", [], {}, 0.0)
        child_session = f"{session}:sub{depth + 1}.{index}"
        # A child is held to the tighter of the delegator's child cap and the host selector's own caps.
        cap_i = min(TIERS.index(self.child_max_tier), TIERS.index(self.selector.max_tier))
        ceil_i = min(cap_i, TIERS.index(self.selector.retry_ceiling))
        sel = ModelSelector(self.selector.classifier, TIERS[min(TIERS.index(self.selector.min_tier), cap_i)],
                            TIERS[cap_i], retry_ceiling=TIERS[ceil_i])
        run_gate = gate or self.gate                 # the calling run's gate (hard_deny, approvals, audit)
        agent = AdaptiveAgent(
            LimitedRouter(self.router, self.limiter, cancel),
            self._child_registry(st, depth, child_session, cancel, allowed, run_gate), run_gate, sel,
            max_escalations=self.max_escalations, max_iterations=st.max_iterations,
            cancel=cancel if cancel is not None else CancelToken(), limits=limits or self.limits)
        task = st.task
        if len(task) > MAX_TASK_CHARS:                # say so, to the child and (below) to the parent
            task = task[:MAX_TASK_CHARS] + f"\n[task truncated: {MAX_TASK_CHARS} of {len(st.task)} characters kept]"
        ar = agent.run(task, st.system, session_id=child_session, hint=st.hint)
        r = ar.result
        final = r.final
        if r.stop_reason == "needs_approval":        # a child cannot ask a human; say so instead of returning ""
            final = ("Subtask stopped: a step needs human approval, which subagents cannot request. "
                     "Do that step in the parent run.")
        return SubResult(st.task, final, r.stop_reason, ar.tiers, ar.usage, time.monotonic() - t0)

    def run_many(self, subtasks: list[SubTask], session: str = "default", depth: int = 0,
                 cancel: "CancelToken | threading.Event | None" = None, allowed: tuple[str, ...] | None = None,
                 limits: RunBudget | None = None, gate: PolicyGate | None = None,
                 on_result: Callable[[SubResult], None] | None = None) -> list[SubResult]:
        """on_result: called once per subtask, in order, as its result is collected (for progress display)."""
        subtasks = subtasks[: self.max_subtasks]
        if not subtasks:
            return []
        token = CancelToken(cancel)          # stops when the parent stops OR the deadline passes
        timer = None
        if self.deadline_s:
            timer = threading.Timer(self.deadline_s, token.set)
            timer.daemon = True
            timer.start()
        try:
            with ThreadPoolExecutor(max_workers=min(len(subtasks), self.limiter.max)) as ex:
                from .budget import RunBudget
                shared = limits or self.limits or RunBudget(max_calls=300)   # one budget for the whole fan-out
                futs = [ex.submit(self.run_one, st, session, depth, i, token, allowed, shared, gate)
                        for i, st in enumerate(subtasks)]
                out = []
                for st, f in zip(subtasks, futs):                # order preserved
                    try:
                        out.append(f.result())
                    except Exception as e:                       # a crashing child is one failed finding, not a crash
                        out.append(SubResult(st.task, f"subtask crashed: {type(e).__name__}", "error", [], {}, 0.0))
                    if on_result:
                        on_result(out[-1])
                return out
        finally:
            if timer:
                timer.cancel()

    async def arun_many(self, *a, **kw) -> list[SubResult]:
        return await asyncio.to_thread(self.run_many, *a, **kw)

    # -- model-facing tool ----------------------------------------------
    def tool(self, session: str = "default", depth: int = 0, cancel: "CancelToken | threading.Event | None" = None,
             allowed: tuple[str, ...] | None = None, gate: PolicyGate | None = None) -> ToolSpec:
        """`delegate_task`: lets a model fan work out itself. Results come back as one text block.
        `allowed` bounds what descendants may use; `cancel` should be the parent loop's token."""
        def fn(tasks: list) -> str:
            ctx = RUN_CONTEXT.get()                  # the calling run's cancel token and budget
            run_cancel = cancel if cancel is not None else (ctx[0] if ctx else None)
            run_limits = ctx[1] if ctx else None
            run_gate = gate or (ctx[2] if ctx and len(ctx) > 2 else None)
            sess = ctx[3] if (session == "default" and ctx and len(ctx) > 3) else session
            run_allowed = allowed
            if ctx and len(ctx) > 4:                 # never wider than what the calling run itself may use
                run_allowed = tuple(ctx[4]) if allowed is None else tuple(n for n in allowed if n in ctx[4])
            items = []
            for t in tasks if isinstance(tasks, list) else []:
                text = t if isinstance(t, str) else (t.get("task") if isinstance(t, dict) else None)
                if isinstance(text, str) and text.strip():
                    items.append(text.strip())
            results = self.run_many([SubTask(t) for t in items], sess, depth, run_cancel, run_allowed, run_limits, run_gate)
            blocks = [f"[subtask {i + 1}] {r.task[:80]}\n(status: {r.stop_reason})"
                      + (f"\n(note: task truncated to {MAX_TASK_CHARS} of {len(r.task)} characters)"
                         if len(r.task) > MAX_TASK_CHARS else "")
                      + f"\n{r.final}" for i, r in enumerate(results)]
            for i in range(len(results), len(items)):    # tasks beyond the limit were never run
                blocks.append(f"[subtask {i + 1}] {items[i][:80]}\n(status: not_run)\n"
                              f"Not run: at most {self.max_subtasks} subtasks per call. Send it again separately.")
            return "\n\n".join(blocks)

        return ToolSpec(
            "delegate_task",
            "Run independent subtasks in parallel in isolated sub-agents and return their final answers. "
            "Use for separable investigations; do not use for steps that depend on each other.",
            {"type": "object", "properties": {"tasks": {"type": "array", "items": {"type": "string"}}},
             "required": ["tasks"]},
            fn=fn, readonly=True, kind="read",
            timeout=0)      # it has its own deadline and budget; a tool time limit would abandon it while its children run on
