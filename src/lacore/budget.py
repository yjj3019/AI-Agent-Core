"""Token estimation, context budgeting, run-level cost limits, text chunking."""
from __future__ import annotations

import threading
import re
import time
from dataclasses import dataclass, field

from .models import ModelProfile

IMAGE_TOKENS = 1000      # flat heuristic per image part; hosts may refine


def estimate_tokens(text: str) -> int:
    """Cheap, dependency-free estimate. CJK ~1 token/char, other text ~1 token/4 chars.
    Intentionally pessimistic; hosts may inject a real tokenizer."""
    if not text:
        return 0
    cjk = sum(1 for c in text if "　" <= c <= "鿿" or "가" <= c <= "힣")
    return cjk + (len(text) - cjk + 3) // 4


# a block written by attachments.py around the content of a user's file (closing tags inside a file are escaped)
_ATT_OPEN = re.compile(r'<attachment name="[^"]*">')
_ATT_CLOSE = "</attachment>"


class _AttachmentBlocks:
    """Same results as re.compile(r'<attachment name="[^"]*">.*?</attachment>', re.S), but linear: that regex scans to
    the end of the text for every opener without a closer, which is quadratic on hostile input."""

    def _spans(self, text: str):
        pos, n, no_close = 0, len(text or ""), False
        while not no_close:
            i = text.find("<attachment name=", pos)
            if i == -1:
                return
            m = _ATT_OPEN.match(text, i)
            if not m:
                pos = i + 1
                continue
            j = text.find(_ATT_CLOSE, m.end())
            if j == -1:
                return                                   # no closer anywhere after this point: no later opener can match
            yield i, j + len(_ATT_CLOSE)
            pos = j + len(_ATT_CLOSE)

    def findall(self, text: str) -> list[str]:
        return [text[a:b] for a, b in self._spans(text)]

    def sub(self, repl: str, text: str) -> str:
        out, last = [], 0
        for a, b in self._spans(text):
            out.append(text[last:a])
            out.append(repl)
            last = b
        out.append(text[last:])
        return "".join(out)


ATTACHMENT_BLOCK = _AttachmentBlocks()


