"""Tool registry: read-only by default, schema-guided argument repair and validation."""
from __future__ import annotations

import contextlib
import contextvars
import errno
import http.client
import json
import os
import re
import signal
import ssl
import subprocess
import threading
import time
import urllib.error
from dataclasses import dataclass
from typing import Any, Callable

from . import textsafe as _textsafe
from .budget import estimate_tokens, truncate_to_tokens


@dataclass
class ToolSpec:
    name: str
    description: str
    parameters: dict                  # JSON schema (object)
    fn: Callable[..., Any]
    readonly: bool = True
    kind: str = "read"                # read | write | delete | send | pay | exec ...
    # Meta tools (e.g. a deferred MCP "call by name") resolve the real tool from the arguments, so the
    # policy gate and audit see the tool that will actually run: resolve(args) -> (ToolSpec, args) | None.
    resolve: Callable[[dict], "tuple[ToolSpec, dict] | None"] | None = None
    retries: int = 0                  # extra attempts after an error; ONLY for read-only tools (a write is never repeated blindly)
    retry_wait: float = 0.5           # seconds between attempts (doubles each time, at most 8)
    timeout: float | None = None      # wall-clock seconds for one call (None = the registry default; 0 = no limit)
    isolate: bool = False             # run in a separate process that is KILLED on timeout (fn and args must be picklable,
                                      # fn defined at module level); costs a process start per call
    alternatives: tuple = ()          # tools to try instead when this one fails or finds nothing (named in the result)
    is_empty: Callable[[str], bool] | None = None   # "found nothing" for this tool's result text (default: empty / [] / {})


@dataclass
class ToolResult:
    ok: bool
    content: str


class RegistryError(Exception):
    pass


RECOVERY_HINT = ("[recovery: this call {what}. Do not repeat it unchanged. Tools that may answer instead: {names}]")
_EMPTY_TEXT = {"", "[]", "{}", "null", "none", '""'}


def _default_empty(text: str) -> bool:
    body = text.strip()
    if body.startswith("[external data") and "\n" in body:        # MCP / service wrappers put a label line first
        body = body.split("\n", 1)[1].strip()
    return body.lower() in _EMPTY_TEXT


class ToolStats:
    """Recent outcomes per tool (ok / empty / failed), shared by a registry and the registries derived from it. A tool
    whose last `window` calls are at least `alarm_ratio` failed-or-empty (and at least `min_calls` calls) is reported by
    unhealthy(): usually a broken connector or a changed upstream, which no prompt fixes."""

    def __init__(self, window: int = 30, alarm_ratio: float = 0.9, min_calls: int = 10):
        from collections import deque
        self.window, self.alarm_ratio, self.min_calls = window, alarm_ratio, min_calls
        self._d: dict[str, "deque[str]"] = {}
        self._deque = deque
        self._lock = threading.Lock()

    def record(self, name: str, outcome: str) -> None:
        with self._lock:
            self._d.setdefault(name, self._deque(maxlen=self.window)).append(outcome)

    def snapshot(self) -> dict[str, dict]:
        with self._lock:
            return {n: {"calls": len(q), "failed": q.count("failed"), "empty": q.count("empty")} for n, q in self._d.items()}

    def unhealthy(self) -> list[dict]:
        out = []
        for name, s in self.snapshot().items():
            bad = s["failed"] + s["empty"]
            if s["calls"] >= self.min_calls and bad / s["calls"] >= self.alarm_ratio:
                out.append({"tool": name, **s})
        return sorted(out, key=lambda r: r["tool"])


def _grams(text: str) -> set[str]:
    t = " ".join(str(text).lower().split())
    return {t[i:i + 3] for i in range(max(0, len(t) - 2))}


