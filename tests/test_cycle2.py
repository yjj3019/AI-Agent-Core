"""Cycle 2 fixes (Fable review): live question survives compression, fairer compare(), nudge strip, team runner,
strict settings coercion, rejected-flag on AdaptiveResult, plan read from the current session. Synthetic data only."""
import unittest

import test_core  # noqa: F401  (sets up sys.path)

from lacore import AgentLoop
from lacore.bench import Answer, Case, compare, run_bench
from lacore.compress import compress
from lacore.settings import validate


def _rep(label, passes, **kw):
    recs = kw.pop("records", None) or [{"id": f"c{i}", "rep": 0, "pass": passes} for i in range(8)]
    r = {"label": label, "cases_digest": "d", "repeats": kw.pop("repeats", 1), "summary": {"tokens": 1, "seconds": 1}, "records": recs}
    r.update(kw)
    return r


def _pairs(n, start=0, size=1500):
    out = []
    for i in range(start, start + n):
        out += [{"role": "assistant", "content": None, "tool_calls": [
                    {"id": f"t{i}", "type": "function", "function": {"name": "f", "arguments": "{}"}}]},
                {"role": "tool", "tool_call_id": f"t{i}", "content": f"result {i} " + "pad " * (size // 4)}]
    return out


class CompressKeepsTheLiveQuestion(unittest.TestCase):
    LIVE = "LIVE QUESTION about the actual task"

    def _tokens(self, msgs):
        from lacore.budget import messages_tokens
        return messages_tokens(msgs)

    def test_question_survives_and_the_history_still_fits(self):
        msgs = [{"role": "system", "content": "sys"}, {"role": "user", "content": "old question " + "pad " * 100},
                {"role": "assistant", "content": "old answer " + "pad " * 100}, {"role": "user", "content": self.LIVE}]
        msgs += _pairs(40)
        out = compress(msgs, target_tokens=3000)
        self.assertIn(self.LIVE, str(out))
        self.assertLessEqual(self._tokens(out), 3000)
        self.assertTrue(any("result 39" in str(m.get("content")) for m in out))      # the newest tool result is not wiped

    def test_without_a_system_prompt_repeated_compression_stays_under_target(self):
        msgs = [{"role": "user", "content": self.LIVE}] + _pairs(20)
        for rnd in range(4):
            msgs = compress(msgs, target_tokens=3000)
            self.assertLessEqual(self._tokens(msgs), 3000, rnd)
            self.assertIn(self.LIVE, str(msgs), rnd)
            msgs = msgs + _pairs(20, start=100 * (rnd + 1))

    def test_loop_notices_are_not_mistaken_for_the_question(self):
        msgs = [{"role": "system", "content": "sys"}, {"role": "user", "content": "old q"}, {"role": "assistant", "content": "a"},
                {"role": "user", "content": self.LIVE}] + _pairs(6)
        msgs += [{"role": "assistant", "content": "partial"},
                 {"role": "user", "content": "Your previous tool call was cut off by the output limit."}] + _pairs(8, start=50)
        out = compress(msgs, target_tokens=3000)
        self.assertIn(self.LIVE, str(out))
        self.assertLessEqual(self._tokens(out), 3000)

    def test_repeated_compression_keeps_the_question_after_a_summary_exists(self):
        msgs = [{"role": "system", "content": "sys"}, {"role": "user", "content": "old q"}, {"role": "assistant", "content": "a"},
                {"role": "user", "content": self.LIVE}] + _pairs(30)
        for rnd in range(3):
            msgs = compress(msgs, target_tokens=3000)
            self.assertIn(self.LIVE, str(msgs), rnd)
            msgs = msgs + _pairs(20, start=200 * (rnd + 1))


class FairerCompare(unittest.TestCase):
    def test_runner_errors_reported_as_ok_false_error_block_adoption(self):
        base = _rep("b", False, records=[{"id": f"c{i}", "rep": 0, "ok": False, "note": "error", "pass": False} for i in range(8)])
        self.assertFalse(compare(base, _rep("c", True))["adopt"])

    def test_a_judge_that_failed_gives_no_verdict_instead_of_a_rule_only_pass(self):
        case = Case("a", "q", groups=[["alpha"]], criteria=["is good"])

        def judge(c, text):
            raise RuntimeError("judge down")
        rep = run_bench([case], lambda p: Answer("alpha"), label="x", judge=judge)
        self.assertIsNone(rep["records"][0]["pass"])

    def test_different_graders_per_case_block_adoption(self):
        base = _rep("b", False, records=[{"id": f"c{i}", "rep": 0, "pass": False, "graded": ["judge", "rule"]} for i in range(8)])
        cand = _rep("c", True, records=[{"id": f"c{i}", "rep": 0, "pass": True, "graded": ["rule"]} for i in range(8)])
        res = compare(base, cand)
        self.assertFalse(res["adopt"])
        self.assertTrue(any("graded" in w for w in res["warnings"]))

    def test_duplicate_repeat_does_not_hide_a_missing_one(self):
        base = _rep("b", False, repeats=2, records=[{"id": f"c{i}", "rep": r, "pass": False} for i in range(8) for r in (0, 1)])
        cand = _rep("c", True, repeats=2, records=[{"id": f"c{i}", "rep": 0, "pass": True} for i in range(8) for _ in (0, 1)])
        self.assertFalse(compare(base, cand)["adopt"])

    def test_bad_repeats_and_pass_values_are_rejected(self):
        for bad in (_rep("c", True, repeats=[1]), _rep("c", True, repeats=0),
                    _rep("c", True, records=[{"id": "c0", "rep": 0, "pass": "yes"}]),
                    _rep("c", True, records=[{"id": "c0", "rep": 0, "pass": 5}])):
            with self.assertRaises(ValueError):
                compare(_rep("b", True), bad)


class NudgeStripIsExact(unittest.TestCase):
    def _st(self, msgs):
        from types import SimpleNamespace
        return SimpleNamespace(msgs=msgs, nudge="Please answer now.")

    def test_legitimate_text_equal_to_the_nudge_stays(self):
        msgs = [{"role": "system", "content": "Rule: Please answer now."},
                {"role": "user", "content": "Please answer now."},
                {"role": "assistant", "content": "ok"},
                {"role": "user", "content": "last question"}]
        before = [dict(m) for m in msgs]
        st = self._st([dict(m) for m in msgs])
        undo = AgentLoop._apply_nudge(st)
        self.assertIn("Please answer now.", st.msgs[-1]["content"])
        undo()
        self.assertEqual(st.msgs, before)

    def test_tool_output_containing_the_text_is_untouched(self):
        msgs = [{"role": "user", "content": "q"},
                {"role": "assistant", "content": None, "tool_calls": [{"id": "1", "type": "function", "function": {"name": "f", "arguments": "{}"}}]},
                {"role": "tool", "tool_call_id": "1", "content": "Please answer now."}]
        st = self._st([dict(m) for m in msgs])
        AgentLoop._apply_nudge(st)()
        self.assertEqual(st.msgs, msgs)


class TeamRunnerBuilds(unittest.TestCase):
    def test_team_runner_runs_against_a_fake_router(self):
        from types import SimpleNamespace
        from lacore import ChatClient, Router
        from lacore.bench import make_runner
        router = Router(ChatClient("http://127.0.0.1:1", sleep=lambda s: None, max_retries=0))
        router.chat = lambda role, msgs, *a, **kw: SimpleNamespace(
            content='{"subtasks": []}', usage={}, finish_reason="stop", tool_calls=[], model="m")
        rep = run_bench([Case("a", "q", groups=[["x"]])], make_runner("team", router), label="t")
        self.assertNotIn(rep["records"][0].get("error"), ("AttributeError", "TypeError"))


class SettingsCoercion(unittest.TestCase):
    def test_string_false_is_not_true(self):
        self.assertFalse(validate({"model": {"insecure": "false"}})["model"]["insecure"])
        self.assertTrue(validate({"model": {"insecure": "true"}})["model"]["insecure"])

    def test_garbage_booleans_and_shapes_raise_value_error(self):
        for bad in ({"model": {"insecure": "maybe"}}, {"roles": {"general": "qwen3"}}, {"roles": ["general"]},
                    {"models": ["x"]}, {"mcp": ["x"]}):
            with self.assertRaises(ValueError):
                validate(bad)


class SummarizerReadsTheCurrentSession(unittest.TestCase):
    def test_open_plan_of_the_running_session_is_kept(self):
        from lacore.context import PlanBoard, RUN_CONTEXT, llm_summarizer

        class R:
            def chat(self, *a, **k):
                raise RuntimeError("down")
        plan = PlanBoard()
        plan.set("chat-42", [{"text": "write the report", "status": "in_progress"}])
        tok = RUN_CONTEXT.set((None, None, None, "chat-42"))
        try:
            text = llm_summarizer(R(), plan=plan)([{"role": "user", "content": "hi"}])
        finally:
            RUN_CONTEXT.reset(tok)
        self.assertIn("write the report", text)


class AdaptiveRejectedFlag(unittest.TestCase):
    def test_a_rejection_without_escalation_is_visible(self):
        from test_core import Stub
        from lacore import ChatClient, Router
        from lacore.routing import AdaptiveAgent
        stub = Stub()
        self.addCleanup(stub.close)
        stub.responder = lambda req: (200, {"choices": [{"message": {"content": "an answer"}, "finish_reason": "stop"}], "usage": {}}, {})
        router = Router(ChatClient(stub.url, sleep=lambda s: None, max_retries=0))
        out = AdaptiveAgent(router, max_escalations=0, verifier=lambda r: False).run("hello")
        self.assertTrue(out.rejected)
        self.assertTrue(any("rejected" in w for w in out.reasons))
        ok = AdaptiveAgent(router, max_escalations=0, verifier=lambda r: True).run("hello")
        self.assertFalse(ok.rejected)


class Cycle3Tests(unittest.TestCase):
    def test_judge_outage_on_a_run_that_already_failed_the_rule_stays_a_failure(self):
        case = Case("a", "q", groups=[["alpha"]], criteria=["good"])

        def judge(c, text):
            raise RuntimeError("down")
        rep = run_bench([case], lambda p: Answer("nothing"), label="x", judge=judge)
        self.assertIs(rep["records"][0]["pass"], False)

    def test_unequal_unscored_repeats_block_adoption(self):
        recs_b = [{"id": f"c{i}", "rep": r, "pass": v} for i in range(8) for r, v in ((0, True), (1, False), (2, False))]
        recs_c = [{"id": f"c{i}", "rep": r, "pass": v} for i in range(8) for r, v in ((0, True), (1, None), (2, None))]
        res = compare(_rep("b", None, repeats=3, records=recs_b), _rep("c", None, repeats=3, records=recs_c))
        self.assertFalse(res["adopt"])

    def test_missing_repeats_key_equals_one(self):
        a = _rep("b", False)
        b = _rep("c", True)
        del a["repeats"]
        self.assertTrue(compare(a, b)["adopt"])

    def test_malformed_values_raise_value_error_not_other_exceptions(self):
        bads = (_rep("c", True, records=[{"id": "c0", "rep": [1], "pass": True}]),
                _rep("c", True, records=[{"id": "c0", "rep": 0, "pass": True, "graded": None}]),
                _rep("c", True, summary="text"), _rep("c", True, summary={"tokens": "many"}))
        for bad in bads:
            with self.assertRaises(ValueError):
                compare(_rep("b", True), bad)

    def test_mcp_booleans_from_a_hand_edited_file(self):
        out = validate({"mcp": {"x": {"url": "http://h", "allow_write": "false", "assume_readonly": "false", "deferred": "false"}}})
        for k in ("allow_write", "assume_readonly", "deferred"):
            self.assertIs(out["mcp"]["x"][k], False)

    def test_null_and_empty_booleans_keep_the_default(self):
        self.assertIs(validate({"model": {"insecure": None}})["model"]["insecure"], False)
        self.assertIs(validate({"model": {"insecure": ""}})["model"]["insecure"], False)
        self.assertEqual(validate({"roles": {"general": None}})["roles"], {})

    def test_an_empty_user_message_is_not_deleted_by_the_nudge_undo(self):
        from types import SimpleNamespace
        st = SimpleNamespace(msgs=[{"role": "user", "content": ""}], nudge="again")
        AgentLoop._apply_nudge(st)()
        self.assertEqual(st.msgs, [{"role": "user", "content": ""}])

    def test_a_text_protocol_tool_result_turn_is_not_a_fold_target(self):
        from types import SimpleNamespace
        st = SimpleNamespace(msgs=[{"role": "user", "content": "<tool_result id=1 name=f>x</tool_result>"}], nudge="again")
        AgentLoop._apply_nudge(st)
        self.assertEqual(len(st.msgs), 2)
        self.assertEqual(st.msgs[0]["content"], "<tool_result id=1 name=f>x</tool_result>")


if __name__ == "__main__":
    unittest.main()