def content_text(content) -> str:
    """Flatten message content (str or OpenAI-style parts list) to text; images become a marker."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        out = []
        for p in content:
            if isinstance(p, dict) and p.get("type") == "text":
                out.append(str(p.get("text", "")))
            elif isinstance(p, dict) and p.get("type") in ("image_url", "image"):
                out.append("[image]")
            else:
                out.append(str(p))
        return "\n".join(out)
    return str(content)


def content_tokens(content) -> int:
    if isinstance(content, list):
        imgs = sum(1 for p in content if isinstance(p, dict) and p.get("type") in ("image_url", "image"))
        return estimate_tokens(content_text(content)) + imgs * IMAGE_TOKENS
    return estimate_tokens(content_text(content))


def messages_tokens(messages: list[dict]) -> int:
    total = 0
    for m in messages:
        total += 4 + content_tokens(m.get("content"))
        for tc in m.get("tool_calls") or []:
            total += estimate_tokens(str(tc.get("function", {}).get("arguments", ""))) + 8
    return total


def has_images(messages: list[dict]) -> bool:
    return any(isinstance(m.get("content"), list) and any(
        isinstance(p, dict) and p.get("type") in ("image_url", "image") for p in m["content"]) for m in messages)


def truncate_to_tokens(text: str, max_tokens: int) -> str:
    """Head/tail truncation measured in estimated tokens (CJK-aware), not characters."""
    tok = estimate_tokens(text)
    if max_tokens <= 0:
        return "[truncated]" if text else text
    if tok <= max_tokens:
        return text
    keep = min(len(text), max(8, int(len(text) * max_tokens / tok)))
    while True:
        head = keep * 2 // 3
        tail = keep - head
        kept = text[:head] + (text[-tail:] if tail else "")
        if keep <= 8 or estimate_tokens(kept) <= max_tokens:   # mixed CJK/ASCII text can overshoot a pure ratio
            break
        keep = max(8, int(keep * 0.85))
    return f"{text[:head]}\n...[truncated ~{tok - max_tokens} tokens]...\n{text[-tail:] if tail else ''}"


def chunk_text(text: str, max_tokens: int, overlap_tokens: int = 0) -> list[str]:
    """Split on paragraph/line boundaries into chunks of at most `max_tokens` (estimated)."""
    if estimate_tokens(text) <= max_tokens:
        return [text]
    chunks, cur, cur_t = [], [], 0
    pieces = []
    for line in text.splitlines(keepends=True):
        while estimate_tokens(line) > max_tokens:       # a single huge line: hard split by chars
            n = max(1, int(len(line) * max_tokens / estimate_tokens(line)))
            while n > 1 and estimate_tokens(line[:n]) > max_tokens:   # ratio is wrong for mixed CJK/ASCII
                n = max(1, int(n * 0.85))
            pieces.append(line[:n])
            line = line[n:]
        pieces.append(line)
    for p in pieces:
        t = estimate_tokens(p)
        if cur and cur_t + t > max_tokens:
            chunks.append("".join(cur))
            tail = "".join(cur)[-int(overlap_tokens * 3):] if overlap_tokens else ""
            cap = min(overlap_tokens, max_tokens // 4)         # overlap may never crowd out new text
            while tail and (estimate_tokens(tail) > cap or estimate_tokens(tail) + t > max_tokens):
                tail = tail[max(1, len(tail) // 4):]
            cur, cur_t = ([tail] if tail else []), estimate_tokens(tail)
        cur.append(p)
        cur_t += t
    if cur:
        chunks.append("".join(cur))
    return chunks


@dataclass(frozen=True)
class ContextBudget:
    window: int
    output_reserve: int
    compress_at: int          # token count of the prompt that triggers compression
    tool_result_cap: int      # per-tool-result token cap

    @classmethod
    def for_model(cls, p: ModelProfile, trigger_ratio: float = 0.6) -> "ContextBudget":
        """Thinking-heavy models get a larger output reserve so answers are not cut off.
        trigger_ratio is a tunable to be calibrated by the eval harness."""
        out = int(p.context_window * (0.25 if p.verbose_reasoning else 0.10))
        usable = p.context_window - out
        return cls(p.context_window, out, int(usable * trigger_ratio), max(512, int(usable * 0.05)))

    @classmethod
    def for_chain(cls, profiles: list[ModelProfile], trigger_ratio: float = 0.6) -> "ContextBudget":
        """A failover may land on any model of the chain, so size for the most constrained one."""
        bs = [cls.for_model(p, trigger_ratio) for p in profiles]
        window = min(b.window for b in bs)
        # ...but the reserve may not outgrow that window: a quarter of it at most (what a thinking model gets alone).
        return cls(window, min(max(b.output_reserve for b in bs), int(window * 0.25)),
                   min(b.compress_at for b in bs), min(b.tool_result_cap for b in bs))


@dataclass
class RunBudget:
    """Shared, thread-safe limit on tokens / wall time / LLM calls for a whole task tree
    (loop + escalation retries + subagents + team stages)."""
    max_tokens: int | None = None
    max_seconds: float | None = None
    max_calls: int | None = None
    tokens: int = 0
    calls: int = 0
    started: float = field(default_factory=time.monotonic)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def reserve(self) -> str | None:
        """Atomically claim one LLM call. Returns the exhaustion reason (and claims nothing) or None.
        `max_calls` is therefore a HARD limit even with parallel workers; token/time limits are checked
        before each call, so they can be overshot by the calls already in flight."""
        with self._lock:
            if self.max_tokens is not None and self.tokens >= self.max_tokens:
                return f"token budget exhausted ({self.tokens}/{self.max_tokens})"
            if self.max_calls is not None and self.calls >= self.max_calls:
                return f"call budget exhausted ({self.calls}/{self.max_calls})"
            if self.max_seconds is not None and time.monotonic() - self.started >= self.max_seconds:
                return f"time budget exhausted ({self.max_seconds}s)"
            self.calls += 1
        return None

    def spend(self, usage: dict, reserved: bool = False) -> None:
        """Account a finished call. reserved=True: the call was already counted by `reserve()`,
        only its tokens are added."""
        with self._lock:
            self.tokens += int(usage.get("prompt_tokens") or 0) + int(usage.get("completion_tokens") or 0)
            if not reserved:
                self.calls += int(usage.get("calls") or 1)

    def charge(self, usage: dict) -> None:
        """Account an extra call that was not reserved (e.g. an image caption)."""
        self.spend(usage, reserved=False)

    def exhausted(self) -> str | None:
        with self._lock:
            if self.max_tokens is not None and self.tokens >= self.max_tokens:
                return f"token budget exhausted ({self.tokens}/{self.max_tokens})"
            if self.max_calls is not None and self.calls >= self.max_calls:
                return f"call budget exhausted ({self.calls}/{self.max_calls})"
        if self.max_seconds is not None and time.monotonic() - self.started >= self.max_seconds:
            return f"time budget exhausted ({self.max_seconds}s)"
        return None

    def remaining_seconds(self) -> float | None:
        if self.max_seconds is None:
            return None
        return max(0.0, self.max_seconds - (time.monotonic() - self.started))
