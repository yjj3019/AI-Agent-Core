"""Meaning-based ranking for tool search and memory recall, on top of an embedding function the host supplies.

Why: word matching cannot find an English tool description from a Korean intent ("취약점 조회" -> "cve lookup") or a
saved note from a paraphrase ("엔진엑스 구성 경로" -> "nginx 설정"). Embeddings can. They are optional and never required:

  * any embedding failure returns None and the caller keeps its word-matching result;
  * after repeated failures the ranker pauses for a while instead of hammering the server on every call;
  * vectors are cached by text hash, so a tool catalog or a note is embedded once;
  * the ranker only reorders and widens candidates; it never invents text, and what it returns still goes through the
    same fencing and policy as before.

`embed(texts) -> list[vector]` is typically `ChatClient.embed`. Stdlib only.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import threading
import time
from pathlib import Path
from typing import Callable, Sequence

__all__ = ["SemanticRanker", "cosine"]


def cosine(a: Sequence[float], b: Sequence[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


class SemanticRanker:
    def __init__(self, embed: Callable[[list[str]], list[list[float]]], weight: float = 0.7, min_cosine: float = 0.35,
                 cache_path=None, max_cache: int = 5000, pause_after: int = 3, pause_seconds: float = 60.0,
                 clock: Callable[[], float] = time.monotonic, max_text_chars: int = 2000):
        """weight: share of the semantic score in the blended score (the rest is the word-match score).
        min_cosine: an item with no word match must reach this similarity to be returned at all. The right value
        depends on the embedding model: measure it on your own tools and notes (docs/HARDENING..., R6)."""
        self.embed, self.weight, self.min_cosine = embed, min(max(weight, 0.0), 1.0), min_cosine
        self.max_cache, self.pause_after, self.pause_seconds = max_cache, pause_after, pause_seconds
        self.clock, self.max_text_chars = clock, max_text_chars
        self._cache: dict[str, list[float]] = {}
        self._lock = threading.Lock()
        self._fails, self._paused_until = 0, 0.0
        self._path = Path(cache_path) if cache_path else None
        if self._path is not None and self._path.exists():
            try:
                data = json.loads(self._path.read_text("utf-8"))
                self._cache = {k: v for k, v in data.items() if isinstance(v, list)} if isinstance(data, dict) else {}
            except (OSError, ValueError):
                self._cache = {}                                   # an unreadable cache is just empty

    @staticmethod
    def _key(text: str) -> str:
        return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:24]

    @property
    def paused(self) -> bool:
        return self.clock() < self._paused_until

    @classmethod
    def from_client(cls, client, model: str = "BAAI/bge-m3", timeout: float = 30.0, **kw) -> "SemanticRanker":
        """Rank with an OpenAI-compatible /embeddings endpoint (a ChatClient). Short timeout: a slow embedding server
        must cost a lexical fallback, not a stalled agent."""
        return cls(lambda texts: client.embed(texts, model=model, timeout=timeout), **kw)

    def vectors(self, texts: list[str]) -> list[list[float]] | None:
        """One vector per text, or None when embedding is unavailable (the caller falls back to word matching)."""
        if self.paused:
            return None
        texts = [t[:self.max_text_chars] for t in texts]
        keys = [self._key(t) for t in texts]
        with self._lock:
            missing = [(k, t) for k, t in dict(zip(keys, texts)).items() if k not in self._cache]
        if missing:
            try:
                vecs = self.embed([t for _, t in missing])
                if len(vecs) != len(missing) or not all(isinstance(v, list) and v for v in vecs):
                    raise ValueError("embedding result does not match the request")
            except Exception:
                with self._lock:
                    self._fails += 1
                    if self._fails >= self.pause_after:
                        self._paused_until = self.clock() + self.pause_seconds
                        self._fails = 0
                return None
            with self._lock:
                self._fails = 0
                for (k, _), v in zip(missing, vecs):
                    self._cache[k] = [float(x) for x in v]
                while len(self._cache) > self.max_cache:
                    self._cache.pop(next(iter(self._cache)))
                self._save()
        with self._lock:
            return [self._cache[k] for k in keys]

    def _save(self) -> None:
        if self._path is None:
            return
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._path.with_suffix(self._path.suffix + ".tmp")
            tmp.write_text(json.dumps(self._cache), "utf-8")
            os.replace(tmp, self._path)
        except OSError:
            pass                                                   # the in-memory cache still works

    def rank(self, query: str, items: Sequence[tuple[str, str]], lexical: dict[str, float] | None = None,
             limit: int = 10, floor: float = 0.0) -> list[tuple[str, float]] | None:
        """items: (key, text). lexical: key -> word-match score (any scale). Returns [(key, blended score)] best
        first, or None when the semantic side is unavailable."""
        if not items or not (query or "").strip():
            return []
        vecs = self.vectors([query] + [t for _, t in items])
        if vecs is None:
            return None
        q, rest = vecs[0], vecs[1:]
        lex = lexical or {}
        top = max(lex.values(), default=0.0)
        scored = []
        for (key, _), v in zip(items, rest):
            cos = max(0.0, cosine(q, v))
            lx = (lex.get(key, 0.0) / top) if top else 0.0
            if cos < floor or (lx <= 0 and cos < self.min_cosine):
                continue                                           # neither a word match nor close in meaning
            scored.append((key, self.weight * cos + (1 - self.weight) * lx))
        scored.sort(key=lambda kv: -kv[1])
        return scored[:max(1, limit)]
