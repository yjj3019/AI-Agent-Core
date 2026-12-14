import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from _review_fakes import ROLES, Scripted, reply            # noqa: E402
from lacore import bench                                     # noqa: E402
from lacore.client import Router                             # noqa: E402
from lacore.delegate import Delegator                        # noqa: E402
from lacore.routing import ModelSelector                     # noqa: E402
from lacore.team import AgentTeam                            # noqa: E402


class TeamBriefTests(unittest.TestCase):
    def test_workers_are_told_to_give_evidence_and_the_synthesis_to_weigh_it(self):
        seen = []

        def script(model, messages, tools, **kw):
            system = messages[0]["content"]
            seen.append(system)
            return reply('["a","b"]') if system.startswith("Split") else reply('{"ok": true}' if system.startswith("Review") else "x")
        router = Router(Scripted(script), role_map=ROLES)
        AgentTeam(Delegator(router, max_concurrent=1), router, selector=ModelSelector(min_tier="team")).run("점검해줘")
        workers = [s for s in seen if s.startswith("You are one of several workers")]
        self.assertEqual(len(workers), 2)
        self.assertIn("evidence", workers[0])
        self.assertIn("without evidence", [s for s in seen if s.startswith("Answer the question")][0])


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
