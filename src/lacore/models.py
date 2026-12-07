"""Model profiles, role routing and the verified-capability lock file.

A profile describes what we *know* about a served model. Unknown capabilities are
``None`` (unverified) rather than guessed: a model is only trusted with a capability after
a probe/eval confirms it and the result is recorded in the lock file (see probe.py).

The catalog below is the *default* for the in-house deployment. Other deployments should
supply their own via ``Catalog.from_file`` instead of editing this module.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field, replace

ROLES = ("fast", "general", "reasoning", "review", "team", "escalation")


@dataclass(frozen=True)
class ModelProfile:
    id: str
    context_window: int
    reasoning: str | None = None      # no_think / low / medium / high / xhigh / max
    vision: bool = False
    native_tools: bool | None = None  # None = unverified; False = use the text fallback
    verbose_reasoning: bool = False   # burns many tokens on thinking -> bigger reserve
    kind: str = "chat"                # chat | embedding | rerank
    known: bool = True                # False: id not in catalog, window is a guess

    def with_(self, **kw) -> "ModelProfile":
        return replace(self, **kw)


_K = 1024
DEFAULT_CATALOG: dict[str, ModelProfile] = {
    m.id: m
    for m in [
        ModelProfile("Qwen/Qwen3.8-27B_no_think", 256 * _K, "no_think", vision=True),
        ModelProfile("Qwen/Qwen3.8-27B_low", 256 * _K, "low", vision=True),
        ModelProfile("Qwen/Qwen3.8-27B_medium", 256 * _K, "medium", vision=True),
        ModelProfile("Qwen/Qwen3.8-27B_xhigh", 256 * _K, "xhigh", vision=True),
        ModelProfile("deepseek-ai/DeepSeek-V4-Flash-0731_no_think", 256 * _K, "no_think"),
        # Provider advises >=384K for agent use: thinking is token-heavy and may truncate
        # mid-answer, so these carry verbose_reasoning=True.
        ModelProfile("deepseek-ai/DeepSeek-V4-Flash-0731_high", 256 * _K, "high", verbose_reasoning=True),
        ModelProfile("deepseek-ai/DeepSeek-V4-Flash-0731_max", 256 * _K, "max", verbose_reasoning=True),
        # V4.1: window taken from the server's /models (max_input_tokens=262144); tools verified by probe.
        ModelProfile("deepseek-ai/DeepSeek-V4.1-Flash_no_think", 256 * _K, "no_think", native_tools=True),
        ModelProfile("deepseek-ai/DeepSeek-V4.1-Flash_high", 256 * _K, "high", native_tools=True, verbose_reasoning=True),
        ModelProfile("deepseek-ai/DeepSeek-V4.1-Flash_max", 256 * _K, "max", native_tools=True, verbose_reasoning=True),
        ModelProfile("BAAI/bge-m3", 8192, kind="embedding"),
        ModelProfile("BAAI/bge-reranker-v2-m3", 8192, kind="rerank"),
    ]
}

DEFAULT_ROLE_MAP: dict[str, tuple[str, ...]] = {
    # DeepSeek-V4-Flash-0731 is no longer served; V4.1-Flash replaces it (verified 2026-12-07, see DESIGN.md).
    "fast": ("Qwen/Qwen3.8-27B_no_think", "deepseek-ai/DeepSeek-V4.1-Flash_no_think"),
    "general": ("Qwen/Qwen3.8-27B_low", "Qwen/Qwen3.8-27B_no_think"),
    "team": ("Qwen/Qwen3.8-27B_medium", "Qwen/Qwen3.8-27B_low"),
    "review": ("Qwen/Qwen3.8-27B_xhigh", "deepseek-ai/DeepSeek-V4.1-Flash_high"),
    "reasoning": ("Qwen/Qwen3.8-27B_xhigh", "deepseek-ai/DeepSeek-V4.1-Flash_high"),
    "escalation": ("deepseek-ai/DeepSeek-V4.1-Flash_max", "Qwen/Qwen3.8-27B_xhigh"),
}


_NOT_CHAT = re.compile(r"embed|bge-|e5-|rerank", re.I)


@dataclass
class Catalog:
    profiles: dict[str, ModelProfile] = field(default_factory=lambda: dict(DEFAULT_CATALOG))
    default_window: int = 8 * _K     # used for ids not in the catalog (a guess; flagged known=False)

    def get(self, model_id: str) -> ModelProfile:
        return self.profiles.get(model_id) or ModelProfile(model_id, self.default_window, known=False)

    def register(self, profile: ModelProfile) -> None:
        self.profiles[profile.id] = profile

    def learn_windows(self, raw: dict) -> dict[str, int]:
        """Register ids that the server lists with a context length (vLLM max_model_len, context_length) and that
        the catalog does not know, so an operator's own model is not sized as an 8K guess. A catalog entry or an
        explicit setting always wins. Returns {id: window} for what was learned."""
        learned: dict[str, int] = {}
        rows = raw.get("data") if isinstance(raw, dict) else None
        for row in rows if isinstance(rows, list) else []:
            if not isinstance(row, dict) or not isinstance(row.get("id"), str):
                continue
            have = self.profiles.get(row["id"])
            if (have is not None and (have.known or have.context_window != self.default_window)) \
                    or _NOT_CHAT.search(row["id"]):         # an explicit window in settings is never overridden
                continue                                  # catalog entries win; embedding/rerank ids are not chat models
            for key in ("max_model_len", "context_length", "max_context_length"):
                v = row.get(key)
                if isinstance(v, bool) or not isinstance(v, (int, float, str)):
                    continue
                try:
                    n = int(v)
                except (TypeError, ValueError, OverflowError):
                    continue
                if 512 <= n <= 4 * 1024 * _K:
                    self.register(have.with_(context_window=n, known=True) if have else ModelProfile(row["id"], n))
                    learned[row["id"]] = n
                    break
        return learned

    # -- files ------------------------------------------------------------
    @classmethod
    def from_file(cls, path: str) -> "Catalog":
        """JSON: {"models": [{"id":..., "context_window":..., "vision":true, ...}], "default_window": 8192}"""
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        fields = set(ModelProfile.__dataclass_fields__)
        profs = {}
        for m in data.get("models", []):
            bad = set(m) - fields
            if bad:
                raise ValueError(f"unknown model fields {sorted(bad)} in {m.get('id')}")
            profs[m["id"]] = ModelProfile(**m)
        return cls(profs, int(data.get("default_window", 8 * _K)))

    def apply_lock(self, path: str) -> list[str]:
        """Apply verified capabilities {"model": {"native_tools": true|false, ...}}. Returns applied ids."""
        try:
            with open(path, encoding="utf-8") as f:
                lock = json.load(f)
        except FileNotFoundError:
            return []
        applied = []
        for mid, caps in (lock.get("models") or {}).items():
            if not isinstance(caps, dict):
                continue
            p = self.get(mid)
            nt, vi = caps.get("native_tools"), caps.get("vision")      # only real booleans count
            self.profiles[mid] = p.with_(native_tools=nt if isinstance(nt, bool) else p.native_tools,
                                         vision=vi if isinstance(vi, bool) else p.vision)
            applied.append(mid)
        return applied
