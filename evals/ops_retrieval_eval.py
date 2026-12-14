"""Model-free retrieval comparison over a local corpus (no server, no network).

usage: python evals/ops_retrieval_eval.py --corpus a.json b.json [oracle.json] [--limit 3]
The corpus files hold document text and must stay outside the repository; only counts are printed.
For every question the retrieved text is checked with bench.rule_score: did the expected fact groups all appear in
what the model would have seen? (Groups that expect a denial such as "does not exist" are not facts and are ignored.)
Strategies: saved (the per-question hits of the earlier blind run, truncated), kb-en / kb-ko (one query over the
chunked pool), kb-both (both phrasings fused by search_many), and the same at a larger limit.
"""
import argparse, json, os, re, sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
from lacore import bench                       # noqa: E402
from lacore.knowledge import KnowledgeBase, chunk_lines    # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("--corpus", nargs="+", required=True)
ap.add_argument("--cases", default=os.path.join(os.path.dirname(__file__), "pending_ops_ko.jsonl"))
ap.add_argument("--queries", default=os.path.join(os.path.dirname(__file__), "ops_rag_queries_2026-12-07.jsonl"))
ap.add_argument("--limit", type=int, default=3)
ap.add_argument("--chunk", type=int, default=1600)
ap.add_argument("--settings", help="also let the model rewrite each question (one short call per case, sequential)")
ap.add_argument("--rewrites", help="cache file for the model rewrites")
a = ap.parse_args()

corpus = {}
for p in a.corpus:
    for k, v in json.load(open(p, encoding="utf-8")).items():
        if isinstance(v, list):
            corpus.setdefault(k, [])
            corpus[k] += [h for h in v if isinstance(h, dict)]
en = {json.loads(l)["id"]: json.loads(l)["q"] for l in open(a.queries, encoding="utf-8") if l.strip()}
cases = {c.id: c for c in bench.load_cases([a.cases])}

kb = KnowledgeBase(":memory:")
seen, docs = set(), 0
for hits in corpus.values():
    for h in hits:
        key = (h.get("url"), h.get("abstract", "")[:200])
        if key in seen or not h.get("abstract"):
            continue
        seen.add(key)
        kb.add(h.get("url") or f"doc-{docs}", h["abstract"])
        docs += 1
print(f"pool: {docs} documents")


def facts_ok(case, text):
    """All fact groups present. Denial groups (the answer should say it does not exist) are ignored here."""
    s = bench.rule_score(case, text)
    miss = s.get("missing") or []
    denial = {i for i, g in enumerate(case.groups or []) if any(w in ("없", "존재하지", "않") for w in g)}
    return not [m for m in miss if m not in denial]


def run(name, fn):
    ok = []
    for cid, case in cases.items():
        text = "\n".join(fn(cid, case))
        ok.append(facts_ok(case, text))
    print(f"{name:34s} {sum(ok):2d} / {len(ok)}  " + "".join("Y" if o else "." for o in ok))
    return ok


run("saved hits (3, truncated)", lambda cid, c: [h.get("abstract", "") for h in corpus.get(cid, [])])
for lim in (a.limit, a.limit * 2):
    run(f"kb en query, top {lim}", lambda cid, c, lim=lim: [h.text for h in kb.search(en.get(cid, ""), limit=lim)])
    run(f"kb ko question, top {lim}", lambda cid, c, lim=lim: [h.text for h in kb.search(bench.prompt_for(c), limit=lim)])
    run(f"kb en+ko fused, top {lim}", lambda cid, c, lim=lim: [h.text for h in kb.search_many([en.get(cid, ""), bench.prompt_for(c)], limit=lim)])

if a.settings:
    from lacore import settings as S
    from lacore.knowledge import llm_rewriter
    cache = json.load(open(a.rewrites, encoding="utf-8")) if a.rewrites and os.path.exists(a.rewrites) else {}
    cfg = S.load(a.settings)
    rw = llm_rewriter(S.router_for(cfg, S.saved_keys(cfg, a.settings), timeout=120))
    for cid, case in cases.items():
        if cid not in cache:
            cache[cid] = rw(bench.prompt_for(case))
            print(cid, "->", cache[cid], flush=True)
    if a.rewrites:
        json.dump(cache, open(a.rewrites, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print("rewrites returned:", sum(1 for v in cache.values() if v), "/", len(cache))
    for lim in (a.limit, a.limit * 2):
        run(f"kb model-rewrite only, top {lim}", lambda cid, c, lim=lim: [h.text for h in kb.search((cache.get(cid) or [bench.prompt_for(c)])[0], limit=lim)])
        run(f"kb ko+model-rewrite fused, top {lim}", lambda cid, c, lim=lim: [h.text for h in kb.search_many([bench.prompt_for(c), *(cache.get(cid) or [])], limit=lim)])