def similar_descriptions(specs, warn_at: float = 0.5) -> list[tuple[str, str, float]]:
    """Pairs of tools whose descriptions overlap (character 3-gram Dice >= warn_at), most similar first. Near-identical
    descriptions make a model pick the wrong tool; the fix is a description that says when to use which."""
    items = [(s.name, _grams(s.description)) for s in specs]
    pairs = []
    for i in range(len(items)):
        for j in range(i + 1, len(items)):
            a, b = items[i][1], items[j][1]
            if a and b:
                score = 2 * len(a & b) / (len(a) + len(b))
                if score >= warn_at:
                    pairs.append((items[i][0], items[j][0], round(score, 3)))
    return sorted(pairs, key=lambda p: -p[2])


def _norm(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.lower())


GATEWAY_UNKNOWN = (502, 503, 504)   # an intermediary answered, but the request may have reached the real server
_CHANGES_STATE = {"write", "delete", "send", "pay", "publish", "share"}   # not "exec": a command can be read-only


def _may_have_happened(e: BaseException) -> bool:
    """Errors after which the request may have reached the other side. A refused connection or a failed name lookup
    sent nothing, and an HTTP error is an answer: those stay failures."""
    if getattr(e, "outcome_unknown", False) or not isinstance(e, Exception):
        return True
    if isinstance(e, urllib.error.HTTPError):
        return e.code in GATEWAY_UNKNOWN   # a gateway timed out waiting for the upstream: it may have acted
    if isinstance(e, urllib.error.URLError) and isinstance(e.reason, BaseException):
        e = e.reason
    if isinstance(e, (ConnectionRefusedError, http.client.InvalidURL)):
        return False
    if isinstance(e, OSError) and e.errno == errno.ENETDOWN:      # the network went down; the request may have left first
        return True
    # A plain ssl.SSLError (handshake, certificate) is NOT listed: it fails before anything is sent. SSLZeroReturnError
    # (the other side closed the TLS session) and a bare EOFError (the stream ended) can come after the request went out.
    return isinstance(e, (TimeoutError, ConnectionError, subprocess.TimeoutExpired, http.client.HTTPException,
                          ssl.SSLEOFError, ssl.SSLZeroReturnError, EOFError))


