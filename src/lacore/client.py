"""OpenAI-compatible client (stdlib only): chat (+streaming), embeddings, rerank, and a role Router.

The client owns retries (no SDK-level retries), honors Retry-After (seconds or HTTP-date), reports
overload to subscribers (so concurrency limiters react early), and never feeds the model's
reasoning text back into history.
"""
from __future__ import annotations

import asyncio
import copy
import email.utils
import http.client
import json
import math
import random
import ssl
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable

from .budget import chunk_text, estimate_tokens, has_images
from .errors import FALLBACK, LLMError, Reason, classify
from .models import DEFAULT_ROLE_MAP, Catalog
from .redact import redact

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow redirects: urllib would re-send Authorization to the new host."""

    def redirect_request(self, *a, **kw):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)

_OVERLOAD = {Reason.RATE_LIMIT, Reason.OVERLOADED, Reason.TIMEOUT}


@dataclass
class ChatResult:
    content: str
    tool_calls: list[dict]
    finish_reason: str
    usage: dict
    model: str
    reasoning: str = ""          # kept for logging only; never re-sent
    raw: dict = field(default_factory=dict, repr=False)


def _text_of(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):                 # some servers return content parts
        return "".join(p.get("text", "") if isinstance(p, dict) and isinstance(p.get("text"), str) else
                       (p if isinstance(p, str) else "") for p in content)
    return ""


def _clean_calls(calls) -> list[dict]:
    out = []
    for c in calls if isinstance(calls, list) else []:
        fn = c.get("function") if isinstance(c, dict) else None
        if not isinstance(fn, dict) or not isinstance(fn.get("name", ""), str):
            continue
        args = fn.get("arguments", "")
        if not isinstance(args, (str, dict)):
            args = ""
        out.append({**c, "id": c.get("id") if isinstance(c.get("id"), str) else "", "type": "function",
                    "function": {"name": fn.get("name", ""), "arguments": args}})
    return out


def _clean_usage(u) -> dict:
    if not isinstance(u, dict):
        return {}
    scalars = {k: (int(v) if k in ("prompt_tokens", "completion_tokens", "total_tokens") else v)
               for k, v in u.items()
               if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and v >= 0}
    counted = ("prompt_tokens", "completion_tokens", "total_tokens")      # accounting keys must be plain numbers
    return scalars | {k: v for k, v in u.items() if isinstance(v, dict) and k not in counted}


def _retry_after(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        dt = email.utils.parsedate_to_datetime(value)
        return max(0.0, dt.timestamp() - time.time())
    except (TypeError, ValueError):
        return None


class ChatClient:
    def __init__(self, base_url: str, api_key: str | None = None, timeout: float = 600.0,
                 max_retries: int = 3, backoff_base: float = 2.0, backoff_max: float = 60.0,
                 sleep: Callable[[float], None] = time.sleep, rng: random.Random | None = None,
                 ca_file: str | None = None, verify_tls: bool = True, repetition_guard_chars: int = 16000,
                 stream_max_seconds: float | None = None):
        """ca_file: PEM bundle of an internal CA (closed networks). verify_tls=False disables certificate
        checks entirely: only for a throw-away test against a self-signed server, never in production.
        repetition_guard_chars: a streamed reply that has grown past this many characters and ends in one unit repeated
        again and again (a model stuck in a loop) is cut off there; the result has finish_reason "repetition". 0 = off.
        stream_max_seconds: opt-in wall limit for ONE streamed attempt (the per-read timeout never fires on a stream that
        keeps producing). Each retry gets the full time. None = no limit."""
        self.repetition_guard_chars, self.stream_max_seconds = int(repetition_guard_chars or 0), stream_max_seconds
        if not base_url.lower().startswith(("http://", "https://")):
            raise ValueError("base_url must be an http:// or https:// address")      # the default opener would also open file: and ftp:
        self.base_url = base_url.rstrip("/")
        self._opener = _OPENER
        if base_url.lower().startswith("https://") and (ca_file or not verify_tls):
            ctx = (ssl.create_default_context(cafile=ca_file) if verify_tls
                   else ssl._create_unverified_context())          # explicit opt-out, see docstring
            self._opener = urllib.request.build_opener(_NoRedirect, urllib.request.HTTPSHandler(context=ctx))
        self.api_key, self.timeout = api_key, timeout
        self.max_retries, self.backoff_base, self.backoff_max = max_retries, backoff_base, backoff_max
        self._sleep, self._rng = sleep, rng or random.Random()
        self.overload_hooks: list[Callable[[Reason], None]] = []   # called on each 429/503/timeout

    # -- transport -------------------------------------------------------
    def _open(self, path: str, payload: dict, timeout: float | None):
        req = urllib.request.Request(
            self.base_url + path, data=None if payload is None else json.dumps(payload).encode("utf-8"),
            method="GET" if payload is None else "POST",
            headers={"Content-Type": "application/json",
                     **({"Authorization": f"Bearer {self.api_key}"} if self.api_key else {})})
        try:
            return self._opener.open(req, timeout=timeout or self.timeout)
        except urllib.error.HTTPError as e:
            try:
                body = e.read(4096).decode("utf-8", "replace")[:2000]
            except (OSError, http.client.HTTPException):
                body = ""                                  # an error body that stalls or is cut off: the status still classifies it
            finally:
                e.close()
            if 300 <= e.code < 400:
                raise LLMError(Reason.BAD_REQUEST, f"redirect refused (status {e.code})", e.code) from None
            ra = _retry_after(e.headers.get("Retry-After") if e.headers else None)
            raise LLMError(classify(e.code, body), redact(body)[:300], e.code, ra) from None
        except TimeoutError:
            raise LLMError(Reason.TIMEOUT, "request timed out") from None
        except urllib.error.URLError as e:
            if isinstance(e.reason, TimeoutError):          # a connect timeout is a timeout, not "the network"
                raise LLMError(Reason.TIMEOUT, "connection timed out") from None
            raise LLMError(Reason.NETWORK, str(e.reason)) from None
        except (OSError, http.client.HTTPException) as e:
            raise LLMError(Reason.NETWORK, f"{type(e).__name__}: {e}") from None

    def _post(self, path: str, payload: dict, timeout: float | None = None) -> dict:
        resp = self._open(path, payload, timeout)
        try:
            with resp:
                return json.loads(_read_capped(resp).decode("utf-8"))
        except TimeoutError:
            raise LLMError(Reason.TIMEOUT, "response timed out") from None
        except (OSError, http.client.HTTPException) as e:
            raise LLMError(Reason.NETWORK, f"{type(e).__name__}: {e}") from None
        except (ValueError, RecursionError) as e:            # JSONDecodeError/UnicodeDecodeError are ValueErrors
            raise LLMError(Reason.SERVER, f"invalid response body: {type(e).__name__}") from None

    def _delay(self, attempt: int, err: LLMError) -> float:
        if err.retry_after is not None:
            return min(err.retry_after, self.backoff_max)
        return min(self.backoff_max, self.backoff_base * (2 ** attempt)) * (0.5 + self._rng.random() / 2)

    def _with_retries(self, fn: Callable[[], Any], started: Callable[[], bool] = lambda: False,
                      cancel: Any = None) -> Any:
        """cancel: anything with is_set()/wait(timeout) (CancelToken, threading.Event). A cancelled caller leaves
        the back-off at once and gets the last error flagged `cancelled`, instead of sitting it out."""
        attempt = 0
        while True:
            try:
                return fn()
            except LLMError as e:
                if cancel is not None and cancel.is_set():
                    e.cancelled = True        # the caller already gave up: whatever failed, do not retry or fail over
                if started():
                    e.partial = True          # text already reached the caller: no retry, no failover
                    raise
                if getattr(e, "cancelled", False) or not e.retryable or attempt >= self.max_retries:
                    raise
                if e.reason in _OVERLOAD:
                    for hook in list(self.overload_hooks):
                        try:
                            hook(e.reason)
                        except Exception:
                            pass
                if e.retry_after is not None and e.retry_after > self.backoff_max:
                    raise                     # the server asks for a longer wait than we allow: retrying sooner is just refused again
                delay = self._delay(attempt, e)
                if cancel is not None and self._sleep is time.sleep:
                    if cancel.wait(delay):    # real waiting: wake as soon as the token is set
                        e.cancelled = True
                        raise
                else:
                    self._sleep(delay)        # an injected sleeper (tests, hosts) is always honoured
                    if cancel is not None and cancel.is_set():
                        e.cancelled = True
                        raise
                attempt += 1

    # -- chat ------------------------------------------------------------
    def chat(self, model: str, messages: list[dict], tools: list[dict] | None = None,
             max_tokens: int | None = None, temperature: float | None = None,
             extra: dict | None = None, timeout: float | None = None,
             on_delta: Callable[[str], None] | None = None,
             on_attempt: Callable[[], None] | None = None, cancel: Any = None) -> ChatResult:
        """`on_attempt` runs before EVERY HTTP attempt (retries included); whatever it raises
        (e.g. BudgetExceeded) propagates unchanged: no retry, no wrapping, no failover.
        `cancel` (CancelToken/Event): wakes a retry back-off early; the error then carries `cancelled=True`."""
        payload: dict[str, Any] = {"model": model, "messages": messages}
        if tools:
            payload["tools"] = tools
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens
        if temperature is not None:
            payload["temperature"] = temperature
        payload.update(extra or {})
        if on_delta is not None:
            return self._chat_stream(payload, model, timeout, on_delta, on_attempt, cancel)

        def once() -> ChatResult:
            if on_attempt is not None:
                on_attempt()
            return self._parse(self._post("/chat/completions", payload, timeout), model)
        return self._with_retries(once, cancel=cancel)

    async def achat(self, *a, **kw) -> ChatResult:
        """Async wrapper for FastAPI hosts; the sync path serves Flask/threaded hosts."""
        return await asyncio.to_thread(self.chat, *a, **kw)

    def _chat_stream(self, payload: dict, model: str, timeout: float | None,
                     on_delta: Callable[[str], None],
                     on_attempt: Callable[[], None] | None = None, cancel: Any = None) -> ChatResult:
        payload = {**payload, "stream": True, "stream_options": {"include_usage": True}}
        state = {"emitted": False}

        def once() -> ChatResult:
            if on_attempt is not None:
                on_attempt()
            drop = getattr(on_delta, "drop", None)
            if drop is not None:                              # held text of an earlier attempt or model
                drop()
            resp = self._open("/chat/completions", payload, timeout)
            try:
                with resp:
                    ctype = (resp.headers.get("Content-Type") or "").lower()
                    if "text/event-stream" not in ctype:      # server ignored stream=true
                        data = json.loads(_read_capped(resp).decode("utf-8"))
                        res = self._parse(data, model)
                        if res.content:
                            state["emitted"] = not getattr(on_delta, "holds", False)
                            on_delta(res.content)
                        return res
                    return self._read_stream(resp, model, on_delta, state, cancel, self.repetition_guard_chars,
                                             (time.monotonic() + self.stream_max_seconds) if self.stream_max_seconds else None)
            except TimeoutError:
                raise LLMError(Reason.TIMEOUT, "stream stalled") from None
            except (OSError, http.client.HTTPException) as e:
                raise LLMError(Reason.NETWORK, f"{type(e).__name__}: {e}") from None
            except (ValueError, RecursionError) as e:
                raise LLMError(Reason.SERVER, f"invalid stream body: {type(e).__name__}") from None

        return self._with_retries(once, started=lambda: state["emitted"], cancel=cancel)

    @staticmethod
    def _read_stream(resp, model: str, on_delta, state, cancel=None, guard_chars: int = 0, deadline: float | None = None) -> ChatResult:
        from .repetition import RunawayStreamWatch
        watch = RunawayStreamWatch(guard_chars) if guard_chars else None
        looped = False
        content, reasoning, finish, usage, done = [], [], "", {}, False
        progress = getattr(on_delta, "progress", None)
        calls: dict[int, dict] = {}
        total = 0
        readline = getattr(resp, "readline", None)       # real HTTP responses; plain iterables keep working
        lines = None if readline else iter(resp)
        while True:
            # Bounded read: a line with no newline must not be buffered whole before the size check can run.
            raw = readline(MAX_RESPONSE_BYTES - total + 1) if readline else next(lines, b"")
            if not raw:
                break
            if deadline is not None and time.monotonic() > deadline:
                raise LLMError(Reason.TIMEOUT, "the stream ran longer than stream_max_seconds")
            if cancel is not None and cancel.is_set():        # Stop must end the generation, not wait for it to finish
                e = LLMError(Reason.UNKNOWN, "cancelled while streaming")
                e.cancelled = True
                raise e
            total += len(raw)
            if total > MAX_RESPONSE_BYTES:
                raise LLMError(Reason.SERVER, f"stream larger than {MAX_RESPONSE_BYTES} bytes")
            line = raw.decode("utf-8", "replace").strip()
            if not line.startswith("data:"):
                continue
            body = line[5:].strip()
            if body == "[DONE]":
                done = True
                break
            try:
                chunk = json.loads(body)
            except (json.JSONDecodeError, RecursionError):
                continue
            if not isinstance(chunk, dict):
                continue
            if progress is not None:                     # any chunk (thinking, tool arguments) is a sign of life
                progress()
            if chunk.get("error"):                       # in-band error: not an empty success
                err = chunk["error"]
                msg = err.get("message") if isinstance(err, dict) else err
                from .redact import redact
                kind = classify(400, str(msg))                  # a context overflow inside the stream is still an overflow: compress, do not resend
                raise LLMError(Reason.CONTEXT_OVERFLOW if kind is Reason.CONTEXT_OVERFLOW else Reason.SERVER,
                               "stream error: " + redact(str(msg))[:300])
            if isinstance(chunk.get("usage"), dict) and chunk["usage"]:
                usage = chunk["usage"]
            choices = chunk.get("choices")
            for ch in choices if isinstance(choices, list) else []:
                if not isinstance(ch, dict):
                    continue
                d = ch.get("delta")
                d = d if isinstance(d, dict) else {}
                piece = _text_of(d.get("content"))
                if piece:
                    content.append(piece)
                    state["emitted"] = not getattr(on_delta, "holds", False)   # held text was not shown
                    on_delta(piece)
                    if watch is not None and watch.feed(piece):
                        looped = True
                r = d.get("reasoning_content") or d.get("reasoning")
                if isinstance(r, str) and r:
                    reasoning.append(r)
                tcs = d.get("tool_calls")
                for tc in tcs if isinstance(tcs, list) else []:
                    if not isinstance(tc, dict):
                        continue
                    idx = tc.get("index")
                    if not isinstance(idx, int) or isinstance(idx, bool):
                        if calls and not tc.get("id"):
                            idx = max(calls)                        # no index, no id: continuation of the last call
                        else:
                            idx = (max(calls) + 1) if calls else 0  # a new call announces itself with an id
                    slot = calls.setdefault(idx, {"id": "", "type": "function",
                                                                  "function": {"name": "", "arguments": ""}})
                    slot["id"] = tc.get("id") or slot["id"]
                    fn = tc.get("function")
                    fn = fn if isinstance(fn, dict) else {}
                    nm, ar = fn.get("name"), fn.get("arguments")
                    slot["function"]["name"] += nm if isinstance(nm, str) else ""
                    slot["function"]["arguments"] += ar if isinstance(ar, str) else ""
                    # Not "emitted": nothing was shown or executed, so a retry cannot duplicate output.
                if isinstance(ch.get("finish_reason"), str) and ch["finish_reason"]:
                    finish = ch["finish_reason"]
            if looped:
                break                                 # stop reading: the rest would be more of the same
        if looped:
            finish = "repetition"
        if not done and not finish:      # connection closed mid-answer: never report a cut-off stream as success
            raise LLMError(Reason.NETWORK, "stream ended before the model finished")
        return ChatResult("".join(content), _clean_calls([calls[i] for i in sorted(calls)]),
                          finish if isinstance(finish, str) else "", _clean_usage(usage), model, "".join(reasoning))

    @staticmethod
    def _parse(data: dict, model: str) -> ChatResult:
        try:
            ch = data["choices"][0]
            msg = ch.get("message") or {}
            if not isinstance(msg, dict) or not isinstance(msg.get("tool_calls") or [], list):
                raise TypeError("bad message")
        except (KeyError, IndexError, TypeError, AttributeError):
            raise LLMError(Reason.SERVER, "response has no choices") from None
        reasoning = msg.get("reasoning_content") or msg.get("reasoning") or ""
        fin = ch.get("finish_reason")
        return ChatResult(
            content=_text_of(msg.get("content")), tool_calls=_clean_calls(msg.get("tool_calls")),
            finish_reason=fin if isinstance(fin, str) else "", usage=_clean_usage(data.get("usage")),
            model=model, reasoning=reasoning if isinstance(reasoning, str) else "", raw=data)

    # -- embeddings / rerank --------------------------------------------
    def embed(self, texts: list[str], model: str = "BAAI/bge-m3", batch_size: int = 32,
              max_input_tokens: int = 7000, timeout: float | None = None) -> list[list[float]]:
        """One vector per input text. Over-long inputs are truncated to the model limit (use
        `chunk_text` first when you need every part embedded)."""
        out: list[list[float]] = []
        for i in range(0, len(texts), batch_size):
            batch = [t if estimate_tokens(t) <= max_input_tokens else chunk_text(t, max_input_tokens)[0]
                     for t in texts[i:i + batch_size]]
            data = self._with_retries(lambda b=batch: self._post("/embeddings", {"model": model, "input": b}, timeout))
            rows = data.get("data") if isinstance(data, dict) else None
            if not isinstance(rows, list) or len(rows) != len(batch):
                raise LLMError(Reason.SERVER, "embedding response does not match the request")
            if not all(isinstance(r, dict) and isinstance(r.get("embedding"), list) for r in rows):
                raise LLMError(Reason.SERVER, "embedding response rows are malformed")
            vecs = [r["embedding"] for r in sorted(
                rows, key=lambda r: r.get("index") if isinstance(r.get("index"), int) else 0)]
            if not all(v and all(isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x) for x in v)
                       for v in vecs) or len({len(v) for v in vecs}) != 1:
                raise LLMError(Reason.SERVER, "embedding vectors are empty, non-numeric or of unequal length")
            out += vecs
        return out

    def models_raw(self, timeout: float | None = None) -> dict:
        """GET /models as a dict ({} when the body is not a JSON object)."""
        resp = self._open("/models", None, timeout or 15)
        try:
            with resp:
                data = json.loads(_read_capped(resp).decode("utf-8"))
        except (ValueError, RecursionError):
            raise LLMError(Reason.SERVER, "invalid /models body") from None
        except TimeoutError:
            raise LLMError(Reason.TIMEOUT, "reading /models timed out") from None
        except (OSError, http.client.HTTPException) as e:
            raise LLMError(Reason.NETWORK, f"{type(e).__name__} while reading /models") from None
        return data if isinstance(data, dict) else {}

    def list_models(self, timeout: float | None = None) -> list[str]:
        """Model ids the server reports at GET /models (empty list when the server does not expose it)."""
        rows = self.models_raw(timeout).get("data")
        return [r["id"] for r in rows if isinstance(r, dict) and isinstance(r.get("id"), str)]             if isinstance(rows, list) else []

    def context_window(self, model: str, timeout: float | None = None) -> int | None:
        """The context length the server reports for `model` (vLLM max_model_len, or context_length), else None.
        A lookup only: nothing here changes the catalog; the host decides whether to trust it."""
        rows = self.models_raw(timeout).get("data")
        for row in rows if isinstance(rows, list) else []:
            if isinstance(row, dict) and row.get("id") == model:
                for key in ("max_model_len", "context_length", "max_context_length"):
                    if isinstance(row.get(key), bool):
                        continue
                    try:
                        n = int(row.get(key))
                    except (TypeError, ValueError, OverflowError):
                        continue
                    if n > 0:
                        return n
        return None

    def rerank(self, query: str, documents: list[str], model: str = "BAAI/bge-reranker-v2-m3",
               top_n: int | None = None, timeout: float | None = None) -> list[tuple[int, float]]:
        """[(document_index, score)] best first. Accepts Cohere-style {results:[{index,relevance_score}]}
        and TEI-style [{index,score}] responses."""
        payload: dict[str, Any] = {"model": model, "query": query, "documents": documents}
        if top_n is not None:
            payload["top_n"] = top_n
        data = self._with_retries(lambda: self._post("/rerank", payload, timeout))
        rows = data.get("results") if isinstance(data, dict) else data
        if not isinstance(rows, list):
            raise LLMError(Reason.SERVER, "rerank response has no results")
        try:
            pairs = [(int(r["index"]), float(r.get("relevance_score", r.get("score")))) for r in rows]
        except (KeyError, TypeError, ValueError, OverflowError, AttributeError):
            raise LLMError(Reason.SERVER, "rerank response is malformed") from None
        if any(not (0 <= i < len(documents)) or not math.isfinite(sc) for i, sc in pairs):
            raise LLMError(Reason.SERVER, "rerank response has an index out of range or a score that is not a number")
        pairs.sort(key=lambda p: -p[1])
        return pairs[:top_n] if top_n else pairs


MAX_RESPONSE_BYTES = 64 * 1024 * 1024        # a chat/embedding response bigger than this is a misbehaving server


def _read_capped(resp, limit: int = MAX_RESPONSE_BYTES) -> bytes:
    data = resp.read(limit + 1)
    if len(data) > limit:
        raise LLMError(Reason.SERVER, f"response larger than {limit} bytes")
    return data


def strip_schema_keywords(tools: list[dict], keys=("pattern", "format")) -> list[dict]:
    """Remove regex-like keywords some local servers cannot convert to grammars."""
    def walk(node, names=False):
        if isinstance(node, dict):
            if names:                               # a "properties" mapping: keys are parameter names, keep them
                return {k: walk(v) for k, v in node.items()}
            return {k: walk(v, k in ("properties", "$defs", "definitions", "patternProperties"))
                    for k, v in node.items() if k not in keys}
        if isinstance(node, list):
            return [walk(v) for v in node]
        return node
    return walk(copy.deepcopy(tools))


class HeldDelta:
    """An on_delta that keeps the text of ONE request until the request is over. Nothing has reached anybody yet, so a
    cut stream may still be retried or answered by another model: the client clears it at the start of every attempt.
    `release()` hands the text on."""

    holds = True

    def __init__(self, sink: Callable[[str], None]):
        self.sink, self.pieces = sink, []

    def __call__(self, piece: str) -> None:
        self.pieces.append(piece)

    def drop(self) -> None:
        self.pieces.clear()

    def release(self) -> None:
        pieces, self.pieces = self.pieces, []
        for piece in pieces:
            self.sink(piece)


def held_until_done(sink: Callable[[str], None]) -> Callable[[str], None]:
    """An on_delta for a host that can wait: the text of each request reaches `sink` when that request has completed, so a
    cut stream can still be retried or answered by a backup model (at the price of no token-by-token display)."""
    def deliver(piece: str) -> None:
        sink(piece)
    deliver.holds = True
    return deliver


class Router:
    """role -> fallback chain of models; one place for failover and usage accounting."""

    COOLDOWN_REASONS = (Reason.RATE_LIMIT, Reason.OVERLOADED, Reason.NETWORK, Reason.TIMEOUT, Reason.SERVER)

    def __init__(self, client: ChatClient, catalog: Catalog | None = None,
                 role_map: dict[str, tuple[str, ...]] | None = None, *, cooldown_base: float = 60.0,
                 cooldown_max: float = 3600.0, clock: Callable[[], float] = time.monotonic,
                 on_failover: Callable[[dict], None] | None = None):
        """on_failover: called with one record for every attempt that failed, and once per cooldown for a model that was passed
        over because it is cooling down (the last 50 are also kept in `failovers`): at, role, kind ("failed"|"skipped"), model, reason,
        status, retry_after, message (masked, shortened) and next (the model tried after it, None if this was the end).
        An exception raised by the callback is ignored.

        cooldown_base / cooldown_max: a model that failed (after the client's own retries) with a rate limit, overload,
        network, timeout or server error is skipped for min(base * 2**(strikes-1), max) seconds, or for the server's
        Retry-After when it gave one, as long as another model of the chain is ready. A success clears it. 0 = off.
        Without this every call walks the chain from the top and pays the dead model's full retries first."""
        self.client, self.catalog = client, catalog or Catalog()
        self.role_map = role_map or DEFAULT_ROLE_MAP
        self.cooldown_base, self.cooldown_max, self._clock = float(cooldown_base), float(cooldown_max), clock
        self._cool: dict[str, list] = {}                     # model -> [ready at, strikes, reason, skip noted]
        self.failovers: deque[dict] = deque(maxlen=50)
        self.on_failover = on_failover
        self.usage = {"prompt_tokens": 0, "completion_tokens": 0, "calls": 0}  # process-wide totals
        self._lock = threading.Lock()

    def chain(self, role: str) -> tuple[str, ...]:
        if role not in self.role_map:
            raise KeyError(f"unknown role {role!r}")
        return self.role_map[role]

    def chat(self, role: str, messages: list[dict], tools: list[dict] | None = None, **kw) -> ChatResult:
        chain = self.chain(role)
        if has_images(messages):
            chain = tuple(m for m in chain if self.catalog.get(m).vision)
            if not chain:
                raise LLMError(Reason.BAD_REQUEST, f"role {role!r} has no vision-capable model for image input")
        if not chain:
            raise LLMError(Reason.BAD_REQUEST, f"role {role!r} has no model configured")
        last: LLMError | None = None
        order = self._order(chain)
        self._note_skipped(role, chain, order)
        for i, model in enumerate(order):
            following = order[i + 1] if i + 1 < len(order) else None
            try:
                res = self._one(model, messages, tools, **kw)
            except LLMError as e:
                last = e
                if getattr(e, "partial", False):
                    self._note(role, "failed", model, e, None)
                    raise                    # output was already streamed: failing over would duplicate it
                if getattr(e, "cancelled", False):
                    raise                    # the caller gave up: do not start a request on another model
                self._arm(model, e)
                self._note(role, "failed", model, e, following if e.reason in FALLBACK or e.retryable else None)
                # Overflow is a per-conversation problem: the loop must compress, not switch model.
                if e.reason in FALLBACK or e.retryable:
                    continue
                raise
            u = res.usage
            with self._lock:
                self._cool.pop(model, None)
                self.usage["prompt_tokens"] += int(u.get("prompt_tokens") or 0)
                self.usage["completion_tokens"] += int(u.get("completion_tokens") or 0)
                self.usage["calls"] += 1
            return res
        assert last is not None
        raise last

    def _order(self, chain: tuple[str, ...]) -> tuple[str, ...]:
        """Models that are ready first, in chain order; models still cooling down only after them (a last resort, so a
        chain whose every model is cooling is still tried)."""
        if not self.cooldown_base:
            return chain
        now = self._clock()
        with self._lock:
            ready = [m for m in chain if self._cool.get(m, (0.0,))[0] <= now]
        return tuple(ready) + tuple(m for m in chain if m not in ready)

    def _arm(self, model: str, e: LLMError) -> None:
        if not self.cooldown_base or e.reason not in self.COOLDOWN_REASONS:
            return
        with self._lock:
            strikes = self._cool.get(model, (0.0, 0))[1] + 1
            wait = e.retry_after if e.retry_after and e.retry_after > 0 else self.cooldown_base * 2 ** (strikes - 1)
            self._cool[model] = [self._clock() + min(float(wait), self.cooldown_max), strikes, e.reason.value, False]

    def _note(self, role: str, kind: str, model: str, e: LLMError | None, following: str | None,
              reason: str = "", message: str = "") -> None:
        entry = {"at": time.time(), "role": role, "kind": kind, "model": model,
                 "reason": e.reason.value if e else reason, "status": e.status if e else None,
                 "retry_after": e.retry_after if e else None, "message": redact(str(e) if e else message)[:300],
                 "next": following}
        with self._lock:
            self.failovers.append(entry)
        if self.on_failover:
            try:
                self.on_failover(dict(entry))
            except Exception:
                pass                                         # a broken observer must not break the model call

    def _note_skipped(self, role: str, chain: tuple[str, ...], order: tuple[str, ...]) -> None:
        """Records a cooling model that a later model of the chain goes ahead of: once per cooldown, so that a long run
        does not push the record of the failure itself out of `failovers`."""
        if not order or order == chain:
            return
        now = self._clock()
        for pos, model in enumerate(chain):
            with self._lock:
                held = self._cool.get(model)
                if not held or held[0] <= now or held[3]:
                    continue
                ahead = [m for m in chain[pos + 1:] if order.index(m) < order.index(model)]
                if not ahead:
                    continue
                held[3] = True
            self._note(role, "skipped", model, None, order[0] if order[0] != model else None, reason=held[2],
                       message=f"cooling down for another {held[0] - now:.0f} s after an earlier failure")

    def cooling(self) -> dict[str, float]:
        """{model: seconds until it is tried first again} for the models that are cooling down now."""
        now = self._clock()
        with self._lock:
            return {m: round(v[0] - now, 1) for m, v in self._cool.items() if v[0] > now}

    def _one(self, model, messages, tools, **kw) -> ChatResult:
        try:
            return self.client.chat(model, messages, tools, **kw)
        except LLMError as e:
            if e.reason is Reason.GRAMMAR_SCHEMA and tools:
                return self.client.chat(model, messages, strip_schema_keywords(tools), **kw)  # retry once
            raise
