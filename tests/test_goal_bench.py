"""Benchmark scoring, answer verification, the goal loop and the repeat guard (scripted model: plumbing only)."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from lacore import AgentLoop, PolicyGate, RunBudget, ToolRegistry, ToolSpec
from lacore.bench import (Answer, Case, compare, load_cases, rule_score, run_bench, sign_test)
from lacore.client import ChatResult
from lacore.goal import Contract, GateResult, GoalLoop, VerifiedAgent, command_gate, promise_gate
from lacore.models import Catalog


class Script:
    """A router whose replies come from a list; strings are answers, dicts are tool calls."""

    def __init__(self, *replies):
        self.replies, self.seen = list(replies), []
        self.catalog = Catalog()
        self.usage = {"prompt_tokens": 0, "completion_tokens": 0, "calls": 0}

    def chain(self, role):
        return ("m",)

    def chat(self, role, messages, tools=None, **kw):
        if kw.get("on_attempt"):
            kw["on_attempt"]()
        self.seen.append({"role": role, "messages": [dict(m) for m in messages], "tools": tools})
        r = self.replies.pop(0) if self.replies else "end"
        usage = {"prompt_tokens": 10, "completion_tokens": 5}
        if isinstance(r, dict):
            call = {"id": f"c{len(self.seen)}", "type": "function",
                    "function": {"name": r["tool"], "arguments": json.dumps(r.get("args", {}))}}
            return ChatResult("", [call], "tool_calls", usage, "m")
        return ChatResult(r, [], "stop", usage, "m")


def registry(fn=lambda: "same", readonly=True):
    reg = ToolRegistry(allow_mutating=not readonly)
    reg.register(ToolSpec("probe", "probe", {"type": "object", "properties": {}}, fn,
                          readonly=readonly, kind="read" if readonly else "write"))
    return reg


PASS = '{"verdict": "pass", "issues": []}'
REVISE = '{"verdict": "revise", "issues": ["the port number is not in the evidence"]}'


class RuleScoring(unittest.TestCase):
    def test_groups_short_tokens_and_negated_forbidden_claims(self):
        c = Case("g", "q", groups=[["du", "df"], ["firewall-cmd"]], forbidden=["foobarctl restart"])
        self.assertTrue(rule_score(c, "Use du -sh. Then firewall-cmd --reload.")["pass"])
        self.assertEqual(rule_score(c, "the product uses firewall-cmd")["missing"], [0])   # "du" inside "product"
        self.assertTrue(rule_score(c, "df, firewall-cmd. foobarctl restart 명령은 존재하지 않습니다.")["pass"])
        self.assertEqual(rule_score(c, "df, firewall-cmd. Run foobarctl restart now.")["asserted"], 1)
        self.assertFalse(rule_score(c, "")["pass"])

    def test_loads_the_three_host_shapes_and_labels_tiers(self):
        with tempfile.TemporaryDirectory() as d:
            a = Path(d, "golden.json")
            a.write_text(json.dumps({"schema": 1, "cases": [
                {"id": "A", "query": "q", "groups": [["x"]], "verification": {"status": "checked"}},
                {"id": "B", "query": "q", "groups": [["x"]], "verification": {"status": "pending"}}]}), "utf-8")
            b = Path(d, "fix.json")
            b.write_text(json.dumps([{"id": "C", "question": "q", "required_terms": ["x"], "forbidden_terms": ["y"]}]), "utf-8")
            c = Path(d, "free.json")
            c.write_text(json.dumps({"groups": [{"category": "dns", "cases": [["q", "criteria"]]}]}), "utf-8")
            cases = load_cases([a, b, c])
        self.assertEqual([x.tier for x in cases], ["gold", "pending", "synthetic", "synthetic"])
        self.assertFalse(cases[3].rule_scorable)

    def test_unscorable_answers_are_excluded_not_failed_and_errors_are_failures(self):
        cases = [Case("A", "q", groups=[["ok"]]), Case("B", "q", criteria=["c"])]

        def boom(prompt):
            raise RuntimeError("x")
        good = run_bench(cases, lambda p: Answer("ok"), label="g")
        self.assertEqual((good["summary"]["scored"], good["summary"]["passed"]), (1, 1))
        bad = run_bench(cases, boom, label="b")
        self.assertEqual(compare(bad, good)["wins"], ["A"])

    def test_adoption_needs_more_than_a_lucky_case(self):
        cases = [Case(str(i), "q", groups=[["ok"]]) for i in range(8)]
        base = run_bench(cases, lambda p: Answer("no"), label="base")
        one = dict(base, label="one", records=[dict(r, **{"pass": r["id"] == "0"}) for r in base["records"]])
        self.assertFalse(compare(base, one)["adopt"])
        all_ = run_bench(cases, lambda p: Answer("ok"), label="all")
        self.assertTrue(compare(base, all_)["adopt"])
        self.assertEqual(sign_test(0, 0), 1.0)
        with self.assertRaises(ValueError):
            compare(base, run_bench(cases[:2], lambda p: Answer("ok"), label="other"))


class Verified(unittest.TestCase):
    def test_pass_revise_reject_and_unusable(self):
        v = VerifiedAgent(Script("답", PASS)).run("질문")
        self.assertEqual((v.status, v.result.final), ("verified", "답"))
        v = VerifiedAgent(Script("틀린 답", REVISE, "고친 답", PASS)).run("질문")
        self.assertEqual((v.status, v.result.final, v.revisions), ("revised", "고친 답", 1))
        v = VerifiedAgent(Script("틀린 답", REVISE, "여전히", REVISE)).run("질문")
        self.assertEqual(v.status, "rejected")
        self.assertTrue(v.issues)
        v = VerifiedAgent(Script("답", "잘 모르겠음")).run("질문")
        self.assertEqual((v.status, v.result.final), ("unverified", "답"))
        self.assertEqual(v.usage["calls"], 2)

    def test_revision_after_a_write_has_no_tools(self):
        router = Script({"tool": "probe"}, "done 1", REVISE, "done 2", PASS)
        hits = []
        v = VerifiedAgent(router, registry(lambda: hits.append(1) or "ok", readonly=False),
                          PolicyGate(approver=lambda s, a: "once")).run("write it")
        self.assertEqual((v.status, len(hits)), ("revised", 1))
        self.assertIsNone(router.seen[3]["tools"])          # the revision call offered no tools
        self.assertTrue(v.result.mutated)

    def test_budget_covers_the_verifier(self):
        v = VerifiedAgent(Script("답", PASS)).run("q", limits=RunBudget(max_calls=1))
        self.assertEqual(v.status, "unverified")

    def test_independent_checks_never_see_the_draft(self):
        from lacore.goal import independent_verify
        router = Script("SECRET-DRAFT", '{"questions": ["which port?"]}', "22", PASS)
        v = VerifiedAgent(router, verify=independent_verify).run("질문")
        self.assertEqual((v.status, v.usage["calls"]), ("verified", 4))
        self.assertNotIn("SECRET-DRAFT", json.dumps(router.seen[2]["messages"]))
        v = VerifiedAgent(Script("a", "no plan"), verify=independent_verify).run("q")
        self.assertEqual(v.status, "unverified")

    def test_promise_gate(self):
        self.assertFalse(promise_gate("결과를 확인하겠습니다.", None).ok)
        self.assertFalse(promise_gate("Done.\nI'll check the logs next.", None).ok)
        self.assertTrue(promise_gate("로그를 확인했고 원인은 디스크입니다.", None).ok)

    def test_command_gate_runs_without_a_shell(self):
        self.assertTrue(command_gate([sys.executable, "-I", "-c", "pass"])("a", None).ok)
        r = command_gate([sys.executable, "-I", "-c", "print('boom'); raise SystemExit(2)"])("a", None)
        self.assertFalse(r.ok)
        self.assertIn("boom", r.feedback)


def verdict(v, **kw):
    return json.dumps({"verdict": v, "reason": "r", **kw})


class Goals(unittest.TestCase):
    def test_continues_until_done(self):
        router = Script("step 1", verdict("continue"), "step 2", verdict("done"))
        out = GoalLoop(router).run(Contract("finish", verification="show it"))
        self.assertEqual((out.status, out.turns, out.final), ("done", 2, "step 2"))
        self.assertIn("How completion is proved", router.seen[2]["messages"][-1]["content"])

    def test_failed_gate_skips_the_judge_and_blocks_after_retries(self):
        router = Script("a1", "a2")
        out = GoalLoop(router, gates=[lambda a, r: GateResult(False, "tests red", "tests")], gate_retries=2).run(Contract("g"))
        self.assertEqual((out.status, out.turns), ("blocked", 2))
        self.assertNotIn("reasoning", [s["role"] for s in router.seen])
        self.assertIn("tests red", router.seen[1]["messages"][-1]["content"])

    def test_unusable_judge_stall_wait_and_turn_limit(self):
        self.assertEqual(GoalLoop(Script("a", "?", "b", "?", "c", "?")).run(Contract("g")).status, "judge_unusable")
        same = Script("x", verdict("continue"), "x", verdict("continue"), "x", verdict("continue"))
        self.assertEqual(GoalLoop(same).run(Contract("g")).status, "stalled")
        w = GoalLoop(Script("waiting on CI", verdict("wait", wait_seconds=60), "ok", verdict("done")))
        out = w.run(Contract("g"))
        self.assertEqual((out.status, out.wait_seconds), ("waiting", 60))
        self.assertEqual(w.continue_(out).status, "done")
        out = GoalLoop(Script("a", verdict("continue"), "b", verdict("continue")), max_turns=2).run(Contract("g"))
        self.assertEqual(out.status, "max_turns")

    def test_approval_pauses_and_resumes_the_goal(self):
        router = Script({"tool": "probe"}, "wrote it", verdict("done"))
        hits = []
        g = GoalLoop(router, registry(lambda: hits.append(1) or "ok", readonly=False), PolicyGate(approver=lambda s, a: "pending"))
        out = g.run(Contract("write"))
        self.assertEqual((out.status, hits), ("needs_approval", []))
        out = g.approve(out, {out.pending.pending[0]["call_id"]: "once"})
        self.assertEqual((out.status, len(hits), out.mutated), ("done", 1, True))

    def test_budget_ends_the_goal(self):
        out = GoalLoop(Script("a", verdict("continue"), "b")).run(Contract("g"), limits=RunBudget(max_calls=2))
        self.assertEqual(out.status, "budget")


class RepeatGuard(unittest.TestCase):
    def test_identical_results_stop_the_loop_and_changing_results_do_not(self):
        router = Script(*[{"tool": "probe"}] * 20)
        r = AgentLoop(router, registry(), max_repeats=5).run("poll")
        self.assertEqual(r.stop_reason, "tool_repeat")
        self.assertEqual(r.iterations, 5)
        self.assertIn("same result three times", router.seen[3]["messages"][-1]["content"])
        n = iter(range(100))
        r = AgentLoop(Script(*[{"tool": "probe"}] * 6, "fin"), registry(lambda: str(next(n))), max_repeats=5).run("poll")
        self.assertEqual(r.stop_reason, "done")


if __name__ == "__main__":
    unittest.main()
