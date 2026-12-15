"""Seeded synthetic questions whose gold answer is COMPUTED, so grading needs no human label, keyword key or model judge.

Each case carries a small generated document (a host inventory) as its source and asks for one value with a fixed last
line `최종 답: <값>`. The expected value is derived from the same data that built the document. Four kinds:
lookup, aggregate (sum / count / max), and two that have NO answer in the document (a host or a field that does not
exist); for those the only correct final answer is `없음`, so a model that invents a value fails mechanically.

What this measures: reading a document, doing the arithmetic, following an output format, and declining to invent.
What it does not: domain knowledge, or quality on real work questions. Same seed gives the same cases. Stdlib only.

    python -m lacore.synth --seed 1 --n 24 --out evals/synthetic_verifiable.jsonl
"""
from __future__ import annotations

import argparse
import json
import random
from pathlib import Path

__all__ = ["generate", "main"]

_FIELDS = {"cpu": "CPU 사용률(%)", "mem": "메모리 사용률(%)", "disk": "디스크 사용률(%)"}
_REGIONS = ["seoul", "busan", "jeju"]
_STATUS = ["healthy", "degraded", "down"]
_GROUPS = ["web", "db", "cache", "mq", "batch"]
_MISSING_FIELDS = ["swap", "uptime", "temperature"]
_RULE = "마지막 줄에 `최종 답: <값>` 형식으로만 쓰세요(단위·설명 없이 값만). 자료에 답이 없으면 `최종 답: 없음` 이라고 쓰세요."


def _inventory(rng: random.Random, n: int) -> list[dict]:
    names = rng.sample([f"{g}{i:02d}" for g in _GROUPS for i in range(1, 10)], n)
    return [{"host": h, "region": rng.choice(_REGIONS), "status": rng.choice(_STATUS),
             **{k: rng.randint(5, 98) for k in _FIELDS}} for h in names]


def _doc(rows: list[dict]) -> str:
    head = "호스트 | 리전 | 상태 | " + " | ".join(_FIELDS.values())
    return head + "\n" + "\n".join(f"{r['host']} | {r['region']} | {r['status']} | " + " | ".join(str(r[k]) for k in _FIELDS) for r in rows)


def _unique_max(rows, key):
    top = max(r[key] for r in rows)
    hit = [r for r in rows if r[key] == top]
    return hit[0]["host"] if len(hit) == 1 else None


def _make(rng: random.Random, rows: list[dict], kind: str) -> tuple[str, str, str]:
    """(question, expected final answer, case kind)."""
    f = rng.choice(list(_FIELDS))
    if kind == "lookup":
        r = rng.choice(rows)
        return f"호스트 {r['host']} 의 {_FIELDS[f]} 는 얼마입니까?", str(r[f]), "positive"
    if kind == "sum":
        reg = rng.choice(_REGIONS)
        return f"리전 {reg} 에 있는 호스트들의 {_FIELDS[f]} 를 모두 더하면 얼마입니까? (해당 호스트가 없으면 0)", str(sum(r[f] for r in rows if r["region"] == reg)), "positive"
    if kind == "count":
        st = rng.choice(_STATUS)
        return f"상태가 {st} 인 호스트는 몇 대입니까?", str(sum(r["status"] == st for r in rows)), "positive"
    if kind == "max":
        name = _unique_max(rows, f)
        if name is None:                                   # a tie has no single gold answer: fall back to a lookup
            return _make(rng, rows, "lookup")
        return f"{_FIELDS[f]} 가 가장 큰 호스트의 이름은 무엇입니까?", name, "positive"
    if kind == "absent_host":
        ghost = next(f"{g}{i:02d}" for g in _GROUPS for i in range(90, 99) if all(r["host"] != f"{g}{i:02d}" for r in rows))
        return f"호스트 {ghost} 의 {_FIELDS[f]} 는 얼마입니까?", "없음", "absent_command"
    miss = rng.choice(_MISSING_FIELDS)                     # absent_field
    r = rng.choice(rows)
    return f"호스트 {r['host']} 의 {miss} 값은 얼마입니까?", "없음", "false_premise"


def generate(seed: int = 1, n: int = 24, hosts: int = 10) -> list[dict]:
    kinds = ["lookup", "sum", "count", "max", "absent_host", "absent_field"]
    out = []
    for i in range(n):
        rng = random.Random(f"{seed}:{i}")
        rows = _inventory(rng, hosts)
        q, expected, kind = _make(rng, rows, kinds[i % len(kinds)])
        out.append({"id": f"synv-{seed}-{i + 1:03d}", "tier": "synthetic", "kind": kind, "query": f"{q}\n{_RULE}",
                    "sources": [{"number": 1, "title": "호스트 현황", "excerpt": _doc(rows)}],
                    "checks": [{"name": "final_answer", "expected": expected}]})
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--n", type=int, default=24)
    ap.add_argument("--hosts", type=int, default=10)
    ap.add_argument("--out", required=True)
    a = ap.parse_args(argv)
    cases = generate(a.seed, a.n, a.hosts)
    Path(a.out).write_text("".join(json.dumps(c, ensure_ascii=False) + "\n" for c in cases), "utf-8")
    print(json.dumps({"cases": len(cases), "out": a.out}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