class ToolRegistry:
    def __init__(self, allow_mutating: bool = False, sanitize_output: bool = True, ledger=None,
                 default_timeout: float | None = None):
        """sanitize_output: strip terminal escape sequences and control bytes from tool results (see textsafe.strip).
        ledger: opt-in sidefx.SideEffectLedger. Every non-read-only call is written down before it runs; a call whose
        outcome is unknown (timeout, lost connection, crash) blocks an identical retry until a person reconciles it."""
        self.ledger = ledger
        self.default_timeout = default_timeout   # seconds per call for tools that set no timeout of their own (None = unlimited)
        self._tools: dict[str, ToolSpec] = {}
        self._rlock = threading.RLock()          # readers and writers of the table; MCPManager.refresh holds it while it rebuilds
        self.allow_mutating = allow_mutating
        self.sanitize_output = sanitize_output
        self.stats = ToolStats()

    def register(self, spec: ToolSpec, _lint: bool = True) -> None:
        if spec.readonly and spec.kind in _CHANGES_STATE:   # it would skip allow_mutating and the side-effect ledger
            raise RegistryError(f"{spec.name}: kind {spec.kind!r} changes state, so it needs readonly=False")
        if not spec.readonly and spec.kind == "read":       # the approval rules go by kind: "read" would hide what it changes
            raise RegistryError(f"{spec.name}: readonly=False needs a kind that says what it changes - declare it with "
                                f"ToolSpec(..., readonly=False, kind=\"write\") (write | delete | send | pay | exec | publish | share)")
        if not spec.readonly and not self.allow_mutating:
            raise RegistryError(f"{spec.name}: mutating tools need ToolRegistry(allow_mutating=True)")
        with self._rlock:
            if spec.name in self._tools:
                raise RegistryError(f"duplicate tool {spec.name}")
            close = similar_descriptions([spec] + list(self._tools.values()), warn_at=0.75) if _lint else []
            self._tools[spec.name] = spec
        for a, b, score in close:
            if spec.name in (a, b):
                import logging
                logging.getLogger("lacore.tools").warning(
                    "tools %s and %s have near-identical descriptions (%.2f); a model may pick the wrong one", a, b, score)

    def derive(self, *extra: ToolSpec) -> "ToolRegistry":
        """A new registry with the same settings and tools plus `extra`. The host's registry is not touched, so a
        helper (a plan tool, a skill loader) can be added for one run only."""
        out = ToolRegistry(allow_mutating=self.allow_mutating, sanitize_output=self.sanitize_output, ledger=self.ledger,
                           default_timeout=self.default_timeout)
        out.stats = self.stats                       # one health record for the host's tools, whichever run used them
        with self._rlock:
            tools = list(self._tools.values())
        for t in tools:
            out.register(t, _lint=False)
        for t in extra:
            if out.get(t.name) is None:
                out.register(t, _lint=False)
        return out

    def unregister(self, name: str) -> None:
        with self._rlock:
            self._tools.pop(name, None)

    def get(self, name: str) -> ToolSpec | None:
        with self._rlock:
            return self._tools.get(name)

    def names(self) -> list[str]:
        with self._rlock:
            return list(self._tools)

    def schemas(self) -> list[dict]:
        with self._rlock:
            return [{"type": "function", "function": {"name": t.name, "description": t.description,
                                                       "parameters": t.parameters}} for t in self._tools.values()]

    def repair_name(self, name: str) -> str | None:
        """Exact, or equal after lower-casing and dropping separators (get-Page == get_page).
        Deliberately NO fuzzy matching: a near-miss name can be a different verb (get_ vs set_)."""
        with self._rlock:
            if name in self._tools:
                return name
            n = _norm(name)
            hits = [k for k in self._tools if _norm(k) == n]
            return hits[0] if len(hits) == 1 else None

    def _invoke_retry(self, spec: ToolSpec, args: dict):
        """Read-only tools may retry after an ordinary error. A timeout is not retried (the abandoned call may still be
        running), and neither is a failed argument check or a refusal: those would fail the same way again."""
        attempts = 1 + (max(0, min(int(spec.retries), 5)) if spec.readonly else 0)
        wait = max(0.0, float(spec.retry_wait))
        for n in range(attempts):
            try:
                return self._invoke(spec, args)
            except (TimeoutError, PermissionError, TypeError, ValueError, KeyError):
                raise
            except Exception:
                if n + 1 >= attempts:
                    raise
                time.sleep(min(8.0, wait * (2 ** n)))

    def _invoke(self, spec: ToolSpec, args: dict):
        """Run the tool, bounded by its wall-clock timeout. A Python thread cannot be killed: on timeout the call is
        abandoned (it may still be running and may still finish its side effect), the caller gets a TimeoutError and
        a ledger entry becomes UNKNOWN, so an identical write is not repeated blindly."""
        limit = spec.timeout if spec.timeout is not None else self.default_timeout
        if spec.isolate:
            return _run_isolated(spec, args, limit if limit and limit > 0 else None)
        if not limit or limit <= 0:
            return spec.fn(**args)
        box: dict = {}

        ctx = contextvars.copy_context()      # the run context (session, cancel, budget, gate) must follow the call into its thread

        def work():
            try:
                box["v"] = ctx.run(lambda: spec.fn(**args))
            except BaseException as e:
                box["e"] = e
        th = threading.Thread(target=work, daemon=True, name=f"tool:{spec.name}")
        th.start()
        th.join(limit)
        if th.is_alive():
            raise TimeoutError(f"{spec.name} did not finish within {limit:g}s and was abandoned (it may still be running)")
        if "e" in box:
            raise box["e"]
        return box.get("v")

    def _ledger_end(self, entry: str, outcome: str) -> None:
        try:
            self.ledger.end(entry, outcome)
        except Exception:        # the ledger keeps the outcome in memory and a later process reads UNKNOWN (the safe side);
            pass                 # the result of a write that already happened must not be thrown away

    def call(self, spec: ToolSpec, args: dict, max_tokens: int, spill=None) -> ToolResult:
        """spill(text) -> id: when the result is cut to fit max_tokens, the full text is handed to it first and the id is
        named in the cut result, so the model can read the rest again instead of losing it. The outcome is recorded in
        `stats`; a failed or empty result of a tool with `alternatives` names the ones registered here."""
        res = self._call(spec, args, max_tokens, spill)
        try:
            empty = res.ok and (spec.is_empty or _default_empty)(res.content)
        except Exception:
            empty = False
        self.stats.record(spec.name, "failed" if not res.ok else "empty" if empty else "ok")
        if (not res.ok or empty) and spec.alternatives:
            names = [n for n in spec.alternatives if n != spec.name and self.get(n) is not None]
            if names:
                what = "failed" if not res.ok else "found nothing"
                res = ToolResult(res.ok, res.content + "\n" + RECOVERY_HINT.format(what=what, names=", ".join(names)))
        return res

    def _call(self, spec: ToolSpec, args: dict, max_tokens: int, spill=None) -> ToolResult:
        try:
            errs = validate_args(spec.parameters, args)
        except Exception as e:                       # a hostile/malformed schema (e.g. from an MCP server)
            return ToolResult(False, f"tool schema unusable ({type(e).__name__})")
        if errs:
            return ToolResult(False, "invalid arguments: " + "; ".join(errs[:8]))
        entry = None
        if self.ledger is not None and not spec.readonly:
            try:
                entry, why = self.ledger.begin("", spec.name, args)
            except Exception as e:                   # no record, no write: a call that cannot be tracked is not run
                return ToolResult(False, f"refused: the side-effect ledger is unavailable ({type(e).__name__})")
            if entry is None:
                return ToolResult(False, why)
        try:
            out = self._invoke_retry(spec, args)
        except Exception as e:  # tool failure is data for the model, not a crash
            from .redact import redact
            if entry is not None:
                unsure = _may_have_happened(e)
                self._ledger_end(entry, "unknown" if unsure else "failed")
            return ToolResult(False, redact(f"{type(e).__name__}: {e}")[:1000])
        except BaseException:        # interrupted mid-call: it may have happened
            if entry is not None:
                self._ledger_end(entry, "unknown")
            raise
        if entry is not None:
            self._ledger_end(entry, "done")
        try:
            text = out if isinstance(out, str) else json.dumps(out, ensure_ascii=False, default=str)
        except (ValueError, TypeError, RecursionError) as e:    # circular / unserializable result
            return ToolResult(False, f"tool result could not be serialized ({type(e).__name__})")
        if self.sanitize_output:
            text = _textsafe.strip(text)       # colour codes and escape sequences are noise for the model and unsafe in a terminal
        if spill is not None and max_tokens > 0 and estimate_tokens(text) > max_tokens:
            try:
                ref = spill(text)
            except Exception:
                ref = None                    # no copy kept: the plain cut below is all there is
            if ref:
                return ToolResult(True, truncate_to_tokens(text, max_tokens)
                                  + f"\n[output cut to fit; the full text is kept: read it with recall_result id={ref}]")
        return ToolResult(True, truncate_to_tokens(text, max_tokens))


