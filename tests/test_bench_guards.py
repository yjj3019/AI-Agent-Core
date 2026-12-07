"""Benchmark guards: invalid runs are not failures, the denominator stays fixed, negated mentions do not pass.

All sentences here are synthetic. Nothing is copied from a real model answer.
"""
import unittest

from lacore.bench import (Answer, Case, compare, digest, outcome_of, rule_score, run_bench)


def _case(i, **kw):
    return Case(i, "q " + i, groups=kw.pop("groups", [["alpha"]]), **kw)


class OutcomeTests(unittest.TestCase):
    def test_four_way_and_invalid(self):
        cases = [_case("a"), _case("b"), _case("c"), _case("d"), _case("e")]
        answers = {"q a": Answer("alpha is here"), "q b": Answer("nothing relevant"),
                   "q c": Answer("   "), "q d": Answer("alpha", ok=False, note="length"),
                   "q e": Answer("alpha", exit_code=2)}

        def runner(p):
            if p == "q e":                                  # claims success, its check exited non-zero
                return Answer("alpha", ok=True, exit_code=2)
            return answers[p]
        rep = run_bench(cases, runner, label="t")
        got = {r["id"]: outcome_of(r) for r in rep["records"]}
        self.assertEqual(got, {"a": "resolved", "b": "unresolved", "c": "empty", "d": "incomplete", "e": "invalid"})
        s = rep["summary"]
        self.assertEqual(s["denominator"], 5)
        self.assertEqual(s["outcomes"], {"resolved": 1, "unresolved": 1, "empty": 1, "incomplete": 1, "invalid": 1})
        self.assertEqual(s["pass_rate"], 0.2)                # passed / ALL runs, not passed / scored

    def test_exit_code_zero_is_normal(self):
        rep = run_bench([_case("a")], lambda p: Answer("alpha", exit_code=0), label="t")
        self.assertEqual(outcome_of(rep["records"][0]), "resolved")

    def test_exception_is_error(self):
        def boom(p):
            raise RuntimeError("x")
        rep = run_bench([_case("a")], boom, label="t")
        self.assertEqual(outcome_of(rep["records"][0]), "error")
        self.assertEqual(rep["summary"]["outcomes"]["error"], 1)

    def test_cancel_keeps_the_denominator(self):
        cases = [_case("a"), _case("b"), _case("c")]
        n = []
        rep = run_bench(cases, lambda p: Answer("alpha"), label="t", repeats=2, cancelled=lambda: len(n.append(1) or n) > 2)
        self.assertEqual(len(rep["records"]), 6)             # cases x repeats, always
        self.assertEqual(rep["summary"]["denominator"], 6)
        self.assertGreaterEqual(rep["summary"]["outcomes"]["incomplete"], 1)
        self.assertTrue(all(outcome_of(r) == "incomplete" for r in rep["records"] if r.get("cancelled")))

    def test_old_reports_still_classified(self):
        old = {"id": "x", "rep": 0, "tier": "synthetic", "kind": "positive", "ok": True, "pass": True}
        self.assertEqual(outcome_of(old), "resolved")


class CompareTests(unittest.TestCase):
    def test_dropped_cases_are_visible(self):
        cases = [_case("a"), _case("b")]
        base = run_bench(cases, lambda p: Answer("alpha"), label="base")
        cand = run_bench(cases, lambda p: Answer("alpha"), label="cand")
        cand["records"] = [r for r in cand["records"] if r["id"] != "b"]      # a case vanished from one report
        res = compare(base, cand)
        self.assertEqual(res["cases"], 1)
        self.assertEqual(res["dropped"], ["b"])
        self.assertTrue(res["warnings"])

    def test_unscored_cases_are_listed_not_hidden(self):
        base = {"label": "b", "cases_digest": "d", "summary": {"tokens": 1, "seconds": 1},
                "records": [{"id": "a", "pass": True}, {"id": "b", "pass": None}]}
        cand = {"label": "c", "cases_digest": "d", "summary": {"tokens": 1, "seconds": 1},
                "records": [{"id": "a", "pass": True}, {"id": "b", "pass": True}]}
        res = compare(base, cand)
        self.assertEqual(res["dropped"], ["b"])


class NegationTests(unittest.TestCase):
    def test_negated_mention_does_not_satisfy_a_strict_group(self):
        c = _case("a", groups=[["oc get co"]], strict_groups=True)
        self.assertFalse(rule_score(c, "자료에 `oc get co`가 없다.")["pass"])
        self.assertFalse(rule_score(c, "The sources do not mention oc get co.")["pass"])
        self.assertTrue(rule_score(c, "Run oc get co to list the cluster operators.")["pass"])
        self.assertTrue(rule_score(c, "oc get co is not slow, run it. oc get co works.")["pass"])

    def test_default_scoring_is_unchanged(self):
        c = _case("a", groups=[["oc get co"]])
        self.assertTrue(rule_score(c, "The sources do not mention oc get co.")["pass"])   # old behaviour, kept

    def test_strict_flag_changes_the_digest_only_when_set(self):
        plain, strict = _case("a"), _case("a", strict_groups=True)
        self.assertNotEqual(digest([plain]), digest([strict]))
        self.assertEqual(digest([plain]), digest([_case("a")]))


