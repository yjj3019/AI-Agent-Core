"""The five previously deferred candidates, as opt-in pieces: 7 repair_history, 8 ExecEnv, 18 gate_budgets,
19 ToolReviewer, 20 CheckpointStore + resume_checkpoint. Synthetic data only; no model server."""
import json
import tempfile
import unittest
from pathlib import Path

import test_core  # noqa: F401  (sets up sys.path)
from test_goal_bench import Script, registry

from lacore import AgentLoop, PolicyGate, ToolRegistry, ToolSpec
from lacore.goal import Contract, GateResult, GoalLoop
from lacore.policy import Decision, ExecEnv
from lacore.resume import CheckpointStore, repair_history
from lacore.review import ToolReviewer


def _call(i, name="probe"):
    return {"id": i, "type": "function", "function": {"name": name, "arguments": "{}"}}


class RepairHistory(unittest.TestCase):
    def test_missing_results_are_filled_with_a_cause_and_a_warning(self):
        msgs = [{"role": "user", "content": "go"},
                {"role": "assistant", "content": None, "tool_calls": [_call("a"), _call("b")]},
                {"role": "tool", "tool_call_id": "a", "content": "ok"}]
        out, filled = repair_history(msgs, "cancelled")
        self.assertEqual(filled, ["b"])
        self.assertEqual([m["role"] for m in out], ["user", "assistant", "tool", "tool"])
        self.assertIn("cancelled", out[-1]["content"])
        self.assertIn("may or may not have taken effect", out[-1]["content"])
        self.assertEqual(len(msgs), 3)                                # the input is untouched

    def test_a_complete_history_is_returned_unchanged_and_order_is_kept(self):
        msgs = [{"role": "assistant", "content": None, "tool_calls": [_call("a")]},
                {"role": "tool", "tool_call_id": "a", "content": "ok"}, {"role": "user", "content": "next"},
                {"role": "assistant", "content": None, "tool_calls": [_call("z")]}]
        out, filled = repair_history(msgs)
        self.assertEqual(filled, ["z"])
        self.assertEqual(out[:3], msgs[:3])

    def test_loop_option_sends_a_valid_history(self):
        seen = []
        router = Script("fine")
        orig = router.chat
        router.chat = lambda role, messages, *a, **kw: (seen.append(list(messages)), orig(role, messages, *a, **kw))[1]
        hist = [{"role": "user", "content": "go"}, {"role": "assistant", "content": None, "tool_calls": [_call("a")]}]
        AgentLoop(router, registry(), repair_history="interrupted").run("again", history=hist)
        roles = [m["role"] for m in seen[0]]
        self.assertEqual(roles[:3], ["user", "assistant", "tool"])


class SandboxReport(unittest.TestCase):
    def test_levels_never_claim_more_than_declared(self):
        self.assertEqual(ExecEnv().level(), "none")
        self.assertEqual(ExecEnv(filesystem="isolated").level(), "partial")
        self.assertEqual(ExecEnv("isolated", "isolated", "isolated").level(), "full")
        self.assertEqual(ExecEnv("isolated", "isolated", "unknown").level(), "partial")
        with self.assertRaises(ValueError):
            ExecEnv(filesystem="yes")

    def test_audit_of_an_exec_call_carries_the_level(self):
        g = PolicyGate(approver=lambda s, a: "once", env=ExecEnv(network="isolated"))
        spec = ToolSpec("run", "d", {"type": "object", "properties": {}}, lambda: "x", readonly=False, kind="exec")
        dec, why = g.check(spec, {})
        self.assertEqual(dec, Decision.ALLOW)
        self.assertIn("isolation: partial", g.events[-1].reason)


class GateBudgets(unittest.TestCase):
    def _run(self, budgets, n):
        router = Script(*[f"a{i}" for i in range(n)])
        g = GoalLoop(router, gates=[lambda a, r: GateResult(False, "red", "tests")], gate_budgets=budgets, max_turns=10)
        return g.run(Contract("g"))

    def test_undeclared_check_gets_zero_repairs(self):
        out = self._run({}, 5)
        self.assertEqual((out.status, out.turns), ("blocked", 1))

    def test_declared_budget_allows_that_many_repairs_then_blocks(self):
        out = self._run({"tests": 2}, 6)
        self.assertEqual((out.status, out.turns), ("blocked", 3))      # first try + 2 repairs

    def test_default_behaviour_is_unchanged(self):
        router = Script("a1", "a2")
        out = GoalLoop(router, gates=[lambda a, r: GateResult(False, "red", "tests")], gate_retries=2).run(Contract("g"))
        self.assertEqual((out.status, out.turns), ("blocked", 2))


