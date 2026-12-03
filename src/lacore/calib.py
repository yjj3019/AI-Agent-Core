"""Calibration report for the difficulty heuristic (`assess`) against a hand-labelled set.

    python -m lacore.calib calib/difficulty_ko_en.jsonl

Reports exact accuracy, within-one-tier accuracy and a confusion matrix per split. The shipped set is
hand-labelled by the author, NOT real usage data: it guards against regressions and keyword blind spots, it
does not prove the thresholds are right for your tasks. Replace/extend it with labelled tasks from your hosts.
"""
from __future__ import annotations

import json
import sys

from .routing import assess

ORDER = ["fast", "general", "team", "reasoning"]


def load(path: str) -> list[dict]:
    rows = []
    with open(path, encoding="utf-8") as f:
        for n, line in enumerate(f, 1):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            try:
                d = json.loads(line)
                if d["expected_tier"] not in ORDER or not isinstance(d["task"], str):
                    raise ValueError("bad tier or task")
            except (ValueError, KeyError, TypeError, AttributeError) as e:
                raise ValueError(f"{path}:{n}: {e}") from e
            d.setdefault("split", "test")
            rows.append(d)
    return rows


def evaluate(rows: list[dict], assessor=assess) -> dict:
    out: dict = {}
    for split in sorted({r["split"] for r in rows} | {"all"}):
        sel = [r for r in rows if split == "all" or r["split"] == split]
        conf = {t: {u: 0 for u in ORDER} for t in ORDER}
        exact = near = 0
        wrong = []
        for r in sel:
            got = assessor(r["task"]).tier
            conf[r["expected_tier"]][got] += 1
            d = abs(ORDER.index(got) - ORDER.index(r["expected_tier"]))
            exact += d == 0
            near += d <= 1
            if d:
                wrong.append({"id": r.get("id"), "expected": r["expected_tier"], "got": got, "task": r["task"][:70]})
        n = len(sel) or 1
        out[split] = {"n": len(sel), "exact": round(exact / n, 3), "within_one": round(near / n, 3),
                      "confusion": conf, "wrong": wrong}
    return out


def main(argv: list[str] | None = None) -> int:
    path = (argv or sys.argv[1:] or ["calib/difficulty_ko_en.jsonl"])[0]
    res = evaluate(load(path))
    for split, r in res.items():
        print(f"{split:6} n={r['n']:3} exact={r['exact']:.2f} within_one={r['within_one']:.2f}")
    print("\nconfusion (rows=expected, cols=got) on 'test':")
    c = res.get("test", res["all"])["confusion"]
    print("          " + " ".join(f"{u:>9}" for u in ORDER))
    for t in ORDER:
        print(f"{t:9} " + " ".join(f"{c[t][u]:9d}" for u in ORDER))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
