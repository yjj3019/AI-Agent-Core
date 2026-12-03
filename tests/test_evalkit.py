import os
import tempfile
import unittest
from pathlib import Path

import test_core  # noqa: F401  (sets up sys.path)
from test_core import Stub

from lacore import ChatClient, Router, ToolRegistry, ToolSpec
from lacore.evalkit import (Case, Scenario, eval_compression_recall, eval_difficulty, eval_escalation_cost,
                            eval_tool_accuracy, load_cases, report)

ROLE_MAP = {"fast": ("m-fast",), "general": ("m-gen",), "team": ("m-team",), "reasoning": ("m-reason",),
            "escalation": ("m-esc",)}
SAMPLE = Path(__file__).resolve().parent / "sample_eval_cases.jsonl"
EASY = "이 문장을 번역해줘"
HARD = "장애 원인을 분석하고 설계를 비교해서 최적화 방안을 설계해줘"


def ok(text):
    return 200, {"choices": [{"message": {"content": text}, "finish_reason": "stop"}],
                 "usage": {"prompt_tokens": 5, "completion_tokens": 2}}, {}


class Base(unittest.TestCase):
    def setUp(self):
        self.stub = Stub()
        self.router = Router(ChatClient(self.stub.url, sleep=lambda s: None, max_retries=0), role_map=ROLE_MAP)

    def tearDown(self):
        self.stub.close()


class LoadAndDifficulty(unittest.TestCase):
    def test_load_sample(self):
        cases = load_cases(str(SAMPLE))
        self.assertEqual(len(cases), 6)
        self.assertEqual(cases[2].tools, ["look"])
        self.assertEqual(cases[0].expect_contains, ["hello"])

    def test_load_rejects_bad_lines(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "bad.jsonl")
            with open(p, "w", encoding="utf-8") as f:
                f.write('# c\n\n{"id": "a", "task": "t", "expected_tier": "nope"}\n')
            with self.assertRaises(ValueError):
                load_cases(p)

    def test_difficulty_metrics(self):
        cases = [Case("a", EASY, "fast"), Case("b", HARD, "reasoning"), Case("c", EASY, "team"),
                 Case("d", "no label")]
        r = eval_difficulty(cases)
        self.assertEqual(r["n"], 3)
        self.assertAlmostEqual(r["accuracy"], 2 / 3)
        self.assertEqual(r["confusion"]["team"], {"fast": 1})
        self.assertAlmostEqual(r["mean_tier_distance"], 2 / 3)       # fast vs team is 2 tiers apart
        self.assertEqual(eval_difficulty([])["accuracy"], 0.0)

    def test_sample_runs_and_reports(self):
        text = report({"difficulty": eval_difficulty(load_cases(str(SAMPLE)))})
        self.assertIn("accuracy", text)
        self.assertIn("confusion", text)


class ToolAndEscalation(Base):
    def registry(self):
        reg = ToolRegistry()
        reg.register(ToolSpec("look", "l", {"type": "object", "properties": {}}, fn=lambda: "seen"))
        return reg

    def test_tool_accuracy(self):
        self.stub.responder = lambda req: ok("hello there" if "greet" in req["messages"][-1]["content"] else "")
        cases = [Case("a", "please greet", expect_contains=["hello"]), Case("b", "stay silent", expect_contains=["x"])]
        r = eval_tool_accuracy(self.router, self.registry(), cases, "fast")
        self.assertEqual(r["n"], 2)
        self.assertEqual(r["ok_rate"], 0.5)                     # second run ends "empty"
        self.assertEqual(r["strikes_rate"], 0.0)
        self.assertEqual(r["match_rate"], 0.5)
        self.assertGreater(r["mean_tokens"], 0)
        self.assertGreaterEqual(r["mean_iterations"], 1)

    def test_tool_subset_restricts_schemas(self):
        seen = []
        self.stub.responder = lambda req: (seen.append([t["function"]["name"] for t in req.get("tools") or []]),
                                           ok("done"))[1]
        reg = self.registry()
        reg.register(ToolSpec("other", "o", {"type": "object", "properties": {}}, fn=lambda: "x"))
        eval_tool_accuracy(self.router, reg, [Case("a", "t", tools=["look"])], "fast")
        self.assertEqual(seen[0], ["look"])

    def test_escalation_cost_vs_baseline(self):
        # fast model returns nothing, every other model answers: routed run escalates once.
        self.stub.responder = lambda req: ok("" if req["model"] == "m-fast" else "good")
        cases = [Case("easy", EASY, expect_contains=["good"]), Case("hard", HARD, expect_contains=["good"])]
        r = eval_escalation_cost(self.router, ToolRegistry(), cases)
        self.assertEqual(r["escalation_rate"], 0.5)
        self.assertEqual(r["success_rate"], 1.0)
        self.assertEqual(r["baseline_success_rate"], 1.0)
        # routed: easy = 2 empty fast calls + 1 general call, hard = 1 call; baseline = 2 calls.
        self.assertEqual(r["routed_tokens"], 4 * 7)
        self.assertEqual(r["baseline_tokens"], 2 * 7)
        self.assertAlmostEqual(r["token_ratio"], 2.0)


class CompressionRecall(unittest.TestCase):
    def scenario(self):
        msgs = [{"role": "system", "content": "SYS-FACT"}, {"role": "user", "content": "start"}]
        for i in range(6):                      # old tool output in the middle is prunable
            msgs.append({"role": "assistant", "content": None, "tool_calls": [
                {"id": f"c{i}", "type": "function", "function": {"name": "look", "arguments": "{}"}}]})
            msgs.append({"role": "tool", "tool_call_id": f"c{i}", "content": f"TOOLFACT{i} " + "z" * 300})
        msgs.append({"role": "user", "content": "LAST-FACT"})
        return msgs

    def test_no_summarizer_keeps_head_and_tail_only(self):
        s = Scenario(self.scenario(), ["SYS-FACT", "LAST-FACT", "TOOLFACT1"], target_tokens=100)
        r = eval_compression_recall(None, [s])
        self.assertAlmostEqual(r["recall"], 2 / 3)               # old tool output is pruned

    def test_summarizer_can_preserve_middle_facts(self):
        s = Scenario(self.scenario(), ["SYS-FACT", "LAST-FACT", "TOOLFACT1"], target_tokens=100)
        r = eval_compression_recall(lambda ms: "summary mentions TOOLFACT1", [s])
        self.assertEqual(r["recall"], 1.0)

    def test_small_conversation_untouched(self):
        s = Scenario([{"role": "user", "content": "FACT"}], ["FACT"], target_tokens=1000)
        self.assertEqual(eval_compression_recall(None, [s])["recall"], 1.0)


if __name__ == "__main__":
    unittest.main()
