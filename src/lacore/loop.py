"""Agent loop with iteration/cost budgets, tool-call hygiene, approvals that can wait, and host opt-in tools.

Invariants a host can rely on:
  * Tools are exposed only when the host passes a registry with tools AND tools_enabled is True.
    tools_enabled=False sends no schemas and ignores any tool_calls the model emits
    (hosts such as a read-only monitor keep their existing safety stance).
  * Truncated tool calls (finish_reason == "length") are refused, never executed.
  * Invalid tool names strike out after `max_strikes` consecutive bad turns.
  * `RunResult.mutated` tells callers whether a non-read-only tool actually ran (escalation retries
    must not repeat side effects).
  * Text-protocol tool calls are parsed only for models that need them (native_tools=False in the
    catalog) or when the host sets text_tool_calls=True, and only from explicit <tool_call> tags unless
    the host asks for lenient parsing: JSON inside an ordinary answer is never executed.
  * Per-run state (cancel token, budget, streaming callback, session) belongs to one run() call, so a
    single AgentLoop may serve many sessions without them affecting each other.
  * An approval can be *pending*: the run stops with `needs_approval`. `resume()` continues it once; the
    saved state is signed (HMAC) and bound to its session, so it cannot be replayed with other arguments.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import re
import secrets
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Callable

from .budget import ContextBudget, RunBudget, has_images, estimate_tokens, messages_tokens
from .cancel import RUN_CONTEXT, CancelToken
from .repetition import is_runaway_repetition, trim_repetition
from .client import Router, HeldDelta
from .compress import compress
from .errors import BudgetExceeded, LLMError, Reason
from .multimodal import caption_images, chain_supports_vision
from .policy import CONFIRM_KINDS, Decision, PolicyGate
from .textcall import INVALID_CALL, escape_tool_result, extract_text_tool_calls, tools_prompt
from .tools import ToolRegistry, ToolSpec, coerce_args, parse_args, validate_args

_NEW_USAGE = lambda: {"prompt_tokens": 0, "completion_tokens": 0, "calls": 0}
_PROCESS_KEY = secrets.token_bytes(32)        # default signing key; set state_key to resume across processes
_CONSUMED: "dict[str, float]" = {}      # resume token -> expiry; used tokens (this process only). Never forgotten:
#                                          an expired state can be renewed, so its expiry no longer keeps it from a replay
_CONSUMED_LOCK = threading.Lock()


_BudgetStop = BudgetExceeded            # kept as an alias for readability inside this module


class ResumeRefused(ValueError):
    """A saved approval was refused BEFORE anything ran (expired, tampered, wrong key, already used, wrong session).
    Any other exception from a resume means the approved tools may already have run."""


@dataclass
class RunResult:
    final: str
    messages: list[dict]
    iterations: int
    # done | truncated | empty | max_iterations | cancelled | strikes | error | budget |
    # needs_approval | tools_disabled_ignored | tool_failures | tool_repeat | tool_cycle | repetition
    stop_reason: str
    usage: dict = field(default_factory=dict)
    error_reason: Reason | None = None        # set when stop_reason == "error"
    mutated: bool = False                     # a non-read-only tool was executed
    pending: list[dict] = field(default_factory=list)   # for needs_approval: what awaits a human
    resume_state: dict | None = field(default=None, repr=False)
    diagnosis: str = ""                       # human-readable hint for stop reasons like "empty"; "" when none

    @property
    def ok(self) -> bool:
        # calls ignored because tools were off are a success only when there is also an answer
        return self.stop_reason == "done" or (self.stop_reason == "tools_disabled_ignored" and bool(self.final.strip()))

    def to_state(self) -> dict:
        """JSON-serializable snapshot of a `needs_approval` result (store it in your own database; delete
        it after resuming - single use is only enforced in-process). Keep it server-side: it contains the
        conversation. It is signed, so a tampered copy is refused by `resume_from_state`."""
        if self.stop_reason != "needs_approval" or not self.resume_state:
            raise ValueError("only a needs_approval result has resumable state")
        return {"messages": self.messages, "iterations": self.iterations, "usage": self.usage,
                "mutated": self.mutated, "pending": self.pending, "resume_state": self.resume_state}


FOLD_SEP = "\n\n\u2063\n\n"          # invisible separator: lets learn.grounded tell folded turns apart


def _schema_tokens(schemas) -> int:
    """Tool definitions ride along on every request but are not in the message list."""
    if not schemas:
        return 0
    try:
        return estimate_tokens(json.dumps(schemas, ensure_ascii=False))
    except (TypeError, ValueError):
        return 0


def _parts(c) -> list:
    return list(c) if isinstance(c, list) else [{"type": "text", "text": str(c or "")}]


def _fold_content(old, new):
    """Join two user messages into one without turning content parts into a repr string."""
    if isinstance(old, str) and isinstance(new, str):
        return f"{old}{FOLD_SEP}{new}"
    return [*_parts(old), {"type": "text", "text": FOLD_SEP.strip("\n")}, *_parts(new)]


STEER_HEADER = ("The user sent the following while you were working. Take it into account from your next step on; it does "
                "not replace the original request unless it says so.")
STEER_MAX_CHARS = 4000                  # per message: a flood from a chat must not fill the context
CONTINUE_NOTICE = "Your answer was cut off by the output limit."
CONTINUE_REDO_LINE = ("Your last line was unfinished and has been removed: continue with that line, written again in full, "
                      "then go on.")
CONTINUE_NEXT_LINE = "Continue with the next line."
CONTINUE_IN_PLACE = "Continue exactly where you stopped."
TEXT_CALL_NOTICE = ("Your reply wrote a tool call as text, so it was not run. Call the tool through the tool calling "
                    "interface, or answer without it.")


def _drop_leading_think(content: str, cut: bool) -> str:
    """Remove a reasoning block the server left at the START of the reply. An unclosed one is reasoning only when the
    reply was cut off; a tag mentioned later in the text is part of the answer."""
    body = content.lstrip()
    if not body.startswith("<think>"):
        return content
    end = body.find("</think>")
    if end != -1:
        return body[end + len("</think>"):].lstrip()
    return "" if cut else content


def _overlap(tail: str, head: str, min_overlap: int = 32) -> int:
    """Length of the longest suffix of `tail` that is also a prefix of `head` (0 when shorter than min_overlap). Linear."""
    probe = head[:2000] + chr(0) + tail[-2000:]
    pi = [0] * len(probe)
    k = 0
    for i in range(1, len(probe)):
        while k and probe[i] != probe[k]:
            k = pi[k - 1]
        if probe[i] == probe[k]:
            k += 1
        pi[i] = k
    ov = pi[-1] if probe else 0
    return ov if ov >= min_overlap else 0


class _SeamFilter:
    """Passes the pieces of a continuation to the caller's on_delta without the words the model repeated at the seam.
    The start of the piece (up to HOLD characters) is held back until the overlap with the text already shown is known;
    flush() releases whatever is still held. at_lines: the text shown ends at a line boundary, so the piece is treated
    exactly as the final answer treats it (_next_lines)."""
    HOLD = 2000

    def __init__(self, shown: str, sink, at_lines: bool = False):
        self.shown, self.sink, self.buf, self.done = shown, sink, "", False
        self.at_lines = at_lines and shown.endswith("\n")

    def __call__(self, piece: str) -> None:
        if self.done:
            self.sink(piece)
            return
        self.buf += piece
        if len(self.buf) >= self.HOLD:
            self.flush()

    def flush(self) -> None:
        if self.done:
            return
        self.done = True
        text = _next_lines(self.shown, self.buf) if self.at_lines else self.buf[_overlap(self.shown, self.buf):]
        self.buf = ""
        if text:
            self.sink(text)


# A continuation starts again at a line boundary. Splicing in the middle of a line goes wrong in ways no join can repair
# afterwards: the model opens with blank lines (splitting a half-written number in two), restarts the line it was writing, or
# loses the space before its next word. So the unfinished last line is taken off before the model is asked to go on.
LINE_REDO_MAX = 500                  # a longer unfinished "line" is a paragraph: throwing it away would cost too much


def _cut_at_line(text: str) -> tuple[str, str]:
    """(whole lines, unfinished rest). The rest is "" when there is nothing safe to take off."""
    end = text.rfind("\n") + 1
    rest = text[end:]
    if not end or not rest or len(rest) > LINE_REDO_MAX or not text[:end].strip():
        return text, ""
    return text[:end], rest


# Lines that legitimately come twice in a row: punctuation only, a lone markup tag, a block closer. Saying one of these
# again is never removed: a doubled closer can be seen, a missing one cannot.
_STRUCTURAL = re.compile(r"\s*(?:[^\w]*|</?[\w:.-]+(?:\s[^<>]*)?/?>|(?:end|else)\b\W*)\s*")
REWIND_MAX = 50


def _said_again(written: list[str], piece: list[str]) -> int:
    """How many lines at the start of `piece` only repeat the end of what was written. When in doubt, 0."""
    counts = Counter(written)
    for k in range(min(len(written), len(piece), REWIND_MAX), 1, -1):    # several lines: all must be unmistakable
        block = written[-k:]
        if piece[:k] == block and sum(map(bool, block)) >= 2 and all(counts[x] == 1 for x in block if x):
            return k
    last = written[-1]
    if not piece or piece[0] != last or _STRUCTURAL.fullmatch(last):
        return 0
    return 0 if len(written) > 1 and written[-2] == last else 1          # rows that already repeat go on repeating


def _next_lines(written: str, piece: str) -> str:
    """A continuation of text that ends at a line boundary: without the blank lines the model opened with, and without the
    written lines the model says again (see _said_again). Indentation is kept."""
    body = piece.lstrip("\r\n")
    lines = body.split("\n")
    drop = _said_again([x.rstrip() for x in written.rstrip("\r\n").split("\n")], [x.rstrip() for x in lines])
    if drop:
        body = "\n".join(lines[drop:]).lstrip("\r\n")
    # blank lines the answer merely starts with (a server's habit) say nothing about its style
    if body and "\n\n" in written.strip() and not written.endswith("\n\n"):
        body = "\n" + body                               # this text separates paragraphs with blank lines: keep doing so
    return body


def join_continuations(parts: list[str], min_overlap: int = 32, at_lines: bool = False) -> str:
    """Join pieces of one answer. A model asked to continue often repeats the last words it wrote; when the end of the text
    so far equals the start of the next piece for at least `min_overlap` characters, that overlap is dropped once
    (longest-overlap match by the prefix function, so it is linear in the length).
    at_lines: where the text so far ends with a newline the next piece was already cleaned by _next_lines and is appended
    as it is; cutting an overlap there would remove repeated rows that belong to the answer."""
    out = parts[0] if parts else ""
    for nxt in parts[1:]:
        out += nxt if at_lines and out.endswith("\n") else nxt[_overlap(out, nxt, min_overlap):]
    return out


def _append_user(msgs: list, text: str) -> None:
    """Add a loop-written user line without creating two user turns in a row (strict chat templates)."""
    last = msgs[-1] if msgs else None
    if last and last.get("role") == "user" and isinstance(last.get("content"), str):
        msgs[-1] = {**last, "content": f"{last['content']}\n\n{text}"}
    elif last and last.get("role") == "user" and isinstance(last.get("content"), list):
        msgs[-1] = {**last, "content": [*last["content"], {"type": "text", "text": text}]}
    else:
        msgs.append({"role": "user", "content": text})


def _with_note(msgs: list, note: str | None) -> list:
    """A copy of the request with `note` added to its system message; the history itself is not touched."""
    if not note:
        return msgs
    if msgs and msgs[0].get("role") == "system":
        c = msgs[0].get("content")
        c = [*c, {"type": "text", "text": note}] if isinstance(c, list) else (f"{c}\n\n{note}" if c else note)
        return [{**msgs[0], "content": c}, *msgs[1:]]
    return [{"role": "system", "content": note}, *msgs]


@dataclass
class _Run:
    msgs: list[dict]
    session: str
    cancel: object
    limits: RunBudget | None
    on_delta: Callable[[str], None] | None
    usage: dict = field(default_factory=_NEW_USAGE)
    it: int = 0
    strikes: int = 0
    retried_empty: bool = False      # reset by a tool batch in which everything worked
    retried_piece: bool = False      # an empty continuation was asked for again
    promised: bool = False           # told once that announcing work is not doing it (promise_check)
    conts: int = 0              # continuations of a cut-off answer so far
    cut: int = 0                # consecutive generations cut off while writing a tool call
    nudge: str | None = None                  # one-shot, request-only text (see AgentLoop.empty_nudge)
    mutated: bool = False
    fails: int = 0              # consecutive tool batches in which nothing succeeded (denied / errored)
    deleg: object = None        # budget handed to delegate_task when the run has no limits of its own
    seen: str = ""              # signature of the last tool batch (calls AND results)
    repeats: int = 0            # how many times in a row that signature came back
    sigs: list = field(default_factory=list)   # recent batch signatures, for cycle detection (max_cycles)
    cycled: bool = False        # the cycle nudge was already given
    run_id: str | None = None   # checkpoint key (None = no checkpointing for this run)
    parts: list = field(default_factory=list)   # pieces of one answer cut by the output limit and continued (max_continuations)
    cont_from: int | None = None                # index in msgs where the continuation exchange began
    held: str = ""                              # the unfinished last line taken off before asking for more
    note: str | None = None     # added to the system prompt of every request of this run, never to the history
    steered: list = field(default_factory=list)   # steer texts added for the request now in flight (see AgentLoop.inbox)
    nogain: int = 0             # consecutive compactions that left the context over its target (see AgentLoop._compress)


class AgentLoop:
    def __init__(self, router: Router, registry: ToolRegistry | None = None, gate: PolicyGate | None = None,
                 role: str = "general", tools_enabled: bool = True, max_iterations: int = 30,
                 max_strikes: int = 3, summarizer: Callable[[list[dict]], str] | None = None,
                 cancel: "CancelToken | threading.Event | None" = None, parallel_tools: int = 1,
                 limits: RunBudget | None = None, text_tool_calls: bool | None = None,
                 on_delta: Callable[[str], None] | None = None, vision_fallback_role: str | None = None,
                 state_key: bytes | None = None, allow_remote_images: bool = False, max_failures: int = 6,
                 approval_ttl: float = 3600.0, consume: Callable[[str], bool] | None = None,
                 max_repeats: int = 8, vault=None, empty_nudge: str | None = None,
                 repair_history: str | None = None, checkpoint=None, ledger=None, max_cycles: int = 0,
                 max_continuations: int = 3, repetition_chars: int = 16000, line_resume: bool = True,
                 promise_check: bool = False, inbox: Callable[[str], list[str]] | None = None,
                 on_unseen: Callable[[str, list[str]], None] | None = None):
        """cancel / limits / on_delta here are DEFAULTS for run(); pass them to run() per request when one
        loop serves several sessions.
        vision_fallback_role: when the chain has no vision model, images are captioned by this role
        and the text chain continues. None = fail fast with BAD_REQUEST.
        text_tool_calls: None = auto (text protocol only when some model in the chain has
        native_tools=False; strict <tool_call> tags), True = always parse text calls (lenient: fenced or
        bare JSON too), False = never.
        state_key: HMAC key for resume state (share it between workers that may resume each other's runs).
        approval_ttl: seconds a pending approval stays valid (signed into the state).
        consume: optional host hook `consume(token) -> bool` that atomically marks a resume token used in
        shared storage (return False when it was already used); needed for single use across processes.
        allow_remote_images: True lets the model server fetch http(s) image URLs (SSRF-style exposure); default False.
        max_failures: stop with "tool_failures" after this many tool batches in a row in which nothing
        succeeded (policy denials, tool errors), so a stuck model cannot loop (or escalate) forever.
        max_repeats: stop with "tool_repeat" when the same calls return the same results this many times in a
        row (the model is told at the third). Polling that returns changing results is not affected. 0 = off.
        max_cycles: opt-in. A model that alternates between two or three calls (A B A B ...) is not caught by
        max_repeats. After this many full repeats of such a cycle it is told once to change approach; if the
        cycle goes on for twice as many repeats the run stops with "tool_cycle". 0 = off (the default).
        max_continuations: a plain answer cut by the output limit is continued this many times ("continue exactly where
        you stopped"); the pieces are joined with the repeated seam removed, and the history keeps ONE answer. If it is
        still cut after that the run ends "truncated" with everything written so far. 0 = the old behaviour (stop at once).
        line_resume: ask for the continuation from a line boundary (the unfinished last line is written again), so the
        pieces never meet in the middle of a line. False = splice exactly where the text stopped.
        promise_check: opt-in. An answer whose last line only announces work ("I will check the log.") is sent back once;
        a second one ends the run as "truncated". Only while tools are available.
        repetition_chars: a plain answer longer than this that ends in one unit repeated again and again is a loop: the
        run stops with "repetition" and the answer is cut back to the first copy. 0 = off."""
        self.parallel_tools = max(1, parallel_tools)   # >1: run a batch of read-only calls concurrently
        self.router, self.registry = router, registry or ToolRegistry()
        self.gate = gate or PolicyGate()
        self.role, self.tools_enabled = role, tools_enabled
        self.max_iterations, self.max_strikes = max_iterations, max_strikes
        self.summarizer = summarizer
        self.cancel = cancel if cancel is not None else CancelToken()
        self.limits, self.on_delta, self.text_tool_calls = limits, on_delta, text_tool_calls
        self.vision_fallback_role = vision_fallback_role
        self._key = state_key or _PROCESS_KEY
        self.allow_remote_images, self.max_failures = allow_remote_images, max_failures
        self.approval_ttl, self._consume = approval_ttl, consume
        self.max_repeats = max_repeats
        self.max_continuations, self.repetition_chars = max(0, int(max_continuations)), max(0, int(repetition_chars))
        self.line_resume = bool(line_resume)
        self.promise_check = bool(promise_check)
        self.on_unseen = on_unseen              # on_unseen(session_id, texts): the request that carried these texts failed; keep them
        self.inbox = inbox                      # opt-in inbox(session_id) -> texts a person sent meanwhile: added before the next request
        self.max_cycles = max(2, int(max_cycles)) if max_cycles else 0     # 1 would flag any two different calls
        self.repair_history = repair_history    # opt-in cause ("interrupted", "cancelled", ...): fill missing tool results
        self.ledger = ledger                    # opt-in ground.EvidenceLedger: every tool result kept, even if compressed away
        self.checkpoint = checkpoint            # opt-in resume.CheckpointStore: one row per tool batch (run(run_id=...))
        self.empty_nudge = empty_nudge          # opt-in: sent once as a user message when a reply comes back empty
        self.vault = vault                      # context.ResultVault: pruned tool output stays readable
        self.token_ratio = 1.0                  # measured tokens / estimated tokens (EMA); > 1 = the estimate runs low
        if vault is not None and self.registry.get("recall_result") is None:
            self.registry.register(vault.tool())
        profiles = [router.catalog.get(m) for m in router.chain(role)]
        self.budget = ContextBudget.for_chain(profiles)
        self._any_text_only = any(p.native_tools is False for p in profiles)

    # -- tool mode ---------------------------------------------------------
    @property
    def _tools_active(self) -> bool:
        return bool(self.tools_enabled and self.registry.names())

    @property
    def _text_mode(self) -> bool:
        """Describe tools in the prompt and parse text calls instead of sending native schemas."""
        return self._tools_active and self._any_text_only and self.text_tool_calls is not False

    def _schemas(self) -> list[dict] | None:
        return self.registry.schemas() if self._tools_active and not self._text_mode else None

    # -- public API --------------------------------------------------------
    def run(self, user_message, system: str | None = None, history: list[dict] | None = None,
            session_id: str = "default", cancel=None, limits: RunBudget | None = None,
            on_delta: Callable[[str], None] | None = None, run_id: str | None = None,
            note: str | None = None) -> RunResult:
        """One conversation turn. note: extra system text for this run's requests only (not saved). run_id: with a checkpoint store configured, state is saved under this id. `user_message` may be a str or content parts (see multimodal.py).
        cancel/limits/on_delta override the constructor defaults for this call only."""
        from .multimodal import validate_content_parts      # raw content parts reach the model server: validate
        msgs: list[dict] = list(history or [])
        if self.repair_history and msgs:
            from .resume import repair_history as _repair
            msgs = _repair(msgs, self.repair_history)[0]
        for m in msgs + [{"role": "user", "content": user_message}]:
            if isinstance(m.get("content"), list):                 # every role: tool/assistant parts reach the server too
                validate_content_parts(m["content"], allow_remote=self.allow_remote_images)
        if self._text_mode:
            extra = tools_prompt(self.registry.schemas())
            if msgs and msgs[0].get("role") == "system":        # extend, never skip, an existing system prompt
                if extra not in str(msgs[0].get("content")):
                    msgs[0] = {**msgs[0], "content": f"{msgs[0].get('content') or ''}\n\n{extra}"}
            else:
                msgs.insert(0, {"role": "system", "content": (f"{system}\n\n" if system else "") + extra})
        elif system and not (msgs and msgs[0].get("role") == "system"):
            msgs.insert(0, {"role": "system", "content": system})
        last = msgs[-1] if msgs else None
        if last and last.get("role") == "user" and not (isinstance(last.get("content"), str)
                                                          and last["content"].startswith("<tool_result ")):
            # a failed or cancelled earlier turn left its question as the last message: two user turns in a row
            # break strict chat templates and make lenient ones answer the old question again.
            msgs[-1] = {**last, "content": _fold_content(last.get("content"), user_message)}
        else:
            msgs.append({"role": "user", "content": user_message})
        st = _Run(msgs, session_id, cancel or self.cancel, limits or self.limits, on_delta or self.on_delta)
        st.run_id = run_id if self.checkpoint is not None else None
        st.note = note
        res = self._drive(st)
        try:
            self._save_checkpoint(st, done=True, stop=res.stop_reason)
        except Exception:                          # on_error="raise" must not throw away a finished answer
            pass
        return res

    def _save_checkpoint(self, st: "_Run", done: bool = False, stop: str = "", extra: list | None = None) -> None:
        """Write the run's state after a tool batch (and once more at the end). A failed write follows the store's
        explicit on_error setting: "raise" stops the run, "ignore" keeps going and leaves store.last_error."""
        if self.checkpoint is None or not st.run_id:
            return
        self.checkpoint.save(st.run_id, st.it, {"messages": list(st.msgs) + list(extra or []), "usage": dict(st.usage),
                                                  "iterations": st.it, "session": st.session, "mutated": st.mutated,
                                                  "stop": stop}, done=done)

    def resume_checkpoint(self, run_id: str, note: str = "", system: str | None = None, **kw) -> RunResult:
        """Continue a run from its last checkpoint: tool calls that never got a result are filled in (and marked as
        possibly applied), then the model is told to carry on. A run that already finished is not re-run."""
        if self.checkpoint is None:
            raise ValueError("no checkpoint store configured")
        row = self.checkpoint.latest(run_id)
        if row is None:
            raise KeyError(f"no checkpoint for run {run_id!r}")
        if row["done"] and row["state"].get("stop") not in ("cancelled", "budget", "error", "max_iterations"):
            raise ValueError(f"run {run_id!r} already finished ({row['state'].get('stop') or 'done'})")
        from .resume import repair_history as _repair
        hist, _ = _repair(row["state"]["messages"], "interrupted")
        for k in ("history", "user_message", "run_id"):
            if k in kw:
                raise TypeError(f"resume_checkpoint() does not accept {k}=")
        kw.setdefault("session_id", row["state"].get("session") or "default")
        return self.run(note or "Continue from where you stopped. Do not repeat steps that already completed.",
                        system, hist, run_id=run_id, **kw)

    async def arun(self, *a, **kw) -> RunResult:
        return await asyncio.to_thread(self.run, *a, **kw)

    # -- approval resume -------------------------------------------------
    def _sign(self, messages: list[dict], rs: dict) -> str:
        body = {"token": rs["token"], "session": rs["session"], "calls": rs["calls"], "content": rs["content"],
                "from_text": rs["from_text"], "pending_ids": rs["pending_ids"], "pre_ok": rs["pre_ok"],
                "pending_targets": rs["pending_targets"], "pending_digest": rs["pending_digest"], "iterations": rs["iterations"], "usage": rs["usage"], "mutated": rs["mutated"], "exp": rs["exp"],
                "messages": hashlib.sha256(json.dumps(messages, sort_keys=True, ensure_ascii=True,
                                                      default=str).encode()).hexdigest()}      # ascii: lone surrogates are safe
        blob = json.dumps(body, sort_keys=True, ensure_ascii=True, default=str).encode()
        return hmac.new(self._key, blob, hashlib.sha256).hexdigest()

    def renew_approval(self, state: dict, session_id: str | None = None) -> dict | None:
        """A fresh question for a saved `needs_approval` state (`to_state()`) whose time ran out: the same calls, a new
        token and expiry, so a person can be asked again. None when it has not expired, or when anything else is wrong
        with it (changed, another key or session, already used): resuming it then refuses as before. Nothing runs.
        "Already used" is known only to this process unless a `consume` hook is set: without one, delete a saved state
        when you resume it."""
        try:
            rs, msgs, now = state["resume_state"], state["messages"], time.time()
            digest = hashlib.sha256(json.dumps(list(state["pending"]), sort_keys=True, ensure_ascii=True,
                                               default=str).encode()).hexdigest()
            if (now <= float(rs["exp"]) or (session_id is not None and session_id != rs["session"])
                    or not hmac.compare_digest(digest, str(rs.get("pending_digest", "")))
                    or not hmac.compare_digest(str(rs.get("sig", "")), self._sign(msgs, rs))):
                return None
            with _CONSUMED_LOCK:
                if rs["token"] in _CONSUMED:
                    return None
                _CONSUMED[rs["token"]] = float(rs["exp"])
            if self._consume is not None and not self._consume(rs["token"]):
                return None
            fresh = {**rs, "token": secrets.token_hex(16), "exp": now + self.approval_ttl}
            fresh["sig"] = self._sign(msgs, fresh)
        except (KeyError, TypeError, ValueError, AttributeError):
            return None
        return {**state, "resume_state": fresh}

    def resume(self, result: RunResult, decisions: dict[str, str], session_id: str | None = None,
               cancel=None, limits: RunBudget | None = None,
               on_delta: Callable[[str], None] | None = None, note: str | None = None,
               run_id: str | None = None) -> RunResult:
        """Continue a run that stopped with `needs_approval`. run_id: with a checkpoint store, the continuation is saved under this id. decisions: call_id -> once|session|deny
        (missing ids are denied). Single use; bound to the original session (a different `session_id`
        is refused); the saved calls must match their signature."""
        rs = result.resume_state
        if result.stop_reason != "needs_approval" or not rs:
            raise ResumeRefused("result is not waiting for approval")
        if session_id is not None and session_id != rs["session"]:
            raise ResumeRefused("resume session does not match the session that asked for approval")
        try:
            expected = self._sign(result.messages, rs)
        except (KeyError, TypeError):
            raise ResumeRefused("resume state is incomplete or from an older version") from None
        if not hmac.compare_digest(str(rs.get("sig", "")), expected):
            raise ResumeRefused("resume state failed verification (modified or signed with another key)")
        now = time.time()
        if now > float(rs["exp"]):
            raise ResumeRefused("this approval has expired")
        with _CONSUMED_LOCK:
            if rs["token"] in _CONSUMED:
                raise ResumeRefused("this approval was already used")
            _CONSUMED[rs["token"]] = float(rs["exp"])
        if self._consume is not None and not self._consume(rs["token"]):
            raise ResumeRefused("this approval was already used")
        # Authoritative numbers come from the SIGNED state, never from the unsigned outer fields.
        st = _Run(list(result.messages), rs["session"], cancel or self.cancel, limits or self.limits,
                  on_delta or self.on_delta, usage={**_NEW_USAGE(), **rs["usage"]}, it=int(rs["iterations"]),
                  mutated=bool(rs["mutated"]))
        st.note = note
        st.run_id = run_id if self.checkpoint is not None else None
        if st.cancel.is_set():                      # cancelled while waiting for the human: run nothing
            return self._done(st, "", "cancelled")
        outcome = self._exec_batch(rs["calls"], rs["content"], rs["from_text"], st, decisions,
                                   set(rs["pending_ids"]), set(rs["pre_ok"]), rs["pending_targets"])
        if outcome is None:
            self._save_checkpoint(st)               # the approved calls ran: a crash from here keeps their results
        res = outcome if outcome is not None else self._drive(st)      # a *new* pending call returns its outcome as is
        try:
            self._save_checkpoint(st, done=True, stop=res.stop_reason)
        except Exception:
            pass
        return res

    def resume_from_state(self, state: dict, decisions: dict[str, str], session_id: str | None = None, **kw) -> RunResult:
        try:
            res = RunResult("", state["messages"], int(state["iterations"]), "needs_approval", dict(state["usage"]),
                            None, bool(state["mutated"]), list(state["pending"]), state["resume_state"])
            digest = hashlib.sha256(json.dumps(res.pending, sort_keys=True, ensure_ascii=True,
                                               default=str).encode()).hexdigest()
            good = hmac.compare_digest(digest, str(state["resume_state"].get("pending_digest", "")))
        except (KeyError, TypeError, ValueError, AttributeError):
            raise ResumeRefused("saved approval state is incomplete or malformed") from None
        if not good:
            raise ResumeRefused("saved approval state failed verification (pending list was modified)")
        return self.resume(res, decisions, session_id, **kw)

    async def aresume(self, *a, **kw) -> RunResult:
        return await asyncio.to_thread(self.resume, *a, **kw)

    def _calibrate(self, msgs: list[dict], schemas, res) -> None:
        """Compare what the server counted with what estimate_tokens() said for the same request. When the estimate runs
        low, compaction starts earlier (never later), so a real tokenizer's count cannot sneak past the window."""
        try:
            pt = int(res.usage.get("prompt_tokens") or 0)
            est = messages_tokens(msgs) + _schema_tokens(schemas)
            if pt > 0 and est >= 500 and not has_images(msgs):
                ratio = min(3.0, max(0.5, pt / est))
                self.token_ratio = 0.7 * self.token_ratio + 0.3 * ratio
        except Exception:
            pass                                   # calibration is a bonus

    def _compress(self, st: _Run, target: int, **kw) -> list[dict]:
        """A summarizer may call the model: it runs inside the run context, so it is charged and cancellable."""
        tok = RUN_CONTEXT.set((st.cancel, st.limits, self.gate, st.session, tuple(self.registry.names())))
        before = messages_tokens(st.msgs)
        # Anti-thrash: when two compactions in a row failed to bring the context under its target (what is left cannot
        # be shortened by summarizing), stop paying for a summary model call at every iteration. Pruning and dropping
        # still happen; the summarizer is used again as soon as a compaction succeeds.
        summarizer = None if st.nogain >= 2 else self.summarizer
        try:
            out = compress(st.msgs, target, summarizer=summarizer, keep_output=self._keeper(st), **kw)
        finally:
            RUN_CONTEXT.reset(tok)
        if before > target:
            after = messages_tokens(out)
            if after > target and before - after < 0.1 * before:
                st.nogain += 1
            elif after <= target:
                st.nogain = 0
        return out

    @staticmethod
    def _apply_nudge(st: "_Run") -> Callable[[], None]:
        """Put the one-shot nudge into the next request only and return the function that takes it out again.
        It is folded into a trailing user turn (a text part for list content), so roles still alternate; after an
        assistant or tool turn it is appended as its own user message. The text carries an invisible random mark and
        the undo removes only text with that mark, so compression that rewrote the list in between cannot leave it
        in history, and identical text written by the user, a tool or the model is never touched."""
        text, st.nudge = st.nudge, None
        if not text:
            return lambda: None
        mark = "".join(secrets.choice("\u200b\u200c") for _ in range(24))
        sent = text + mark
        last = st.msgs[-1] if st.msgs else None
        if last is not None and last.get("role") == "user" and isinstance(last.get("content"), str) \
                and not last["content"].startswith("<tool_result "):
            st.msgs[-1] = {**last, "content": last["content"] + "\n\n" + sent}
        elif last is not None and last.get("role") == "user" and isinstance(last.get("content"), list):
            st.msgs[-1] = {**last, "content": [*last["content"], {"type": "text", "text": sent}]}
        else:
            st.msgs.append({"role": "user", "content": sent})

        def undo() -> None:
            out = []
            for m in st.msgs:
                c = m.get("content")
                if isinstance(c, str) and sent in c:
                    if c == sent:
                        continue                            # the message was only the nudge: we appended it
                    m = {**m, "content": c.replace("\n\n" + sent, "").replace(sent, "")}
                elif isinstance(c, list):
                    kept = [p for p in c if not (isinstance(p, dict) and p.get("type") == "text" and p.get("text") == sent)]
                    if len(kept) != len(c):
                        if not kept:
                            continue
                        m = {**m, "content": kept}
                out.append(m)
            st.msgs[:] = out
        return undo

    # -- main loop -----------------------------------------------------------
    def _take_steer(self, st: _Run) -> None:
        """Add what a person sent while the run was working as a user message (joined to the last one when that is a user
        message, so roles keep alternating). The texts are removed from the inbox by asking for them: none is lost here."""
        if self.inbox is None:
            return
        try:
            texts = [str(t).strip() for t in (self.inbox(st.session) or []) if str(t).strip()]
        except Exception:
            return                                   # an inbox that fails must not stop the run
        if not texts:
            return
        cut = " [cut]"
        st.steered = list(texts)
        body = STEER_HEADER + "\n" + "\n---\n".join(t if len(t) <= STEER_MAX_CHARS else t[:STEER_MAX_CHARS] + cut for t in texts)
        last = st.msgs[-1] if st.msgs else None
        if last is not None and last.get("role") == "user":
            st.msgs[-1] = {**last, "content": _fold_content(last.get("content"), body)}
        else:
            st.msgs.append({"role": "user", "content": body})

    def _give_back(self, st: _Run) -> None:
        """The request that carried steer texts did not get an answer: hand the texts back, so a later request has them."""
        texts, st.steered = st.steered, []
        if texts and self.on_unseen is not None:
            try:
                self.on_unseen(st.session, texts)
            except Exception:
                pass

    def _drive(self, st: _Run) -> RunResult:
        schemas = self._schemas()
        use_text = self._text_mode or self.text_tool_calls is True
        while st.it < self.max_iterations:
            st.it += 1
            if st.cancel.is_set():
                if st.parts:                              # cancelled between pieces: keep what was written
                    return self._finish_parts(st, "", "cancelled")
                return self._done(st, "", "cancelled")
            self._take_steer(st)
            try:
                st.msgs = self._compress(st, int(max(self.budget.compress_at - _schema_tokens(schemas),
                                                     self.budget.compress_at // 2) / max(1.0, self.token_ratio)))
                undo = self._apply_nudge(st)
                try:
                    res = self._call(st, schemas)
                    st.steered = []                   # answered: the model has seen them
                finally:
                    undo()
            except _BudgetStop as e:
                self._give_back(st)
                if st.parts:                              # keep the pieces already written
                    return self._finish_parts(st, "", "budget")
                return self._done(st, str(e), "budget")
            except LLMError as e:
                self._give_back(st)
                if st.parts:                              # a continuation failed: the earlier pieces are not lost
                    return self._finish_parts(st, "", "cancelled" if st.cancel.is_set() else "truncated")
                if st.cancel.is_set():
                    return self._done(st, "", "cancelled")
                return self._done(st, str(e), "error", e.reason)
            from_text = False
            calls = res.tool_calls if schemas else []
            if not calls and self._tools_active and use_text and self.text_tool_calls is not False:
                # Strict by default: only explicit <tool_call> blocks. Unknown names become strikes.
                calls = extract_text_tool_calls(res.content, tagged_only=self.text_tool_calls is not True)
                from_text = bool(calls)
            if not calls:
                ignored = bool(res.tool_calls and not schemas and not self._text_mode)
                cut = res.finish_reason == "length"
                res.content = _drop_leading_think(res.content or "", cut)
                if schemas and not cut and not st.parts and self.text_tool_calls is None:
                    # native tools are on, so a call written as text is neither run nor an answer
                    written = extract_text_tool_calls(res.content, tagged_only=True)
                    if written and all(self.registry.get(c["function"]["name"]) for c in written):
                        st.msgs.append({"role": "assistant", "content": res.content})
                        st.strikes += 1
                        if st.strikes >= self.max_strikes:
                            return self._done(st, "Stopped: repeated invalid tool calls.", "strikes")
                        _append_user(st.msgs, TEXT_CALL_NOTICE)
                        continue
                # An answer cut by the output limit that ends in a loop is already known to be broken, so a lower bar
                # applies there: with a small context window the whole reply may be shorter than repetition_chars.
                content = res.content
                if self.line_resume and st.parts and st.parts[-1].endswith("\n"):
                    content = _next_lines(join_continuations(list(st.parts), at_lines=True), content)
                joined = join_continuations([*st.parts, content], at_lines=self.line_resume) if st.parts else content
                bar = min(self.repetition_chars, 4000) if cut else self.repetition_chars
                if res.finish_reason == "repetition" or (self.repetition_chars and is_runaway_repetition(joined, bar)):
                    text = trim_repetition(joined)
                    self._drop_pieces(st)
                    st.msgs.append({"role": "assistant", "content": text})
                    out = self._done(st, text, "repetition")
                    out.diagnosis = "the model fell into a loop and repeated the same text until its output limit"
                    return out
                if st.parts and not content.strip():            # the continuation came back empty: keep what was written
                    if not st.retried_piece:                    # one more try first
                        st.retried_piece = True
                        st.nudge = self.empty_nudge or None
                        continue
                    return self._finish_parts(st, "", "truncated")
                if cut and not ignored and content.strip() and st.conts < self.max_continuations:
                    if st.cont_from is None:
                        st.cont_from = len(st.msgs)
                    piece, st.held = _cut_at_line(content) if self.line_resume else (content, "")
                    st.parts.append(piece)
                    st.conts += 1
                    st.msgs.append({"role": "assistant", "content": piece})
                    if st.held and st.on_delta:
                        st.on_delta("\n")                # the screen shows the cut line; its rewrite starts on a new one
                    where = (CONTINUE_REDO_LINE if st.held else
                             CONTINUE_NEXT_LINE if self.line_resume and piece.endswith("\n") else CONTINUE_IN_PLACE)
                    _append_user(st.msgs, f"{CONTINUE_NOTICE} {where} Do not repeat what you already wrote and do not start over.")
                    continue
                if st.parts:
                    # A call written as text and split by the output limit is only whole once the pieces are joined. It is
                    # not run (a seam may have damaged its arguments), and it must not pass for an answer either.
                    split = (extract_text_tool_calls(joined, tagged_only=True)
                             if self._tools_active and not cut and self.text_tool_calls is not False else [])
                    if split and (use_text or all(self.registry.get(c["function"]["name"]) for c in split)):
                        out = self._finish_parts(st, content, "truncated")
                        out.diagnosis = "a tool call written as text was split by the output limit; it was not run"
                        return out
                    return self._finish_parts(st, content, "truncated" if cut else "done")
                if not res.content.strip() and not ignored:
                    # Thinking models can spend the whole output budget on reasoning and return nothing.
                    if not st.retried_empty:
                        st.retried_empty = True
                        st.nudge = self.empty_nudge or None
                        continue
                    out = self._done(st, "", "truncated" if cut else "empty")
                    gen = (res.usage or {}).get("completion_tokens") or 0
                    if not cut and gen and use_text:
                        out.diagnosis = (f"the model generated {gen} tokens but the server returned no text: its tool-call "
                                         "parser probably removed the <tool_call> block. Use native tool calling for "
                                         "this model (native_tools=True) instead of the text protocol.")
                    elif not cut and gen:
                        out.diagnosis = (f"the server reported {gen} generated tokens but returned no text "
                                         "(reasoning only, or output filtered by the server)")
                    return out
                if self.promise_check and self._tools_active and not cut and not ignored:
                    from .goal import promise_gate              # goal imports this module
                    gate = promise_gate(res.content, None)
                    if not gate.ok:
                        st.msgs.append({"role": "assistant", "content": res.content})
                        if not st.promised:
                            st.promised = True
                            _append_user(st.msgs, gate.feedback)
                            continue
                        out = self._done(st, res.content, "truncated")
                        out.diagnosis = "the answer ends by announcing work that was not done"
                        return out
                st.msgs.append({"role": "assistant", "content": res.content})
                return self._done(st, res.content,
                                  "tools_disabled_ignored" if ignored else ("truncated" if cut else "done"))
            # Truncated generation: arguments cannot be trusted.
            if res.finish_reason == "length":
                st.cut += 1
                st.msgs.append({"role": "assistant", "content": res.content})
                if st.cut >= 3:                      # the same oversized call again and again burns whole generations
                    return self._done(st, "Stopped: the tool call was cut off by the output limit three times in a row.",
                                      "truncated")
                _append_user(st.msgs, "Your previous tool call was cut off by the output "
                             "limit and was not run. Retry with shorter arguments.")
                continue
            st.cut = 0
            st.parts, st.cont_from = [], None            # tool calls follow: the cut-off text stays in the history as it is
            calls = self._unique_ids(calls)
            before = len(st.msgs)
            # saved BEFORE the tools run: a crash mid-batch then resumes with "this call may have applied"
            self._save_checkpoint(st, extra=[{"role": "assistant", "content": res.content or None, "tool_calls": calls}])
            outcome = self._exec_batch(calls, res.content, from_text, st, None)
            if outcome is not None:
                return outcome
            self._save_checkpoint(st)
            if not st.fails:
                st.retried_empty = False                 # the run is making progress: a later hiccup gets its own retry
            if (self.max_repeats or self.max_cycles) and (
                    self._repeated(st, calls, before, 24 if not self.max_cycles else max(24, 6 * self.max_cycles),
                                   bool(self.max_repeats)) >= self.max_repeats > 0):
                return self._done(st, "Stopped: the same tool call kept returning the same result.", "tool_repeat")
            if self.max_cycles and (n := self._cycle_reps(st)) < self.max_cycles:
                st.cycled = False                # the cycle broke: a later, different one is nudged again
            if self.max_cycles and n >= self.max_cycles:
                if n >= 2 * self.max_cycles:
                    return self._done(st, "Stopped: the model kept alternating between the same tool calls.", "tool_cycle")
                if not st.cycled:
                    st.cycled = True
                    last = next((m for m in reversed(st.msgs[before:]) if m.get("role") != "assistant"), None)
                    if last is not None and isinstance(last.get("content"), str):
                        last["content"] += ("\n[Note: you are repeating the same short sequence of calls. Change the "
                                            "approach, ask the user, or answer with what you have.]")
            if st.strikes >= self.max_strikes:
                return self._done(st, "Stopped: repeated invalid tool calls.", "strikes")
            if st.fails >= self.max_failures:
                return self._done(st, "Stopped: tool calls kept being denied or failing.", "tool_failures")
        # Iteration budget exhausted: one grace call without tools, asking for a summary.
        _append_user(st.msgs, "Iteration limit reached. Summarize progress and what remains.")
        try:
            res = self._call(st, None)
            st.msgs.append({"role": "assistant", "content": res.content})
            return self._done(st, res.content, "max_iterations")
        except _BudgetStop as e:
            return self._done(st, str(e), "budget")
        except LLMError as e:
            return self._done(st, str(e), "max_iterations", e.reason)

    # -- internals -----------------------------------------------------------
    def _keeper(self, st: _Run):
        return None if self.vault is None else (lambda text: self.vault.put(st.session, text))

    @staticmethod
    def _repeated(st: _Run, calls: list[dict], before: int, keep: int = 24, note: bool = True) -> int:
        """Count identical consecutive batches; at the third, tell the model to change its approach."""
        new = st.msgs[before:]
        results = [re.sub(r"<tool_result id=\S+ ", "<tool_result ", str(m.get("content")))
                   for m in new if m.get("role") != "assistant"]
        def canon(a):                    # same arguments with the keys in another order are the same call
            try:
                return json.dumps(json.loads(a) if isinstance(a, str) else a, sort_keys=True, ensure_ascii=True)
            except (TypeError, ValueError):
                return str(a)
        sig = json.dumps(sorted([(c.get("function") or {}).get("name"), canon((c.get("function") or {}).get("arguments"))]
                                for c in calls) + sorted(results), ensure_ascii=True, default=str)
        st.repeats = st.repeats + 1 if sig == st.seen else 1
        st.seen = sig
        st.sigs.append(sig)
        del st.sigs[:-keep]
        if note and st.repeats == 3 and new and isinstance(new[-1].get("content"), str):
            new[-1]["content"] += ("\n[Note: the same call returned the same result three times. Use different "
                                   "arguments or another tool, ask the user, or answer with what you have.]")
        return st.repeats

    @staticmethod
    def _cycle_reps(st: _Run) -> int:
        """How many full times the last 2 or 3 batches have repeated (A B A B ... counts 2 per pair). Identical
        batches in a row are not a cycle (max_repeats handles those)."""
        s, best = st.sigs, 0
        for p in (2, 3):
            if len(s) < 2 * p or len(set(s[-p:])) < 2:
                continue
            reps = 1
            while len(s) >= (reps + 1) * p and s[len(s) - (reps + 1) * p:len(s) - reps * p] == s[-p:]:
                reps += 1
            best = max(best, reps)
        return best

    @staticmethod
    def _attempt_hook(st: _Run):
        """Called before EVERY model request (retries, failover, schema retry, captions included)."""
        if not st.limits:
            return None

        def attempt() -> None:
            if why := st.limits.reserve():
                raise BudgetExceeded(why)
        return attempt

    def _call(self, st: _Run, schemas):
        # max_tokens = output reserve keeps prompt + output inside the window; a server that
        # rejects it as too large surfaces as CONTEXT_OVERFLOW and triggers compression below.
        kw: dict = {"max_tokens": self.budget.output_reserve, "cancel": st.cancel}
        hook = self._attempt_hook(st)
        if hook is not None:
            kw["on_attempt"] = hook
        if st.limits and st.limits.remaining_seconds() is not None:
            kw["timeout"] = max(1.0, st.limits.remaining_seconds())
        seam = None
        if st.on_delta is not None:
            if st.parts:                                  # a continuation: do not show the words repeated at the seam
                seam = _SeamFilter(join_continuations(list(st.parts), at_lines=self.line_resume), st.on_delta,
                                   at_lines=self.line_resume)
                kw["on_delta"] = seam
            else:
                kw["on_delta"] = st.on_delta
        held = None
        if st.on_delta is not None and getattr(st.on_delta, "holds", False):
            held = kw["on_delta"] = HeldDelta(kw["on_delta"])   # nobody sees this yet: a cut stream can be redone
        if (self.vision_fallback_role and has_images(st.msgs)
                and not chain_supports_vision(self.router, self.role)):
            def charge(u: dict) -> None:            # caption calls cost tokens and calls like any other
                st.usage["calls"] += 1
                st.usage["prompt_tokens"] += int(u.get("prompt_tokens") or 0)
                st.usage["completion_tokens"] += int(u.get("completion_tokens") or 0)
                if st.limits:
                    st.limits.spend(u, reserved=True)      # the request itself was reserved by on_attempt
            st.msgs[:] = caption_images(self.router, st.msgs, self.vision_fallback_role, on_usage=charge,
                                        on_attempt=hook)
        try:
            try:
                res = self.router.chat(self.role, _with_note(st.msgs, st.note), schemas, **kw)
            except LLMError as e:
                if e.reason is not Reason.CONTEXT_OVERFLOW:
                    raise
                shorter = self._compress(st, self.budget.compress_at // 2, keep_last=4)
                if messages_tokens(shorter) >= messages_tokens(st.msgs):
                    raise                                       # nothing could be cut: the same request would fail again
                st.msgs[:] = shorter
                res = self.router.chat(self.role, _with_note(st.msgs, st.note), schemas, **kw)
        finally:
            if held is not None:                                # on failure too: what was written is not thrown away
                held.release()
        if seam is not None:
            seam.flush()
        st.usage["calls"] += 1
        st.usage["prompt_tokens"] += int(res.usage.get("prompt_tokens") or 0)
        st.usage["completion_tokens"] += int(res.usage.get("completion_tokens") or 0)
        self._calibrate(st.msgs, schemas, res)
        if st.limits:
            st.limits.spend({**res.usage, "calls": 1}, reserved=True)
        return res

    @staticmethod
    def _unique_ids(calls):
        seen, out = set(), []
        for i, c in enumerate(calls):
            c = dict(c)
            cid = c.get("id") or f"call_{i}"
            while cid in seen:
                cid += "_x"
            seen.add(cid)
            c["id"] = cid
            out.append(c)
        return out

    def _gate_one(self, spec: ToolSpec, args: dict, session: str, override: str | None):
        """Gate a single resolved tool. Returns ("run",) | ("reply", text, valid) | ("pending",)."""
        if override is not None:                    # a human already decided (resume)
            try:
                why = self.gate.hard_deny(spec, args) if self.gate.hard_deny else None
            except Exception as e:                  # same fail-closed rule as PolicyGate.check
                why = f"hard_deny failed: {type(e).__name__}"
            if why or override not in ("once", "session", "pre_ok"):
                self.gate.record(session, spec, args, Decision.DENY, why or "user denied")
                return ("reply", f"Tool call refused by policy: {why or 'user denied'}", True)
            if override == "pre_ok":                # policy allowed it earlier; no human decided anything here
                d, w = self.gate.record(session, spec, args, Decision.ALLOW, "allowed before the batch stopped (resumed)")
                return ("run",) if d is Decision.ALLOW else ("reply", f"Tool call refused by policy: {w}", True)
            if override == "session" and spec.kind in CONFIRM_KINDS:
                override = "once"                   # same rule as PolicyGate.check: a tool that changes something is asked every time
            if override == "session":
                self.gate.grant(session, spec.name)
            d, w = self.gate.record(session, spec, args, Decision.ALLOW, f"approved:{override} (resumed)")
            if d is not Decision.ALLOW:             # the audit trail could not be written: nothing runs unrecorded
                return ("reply", f"Tool call refused by policy: {w}", True)
            return ("run",)
        decision, why = self.gate.check(spec, args, session)
        if decision is Decision.DENY:
            return ("reply", f"Tool call refused by policy: {why}", True)      # well-formed: not a strike
        if decision is Decision.PENDING:
            return ("pending",)
        return ("run",)

    def _prepare(self, call: dict, session: str, override: str | None, override_target: list | None = None):
        """Validate + gate one call (sequential: may prompt a human).
        Returns ("reply", text, valid) | ("run", spec, args) | ("pending", spec, args).
        Anything the model (or a hook) gets wrong becomes a reply, never an exception."""
        try:
            return self._prepare_inner(call, session, override, override_target)
        except Exception as e:
            return "reply", f"Tool call could not be processed ({type(e).__name__}).", False

    def _prepare_inner(self, call: dict, session: str, override: str | None, override_target: list | None = None):
        fn = call.get("function") or {}
        if not isinstance(fn, dict):
            return "reply", "Malformed tool call.", False
        if fn.get("name") == INVALID_CALL:
            return "reply", ("Your <tool_call> block could not be used: it was not valid JSON, or had text after it. "
                             'Resend ONLY the block, for example <tool_call>{"name": "...", "arguments": {...}}'
                             "</tool_call>, with nothing after it."), False
        name = self.registry.repair_name(fn.get("name", ""))
        if name is None:
            return "reply", f"Unknown tool '{fn.get('name')}'. Available: {', '.join(self.registry.names())}", False
        spec = self.registry.get(name)
        args, err = parse_args(fn.get("arguments"))
        if args is None:
            return "reply", f"Invalid arguments: {err}", False
        args = coerce_args(spec.parameters, args)
        targets = [(spec, args)]
        if spec.resolve is not None:                # meta tool: the gate must also judge the tool that will run
            inner = spec.resolve(args)
            if inner:
                i_spec, i_args = inner
                i_args = coerce_args(i_spec.parameters, i_args) if isinstance(i_args, dict) else None
                errs = validate_args(i_spec.parameters, i_args) if i_args is not None else ["arguments must be an object"]
                if errs:                            # judge only well-formed inner calls
                    return "reply", f"Invalid arguments for {i_spec.name}: " + "; ".join(errs[:5]), False
                targets.append((i_spec, i_args))
        remaining = list(override_target or ())
        for t_spec, t_args in targets:
            ov = override
            if override is not None and override_target is not None:
                # Only the targets seen when the batch stopped may reuse the decision; a changed or extra
                # target is judged afresh.
                if t_spec.name in remaining:
                    remaining.remove(t_spec.name)
                else:
                    ov = None
            r = self._gate_one(t_spec, t_args, session, ov)
            if r[0] == "reply":
                return r
            if r[0] == "pending":
                return "pending", t_spec, t_args
        return "run", spec, args, all(t.readonly for t, _ in targets), [t.name for t, _ in targets]

    @staticmethod
    def _would_run(spec: ToolSpec, args: dict) -> bool:
        """True when the registry would actually invoke the tool (arguments valid, schema usable)."""
        try:
            return not validate_args(spec.parameters, args)
        except Exception:
            return False

    def _run_tool(self, spec: ToolSpec, args: dict, st: _Run) -> str:
        if st.limits is None and st.deleg is None:          # one shared cap for every delegation in this run
            st.deleg = RunBudget(max_calls=300)
        tok = RUN_CONTEXT.set((st.cancel, st.limits or st.deleg, self.gate, st.session,
                               tuple(self.registry.names())))   # delegate_task inherits these
        try:
            out = self.registry.call(spec, args, max_tokens=self.budget.tool_result_cap,
                                spill=None if spec.name == "recall_result" else self._keeper(st))
        finally:
            RUN_CONTEXT.reset(tok)
        return out.content if out.ok else f"ERROR: {out.content}"

    def _exec_batch(self, calls: list[dict], content: str, from_text: bool, st: _Run,
                    decisions: dict[str, str] | None, pending_ids: set[str] | None = None,
                    pre_ok: set[str] | None = None,
                    pending_targets: dict[str, str] | None = None) -> RunResult | None:
        """Runs one batch of tool calls and appends the assistant + result messages.
        Returns a RunResult only when the batch must wait for a human."""
        def override_for(cid: str) -> str | None:
            if decisions is None:
                return None
            if cid in (pending_ids or ()):
                d = decisions.get(cid, "deny")
                return d if d in ("once", "session") else "deny"    # "pre_ok" is internal: a caller cannot send it
            if cid in (pre_ok or ()):
                return "pre_ok"                      # already allowed by policy before the batch stopped: never ask
                #                                      twice, and never log it as a human approval
            return "deny"                            # not asked and not pre-approved: a human never saw it
        if st.limits is None and st.deleg is None:          # create before any worker thread starts
            st.deleg = RunBudget(max_calls=300)
        prepared = [self._prepare(c, st.session, override_for(c["id"]),
                                  (pending_targets or {}).get(c["id"]) if (c["id"] in (pending_ids or ()) or
                                                                           c["id"] in (pre_ok or ())) else None)
                    for c in calls]
        pend = [(c, p) for c, p in zip(calls, prepared) if p[0] == "pending"]
        if pend:                                    # nothing of this batch is recorded or executed yet
            info = [{"call_id": c["id"], "tool": p[1].name, "kind": p[1].kind, "args": p[2]} for c, p in pend]
            rs = {"token": secrets.token_hex(16), "session": st.session, "calls": calls, "content": content,
                  "from_text": from_text, "pending_ids": [c["id"] for c, _ in pend],
                  "pre_ok": [c["id"] for c, p in zip(calls, prepared) if p[0] == "run"],
                  "pending_targets": {**{c["id"]: [p[1].name] for c, p in pend},
                                      **{c["id"]: list(p[4]) for c, p in zip(calls, prepared) if p[0] == "run"}},
                  "pending_digest": hashlib.sha256(json.dumps(info, sort_keys=True, ensure_ascii=True,
                                                              default=str).encode()).hexdigest(),
                  "iterations": st.it, "usage": dict(st.usage), "mutated": st.mutated,
                  "exp": time.time() + self.approval_ttl}
            rs["sig"] = self._sign(st.msgs, rs)
            return RunResult("", st.msgs, st.it, "needs_approval", dict(st.usage), None, st.mutated, info, rs)
        texts: list[str | None] = [p[1] if p[0] == "reply" else None for p in prepared]
        todo = [i for i, p in enumerate(prepared) if p[0] == "run"]
        for i in todo:
            if not prepared[i][3] and self._would_run(prepared[i][1], prepared[i][2]):
                st.mutated = True                   # a write that passed validation may have had effects, even if it fails
        if self.parallel_tools > 1 and len(todo) > 1 and all(prepared[i][3] for i in todo):
            with ThreadPoolExecutor(max_workers=min(self.parallel_tools, len(todo))) as ex:
                for i, t in zip(todo, ex.map(lambda i: (self._run_tool(prepared[i][1], prepared[i][2], st) if not st.cancel.is_set()
                                                       else "ERROR: not run: the run was cancelled"), todo)):
                    texts[i] = t
        else:
            for i in todo:
                texts[i] = (self._run_tool(prepared[i][1], prepared[i][2], st) if not st.cancel.is_set()
                            else "ERROR: not run: the run was cancelled")      # a stop must not let the rest of the batch write
        if from_text:     # text protocol: no tool role; results come back in one user turn
            st.msgs.append({"role": "assistant", "content": content})
            st.msgs.append({"role": "user", "content": "\n\n".join(
                f"<tool_result id={c['id']} name={c['function']['name']}>\n{escape_tool_result(str(t))}\n</tool_result>"
                for c, t in zip(calls, texts))})
        else:
            st.msgs.append({"role": "assistant", "content": content or None, "tool_calls": calls})
            for c, t in zip(calls, texts):          # results keep the model's call order
                st.msgs.append({"role": "tool", "tool_call_id": c["id"], "content": t})
        if self.ledger is not None:
            for p, t in zip(prepared, texts):
                if p[0] == "run" and t and not t.startswith("ERROR:"):
                    try:
                        self.ledger.add(st.session, t)
                    except Exception:               # keeping evidence is best effort; it must not end the run
                        pass
        valid_any = any((p[0] != "reply") or p[2] for p in prepared)
        st.strikes = 0 if valid_any else st.strikes + 1
        clean = all(prepared[i][0] == "run" and not (texts[i] or "").startswith("ERROR:") for i in range(len(calls)))
        st.fails = 0 if clean else st.fails + 1      # only a fully clean batch resets: one good call cannot mask denials
        return None

    def _finish_parts(self, st: _Run, last: str, reason: str) -> RunResult:
        """An answer written in several pieces: join them, keep ONE assistant message in the history."""
        text = join_continuations([*st.parts, last] if last else list(st.parts), at_lines=self.line_resume)
        if not last:
            text += st.held                  # nothing replaced the line that was taken off: give it back
        AgentLoop._drop_pieces(st)
        st.msgs.append({"role": "assistant", "content": text})
        return AgentLoop._done(st, text, reason)

    @staticmethod
    def _drop_pieces(st: _Run) -> None:
        """Take the continuation exchange (the pieces and our "continue" requests) off the end of the history, so one
        answer is left. Matches by content, so it still works after the context was compressed."""
        pieces = set(st.parts)
        while st.msgs:
            m = st.msgs[-1]
            c = m.get("content")
            if m.get("role") == "assistant" and c in pieces and not m.get("tool_calls"):
                st.msgs.pop()
            elif m.get("role") == "user" and isinstance(c, str) and c.startswith(CONTINUE_NOTICE):
                st.msgs.pop()
            else:
                break

    @staticmethod
    def _done(st: _Run, final: str, reason: str, error_reason: Reason | None = None) -> RunResult:
        return RunResult(final, st.msgs, st.it, reason, dict(st.usage), error_reason, st.mutated)
