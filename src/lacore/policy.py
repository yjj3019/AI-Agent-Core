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
from collections import deque
from dataclasses import dataclass
from typing import Callable

from .redact import redact
from .tools import ToolSpec

__all__ = ["Decision", "PolicyGate", "AuditEvent", "redact", "CONFIRM_KINDS"]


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


# approver(tool, args) -> "once" | "session" | "deny" | "pending"
Approver = Callable[[ToolSpec, dict], str]


class PolicyGate:
    """Thread-safe; one instance may be shared by many sessions (state is keyed by session id)."""

    def __init__(self, approver: Approver | None = None, hard_deny: Callable[[ToolSpec, dict], str | None] | None = None,
                 audit_path: str | None = None, max_events: int = 10000):
        self.approver, self.hard_deny, self.audit_path = approver, hard_deny, audit_path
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
        with self._lock:
            allowed = (session, spec.name) in self._session_allowed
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
            if ans == "session":
                self.grant(session, spec.name)
            if ans in ("once", "session"):
                return self._rec(session, spec, args, Decision.ALLOW, f"approved:{ans}")
            return self._rec(session, spec, args, Decision.DENY, "user denied")
        return self._rec(session, spec, args, Decision.ALLOW, "default")

    def record(self, session: str, spec: ToolSpec, args: dict, decision: Decision, reason: str):
        return self._rec(session, spec, args, decision, reason)

    def _rec(self, session, spec, args, decision, reason):
        ev = AuditEvent(time.time(), session, spec.name, spec.kind, decision.value, redact(reason),
                        redact(json.dumps(args, ensure_ascii=False, default=str))[:1000])
        with self._lock:                  # list append + file write are serialized together
            self.events.append(ev)
            if self.audit_path:
                try:
                    with open(self.audit_path, "a", encoding="utf-8") as f:
                        f.write(json.dumps(ev.__dict__, ensure_ascii=False) + "\n")
                except (OSError, UnicodeError):
                    pass                           # the in-memory trail still has the event
        return decision, reason
