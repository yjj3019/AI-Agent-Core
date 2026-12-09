"""Terminal-safe text: strip control sequences from untrusted output (tool results, model text, shell output).

Why: a tool result or a model answer that carries ESC sequences can recolor or clear a terminal, rewrite its title
(OSC 0/2), plant a clickable link (OSC 8) or fake a prompt with carriage returns. It also wastes model context (colour
codes from `ls --color`, progress bars). Two modes:

  * strip(text)            remove everything that is not printable text, tab or newline. For model text and logs.
  * terminal_output(text)  keep only SGR colour sequences and resolve carriage-return overwrites (progress bars) to what
                           the screen would show. For command output that is displayed as-is.

`title(text)` makes a one-line label that is safe inside an OSC title (no BEL, no controls, collapsed, capped).
`safe_link(url)` returns the url only for http, https and mailto without control bytes.

Stdlib only; never raises. The input is never modified in place; identity is kept when nothing needs to change.
This is cleanup of display and context, not a security boundary.
"""
from __future__ import annotations

import re

__all__ = ["strip", "terminal_output", "title", "safe_link", "sanitize_deep"]

_CTRL = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")
# OSC / DCS / SOS / PM / APC strings end with BEL, ESC \ or the C1 string terminator.
_STRING = re.compile("\x1b[\\]PX^_].*?(?:\x07|\x1b\\\\|\x9c)", re.S)
_CSI = re.compile("(?:\x1b\\[|\x9b)[0-?]*[ -/]*[@-~]")
_SGR = re.compile("\x1b\\[[0-9;:]*m")
_ESC_OTHER = re.compile("\x1b[ -/]*[0-~]")
_OPENER = re.compile("\x1b[\\]PX^_]")       # an unterminated string: drop only the introducer, keep the text
_MARK0 = 0xE000                              # private-use code points stand in for kept SGR sequences


def _has_special(text: str) -> bool:
    return any(c < " " and c not in "\t\n" or "\x7f" <= c <= "\x9f" for c in text)


def _drop_strings(s: str) -> str:
    """Remove OSC/DCS/SOS/PM/APC strings (opener up to a BEL, ESC-backslash or C1 string terminator) in ONE pass. A regex
    that scans to the end of the text for every opener is quadratic on input with many unterminated openers (80 KB took 37 s)."""
    if "" not in s:
        return s
    terms = ("", "\\", "")
    cache: dict[str, int] = {}                   # terminator -> its next known position (-1: none left, ever)

    def nearest(start: int) -> tuple[int, int]:
        best, width = -1, 0
        for t in terms:
            pos = cache.get(t, -2)
            if pos != -1 and pos < start:
                pos = s.find(t, start)
                cache[t] = pos
            if pos != -1 and (best == -1 or pos < best):
                best, width = pos, len(t)
        return best, width

    out: list[str] = []
    i, n = 0, len(s)
    while i < n:
        j = s.find("", i)
        if j == -1 or j + 1 >= n:
            break
        if s[j + 1] in "]PX^_":
            end, width = nearest(j + 2)
            if end != -1:
                out.append(s[i:j])
                i = end + width
                continue
        out.append(s[i:j + 1])                   # not a (terminated) string: keep the ESC, later passes handle it
        i = j + 1
    out.append(s[i:])
    return "".join(out)


def strip(text: str) -> str:
    """Remove escape sequences and control bytes, keep tab and newline; CRLF becomes LF and a lone CR is dropped."""
    if not isinstance(text, str) or not _has_special(text):
        return text
    s = text.replace("\r\n", "\n")
    s = _drop_strings(s)
    s = _CSI.sub("", s)
    s = _OPENER.sub("", s)
    s = _ESC_OTHER.sub("", s)
    return _CTRL.sub("", s)


def terminal_output(text: str) -> str:
    """For command output shown on a terminal: keep SGR colours only, and let a carriage return overwrite the line
    (a progress bar shows its last state, not every frame)."""
    if not isinstance(text, str) or not _has_special(text):
        return text
    keep: list[str] = []

    def stash(m: "re.Match") -> str:
        keep.append(m.group(0))
        return chr(_MARK0 + len(keep) - 1)

    s = _SGR.sub(stash, text.replace("\r\n", "\n"))
    lines = []
    for line in s.split("\n"):
        parts = [p for p in line.split("\r") if p]
        lines.append(parts[-1] if parts else "")
    s = strip("\n".join(lines))

    def back(m: "re.Match") -> str:
        i = ord(m.group(0)) - _MARK0
        return keep[i] if 0 <= i < len(keep) else ""

    return re.sub("[-]", back, s)


def title(text, limit: int = 120) -> str:
    """A single-line label: controls removed, whitespace collapsed, capped. A BEL inside an OSC title ends it early."""
    s = re.sub(r"\s+", " ", strip(str(text))).strip()
    return s if len(s) <= limit else s[: max(1, limit - 1)] + "…"


def safe_link(url) -> str | None:
    u = str(url).strip()
    if not re.match(r"^(https?://|mailto:)", u, re.I) or _has_special(u) or re.search(r"\s", u):
        return None
    return u


def sanitize_deep(value, fn=strip, _depth: int = 0):
    """Apply fn to every string in plain dicts and lists (depth-capped); other objects pass through unchanged."""
    if isinstance(value, str):
        return fn(value)
    if _depth > 32:
        return value
    if isinstance(value, list):
        out = [sanitize_deep(v, fn, _depth + 1) for v in value]
        return value if all(a is b for a, b in zip(out, value)) else out
    if isinstance(value, dict):
        out = {k: sanitize_deep(v, fn, _depth + 1) for k, v in value.items()}
        return value if all(out[k] is value[k] for k in value) else out
    return value
