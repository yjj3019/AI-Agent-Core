"""Secret redaction for audit logs and error text. Heuristic: it reduces leaks, it is not a guarantee."""
from __future__ import annotations

import json
import re

_PATTERNS = [
    # key: value / key=value where the value may be quoted and contain spaces
    re.compile(r"(?i)([\"']?(?:password|passwd|pwd|secret|token|api[_-]?key|access[_-]?key|authorization)[\"']?\s*[:=]\s*)"
               r"(\"(?:[^\"\\]|\\.)*\"|'[^']*'|(?:(?:bearer|basic)\s+)?[^\s\",}&]+)"),
    # cookie / api-key style headers (whole header value)
    re.compile(r"(?im)^([ \t]*(?:set-)?cookie[ \t]*:[ \t]*|[ \t]*x-[a-z0-9-]*(?:api[_-]?key|auth[_-]?token|token|secret)[ \t]*:[ \t]*)[^\r\n]+"),
    # Authorization headers and bearer tokens
    re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=\-]{6,}"),
    # well-known token shapes
    re.compile(r"\b(?:sk-[A-Za-z0-9_\-]{12,}|gh[pousr]_[A-Za-z0-9]{20,}|xox[abprs]-[A-Za-z0-9\-]{10,}|"
               r"AKIA[0-9A-Z]{16}|eyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,})"),
    # credentials inside URLs
    re.compile(r"(?i)(://)[^/\s:@]+:[^/\s@]+@"),
]


def redact(text: str) -> str:
    if not text:
        return text
    text = _PATTERNS[0].sub(lambda m: m.group(1) + "[REDACTED]", text)
    text = _PATTERNS[1].sub(lambda m: m.group(1) + "[REDACTED]", text)
    text = _PATTERNS[2].sub(lambda m: m.group(1) + " [REDACTED]", text)
    text = _PATTERNS[3].sub("[REDACTED]", text)
    return _PATTERNS[4].sub(lambda m: m.group(1) + "[REDACTED]@", text)


_SECRET_KEY = re.compile(r"(?i)password|passwd|pwd|secret|token|api[_-]?key|access[_-]?key|authorization")


_STRICT_KEY = re.compile(r"(?i)password|passwd|pwd|secret|api[_-]?key|access[_-]?key|authorization|^token$")


def _walk(o, secret_key=False):
    if isinstance(o, str):
        return "[REDACTED]" if secret_key else redact(o)
    if isinstance(o, list):
        return [_walk(x, secret_key) for x in o]
    if isinstance(o, dict):
        return {k: _walk(v, secret_key or ("strict" if _STRICT_KEY.search(str(k)) else
                                           bool(_SECRET_KEY.search(str(k))))) for k, v in o.items()}
    if secret_key == "strict" and isinstance(o, (int, float)) and not isinstance(o, bool):
        return "[REDACTED]"
    return o


def redact_json_text(s: str) -> str:
    """Redact a JSON document and keep it valid JSON: string values under secret-looking keys are
    replaced, other strings go through redact(). Non-JSON text falls back to plain redact()."""
    if not s:
        return s
    try:
        obj = json.loads(s)
    except (ValueError, RecursionError):
        return redact(s)
    if isinstance(obj, str):
        return redact(s)
    try:
        return json.dumps(_walk(obj), ensure_ascii=False)
    except RecursionError:                              # nested deeper than the interpreter can walk: plain text redaction
        return redact(s)
