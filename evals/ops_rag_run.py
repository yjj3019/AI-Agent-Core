"""Grounded run of the pending ops cases (blind corpus, fixed top-k). Sequential, one model call per case.

usage: python evals/ops_rag_run.py --settings <settings.json> --corpus a.json b.json --out <dir> [--repeats 2] [--role general]
The corpus files hold fetched doc text and must stay outside the repository; this script never writes doc text
into the sanitized result, only source URLs and scores.
"""
import argparse, json, os, sys, time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
from lacore import bench, settings as S          # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("--settings", required=True)
ap.add_argument("--corpus", nargs="+", required=True)
ap.add_argument("--cases", default=os.path.join(os.path.dirname(__file__), "pending_ops_ko.jsonl"))
ap.add_argument("--out", required=True)
ap.add_argument("--repeats", type=int, default=2)
ap.add_argument("--role", default="general")
ap.add_argument("--timeout", type=int, default=300)
a = ap.parse_args()
os.makedirs(a.out, exist_ok=True)

corpus = {}
for p in a.corpus:
    corpus.update(json.load(open(p, encoding="utf-8")))
cfg = S.load(a.settings)
router = S.router_for(cfg, S.saved_keys(cfg, a.settings), timeout=a.timeout)
run = bench.baseline_runner(router, role=a.role)

os.makedirs(a.out, exist_ok=True)
rows, answers = [], []
for case in bench.load_cases([a.cases]):
    hits = corpus.get(case.id, [])
    case.sources = [{"number": i, "title": h.get("title", ""), "excerpt": h.get("abstract", "")} for i, h in enumerate(hits, 1)]
    src_text = "\n".join(h.get("abstract", "") for h in hits)
    src_rule = bench.rule_score(case, src_text)       # were the key facts in the retrieved text at all?
    for rep in range(a.repeats):
        t = time.monotonic()
        try:
            ans = run(bench.prompt_for(case))
            sc = bench.rule_score(case, ans.text)
            row = dict(id=case.id, rep=rep, kind=case.kind, passed=bool(sc["pass"]), rule=sc,
                       sources_missing_groups=src_rule.get("missing"), urls=[h.get("url") for h in hits],
                       calls=ans.calls, prompt_tokens=ans.prompt_tokens, completion_tokens=ans.completion_tokens,
                       seconds=round(time.monotonic() - t, 2))
            answers.append(dict(id=case.id, rep=rep, answer=ans.text))
        except Exception as e:
            row = dict(id=case.id, rep=rep, error=type(e).__name__)
        rows.append(row)
        with open(os.path.join(a.out, "partial.jsonl"), "a", encoding="utf-8") as _p:   # an interrupted run keeps what it measured
            _p.write(json.dumps(row, ensure_ascii=False) + "\n")
        print(row["id"], rep, row.get("passed"), row.get("error", ""), flush=True)
json.dump(dict(role=a.role, repeats=a.repeats, records=rows), open(os.path.join(a.out, "grounded.json"), "w", encoding="utf-8"), ensure_ascii=False, indent=1)
json.dump(answers, open(os.path.join(a.out, "grounded_answers.json"), "w", encoding="utf-8"), ensure_ascii=False, indent=1)
print("pass", sum(1 for r in rows if r.get("passed")), "/", len(rows))
