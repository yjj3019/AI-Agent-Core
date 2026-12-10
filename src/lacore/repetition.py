"""Detect a model stuck in a loop, so a runaway reply is not delivered and does not burn the whole output budget.

A degenerate generation ends in the same few words or lines over and over until the token limit. This module finds that
shape: the END of the text is made of one unit repeated many times. It works on the tail only, in linear time.

Two safeguards keep it from flagging honest repetition:
  * nothing is flagged below `min_chars` (default 16,000): "write this line 50 times" or a table of identical template
    rows is a few thousand characters and is delivered;
  * when the repeated part has line structure, at most half of its non-empty lines may be distinct. Batch output with
    distinct rows never repeats exactly, so it is not a loop either way.
Idea after Nous Research's hermes-agent `repetition_guard` (MIT); this implementation is written from the description.
Stdlib only.
"""
from __future__ import annotations

__all__ = ["repeating_tail", "is_runaway_repetition", "trim_repetition", "RunawayStreamWatch", "MIN_CHARS"]

MIN_CHARS = 16_000
_WINDOW = 8_000          # only the last this-many characters are examined
_MIN_REPEATS = 5         # a unit must occur at least this many times in a row
_MAX_PERIOD = 2_000


def repeating_tail(text: str, window: int = _WINDOW, min_repeats: int = _MIN_REPEATS) -> tuple[int, int]:
    """(length, period) of the longest suffix of the last `window` characters that is one unit repeated at least
    `min_repeats` times (the last repetition may be partial); (0, 0) when there is none. Linear time (prefix function of
    the reversed tail)."""
    t = text[-window:][::-1]
    n = len(t)
    if n < min_repeats:
        return 0, 0
    pi = [0] * n
    best = (0, 0)
    k = 0
    for i in range(1, n):
        while k and t[i] != t[k]:
            k = pi[k - 1]
        if t[i] == t[k]:
            k += 1
        pi[i] = k
        length, period = i + 1, i + 1 - k
        if period <= _MAX_PERIOD and length >= min_repeats * period and length > best[0]:
            best = (length, period)
    return best


def _distinct_lines_ok(run: str) -> bool:
    lines = [ln.strip() for ln in run.splitlines() if ln.strip()]
    if len(lines) < _MIN_REPEATS:
        return True                                  # no line structure to judge by
    return len(set(lines)) <= len(lines) * 0.5


def is_runaway_repetition(text: str, min_chars: int = MIN_CHARS) -> bool:
    if not isinstance(text, str) or len(text) < min_chars:
        return False
    span = min(len(text), _WINDOW)
    length, _ = repeating_tail(text)
    if length < span * 0.5:
        return False
    return _distinct_lines_ok(text[-length:])


def trim_repetition(text: str) -> str:
    """The text up to and including the first copy of the repeated unit, with a marker that says what was removed."""
    length, period = repeating_tail(text)
    if not length:
        return text
    start = len(text) - length
    while start > 0 and text[start - 1] == text[start - 1 + period]:     # the loop began before the examined window
        start -= 1
    return text[:start + period].rstrip() + chr(10) + f"[repetition removed: the model repeated the same {period} characters until its output limit]"


class RunawayStreamWatch:
    """Feed it the text pieces of a stream; `feed` returns True when the reply so far is a runaway loop. The check runs
    on a growing schedule (at `min_chars`, then every 50% more) on a bounded tail, so its cost stays small."""

    def __init__(self, min_chars: int = MIN_CHARS):
        self.min_chars = min_chars
        self._tail = ""
        self._total = 0
        self._next = min_chars

    def feed(self, piece: str) -> bool:
        if not self.min_chars or not piece:
            return False
        self._total += len(piece)
        self._tail = (self._tail + piece)[-_WINDOW * 2:]
        if self._total < self._next:
            return False
        self._next = int(self._total * 1.5)
        span = min(self._total, _WINDOW)
        length, _ = repeating_tail(self._tail)
        return length >= span * 0.5 and _distinct_lines_ok(self._tail[-length:])