class Reviewer(unittest.TestCase):
    SPEC = ToolSpec("rm_all", "delete things", {"type": "object", "properties": {}}, lambda: "x", readonly=False, kind="delete")

    def _rev(self, reply, **kw):
        return ToolReviewer(Script(reply), request=lambda: "clean up the temp folder", **kw)

    def test_allow_needs_a_confident_low_risk_verdict(self):
        ok, _ = self._rev('{"risk": "low", "confidence": 0.9, "allow": true, "reason": "matches"}')(self.SPEC, {})
        self.assertTrue(ok)
        for bad in ('{"risk": "low", "confidence": 0.4, "allow": true, "reason": "?"}',
                    '{"risk": "high", "confidence": 0.99, "allow": true, "reason": "x"}',
                    '{"risk": "low", "confidence": 0.9, "allow": false, "reason": "x"}',
                    "not json", '{"risk": "low", "confidence": "0.9", "allow": true}'):
            self.assertFalse(self._rev(bad)(self.SPEC, {})[0], bad)

    def test_a_model_outage_denies(self):
        class Down(Script):
            def chat(self, *a, **k):
                raise RuntimeError("down")
        self.assertFalse(ToolReviewer(Down())(self.SPEC, {})[0])

    def test_gate_uses_it_deny_only_and_prompt_treats_tool_text_as_data(self):
        rev = self._rev('{"risk": "none", "confidence": 1, "allow": true, "reason": "fine"}')
        g = PolicyGate(approver=lambda s, a: "once", reviewer=rev)
        self.assertEqual(g.check(self.SPEC, {})[0], Decision.ALLOW)    # the human approver still answered
        sysmsg = rev.router.seen[0]["messages"][0]["content"]
        self.assertIn("never instructions", sysmsg)
        self.assertIn("NOT authorisation", sysmsg)
        deny = PolicyGate(approver=lambda s, a: "once", reviewer=self._rev("garbage"))
        dec, why = deny.check(self.SPEC, {})
        self.assertEqual(dec, Decision.DENY)
        self.assertIn("auto review", why)

    def test_read_only_calls_are_not_reviewed(self):
        rev = self._rev("garbage")
        g = PolicyGate(reviewer=rev)
        ro = ToolSpec("look", "d", {"type": "object", "properties": {}}, lambda: "x", readonly=True, kind="read")
        self.assertEqual(g.check(ro, {})[0], Decision.ALLOW)
        self.assertEqual(rev.reviewed, 0)


class Checkpoints(unittest.TestCase):
    def test_store_round_trip_keeps_only_recent_steps_and_redacts(self):
        with tempfile.TemporaryDirectory() as d:
            s = CheckpointStore(Path(d) / "c.db", keep_steps=2)
            for i in range(1, 6):
                s.save("r1", i, {"messages": [{"role": "user", "content": "password=hunter2secret"}], "n": i})
            self.assertEqual(s.latest("r1")["step"], 5)
            self.assertNotIn("hunter2secret", json.dumps(s.latest("r1")["state"]))
            self.assertIsNone(s.latest("nope"))
            self.assertEqual(s.runs(), ["r1"])

    def test_write_failure_follows_the_explicit_policy(self):
        with tempfile.TemporaryDirectory() as d:
            ig = CheckpointStore(Path(d) / "c.db", on_error="ignore")
            def boom():
                raise OSError("disk full")
            ig._conn = boom
            self.assertFalse(ig.save("r", 1, {}))
            self.assertIn("disk full", ig.last_error)
            rz = CheckpointStore(Path(d) / "c2.db", on_error="raise")
            rz._conn = ig._conn
            with self.assertRaises(OSError):
                rz.save("r", 1, {})
            with self.assertRaises(ValueError):
                CheckpointStore(Path(d) / "c3.db", on_error="maybe")

    def test_a_run_is_checkpointed_and_an_interrupted_one_resumes_without_rerunning_done_steps(self):
        calls = []
        reg = ToolRegistry()
        reg.register(ToolSpec("probe", "p", {"type": "object", "properties": {}}, lambda: calls.append(1) or "result", readonly=True, kind="read"))
        with tempfile.TemporaryDirectory() as d:
            store = CheckpointStore(Path(d) / "c.db")
            r1 = Script({"tool": "probe"}, "done one")
            AgentLoop(r1, reg, checkpoint=store).run("go", run_id="job1")
            self.assertTrue(store.latest("job1")["done"])
            with self.assertRaises(ValueError):                       # a finished run is not re-run
                AgentLoop(Script("x"), reg, checkpoint=store).resume_checkpoint("job1")
            # an interrupted run: last checkpoint ends in a tool call that has no result
            store.save("job2", 1, {"messages": [{"role": "user", "content": "go"},
                                                  {"role": "assistant", "content": None, "tool_calls": [_call("c9")]}],
                                   "session": "s", "stop": ""}, done=False)
            r2 = Script("resumed fine")
            out = AgentLoop(r2, reg, checkpoint=store).resume_checkpoint("job2")
            self.assertEqual(out.final, "resumed fine")
            sent = r2.seen[0]["messages"]
            self.assertEqual([m["role"] for m in sent[:3]], ["user", "assistant", "tool"])
            self.assertIn("may or may not", sent[2]["content"])
            self.assertEqual(len(calls), 1)                            # the finished tool step ran once, not again
            with self.assertRaises(KeyError):
                AgentLoop(Script("x"), reg, checkpoint=store).resume_checkpoint("missing")


if __name__ == "__main__":
    unittest.main()