# What `_ProcessTree.kill` can honestly say. The texts go into messages as they are.
TREE_KILLED = "the process tree was killed"
TREE_REACHED = ("the processes still linked to it were killed with taskkill; one whose parent had already ended would not "
                "have been found")
TREE_UNSURE = "it is NOT confirmed that it was stopped: it, or something it started, may still be running"


def _taskkill(pid: int) -> str:
    """Windows without a job object: stop `pid` and what is still linked to it by parent process id."""
    try:
        done = subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return TREE_UNSURE
    return TREE_REACHED if done.returncode == 0 else TREE_UNSURE


class _ProcessTree:
    """An isolated call and whatever it started, so that stopping the call stops those too. A process that moves
    itself out (its own session on POSIX, job breakaway on Windows) is not reached."""

    def __init__(self, pid: int):
        self.pid, self.job = pid, None
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes
            k = ctypes.WinDLL("kernel32", use_last_error=True)
            k.CreateJobObjectW.restype = k.OpenProcess.restype = wintypes.HANDLE
            k.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
            k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            k.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
            k.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
            k.CloseHandle.argtypes = [wintypes.HANDLE]
            self.k = k
            job = k.CreateJobObjectW(None, None)
            process = k.OpenProcess(0x0101, False, pid)          # PROCESS_SET_QUOTA | PROCESS_TERMINATE
            if job and process and k.AssignProcessToJobObject(job, process):
                self.job = job
            elif job:
                k.CloseHandle(job)
            if process:
                k.CloseHandle(process)

    def kill(self) -> str:
        """Stop the tree and say how sure that is: TREE_KILLED, TREE_REACHED or TREE_UNSURE."""
        if os.name != "nt":
            try:
                os.killpg(self.pid, signal.SIGKILL)
            except ProcessLookupError:                # nothing is left in the group
                pass
            except OSError:
                return TREE_UNSURE
            return TREE_KILLED
        if self.job and self.k.TerminateJobObject(self.job, 1):
            return TREE_KILLED
        return _taskkill(self.pid)                    # the process could not be put into a job object

    def close(self) -> None:
        if self.job:                                  # not kill-on-close: what a finished tool started keeps running
            self.k.CloseHandle(self.job)
            self.job = None


