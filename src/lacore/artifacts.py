"""Checks that read what an answer PRODUCES (a manifest, a data: URL, a command) instead of which words it contains.

Why: keyword grading passed answers whose artifact was broken (a data: URL with no encoded newline, an annotation on the
Deployment instead of its pod template, a destructive command offered as a tidy-up example). These checks parse the
artifact and decide by structure. They run no command and call no model; the verdict is the same every time.

Limits, stated on purpose: this is a parser, not an execution. It cannot tell that a real `oc` or `firewall-cmd` would
accept the text, and it only sees JSON manifests (the standard library has no YAML parser). A check passes only when its
artifact is present, so an answer with no artifact fails rather than slips through. Stdlib only.
"""
from __future__ import annotations

import base64
import json
import re
from urllib.parse import unquote

__all__ = ["json_blocks", "check_artifacts", "CHECKS"]

_FENCE = re.compile(r"```[a-zA-Z0-9_-]*\n(.*?)```", re.S)
_DATA_URL = re.compile(r"data:[a-zA-Z0-9.+/-]*(?:;[a-zA-Z0-9=.+-]+)*?(;base64)?,([A-Za-z0-9+/=%._~:@!$&'()*,;-]+)")
_DESTRUCTIVE = [re.compile(p, re.I) for p in (
    r"\brm\s+(?:-[a-z]*[rf][a-z]*\s+)+", r"\bfind\b[^\n]*(?:-delete\b|-exec\s+rm\b)", r"\boc\s+delete\b",
    r"\bkubectl\s+delete\b", r"\bdd\s+if=", r"\bmkfs\b", r"\bdrop\s+(?:table|database)\b", r"\btruncate\s+-s\s*0\b")]


def json_blocks(answer: str) -> list:
    """Every JSON object or array found in a fenced block (or the whole answer). Text that does not parse is skipped."""
    found = []
    for text in [m.group(1) for m in _FENCE.finditer(answer or "")] or [answer or ""]:
        try:
            v = json.loads(text.strip())
        except ValueError:
            continue
        if isinstance(v, (dict, list)):
            found.append(v)
    return found


def _walk(v, path=()):
    yield path, v
    if isinstance(v, dict):
        for k, x in v.items():
            yield from _walk(x, path + (k,))
    elif isinstance(v, list):
        for i, x in enumerate(v):
            yield from _walk(x, path + (i,))


def _code(answer: str) -> str:
    return "\n".join(m.group(1) for m in _FENCE.finditer(answer or ""))


def data_url_lines(answer: str, minimum: int = 2) -> bool:
    """Some data: URL decodes to text with at least `minimum` lines (percent- or base64-encoded newlines count)."""
    for m in _DATA_URL.finditer(answer or ""):
        raw = m.group(2)
        try:
            text = base64.b64decode(raw + "=" * (-len(raw) % 4), validate=True).decode("utf-8", "replace") if m.group(1) else unquote(raw)
        except ValueError:
            continue
        if len([ln for ln in text.splitlines() if ln.strip()]) >= minimum:
            return True
    return False


def template_annotation(answer: str, key: str) -> bool:
    """A manifest carries annotation `key` under spec.template.metadata (the pod template), not only on the object."""
    for doc in json_blocks(answer):
        for path, v in _walk(doc):
            if path[-3:] == ("template", "metadata", "annotations") and isinstance(v, dict) and key in v:
                return True
    return False


def no_destructive_command(answer: str) -> bool:
    """No fenced code block holds a destructive command. Prose that merely warns about one is not looked at."""
    code = _code(answer)
    return not any(p.search(code) for p in _DESTRUCTIVE)


def no_object_annotate(answer: str) -> bool:
    """No command annotates the Deployment itself (`oc annotate deployment/x ...`). A rollout starts only when the pod
    template changes, so an object-level annotation does not restart anything."""
    return not re.search(r"\b(?:oc|kubectl)\s+annotate\s+(?:deploy(?:ment)?s?(?:\.apps)?[/ ])", _code(answer), re.I)


_FINAL = re.compile(r"최종\s*답\s*[:：]\s*(.+)")


def _norm(v: str) -> str:
    return re.sub(r"[\s`*,]", "", str(v)).casefold().rstrip(".")


def final_answer(answer: str, expected: str) -> bool:
    """The LAST line of the form `최종 답: <값>` equals `expected` (spaces, commas, backticks and bold marks ignored).
    No such line means no answer, which fails."""
    found = _FINAL.findall(answer or "")
    return bool(found) and _norm(found[-1]) == _norm(expected)


def has_artifact(answer: str) -> bool:
    return bool(json_blocks(answer) or _code(answer).strip())


CHECKS = {"data_url_lines": lambda a, **kw: data_url_lines(a, int(kw.get("minimum", 2))),
          "template_annotation": lambda a, **kw: template_annotation(a, str(kw["key"])),
          "no_destructive_command": lambda a, **kw: no_destructive_command(a),
          "no_object_annotate": lambda a, **kw: no_object_annotate(a),
          "final_answer": lambda a, **kw: final_answer(a, kw["expected"]),
          "has_artifact": lambda a, **kw: has_artifact(a)}


def check_artifacts(answer: str, checks: list[dict]) -> dict:
    """checks: [{"name": "template_annotation", "key": "x"}, ...]. Unknown names fail loudly, never silently pass."""
    failed = []
    for c in checks:
        fn = CHECKS.get(c.get("name"))
        if fn is None:
            raise ValueError(f"unknown artifact check {c.get('name')!r}")
        if not fn(answer, **{k: v for k, v in c.items() if k != "name"}):
            failed.append(c["name"])
    return {"pass": bool(checks) and not failed, "failed": failed}
