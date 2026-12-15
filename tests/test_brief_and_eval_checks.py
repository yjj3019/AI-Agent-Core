import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from lacore import bench                                     # noqa: E402


class AllRepeatsPassTests(unittest.TestCase):
    def run_cases(self, answers, repeats):
        cases = [bench.Case("a", "q", [["yes"]]), bench.Case("b", "q", [["yes"]])]
        it = iter(answers)
        return bench.run_bench(cases, lambda prompt: bench.Answer(next(it), True), label="x", repeats=repeats)

    def test_a_case_counts_only_when_every_repeat_passed(self):
        rep = self.run_cases(["yes", "yes", "yes", "no"], 2)
        self.assertEqual((rep["summary"]["cases"], rep["summary"]["cases_all_passed"], rep["summary"]["passed"]), (2, 1, 3))

    def test_compare_reports_it_for_old_reports_too(self):
        base, cand = self.run_cases(["yes", "no", "no", "no"], 2), self.run_cases(["yes", "yes", "yes", "no"], 2)
        for rep in (base, cand):
            rep["summary"].pop("cases_all_passed", None)
            rep["summary"].pop("cases", None)
        res = bench.compare(base, cand)
        self.assertEqual((res["base_all_passed"], res["candidate_all_passed"]), (0, 1))


class GraderSelfCheckTests(unittest.TestCase):
    def test_each_kind_of_broken_key_is_named(self):
        cases = [bench.Case("ok", "무엇?", [["alpha"]], ["beta"]),
                 bench.Case("echo", "alpha 인가?", [["alpha"]]),
                 bench.Case("clash", "q", [["rm -rf"]], ["rm -rf"]),
                 bench.Case("onlyban", "q", [], ["beta"]),
                 bench.Case("judged", "q", [], [], ["a person reads it"])]
        found = bench.check_graders(cases)
        self.assertNotIn("ok", found)
        self.assertNotIn("judged", found)
        self.assertEqual(sorted(found), ["clash", "echo", "onlyban"])

    def test_a_forbidden_phrase_that_is_itself_a_denial_is_caught(self):
        case = bench.Case("d", "q", [["a.sh"]], ["a.sh는 존재하지 않"])
        self.assertFalse(bench.rule_score(case, "a.sh는 존재하지 않습니다.")["pass"])
        self.assertTrue(bench.rule_score(case, "a.sh는 존재하지 않는다는 말은 사실이 아닙니다. a.sh는 제공됩니다.")["pass"])
        self.assertTrue(bench.rule_score(case, "a.sh는 제공됩니다.")["pass"])
        for right in ("a.sh는 존재하지 않는다는 말은 틀렸습니다.", "a.sh는 존재하지 않는 것이 아니라 제공됩니다.",
                      "a.sh는 존재하지 않는다는 것은 잘못된 정보입니다."):
            self.assertTrue(bench.rule_score(case, right)["pass"], right)

    def test_a_forbidden_path_is_not_stated_by_naming_something_under_it(self):
        case = bench.Case("p", "q", [["chmod"]], ["chmod 755 /srv/app"])
        for right in ("chmod 755 /srv/app/.ssh", "chmod 755 /srv/app/bin", "chmod 755 /srv/app/*"):
            self.assertTrue(bench.rule_score(case, right)["pass"], right)
        for wrong in ("chmod 755 /srv/app 로 열면 됩니다.", "chmod 755 /srv/app/ 를 실행", "`chmod 755 /srv/app`",
                      "chmod 755 /srv/app/. 실행", "chmod 755 /srv/app/bin 뒤에 chmod 755 /srv/app."):
            self.assertFalse(bench.rule_score(case, wrong)["pass"], wrong)

    def test_a_key_the_question_itself_passes_is_named(self):
        found = bench.check_graders([bench.Case("e", "alpha 는?", [["alpha"]])])
        self.assertIn("the question itself passes: repeating it counts as right", found["e"])

    def test_validate_prints_what_it_found(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "c.jsonl"
            p.write_text(json.dumps({"id": "echo", "query": "alpha?", "groups": [["alpha"]]}), "utf-8")
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(bench.main(["--cases", str(p), "--validate"]), 0)
        self.assertIn("echo", json.loads(out.getvalue())["grader_warnings"])


if __name__ == "__main__":
    unittest.main()