def _isolated_child(conn, fn, args) -> None:
    try:
        if os.name != "nt":
            with contextlib.suppress(OSError):
                os.setsid()                           # a group of its own, so it can be stopped with its children
        conn.recv()                                   # not before the parent can reach whatever this starts
        conn.send(("started",))                       # sent before the call: without it the tool was never called
        result = fn(**args)
        try:
            conn.send(("ok", result))
        except BaseException:                        # noqa: BLE001 - the work is done, only the answer is lost
            conn.send(("err", "RuntimeError", "the result could not be sent back", True))
    except BaseException as e:                       # noqa: BLE001 - everything must reach the parent
        unsure = _may_have_happened(e)
        try:
            conn.send(("err", type(e).__name__, str(e), unsure))
        except Exception:
            conn.send(("err", "RuntimeError", "the isolated call failed and its error could not be sent", unsure))
    finally:
        conn.close()


def _run_isolated(spec: ToolSpec, args: dict, limit: float | None):
    """Run the call in a fresh process and kill it when the time is up: unlike a thread, it really stops."""
    import multiprocessing
    ctx = multiprocessing.get_context("spawn")
    parent, child = ctx.Pipe()
    proc = ctx.Process(target=_isolated_child, args=(child, spec.fn, args), daemon=True)
    proc.start()
    child.close()
    tree, answered, killed = None, False, False
    try:
        tree = _ProcessTree(proc.pid)
        with contextlib.suppress(OSError):
            parent.send("go")
        deadline = None if limit is None else time.monotonic() + limit
        started = False
        while True:
            try:                                     # poll too: on Windows it raises on a pipe the child has closed
                msg = parent.recv() if parent.poll(None if deadline is None else max(0.0, deadline - time.monotonic())) else None
            except Exception as e:                   # EOF: it died; anything else: the answer cannot be read
                if not started and isinstance(e, (EOFError, ConnectionError)):
                    raise RuntimeError(f"{spec.name}: the isolated process stopped before the tool was called") from None
                raise _unsure(RuntimeError(f"{spec.name}: the isolated process gave no readable answer")) from None
            if msg is None:
                how, killed = tree.kill(), True
                raise TimeoutError(f"{spec.name} did not finish within {limit:g}s" + (
                    f"; {how}" if how == TREE_UNSURE else f" and was stopped ({how})"))
            if msg[0] != "started":
                break
            started = True
        answered = True
    finally:
        if tree and not answered and not killed and proc.is_alive():     # stopped by us: an interrupt
            tree.kill()
        if proc.is_alive():
            proc.kill()
        proc.join(5)
        if tree:
            tree.close()
        parent.close()
    if msg[0] == "ok":
        return msg[1]
    error = RuntimeError(f"{msg[1]}: {msg[2]}")
    raise _unsure(error) if msg[3] else error


