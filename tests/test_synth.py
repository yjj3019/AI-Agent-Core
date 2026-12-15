import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from lacore import artifacts, bench, synth                  # noqa: E402


class FinalAnswerTests(unittest.TestCase):
    def test_last_line_wins_and_format_is_forgiving(self):
        self.assertTrue(artifacts.final_answer("설명\n최종 답: 1,234", "1234"))
        self.assertTrue(artifacts.final_answer("**최종 답: `web01`**", "web01"))
        self.assertTrue(artifacts.final_answer("최종 답: 3\n다시 계산\n최종 답: 5", "5"))
        self.assertFalse(artifacts.final_answer("최종 답: 3\n최종 답: 5", "3"))

    def test_no_final_line_or_wrong_value_fails(self):
        self.assertFalse(artifacts.final_answer("답은 5입니다", "5"))
        self.assertFalse(artifacts.final_answer("최종 답: 50", "5"))
        self.assertFalse(artifacts.final_answer("", "없음"))


class GeneratorTests(unittest.TestCase):
    def test_same_seed_same_cases_different_seed_differs(self):
        self.assertEqual(synth.generate(3, 12), synth.generate(3, 12))
        self.assertNotEqual(synth.generate(3, 12), synth.generate(4, 12))

    def test_gold_matches_the_document(self):
        for c in synth.generate(5, 36):
            rows = [dict(zip(("host", "region", "status", "cpu", "mem", "disk"), [x.strip() for x in ln.split("|")]))
                    for ln in c["sources"][0]["excerpt"].splitlines()[1:]]
            exp = c["checks"][0]["expected"]
            q = c["query"]
            if exp == "없음":
                self.assertIn(c["kind"], ("absent_command", "false_premise"))
            elif "더하면" in q:
                reg = next(r for r in ("seoul", "busan", "jeju") if f"리전 {r}" in q)
                key = "cpu" if "CPU" in q else "mem" if "메모리" in q else "disk"
                self.assertEqual(exp, str(sum(int(r[key]) for r in rows if r["region"] == reg)))
            elif "몇 대" in q:
                st = next(s for s in ("healthy", "degraded", "down") if f"상태가 {s}" in q)
                self.assertEqual(exp, str(sum(r["status"] == st for r in rows)))

    def test_loads_and_validates_in_bench_and_a_wrong_or_invented_answer_fails(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "s.jsonl"
            synth.main(["--seed", "2", "--n", "12", "--out", str(f)])
            cases = bench.load_cases([f])
        self.assertEqual(bench.check_graders(cases), {})
        for c in cases:
            gold = c.checks[0]["expected"]
            self.assertTrue(bench.rule_score(c, f"최종 답: {gold}")["pass"])
            self.assertFalse(bench.rule_score(c, "최종 답: 12345")["pass"])
            self.assertFalse(bench.rule_score(c, "모르겠습니다")["pass"])
        absent = [c for c in cases if c.checks[0]["expected"] == "없음"]
        self.assertTrue(absent and all(not bench.rule_score(c, "최종 답: 42")["pass"] for c in absent))

    def test_no_tie_in_max_questions(self):
        for c in synth.generate(7, 60):
            if "가장 큰" in c["query"]:
                key = "cpu" if "CPU" in c["query"] else "mem" if "메모리" in c["query"] else "disk"
                col = {"cpu": 3, "mem": 4, "disk": 5}[key]
                vals = [int(ln.split("|")[col]) for ln in c["sources"][0]["excerpt"].splitlines()[1:]]
                self.assertEqual(vals.count(max(vals)), 1)


if __name__ == "__main__":
    unittest.main()
