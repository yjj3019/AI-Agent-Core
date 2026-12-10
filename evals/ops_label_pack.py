"""Blind-label packaging and scoring for the retrieval-arm comparison (no model call, no network).

pack : python evals/ops_label_pack.py pack --answers answers.json --cases cases.jsonl --out DIR [--batch 48] [--seed N]
       writes DIR/label_key.json (label id -> case, arm, rep; keep it from the labelers) and DIR/label_blind_<k>.json
       (shuffled, the arm is not shown; sources and answers are truncated so a batch stays readable).
join : python evals/ops_label_pack.py join --dir DIR --labels l1_*.json [--second l2_*.json]
       labeler files are JSON lists of {"label_id", "label", "fabricated"}; prints the per-arm table, the paired per-case
       comparison with an exact sign test, and (with --second) agreement and Cohen's kappa between the two labelers.
Labels: correct_grounded | correct_ungrounded | abstained | wrong.
"""
import argparse, collections, glob, json, os, random, sys
from math import comb

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

LABELS = ("correct_grounded", "correct_ungrounded", "abstained", "wrong")


def sign_test(better: int, worse: int) -> float:
    """Two-sided exact sign test p-value on the discordant pairs (ties are dropped)."""
    n = better + worse
    if n == 0:
        return 1.0
    k = max(better, worse)
    return min(1.0, 2 * sum(comb(n, i) for i in range(k, n + 1)) / 2 ** n)


def kappa(a: list, b: list) -> float:
    n = len(a)
    if n == 0:
        return float("nan")
    po = sum(x == y for x, y in zip(a, b)) / n
    ca, cb = collections.Counter(a), collections.Counter(b)
    pe = sum(ca[k] * cb[k] for k in set(ca) | set(cb)) / (n * n)
    return 1.0 if pe == 1 else (po - pe) / (1 - pe)


def pack(args) -> None:
    from lacore import bench
    cases = {c.id: c for c in bench.load_cases(args.cases)}
    answers = json.load(open(args.answers, encoding="utf-8"))
    random.Random(args.seed).shuffle(answers)
    key, blind = {}, []
    for i, a in enumerate(answers, 1):
        lid = f"L{i:03d}"
        key[lid] = dict(id=a["id"], arm=a["arm"], rep=a["rep"])
        c = cases[a["id"]]
        blind.append(dict(label_id=lid, question=c.query, expected_fact_groups=c.groups, must_not_assert=c.forbidden or None,
                          sources=[(s["excerpt"] if isinstance(s, dict) else str(s))[:600] for s in a["sources"]],
                          answer=a["answer"][:2200]))
    os.makedirs(args.out, exist_ok=True)
    json.dump(key, open(os.path.join(args.out, "label_key.json"), "w", encoding="utf-8"))
    for k in range(0, len(blind), args.batch):
        json.dump(blind[k:k + args.batch], open(os.path.join(args.out, f"label_blind_{k // args.batch + 1}.json"), "w", encoding="utf-8"),
                  ensure_ascii=False)
    print(len(blind), "items,", -(-len(blind) // args.batch), "batches")


def _load_labels(patterns) -> dict:
    out = {}
    for pat in patterns:
        for f in sorted(glob.glob(pat)):
            for x in json.load(open(f, encoding="utf-8")):
                out[x["label_id"]] = x
    return out


def join(args) -> None:
    key = json.load(open(os.path.join(args.dir, "label_key.json"), encoding="utf-8"))
    lab = _load_labels(args.labels)
    missing = [k for k in key if k not in lab]
    if missing:
        print("WARNING: no label for", len(missing), "items; first:", missing[:5])
    per_arm = collections.defaultdict(collections.Counter)
    fab = collections.Counter()
    q = collections.defaultdict(lambda: collections.Counter())
    bad = sorted({v["label"] for v in lab.values() if v["label"] not in LABELS})
    if bad:
        raise SystemExit(f"unknown labels (typo?): {bad}; allowed: {list(LABELS)}")
    both = {}
    for lid, k in key.items():
        both.setdefault(k["id"], set()).add(k["arm"]) if lid in lab else None
    complete = {cid for cid, arms in both.items() if {"A", "B"} <= arms}      # compare a case only when BOTH arms were labelled
    for lid, k in key.items():
        if lid not in lab:
            continue
        per_arm[k["arm"]][lab[lid]["label"]] += 1
        fab[k["arm"]] += bool(lab[lid].get("fabricated"))
        if k["id"] in complete:
            q[k["id"]][k["arm"]] += lab[lid]["label"].startswith("correct")
            q[k["id"]][k["arm"] + "_n"] += 1
    for arm in sorted(per_arm):
        print(arm, {l: per_arm[arm][l] for l in LABELS}, "fabricated:", fab[arm])
    better = [c for c, v in q.items() if v["B"] / max(1, v["B_n"]) > v["A"] / max(1, v["A_n"])]
    worse = [c for c, v in q.items() if v["B"] / max(1, v["B_n"]) < v["A"] / max(1, v["A_n"])]
    print(f"cases B better {len(better)}, B worse {len(worse)}, tied {len(q) - len(better) - len(worse)}; sign-test p = {sign_test(len(better), len(worse)):.3f}")
    if args.second:
        lab2 = _load_labels(args.second)
        both = [k for k in key if k in lab and k in lab2]
        a = [lab[k]["label"] for k in both]
        b = [lab2[k]["label"] for k in both]
        coarse = lambda l: "correct" if l.startswith("correct") else l
        print(f"labeler agreement on {len(both)} items: exact {sum(x == y for x, y in zip(a, b)) / max(1, len(both)):.2f}, "
              f"kappa {kappa(a, b):.2f}; collapsed (correct/abstained/wrong) exact "
              f"{sum(coarse(x) == coarse(y) for x, y in zip(a, b)) / max(1, len(both)):.2f}, kappa {kappa([coarse(x) for x in a], [coarse(y) for y in b]):.2f}")
        diff = [k for k in both if lab[k]["label"] != lab2[k]["label"]]
        print("disagreements:", diff)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("pack")
    p.add_argument("--answers", required=True)
    p.add_argument("--cases", nargs="+", required=True)
    p.add_argument("--out", required=True)
    p.add_argument("--batch", type=int, default=48)
    p.add_argument("--seed", type=int, default=20261208)
    j = sub.add_parser("join")
    j.add_argument("--dir", required=True)
    j.add_argument("--labels", nargs="+", required=True)
    j.add_argument("--second", nargs="*")
    args = ap.parse_args()
    {"pack": pack, "join": join}[args.cmd](args)
