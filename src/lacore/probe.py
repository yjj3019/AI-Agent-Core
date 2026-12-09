"""Empirical capability probe: does a served model really do native tool calls / accept images?

Writes a lock file in the format `Catalog.apply_lock` reads:
    {"models": {"<id>": {"native_tools": bool, "vision": bool}}}
A key is present only when the probe could determine it (transient errors leave it undetermined).
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import re
import struct
import sys
import tempfile
import time
import zlib
from typing import Iterable

from .client import ChatClient
from .errors import LLMError, Reason

_TOOL_NAME = "probe_ping"
_TOOLS = [{"type": "function", "function": {
    "name": _TOOL_NAME, "description": "Record a ping. Must be called to answer.",
    "parameters": {"type": "object", "properties": {"value": {"type": "string"}}, "required": ["value"]}}}]
_RED = re.compile(r"(?<![a-z])red(?![a-z])|빨강|빨간|붉")
_NEG = re.compile(r"\b(not|isn't|aren't|no|never|cannot|can't|unable|unlikely|unclear|maybe|perhaps|guess)\b"
                  r"|\?|아닙니다|아니|않|모르")
# Server answered but refused the request itself: a definite "not supported" (vs. auth/net/overload = unknown).
_REFUSED = {Reason.BAD_REQUEST, Reason.GRAMMAR_SCHEMA, Reason.CONTEXT_OVERFLOW}


def make_png(width: int = 8, height: int = 8, rgb: tuple[int, int, int] = (255, 0, 0)) -> bytes:
    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
    raw = b"".join(b"\x00" + bytes(rgb) * width for _ in range(height))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def _tool_ok(res) -> bool:
    for tc in res.tool_calls or []:
        fn = tc.get("function") if isinstance(tc, dict) else None
        if not isinstance(fn, dict) or fn.get("name") != _TOOL_NAME:
            continue
        args = fn.get("arguments")
        try:
            parsed = json.loads(args) if isinstance(args, str) else args
        except ValueError:
            continue
        v = parsed.get("value") if isinstance(parsed, dict) else None
        if isinstance(v, str) and v.strip():
            return True
    return False


def probe_model(client: ChatClient, model: str, *, vision: bool = True, timeout: float = 60) -> dict:
    """Never raises. Result keys: native_tools/vision (when determined), latency_ms, error (reason of the
    first undetermined check)."""
    out: dict = {}
    t0 = time.monotonic()

    def note(e: LLMError) -> None:
        out.setdefault("error", e.reason.value)

    try:
        res = client.chat(model, [{"role": "user", "content": f"Call the {_TOOL_NAME} tool with value 'hi'. "
                                                              "Do not answer in text."}],
                          _TOOLS, max_tokens=2048, temperature=0, extra={"tool_choice": "auto"}, timeout=timeout)
        if _tool_ok(res):
            out["native_tools"] = True
        elif res.finish_reason == "length":
            out.setdefault("error", "truncated")      # a thinking model spent the budget: undetermined, not "no"
        else:
            out["native_tools"] = False
    except LLMError as e:
        if e.reason in _REFUSED:
            out["native_tools"] = False
        else:
            note(e)
    except Exception as e:                      # defensive: a probe must never take the caller down
        out.setdefault("error", f"unexpected:{type(e).__name__}")
    out["latency_ms"] = int((time.monotonic() - t0) * 1000)

    if vision:
        uri = "data:image/png;base64," + base64.b64encode(make_png()).decode("ascii")
        try:
            res = client.chat(model, [{"role": "user", "content": [
                {"type": "text", "text": "What color is this image? Answer in one word."},
                {"type": "image_url", "image_url": {"url": uri}}]}], max_tokens=1024, temperature=0, timeout=timeout)
            said = res.content.lower()
            has_red = bool(_RED.search(said))         # the image really is solid red: any other answer is a guess
            if has_red and not _NEG.search(said):
                out["vision"] = True
            elif not has_red and res.finish_reason == "length":
                out.setdefault("error", "truncated")
            else:
                out["vision"] = False
        except LLMError as e:
            if e.reason in _REFUSED:
                out["vision"] = False
            else:
                note(e)
        except Exception as e:
            out.setdefault("error", f"unexpected:{type(e).__name__}")
    return out


def probe_catalog(client: ChatClient, model_ids: Iterable[str], *, skip: Iterable[str] = (), **kw) -> dict:
    skipped = set(skip)
    models: dict = {}
    for mid in model_ids:
        if mid in skipped:
            continue
        r = probe_model(client, mid, **kw)
        caps = {k: r[k] for k in ("native_tools", "vision") if k in r}
        if caps:
            models[mid] = caps
    return {"models": models}


def write_lock(path: str, result: dict) -> None:
    """Atomic write (temp file in the same dir + os.replace) of only the keys apply_lock reads."""
    models = {mid: {k: c[k] for k in ("native_tools", "vision") if isinstance(c.get(k), bool)}
              for mid, c in (result.get("models") or {}).items()}
    d = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".lock-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"models": models}, f, indent=2, ensure_ascii=False, sort_keys=True)
            f.write("\n")
        from .memory import _replace
        _replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m lacore.probe", description=__doc__.splitlines()[0])
    ap.add_argument("--base-url", required=True)
    ap.add_argument("--models", required=True, help="comma-separated model ids")
    ap.add_argument("--out", required=True)
    ap.add_argument("--api-key-env", help="NAME of the environment variable holding the API key")
    ap.add_argument("--skip", default="", help="comma-separated ids to skip (embedding/rerank models)")
    ap.add_argument("--timeout", type=float, default=60)
    ap.add_argument("--no-vision", action="store_true")
    a = ap.parse_args(argv)
    key = os.environ.get(a.api_key_env) if a.api_key_env else None
    client = ChatClient(a.base_url, api_key=key, timeout=a.timeout, max_retries=1)
    ids = [m.strip() for m in a.models.split(",") if m.strip()]
    skip = [m.strip() for m in a.skip.split(",") if m.strip()]
    result = probe_catalog(client, ids, skip=skip, vision=not a.no_vision, timeout=a.timeout)
    missing = [m for m in ids if m not in skip and "native_tools" not in result["models"].get(m, {})]
    try:                                            # keep earlier verified entries for models we could not reach
        with open(a.out, encoding="utf-8") as f:
            old = json.load(f).get("models", {})
        if isinstance(old, dict):
            result["models"] = {m: {**(old[m] if isinstance(old.get(m), dict) else {}), **result["models"].get(m, {})}
                                for m in {**old, **result["models"]}}
    except (OSError, ValueError, AttributeError):
        pass
    write_lock(a.out, result)
    for mid, caps in result["models"].items():
        print(f"{mid}: {caps}")
    if missing:
        print("undetermined: " + ", ".join(missing), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
