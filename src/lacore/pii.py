"""Personal-data masking for text that leaves the machine (opt-in: Notifier(mask_pii=True)).

Finds: Korean resident registration numbers (checksum verified, so random 13-digit numbers are left alone),
payment card numbers (Luhn verified), e-mail addresses, Korean mobile numbers. Everything is replaced by a typed
placeholder such as [RRN]. Heuristic, not a guarantee: names, addresses and free-text identifiers are NOT found,
and a number split by unusual separators or written out in words is missed. Use it to reduce accidental leaks in
notifications, not as a compliance control.
"""
from __future__ import annotations

import re

_RRN = re.compile(r"(?<!\d)(\d{2})(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])[- ]?([1-4]\d{6})(?!\d)")
_CARD = re.compile(r"(?<!\d)(?:\d[ -]?){12,18}\d(?!\d)")
_EMAIL = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
_PHONE = re.compile(r"(?<!\d)01[016789][- .]?\d{3,4}[- .]?\d{4}(?!\d)")


def _rrn_ok(digits: str) -> bool:
    w = (2, 3, 4, 5, 6, 7, 8, 9, 2, 3, 4, 5)
    total = sum(int(d) * k for d, k in zip(digits[:12], w))
    return (11 - total % 11) % 10 == int(digits[12])


def _luhn(digits: str) -> bool:
    total, flip = 0, False
    for ch in reversed(digits):
        n = int(ch)
        if flip:
            n *= 2
            n -= 9 if n > 9 else 0
        total += n
        flip = not flip
    return total % 10 == 0


def mask(text: str, kinds: tuple[str, ...] = ("rrn", "card", "email", "phone")) -> str:
    if not text:
        return text
    if "rrn" in kinds:
        text = _RRN.sub(lambda m: "[RRN]" if _rrn_ok(re.sub(r"\D", "", m.group(0))) else m.group(0), text)
    if "card" in kinds:
        def card(m):
            d = re.sub(r"\D", "", m.group(0))
            return "[CARD]" if 13 <= len(d) <= 19 and _luhn(d) else m.group(0)
        text = _CARD.sub(card, text)
    if "email" in kinds:
        text = _EMAIL.sub("[EMAIL]", text)
    if "phone" in kinds:
        text = _PHONE.sub("[PHONE]", text)
    return text