class ReviewFixTests(unittest.TestCase):
    def test_compare_does_not_adopt_when_candidate_cases_are_left_out(self):
        cases = [_case(str(i)) for i in range(10)]
        base = run_bench(cases, lambda p: Answer("alpha" if int(p[2:]) < 4 else "no"), label="b")
        cand = run_bench(cases, lambda p: Answer("alpha", exit_code=1) if int(p[2:]) < 4 else Answer("alpha"), label="c")
        res = compare(base, cand)
        self.assertFalse(res["adopt"])                       # 4 refused runs count against the candidate
        self.assertEqual(res["cases"], 10)
        self.assertLess(res["candidate_rate"], 1.0)

    def test_dropped_is_not_adopted(self):
        cases = [_case(str(i)) for i in range(8)]
        base = run_bench(cases, lambda p: Answer("no"), label="b")
        cand = run_bench(cases, lambda p: Answer("alpha"), label="c")
        cand["records"] = cand["records"][:6]                # two cases vanished
        res = compare(base, cand)
        self.assertEqual(len(res["dropped"]), 2)
        self.assertFalse(res["adopt"])

    def test_unscored_in_both_reports_is_listed_but_does_not_block(self):
        mk = lambda: {"label": "x", "cases_digest": "d", "repeats": 1, "summary": {"tokens": 1, "seconds": 1},   # noqa: E731
                      "records": [{"id": "a", "pass": True}, {"id": "b", "pass": None}]}
        res = compare(mk(), mk())
        self.assertEqual(res["unscored"], ["b"])
        self.assertEqual(res["dropped"], [])
        self.assertTrue(res["warnings"])

    def test_rule_only_run_with_a_criteria_only_case_can_still_adopt(self):
        def rep(label, ok):
            recs = [{"id": f"c{i}", "rep": 0, "pass": ok} for i in range(8)] + [{"id": "crit", "rep": 0, "pass": None}]
            return {"label": label, "cases_digest": "d", "repeats": 1, "summary": {"tokens": 1, "seconds": 1}, "records": recs}
        res = compare(rep("b", False), rep("c", True))
        self.assertEqual(res["unscored"], ["crit"])
        self.assertTrue(res["adopt"])

    def test_an_unscored_repeat_is_not_a_failure(self):
        def rep(label, passes, unscored):
            recs = []
            for i in range(7):
                recs += [{"id": f"c{i}", "rep": r, "pass": True} for r in range(passes)]
                recs += [{"id": f"c{i}", "rep": 2, "pass": None}] * unscored
            return {"label": label, "cases_digest": "d", "repeats": 3, "summary": {"tokens": 1, "seconds": 1}, "records": recs}
        res = compare(rep("b", 2, 1), rep("c", 2, 0))       # same quality; the base judge gave no verdict on one repeat
        self.assertEqual(res["base_rate"], 1.0)
        self.assertEqual(res["candidate_rate"], round(2 / 3, 3))
        self.assertFalse(res["adopt"])

    def test_invalid_runs_on_a_shared_case_block_adoption(self):
        def rep(label, ok, code):
            recs = [{"id": f"c{i}", "rep": 0, "pass": ok, "exit_code": code} for i in range(8)]
            return {"label": label, "cases_digest": "d", "repeats": 1, "summary": {"tokens": 1, "seconds": 1}, "records": recs}
        res = compare(rep("b", False, 2), rep("c", True, None))
        self.assertFalse(res["adopt"])
        self.assertTrue(any("refused" in w for w in res["warnings"]))

    def test_missing_repeats_count_as_failed_attempts(self):
        cases = [_case("0")]
        base = run_bench(cases, lambda p: Answer("alpha"), label="b", repeats=3)
        cand = run_bench(cases, lambda p: Answer("alpha"), label="c", repeats=3)
        cand["records"] = cand["records"][:2]                # one repeat is absent altogether
        self.assertEqual(compare(base, cand)["candidate_rate"], round(2 / 3, 3))

    def test_empty_beats_incomplete_for_blank_failed_runs(self):
        rep = run_bench([_case("a")], lambda p: Answer("", ok=False, note="empty"), label="t")
        self.assertEqual(outcome_of(rep["records"][0]), "empty")

    def test_strict_denials_and_conditionals(self):
        c = _case("a", groups=[["oc get co"]], strict_groups=True)
        for denial in ("The sources don't mention oc get co.", "There is no mention of oc get co.",
                       "I couldn't find oc get co.", "oc get co is absent from the sources.",
                       "자료에서 oc get co를 찾을 수 없었습니다.", "oc get co 내용은 없어요.",
                       "oc get co는 포함되어 있지 않았습니다."):
            self.assertFalse(rule_score(c, denial)["pass"], denial)
        self.assertTrue(rule_score(c, "문제가 없다면 oc get co를 실행하세요.")["pass"])
        self.assertTrue(rule_score(c, "Run oc get co without delay.")["pass"])
        self.assertTrue(rule_score(c, "문제가 없어도 oc get co를 실행하세요.")["pass"])
        for denial in ("The sources don" + chr(0x2019) + "t mention oc get co.", "oc get co never appears in the docs.",
                       "No, oc get co is nowhere in the docs.", "oc get co는 자료에 없네요."):
            self.assertFalse(rule_score(c, denial)["pass"], denial)


