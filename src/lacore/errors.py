"""Error classification: every failure maps to a reason that decides what to do next."""
from __future__ import annotations

import enum
import re


class Reason(enum.Enum):
    AUTH = "auth"
    RATE_LIMIT = "rate_limit"
    OVERLOADED = "overloaded"
    TIMEOUT = "timeout"
    NETWORK = "network"
    SERVER = "server"
    CONTEXT_OVERFLOW = "context_overflow"
    MODEL_NOT_FOUND = "model_not_found"
    GRAMMAR_SCHEMA = "grammar_schema"   # local server rejected tool schema (e.g. regex pattern)
    BAD_REQUEST = "bad_request"
    UNKNOWN = "unknown"


RETRYABLE = {Reason.RATE_LIMIT, Reason.OVERLOADED, Reason.TIMEOUT, Reason.NETWORK, Reason.SERVER}
FALLBACK = {Reason.MODEL_NOT_FOUND, Reason.AUTH}  # try next model in chain (or give up)

# What to do next for each reason. One word per reason; the loop and router keep their own mechanics.
RECOVERY = {
    Reason.AUTH: "switch_model", Reason.RATE_LIMIT: "retry_backoff", Reason.OVERLOADED: "retry_backoff",
    Reason.TIMEOUT: "retry_backoff", Reason.NETWORK: "retry_backoff", Reason.SERVER: "retry_backoff",
    Reason.CONTEXT_OVERFLOW: "compress", Reason.MODEL_NOT_FOUND: "switch_model",
    Reason.GRAMMAR_SCHEMA: "fix_request", Reason.BAD_REQUEST: "fix_request", Reason.UNKNOWN: "stop",
}


def recovery_for(reason) -> str:
    return RECOVERY.get(reason, "stop")


_OVERFLOW = re.compile(
    r"context.{0,20}(length|window|size)|maximum context|too many tokens|"
    r"prompt is too long|exceed(s|ed)? (the |its )?(model|context|maximum)|input.{0,20}too long", re.I)
_GRAMMAR = re.compile(r"grammar|json[_ -]?schema.{0,30}(convert|unsupported|invalid)|failed to parse.{0,20}schema", re.I)
_NOMODEL = re.compile(r"model.{0,200}(not found|does not exist|not available)|unknown model", re.I)


class LLMError(Exception):
    def __init__(self, reason: Reason, message: str, status: int | None = None,
                 retry_after: float | None = None):
        super().__init__(f"[{reason.value}] {message}")
        self.reason, self.status, self.retry_after = reason, status, retry_after
        self.partial = False        # True: output was already streamed to the caller (no failover/retry allowed)

    @property
    def retryable(self) -> bool:
        return self.reason in RETRYABLE


def classify(status: int | None, body: str = "") -> Reason:
    body = body or ""
    if status is None:
        return Reason.NETWORK
    if status in (401, 403):
        return Reason.AUTH
    if status == 429:
        return Reason.RATE_LIMIT
    if status in (502, 503, 529):
        return Reason.OVERLOADED
    if status in (408, 504):
        return Reason.TIMEOUT
    if status == 404 and _NOMODEL.search(body):
        return Reason.MODEL_NOT_FOUND
    if status in (400, 413, 422):
        if _OVERFLOW.search(body) or status == 413:
            return Reason.CONTEXT_OVERFLOW
        if _GRAMMAR.search(body):
            return Reason.GRAMMAR_SCHEMA
        if _NOMODEL.search(body):
            return Reason.MODEL_NOT_FOUND
        return Reason.BAD_REQUEST
    if status >= 500:
        if _OVERFLOW.search(body) and status not in (502, 503, 504, 529):      # some servers answer an overflow with 500
            return Reason.CONTEXT_OVERFLOW
        return Reason.SERVER
    return Reason.UNKNOWN


class BudgetExceeded(Exception):
    """Raised by a host/loop `on_attempt` hook when the run budget forbids another model request.
    Deliberately NOT an LLMError: clients must not retry it and routers must not fail over on it."""
