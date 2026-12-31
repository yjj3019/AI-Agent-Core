"""Asking a person in a chat to approve tool calls: what is shown, and the answers call by call.

The record of one question (`asked`) is kept next to the signed resume state, never inside it, and is never sent to the
model: {"refs": {call_id: short id}, "decided": {call_id: "once"|"deny"}, "shown": bool, "too_long": bool}."""
from __future__ import annotations

import json
import re
import secrets
import unicodedata

from .redact import redact, redact_json_text

__all__ = ["new_asked", "with_refs", "answer", "show_args", "visible"]

# Characters that print as nothing although their category does not say so: the Unicode property
# Default_Ignorable_Code_Point (the combining grapheme joiner, Hangul fillers, Khmer and Mongolian marks here, the
# variation selectors in the ranges below) and BRAILLE PATTERN BLANK.
_BLANK = {0x034F, 0x115F, 0x1160, 0x17B4, 0x17B5, 0x180B, 0x180C, 0x180D, 0x180F, 0x2800, 0x3164, 0xFFA0}
_UNSEEN = {"Cc", "Cf", "Cn", "Co", "Cs", "Zl", "Zp", "Zs"}
_PADDING = re.compile(" {8,}")


def visible(text: str) -> str:
    """For display only: characters that cannot be seen are written as <U+XXXX>, long runs of spaces are counted."""
    out = []
    for ch in text:
        cp = ord(ch)
        unseen = ch not in " \n" and (unicodedata.category(ch) in _UNSEEN or cp in _BLANK
                                      or 0xFE00 <= cp <= 0xFE0F or 0xE0100 <= cp <= 0xE01EF)
        out.append(f"<U+{cp:04X}>" if unseen else ch)
    return _PADDING.sub(lambda m: f"<공백 {len(m.group())}개>", "".join(out))


def show_args(args) -> tuple[str, bool]:
    """(the arguments as they are shown, whether a secret was masked in them). The whole of them: nothing is cut."""
    raw = json.dumps(args, ensure_ascii=False, default=str)
    masked = redact(redact_json_text(raw))
    return visible(masked), masked != raw


def new_asked(pending: list[dict]) -> dict:
    """A fresh question. Ids are lacore's own (a model may repeat its call ids); calls that share a call id share the id,
    because one decision covers them all."""
    refs: dict[str, str] = {}
    for p in pending:
        if p["call_id"] not in refs:
            ref = secrets.token_hex(3)
            while ref in refs.values():
                ref = secrets.token_hex(3)
            refs[p["call_id"]] = ref
    return {"refs": refs, "decided": {}, "shown": False, "too_long": False}


def with_refs(pending: list[dict], asked: dict, only_open: bool = False) -> list[dict]:
    """Copies of the pending calls with their ids, for display; the signed originals stay as they are."""
    return [{**p, "ref": asked["refs"].get(p["call_id"], "")} for p in pending
            if not only_open or p["call_id"] not in asked["decided"]]


def answer(asked: dict, approve: bool, ref: str) -> tuple[str, int]:
    """Record one answer in `asked`. ref: "", "all" or the id of one call. Returns (what to do, calls still open):
    "run" (every call has an answer), "partial", "need_ref", "unknown_ref", "show" (approval asked for something the
    person has not seen: show it first) or "only_deny" (it is too long to be shown, so it cannot be approved).

    A refusal always wins: as long as nothing has run, /deny also takes back an earlier approval."""
    refs, decided = asked["refs"], asked["decided"]
    still = [c for c in refs if c not in decided]
    ref = ref.strip().lower()
    seen = asked["shown"] and not asked["too_long"]
    if approve and not seen:
        if ref not in ("", "all") and ref not in refs.values():
            return "unknown_ref", len(still)
        return ("only_deny" if asked["too_long"] else "show"), len(still)
    pool = still if approve else list(refs)
    if ref == "all" or (not ref and not seen):                  # an unseen question can only be refused whole
        chosen = pool
    elif not ref:
        if len(still) > 1:
            return "need_ref", len(still)
        chosen = still
    else:
        chosen = [c for c in pool if refs[c] == ref]
        if not chosen:
            return "unknown_ref", len(still)
    for c in chosen:
        decided[c] = "once" if approve else "deny"
    left = sum(c not in decided for c in refs)
    return ("partial" if left else "run"), left