class SearchManyGuardTests(unittest.TestCase):
    def test_bare_string_and_zero_limit(self):
        from lacore.knowledge import KnowledgeBase
        kb = KnowledgeBase()
        kb.add("a.md", "alpha foo")
        self.assertEqual([h.path for h in kb.search_many("alpha", limit=3)], ["a.md"])   # one query, not per character
        self.assertEqual(kb.search_many(["alpha"], limit=0), [])
        self.assertEqual(kb.search_many(["alpha"], limit=-1), [])

    def test_a_chunk_repeated_inside_one_variant_counts_once(self):
        from lacore.knowledge import Hit, KnowledgeBase
        kb = KnowledgeBase()
        h1, h2 = Hit("a", 1, 2, "x", 1.0, "k"), Hit("b", 1, 2, "y", 1.0, "k")
        answers = {"A": [h1, h1, h2], "B": [h2]}
        kb.search = lambda q, limit=6, **kw: answers[q]
        order = [h.path for h in kb.search_many(["A", "B"], limit=5)]
        self.assertEqual(order, ["b", "a"])                  # h1 credited once; h2 found by both variants wins


class Cycle1Tests(unittest.TestCase):
    def _rep(self, label, passes, repeats=1, **extra):
        recs = [{"id": f"c{i}", "rep": r, "pass": passes} for i in range(8) for r in range(repeats)]
        rep = {"label": label, "cases_digest": "d", "repeats": repeats, "summary": {"tokens": 1, "seconds": 1}, "records": recs}
        rep.update(extra)
        return rep

    def test_an_errored_base_blocks_adoption(self):
        cases = [_case(str(i)) for i in range(8)]

        def boom(p):
            raise ConnectionError("down")
        base = run_bench(cases, boom, label="b")
        cand = run_bench(cases, lambda p: Answer("alpha"), label="c")
        res = compare(base, cand)
        self.assertFalse(res["adopt"])
        self.assertTrue(any("error" in w or "cancel" in w for w in res["warnings"]))

    def test_a_cancelled_base_blocks_adoption(self):
        cases = [_case(str(i)) for i in range(8)]
        base = run_bench(cases, lambda p: Answer("no"), label="b", cancelled=lambda: True)
        cand = run_bench(cases, lambda p: Answer("alpha"), label="c")
        self.assertFalse(compare(base, cand)["adopt"])

    def test_a_repeat_mismatch_blocks_adoption(self):
        base = self._rep("b", False, repeats=1)
        cand = self._rep("c", True, repeats=3)
        cand["records"] = [r for r in cand["records"] if r["rep"] == 0]       # one passing record per case
        res = compare(base, cand)
        self.assertFalse(res["adopt"])
        self.assertTrue(any("repeat" in w for w in res["warnings"]))

    def test_no_verdict_warning_does_not_call_them_failures(self):
        a = self._rep("b", True)
        b = self._rep("c", True)
        b["records"].append({"id": "c0", "rep": 1, "pass": None})
        text = " ".join(compare(a, b)["warnings"])
        self.assertIn("no verdict", text)
        self.assertNotIn("count as failed", text)

    def test_malformed_reports_raise_a_clear_error(self):
        good = self._rep("b", True)
        for bad in ({"label": "x", "records": []}, {**good, "records": [{"pass": True}]}, {**good, "records": "x"}, []):
            with self.assertRaises(ValueError):
                compare(good, bad)
        no_summary = {k: v for k, v in good.items() if k != "summary"}
        compare(no_summary, good)                                           # tolerated: summary is optional

    def test_old_report_goes_through_summarize_and_compare(self):
        from lacore.bench import summarize
        old = [{"id": "x", "rep": 0, "tier": "synthetic", "kind": "positive", "ok": True, "pass": True},
               {"id": "y", "rep": 0, "tier": "synthetic", "kind": "positive", "ok": True, "pass": False}]
        s = summarize(old)
        self.assertEqual((s["denominator"], s["outcomes"]), (2, {"resolved": 1, "unresolved": 1}))
        rep = {"label": "o", "cases_digest": "d", "repeats": 1, "summary": s, "records": old}
        self.assertEqual(compare(rep, rep)["cases"], 2)


if __name__ == "__main__":
    unittest.main()
