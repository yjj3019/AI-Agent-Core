"""Server comparison of two retrieval arms over a fixed local document pool (sequential, one call per run).

arm A: the question itself is the search query.   arm B: the question plus a model-written English query (KnowledgeBase.tool(rewrite=) behaviour).
usage: python evals/ops_rag_compare.py --settings s.json --corpus a.json b.json oracle.json --rewrites rewrites.json --out DIR [--repeats 2] [--limit 5] [--dry]
--dry: retrieval only (no model call): prints how many questions get their fact groups into the sources, per arm.
The corpus holds document text and must stay outside the repository; only scores and ids are written to --out/compare.json.
"""
import argparse, json, os, sys, time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
from lacore import bench, settings as S                      # noqa: E402
from lacore.ground import coverage_report                    # noqa: E402
from lacore.knowledge import KnowledgeBase                   # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("--settings")
ap.add_argument("--corpus", nargs="+", required=True)
ap.add_argument("--rewrites", required=True)
ap.add_argument("--cases", default=os.path.join(os.path.dirname(__file__), "pending_ops_ko.jsonl"))
ap.add_argument("--out")
ap.add_argument("--repeats", type=int, default=2)
ap.add_argument("--limit", type=int, default=5)
ap.add_argument("--role", default="general")
ap.add_argument("--timeout", type=int, default=300)
ap.add_argument("--floor", type=float, default=0.7)
ap.add_argument("--dry", action="store_true")
ap.add_argument("--only", nargs="*", help="restrict to these case ids")
a = ap.parse_args()

corpus = {}
for p in a.corpus:
    for k, v in json.load(open(p, encoding="utf-8")).items():
        if isinstance(v, list):
            corpus.setdefault(k, []).extend(h for h in v if isinstance(h, dict))
rewrites = json.load(open(a.rewrites, encoding="utf-8"))
cases = [c for c in bench.load_cases([a.cases]) if not a.only or c.id in a.only]

kb, seen, pool_docs = KnowledgeBase(":memory:"), set(), []
for hits in corpus.values():
    for h in hits:
        key = (h.get("url"), h.get("abstract", "")[:200])
        if h.get("abstract") and key not in seen:
            seen.add(key)
            kb.add(h.get("url") or f"doc-{len(seen)}", h["abstract"])
            pool_docs.append(h["abstract"])


def sources(arm, case):
    q = case.query          # NEVER prompt_for(case): once case.sources is set it carries the other arm's excerpts into the query
    hits = kb.search(q, limit=a.limit) if arm == "A" else kb.search_many([q, *rewrites.get(case.id, [])], limit=a.limit)
    return [{"number": i, "title": h.path, "excerpt": h.text} for i, h in enumerate(hits, 1)]


def facts_ok(case, text):
    s = bench.rule_score(case, text)
    deny = {i for i, g in enumerate(case.groups or []) if any(w in ("없", "존재하지", "않") for w in g)}
    return not [m for m in (s.get("missing") or []) if m not in deny]


def pool_ceiling(case):
    """(some single pool document holds every fact group, the pool as a whole holds them): the most any retrieval could reach."""
    return (any(facts_ok(case, d) for d in pool_docs), facts_ok(case, "\n".join(pool_docs)))


if a.dry:
    ceil = [pool_ceiling(c) for c in cases]
    print(f"pool ceiling: one document has every group for {sum(x[0] for x in ceil)} / {len(ceil)}; the pool as a whole for {sum(x[1] for x in ceil)} / {len(ceil)}  "
          + "".join("D" if x[0] else ("u" if x[1] else ".") for x in ceil))
    for arm in "AB":
        ok = [facts_ok(c, "\n".join(s["excerpt"] for s in sources(arm, c))) for c in cases]
        print(f"arm {arm}: facts reach the sources for {sum(ok)} / {len(ok)}  " + "".join("Y" if o else "." for o in ok))
    sys.exit(0)

router = S.router_for(S.load(a.settings), timeout=a.timeout)
run = bench.baseline_runner(router, role=a.role)
rows, answers = [], []
for case in cases:
    for arm in "AB":
        srcs = sources(arm, case)
        src_text = "\n".join(s["excerpt"] for s in srcs)
        case.sources = srcs
        ev = [(str(s["number"]), s["excerpt"]) for s in srcs]
        for rep in range(a.repeats):
            t = time.monotonic()
            try:
                ans = run(bench.prompt_for(case))
                passed = bool(bench.rule_score(case, ans.text)["pass"])
                cov = coverage_report(ans.text, case.query, ev, adequacy_floor=a.floor)     # the question only, never the prompt that carries the sources
                row = dict(id=case.id, arm=arm, rep=rep, passed=passed, cls=bench.answer_class(passed, ans.text),
                           facts_in_sources=facts_ok(case, src_text), pool_doc_has=pool_ceiling(case)[0], pool_union_has=pool_ceiling(case)[1], gate=cov["status"], adequacy=cov["adequacy"],
                           prompt_tokens=ans.prompt_tokens, seconds=round(time.monotonic() - t, 1))
            except Exception as e:
                row = dict(id=case.id, arm=arm, rep=rep, error=type(e).__name__)
            rows.append(row)
            if "error" not in row:
                answers.append(dict(id=case.id, arm=arm, rep=rep, answer=ans.text, sources=[x[1] for x in ev]))
            print(row["id"], arm, rep, row.get("cls", row.get("error")), row.get("gate", ""), flush=True)
os.makedirs(a.out, exist_ok=True)
json.dump(dict(role=a.role, limit=a.limit, floor=a.floor, records=rows), open(os.path.join(a.out, "compare.json"), "w", encoding="utf-8"), ensure_ascii=False, indent=1)
json.dump(answers, open(os.path.join(a.out, "answers.json"), "w", encoding="utf-8"), ensure_ascii=False)   # answers + sources: keep OUTSIDE the repository