def _unsure(error: Exception) -> Exception:
    error.outcome_unknown = True                     # the ledger records "unknown": the effect may have happened
    return error


_FENCE = re.compile(r"^```[A-Za-z0-9_-]*[ \t]*\r?\n?(.*?)\r?\n?```$", re.S)
_MAX_LITERAL = 65536          # a Python-literal fallback is never run on a bigger input
_MAX_DEPTH = 32


def _depth_ok(v: Any, limit: int = _MAX_DEPTH) -> bool:
    stack = [(v, 1)]
    while stack:
        x, d = stack.pop()
        if d > limit:
            return False
        if isinstance(x, dict):
            stack.extend((y, d + 1) for y in x.values())
        elif isinstance(x, list):
            stack.extend((y, d + 1) for y in x)
    return True


def _loads_lenient(s: str) -> Any:
    """json.loads, then the same without trailing commas, then (small inputs only) a Python literal, which
    models send as {'a': True}. ast.literal_eval evaluates nothing: it accepts literals only. Raises ValueError."""
    for cand in (s, re.sub(r",\s*([}\]])", r"\1", s)):
        try:
            return json.loads(cand)
        except (json.JSONDecodeError, RecursionError):
            pass
    if len(s) <= _MAX_LITERAL and s.startswith("{"):
        import ast
        try:
            return ast.literal_eval(s)
        except (ValueError, SyntaxError, MemoryError, RecursionError):
            pass
    raise ValueError("not valid JSON")


def parse_args(raw: Any) -> tuple[dict | None, str]:
    """Parse tool-call arguments. Returns (args, error). Repairs only trivial damage: a ```json fence around the
    object, trailing commas, one layer of double encoding (a JSON string that holds the object), a Python-literal
    dict. Anything deeper than 32 levels is refused."""
    if isinstance(raw, dict):
        return (raw, "") if _depth_ok(raw) else (None, "arguments are nested too deeply")
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return {}, ""
    s = raw.strip() if isinstance(raw, str) else ""
    m = _FENCE.match(s)
    if m:
        s = m.group(1).strip()
    try:
        v = _loads_lenient(s)
        if isinstance(v, str):                                   # double-encoded: unwrap exactly one layer
            v = _loads_lenient(v.strip())
    except ValueError:
        return None, "arguments are not valid JSON"
    if not isinstance(v, dict):
        return None, "arguments are not a JSON object"
    return (v, "") if _depth_ok(v) else (None, "arguments are nested too deeply")


def _try_json(s: str) -> Any:
    try:
        return json.loads(s)
    except json.JSONDecodeError:
        return None


def coerce_args(schema: dict, args: dict) -> dict:
    """Conservative, schema-guided coercion; keeps the original value when unsure."""
    schema = schema if isinstance(schema, dict) else {}
    props = schema.get("properties") or {}
    required = set(schema.get("required") or [])
    # Models often send null for optional arguments: treat as omitted.
    args = {k: v for k, v in args.items() if not (v is None and k not in required)}
    out = dict(args)
    for k, v in args.items():
        sub = props.get(k)
        sub = sub if isinstance(sub, dict) else {}            # JSON-schema allows `true`/`false` subschemas
        t = sub.get("type")
        try:
            if t == "integer" and isinstance(v, str) and re.fullmatch(r"\s*-?\d+\s*", v):
                out[k] = int(v)
            elif t == "number" and isinstance(v, str) and re.fullmatch(r"\s*-?\d+(\.\d+)?\s*", v):
                out[k] = float(v)
            elif t == "boolean" and isinstance(v, str) and v.strip().lower() in ("true", "false"):
                out[k] = v.strip().lower() == "true"
            elif t in ("array", "object") and isinstance(v, str):
                j = _try_json(v)
                if t == "array" and isinstance(j, list) or t == "object" and isinstance(j, dict):
                    out[k] = j
                elif t == "array" and (sub.get("items") if isinstance(sub.get("items"), dict) else {}).get("type") == "string":
                    out[k] = [v]             # bare string for a string-array -> one element
            elif t == "array" and v is not None and not isinstance(v, list):
                out[k] = [v]
        except ValueError:
            pass
    return out


