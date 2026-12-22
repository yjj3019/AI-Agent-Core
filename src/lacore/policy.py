"""Policy gate: hard deny first, then kind-based confirmation, with an audit trail.

NOTE: this is a heuristic guard, not a security boundary. The real boundary for any
code-executing tool must be OS/container isolation (see docs/DESIGN.md, "safety").

Approval can be synchronous (approver returns once/session/deny) or deferred: the approver may
return "pending", the gate answers PENDING, the loop stops with `needs_approval`, and the host
resumes later with the human's decision (web flows that cannot block a request thread).
"""
from __future__ import annotations

import enum
import json
import threading
import time
from pathlib import Path
from collections import deque
from dataclasses import dataclass
from typing import Callable

from .memory import rotate_if_big
from .redact import redact
from .tools import ToolSpec

__all__ = ["Decision", "PolicyGate", "AuditEvent", "ExecEnv", "redact", "CONFIRM_KINDS"]


class Decision(enum.Enum):
    ALLOW = "allow"
    DENY = "deny"
    PENDING = "pending"


# Action kinds that always need an explicit human answer when not read-only.
CONFIRM_KINDS = {"delete", "send", "pay", "publish", "share", "exec", "write"}


@dataclass
class AuditEvent:
    ts: float
    session: str
    tool: str
    kind: str
    decision: str
    reason: str
    args: str


_ISOLATION_VALUES = ("isolated", "shared", "unknown")


@dataclass(frozen=True)
class ExecEnv:
    """What the HOST says about where code-running tools execute. lacore builds no sandbox; this only reports
    what the host declares, so a report never claims more isolation than was declared. "unknown" is not isolated.
    level(): "full" when filesystem, network and processes are all isolated; "partial" when at least one is;
    otherwise "none"."""
    filesystem: str = "unknown"
    network: str = "unknown"
    processes: str = "unknown"
    note: str = ""

    def __post_init__(self):
        for f in ("filesystem", "network", "processes"):
            if getattr(self, f) not in _ISOLATION_VALUES:
                raise ValueError(f"{f} must be one of {_ISOLATION_VALUES}")

    def level(self) -> str:
        vals = [self.filesystem, self.network, self.processes]
        n = sum(v == "isolated" for v in vals)
        return "full" if n == 3 else "partial" if n else "none"

    def report(self) -> dict:
        return {"level": self.level(), "filesystem": self.filesystem, "network": self.network,
                "processes": self.processes, "note": self.note}


# approver(tool, args) -> "once" | "session" | "deny" | "pending"
Approver = Callable[[ToolSpec, dict], str]


class PolicyGate:
    """Thread-safe; one instance may be shared by many sessions (state is keyed by session id)."""

    def __init__(self, approver: Approver | None = None, hard_deny: Callable[[ToolSpec, dict], str | None] | None = None,
                 audit_path: str | None = None, max_events: int = 10000, audit_required: bool = False,
                 audit_max_bytes: int = 8 * 1024 * 1024,
                 reviewer: "Callable[[ToolSpec, dict], tuple[bool, str]] | None" = None, env: "ExecEnv | None" = None):
        """reviewer(spec, args) -> (ok, reason): an optional extra check for calls that would need approval. It can
        only deny (never approve); an exception denies. env: the host's declaration of its execution isolation;
        it is added to the audit reason of exec-kind calls."""
        self.approver, self.hard_deny, self.audit_path = approver, hard_deny, audit_path
        self.audit_required, self.audit_max_bytes = audit_required, audit_max_bytes     # required: no trail, no ALLOW
        self.reviewer, self.env = reviewer, env
        self.events: deque[AuditEvent] = deque(maxlen=max_events)
        self._session_allowed: set[tuple[str, str]] = set()   # (session_id, tool): never shared across sessions
        self._lock = threading.Lock()

    def grant(self, session: str, tool: str) -> None:
        """Record a human 'allow for this session' decision (used when resuming a pending approval)."""
        with self._lock:
            self._session_allowed.add((session, tool))

    def check(self, spec: ToolSpec, args: dict, session: str = "default") -> tuple[Decision, str]:
        if self.hard_deny:
            try:
                why = self.hard_deny(spec, args)
            except Exception as e:                 # a broken rule must fail closed, never crash the run
                return self._rec(session, spec, args, Decision.DENY, f"hard_deny failed: {type(e).__name__}")
            if why:
                return self._rec(session, spec, args, Decision.DENY, f"hard deny: {why}")
        if spec.readonly and spec.kind == "read":
            return self._rec(session, spec, args, Decision.ALLOW, "read-only")
        if self.reviewer is not None and (spec.readonly is False or spec.kind in CONFIRM_KINDS):   # deny-only
            try:
                ok, why = self.reviewer(spec, args)
            except Exception as e:
                ok, why = False, f"reviewer failed: {type(e).__name__}"
            if not ok:
                return self._rec(session, spec, args, Decision.DENY, f"auto review: {why}")
        with self._lock:                   # a confirm-kind tool is asked every time: a grant kept from before is ignored for it
            allowed = spec.kind not in CONFIRM_KINDS and (session, spec.name) in self._session_allowed
        if allowed:
            return self._rec(session, spec, args, Decision.ALLOW, "session-allowed")
        if spec.readonly is False or spec.kind in CONFIRM_KINDS:
            if self.approver is None:      # unattended: default deny
                return self._rec(session, spec, args, Decision.DENY, "needs approval, no approver (unattended)")
            try:
                ans = self.approver(spec, args)    # may block (UI) - deliberately outside the lock
            except Exception as e:                 # a broken approval UI must deny, never crash the run
                return self._rec(session, spec, args, Decision.DENY, f"approver failed: {type(e).__name__}")
            if ans == "pending":
                return self._rec(session, spec, args, Decision.PENDING, "awaiting human approval")
            if ans == "session" and spec.kind in CONFIRM_KINDS:
                ans = "once"                       # "for this session" is never given to a tool that changes something
            if ans == "session":
                self.grant(session, spec.name)
            if ans in ("once", "session"):
                return self._rec(session, spec, args, Decision.ALLOW, f"approved:{ans}")
            return self._rec(session, spec, args, Decision.DENY, "user denied")
        return self._rec(session, spec, args, Decision.ALLOW, "default")

    def record(self, session: str, spec: ToolSpec, args: dict, decision: Decision, reason: str):
        return self._rec(session, spec, args, decision, reason)

    def _rec(self, session, spec, args, decision, reason):
        shown = reason
        if self.env is not None and spec.kind == "exec":
            shown = f"{reason} [isolation: {self.env.level()}]"   # audit only: the model never sees it
        ev = AuditEvent(time.time(), session, spec.name, spec.kind, decision.value, redact(shown),
                        redact(json.dumps(args, ensure_ascii=False, default=str))[:1000])
        unwritten = False
        with self._lock:                  # list append + file write are serialized together
            self.events.append(ev)
            if self.audit_path:
                try:
                    rotate_if_big(Path(self.audit_path), self.audit_max_bytes)
                    with open(self.audit_path, "a", encoding="utf-8") as f:
                        f.write(json.dumps(ev.__dict__, ensure_ascii=False) + "\n")
                except (OSError, UnicodeError):
                    unwritten = True               # the in-memory trail still has the event
        if unwritten and self.audit_required and decision is Decision.ALLOW:
            return Decision.DENY, "the audit log cannot be written, so nothing is allowed to run unrecorded"
        return decision, reason
