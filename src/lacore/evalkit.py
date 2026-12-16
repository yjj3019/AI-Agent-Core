"""Offline evaluation harness for the heuristics that ship uncalibrated.

Point it at your own model server and a JSONL file of cases to measure difficulty routing, tool
use, escalation cost and compression recall. Nothing here prints or stores credentials; results
are plain dicts of numbers.

JSONL case format (one object per line, `#` lines and blanks ignored):
    {"id": "c1", "task": "...", "expected_tier": "fast", "expect_contains": ["x"], "tools": ["look"]}
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Callable

from .compress import compress
from .loop import AgentLoop
from .routing import TIERS, AdaptiveAgent, assess
from .tools import ToolRegistry


@dataclass
class Case:
    id: str
    task: str
    expected_tier: str | None = None
    expect_contains: list[str] | None = None
    tools: list[str] | None = None        # restrict the registry to these tool names (None = all)
    split: str | None = None              # "train" (used for tuning) or "test" (for reporting); None = unsplit


def load_cases(path: str) -> list[Case]:
    cases: list[Case] = []
    with open(path, encoding="utf-8-sig") as f:
        for n, line in enumerate(f, 1):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            try:
                d = json.loads(line)
                tier = d.get("expected_tier")
                if tier is not None and tier not in TIERS:
                    raise ValueError(f"unknown tier {tier!r}")
                cases.append(Case(str(d.get("id", f"case{n}")), str(d["task"]), tier,
                                  ([d["expect_contains"]] if isinstance(d["expect_contains"], str) else list(d["expect_contains"])) if d.get("expect_contains") else None,
                                  ([d["tools"]] if isinstance(d["tools"], str) else list(d["tools"])) if d.get("tools") is not None else None,
                                  d.get("split")))
            except (ValueError, KeyError, TypeError, AttributeError) as e:
                raise ValueError(f"{path}:{n}: {e}") from e
    return cases


def _mean(xs: list[float]) -> float:
    return sum(xs) / len(xs) if xs else 0.0


def _subset(registry: ToolRegistry, names: list[str] | None) -> ToolRegistry:
    if names is None:
        return registry
    sub = ToolRegistry(allow_mutating=registry.allow_mutating, ledger=registry.ledger)
    for n in names:
        spec = registry.get(n)
        if spec is not None:
            sub.register(spec)
    return sub


def _tokens(usage: dict) -> int:
    return int(usage.get("prompt_tokens", 0) or 0) + int(usage.get("completion_tokens", 0) or 0)


def _match(text: str, needles: list[str] | None) -> bool | None:
    if not needles:
        return None
    return all(n in text for n in needles)


# -- difficulty (no LLM) ---------------------------------------------------------------------
def eval_difficulty(cases: list[Case], assessor: Callable[[str], object] = assess) -> dict:
    labelled = [c for c in cases if c.expected_tier]
    confusion: dict[str, dict[str, int]] = {}
    hits, dists = 0, []
    for c in labelled:
        got = assessor(c.task).tier
        confusion.setdefault(c.expected_tier, {}).setdefault(got, 0)
        confusion[c.expected_tier][got] += 1
        hits += got == c.expected_tier
        dists.append(abs(TIERS.index(got) - TIERS.index(c.expected_tier)))
    n = len(labelled)
    return {"n": n, "accuracy": hits / n if n else 0.0, "confusion": confusion,
            "mean_tier_distance": _mean(dists)}


# -- tool accuracy ---------------------------------------------------------------------------
def eval_tool_accuracy(router, registry: ToolRegistry, cases: list[Case], role: str, **loop_kwargs) -> dict:
    oks, strikes, iters, toks, matches = [], [], [], [], []
    per_case = []
    for c in cases:
        r = AgentLoop(router, _subset(registry, c.tools), role=role, **loop_kwargs).run(c.task)
        m = _match(r.final, c.expect_contains)
        oks.append(r.ok)
        strikes.append(r.stop_reason == "strikes")
        iters.append(r.iterations)
        toks.append(_tokens(r.usage))
        if m is not None:
            matches.append(m)
        per_case.append({"id": c.id, "stop_reason": r.stop_reason, "match": m})
    n = len(cases)
    return {"n": n, "role": role, "ok_rate": sum(oks) / n if n else 0.0,
            "strikes_rate": sum(strikes) / n if n else 0.0, "mean_iterations": _mean(iters),
            "mean_tokens": _mean(toks), "match_rate": (sum(matches) / len(matches)) if matches else None,
            "cases": per_case}


# -- escalation cost -------------------------------------------------------------------------
def eval_escalation_cost(router, registry: ToolRegistry, cases: list[Case], baseline_role: str = "reasoning",
                         **agent_kwargs) -> dict:
    esc = succ = 0
    routed_tokens = base_tokens = base_succ = 0
    for c in cases:
        reg = _subset(registry, c.tools)
        a = AdaptiveAgent(router, reg, **agent_kwargs).run(c.task)
        good = a.result.ok and _match(a.result.final, c.expect_contains) is not False
        esc += len(a.tiers) > 1
        succ += good
        routed_tokens += _tokens(a.usage)
        b = AgentLoop(router, reg, role=baseline_role).run(c.task)
        base_succ += b.ok and _match(b.final, c.expect_contains) is not False
        base_tokens += _tokens(b.usage)
    n = len(cases)
    return {"n": n, "escalation_rate": esc / n if n else 0.0, "success_rate": succ / n if n else 0.0,
            "routed_tokens": routed_tokens, "baseline_role": baseline_role,
            "baseline_success_rate": base_succ / n if n else 0.0, "baseline_tokens": base_tokens,
            "token_ratio": routed_tokens / base_tokens if base_tokens else None}


# -- compression recall ----------------------------------------------------------------------
@dataclass
class Scenario:
    messages: list[dict]
    facts: list[str]
    target_tokens: int = 200
    kwargs: dict = field(default_factory=dict)      # passed to compress (keep_head, keep_last, ...)


def _blob(messages: list[dict]) -> str:
    parts = []
    for m in messages:
        c = m.get("content")
        if isinstance(c, list):
            c = " ".join(str(p.get("text", "")) for p in c if isinstance(p, dict))
        parts.append(str(c or ""))
        for tc in m.get("tool_calls") or []:
            parts.append(str((tc.get("function") or {}).get("arguments", "")))
    return "\n".join(parts)


def eval_compression_recall(summarizer: Callable[[list[dict]], str] | None, scenarios: list[Scenario]) -> dict:
    kept = total = 0
    rates = []
    for s in scenarios:
        out = compress(s.messages, s.target_tokens, summarizer=summarizer, **s.kwargs)
        text = _blob(out)
        found = sum(1 for f in s.facts if f in text)
        kept, total = kept + found, total + len(s.facts)
        rates.append(found / len(s.facts) if s.facts else 1.0)
    return {"n": len(scenarios), "facts": total, "recall": kept / total if total else 1.0,
            "mean_scenario_recall": _mean(rates), "per_scenario": rates}


# -- reporting -------------------------------------------------------------------------------
def report(results: dict) -> str:
    """results: {section_name: result dict}. Renders a plain-text table per section."""
    lines: list[str] = []
    for name, res in results.items():
        lines.append(f"== {name} ==")
        for k, v in res.items():
            if k in ("cases", "per_scenario"):
                continue
            if k == "confusion":
                lines.append("  confusion (expected -> got):")
                for exp, row in v.items():
                    lines.append(f"    {exp:<11}" + "  ".join(f"{g}:{c}" for g, c in sorted(row.items())))
                continue
            if isinstance(v, float):
                v = "n/a (no cases)" if res.get("n") == 0 else f"{v:.3f}"     # an empty set was not measured: never show it as 0.000
            lines.append(f"  {k:<22}{v}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    import argparse

    p = argparse.ArgumentParser(prog="python -m lacore.evalkit",
                                description="Offline difficulty-routing eval (no model server needed).")
    p.add_argument("cases", help="JSONL case file")
    args = p.parse_args(argv)
    cases = load_cases(args.cases)
    sections = {"difficulty": eval_difficulty(cases)}
    for split in sorted({c.split for c in cases if c.split}):       # tuned-on and held-out numbers are never merged silently
        sections[f"difficulty [{split}]"] = eval_difficulty([c for c in cases if c.split == split])
    print(report(sections))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