_PY = {"string": str, "integer": int, "number": (int, float), "boolean": bool,
       "array": list, "object": dict, "null": type(None)}


def _type_ok(t: Any, v: Any) -> bool:
    types = t if isinstance(t, list) else [t]
    for x in types:
        py = _PY.get(x)
        if py is None:
            return True                      # unknown type keyword: do not reject
        if isinstance(v, py) and not (x in ("integer", "number") and isinstance(v, bool)):
            return True
    return False


def _same(a, b) -> bool:
    """JSON equality: True is not 1 and False is not 0, at every nesting level."""
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool) and a == b
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(_same(a[k], b[k]) for k in a)
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(_same(x, y) for x, y in zip(a, b))
    if isinstance(a, (dict, list)) or isinstance(b, (dict, list)):
        return False
    return a == b


def validate_args(schema: dict, args: Any, path: str = "") -> list[str]:
    """Recursive JSON-schema subset: type, required, properties, additionalProperties, enum, const,
    items, minimum/maximum, minLength/maxLength, minItems/maxItems. Unknown keywords are ignored."""
    errs: list[str] = []
    where = path or "arguments"
    if schema is True or schema is None:
        return []
    if schema is False:
        return [f"'{where}' is not allowed"]
    if not isinstance(schema, dict):
        return []
    if "type" in schema and not _type_ok(schema["type"], args):
        return [f"'{where}' should be {schema['type']}"]
    if "enum" in schema and not any(_same(args, v) for v in (schema["enum"] if isinstance(schema["enum"], list) else [])):
        errs.append(f"'{where}' must be one of {schema['enum'][:10]}")
    if "const" in schema and not _same(args, schema["const"]):
        errs.append(f"'{where}' must equal {schema['const']!r}")
    if isinstance(args, dict):
        props = schema.get("properties") or {}
        for r in (schema.get("required") or []):
            if r not in args:
                errs.append(f"missing required '{(path + '.' if path else '') + r}'")
        extra = schema.get("additionalProperties")
        for k, v in args.items():
            sub = (path + "." if path else "") + k
            if k in props:
                errs += validate_args(props[k], v, sub)
            elif isinstance(extra, dict):
                errs += validate_args(extra, v, sub)
            elif extra is not True and "properties" in schema:
                errs.append(f"unknown argument '{sub}'")
    elif isinstance(args, list):
        if "minItems" in schema and len(args) < schema["minItems"]:
            errs.append(f"'{where}' needs at least {schema['minItems']} items")
        if "maxItems" in schema and len(args) > schema["maxItems"]:
            errs.append(f"'{where}' allows at most {schema['maxItems']} items")
        if len(args) > 10000:
            errs.append(f"'{where}' has more than 10000 items")
        elif schema.get("items") is False and args:
            errs.append(f"'{where}' must be empty")
        elif isinstance(schema.get("items"), dict):
            for i, v in enumerate(args):
                errs += validate_args(schema["items"], v, f"{where}[{i}]")
                if len(errs) >= 20:
                    break
    elif isinstance(args, str):
        if "minLength" in schema and len(args) < schema["minLength"]:
            errs.append(f"'{where}' is shorter than {schema['minLength']}")
        if "maxLength" in schema and len(args) > schema["maxLength"]:
            errs.append(f"'{where}' is longer than {schema['maxLength']}")
    elif isinstance(args, (int, float)) and not isinstance(args, bool):
        if "minimum" in schema and args < schema["minimum"]:
            errs.append(f"'{where}' must be >= {schema['minimum']}")
        if "maximum" in schema and args > schema["maximum"]:
            errs.append(f"'{where}' must be <= {schema['maximum']}")
    return errs
