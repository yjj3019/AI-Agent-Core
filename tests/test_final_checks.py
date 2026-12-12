"""Replies that used to end a run as "done" (or give up too early): an empty one after a second hiccup or in the middle of
a continued answer, a tool call written as text while native tools are on, leaked reasoning, a bare promise."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_attempt_note import Script

from lacore.compress import _live_question
from lacore.delegate import SubResult
from lacore.learn import _typed_part
from lacore.loop import TEXT_CALL_NOTICE, AgentLoop
from lacore.tools import ToolRegistry, ToolSpec

N = chr(10)
CALL = [{"id": "c1", "type": "function", "function": {"name": "look", "arguments": "{}"}}]
AS_TEXT = '<tool_call>{"name": "look", "arguments": {}}</tool_call>'
PROMISE = "로그를 확인해 보겠습니다."


def tools():
    reg = ToolRegistry()
    reg.register(ToolSpec("look", "Look.", {"type": "object", "properties": {}}, lambda: "v", kind="read"))
    return reg


def run(*answers, reg=None, **kw):
    r = Script(*answers)
    return r, AgentLoop(r, reg, **kw).run("q")


class EmptyReplyTests(unittest.TestCase):
    def test_a_working_tool_batch_earns_a_new_retry(self):
        _, out = run(("", "stop"), ("", "stop", CALL), ("", "stop"), ("answer", "stop"), reg=tools())
        self.assertEqual((out.stop_reason, out.final), ("done", "answer"))

    def test_without_progress_there_is_still_only_one_retry(self):
        r, out = run(("", "stop"), ("", "stop"), reg=tools())
        self.assertEqual((out.stop_reason, len(r.seen)), ("empty", 2))

    def test_an_empty_continuation_is_asked_again_once(self):
        _, out = run((f"1: a{N}2: b{N}3", "length"), ("", "stop"), (f"3: c", "stop"))
        self.assertEqual((out.stop_reason, out.final), ("done", f"1: a{N}2: b{N}3: c"))
        r, out = run((f"1: a{N}2: b{N}3", "length"), ("", "stop"), ("", "stop"))
        self.assertEqual((out.stop_reason, out.final, len(r.seen)), ("truncated", f"1: a{N}2: b{N}3", 3))

    def test_tools_switched_off_and_no_text_is_not_a_success(self):
        _, out = run(("", "stop", CALL), reg=tools(), tools_enabled=False)
        self.assertEqual((out.stop_reason, out.ok), ("tools_disabled_ignored", False))
        _, out = run(("here is the answer", "stop", CALL), reg=tools(), tools_enabled=False)
        self.assertTrue(out.ok)


class TextCallInNativeModeTests(unittest.TestCase):
    def test_it_is_not_run_and_not_accepted_as_the_answer(self):
        r, out = run((AS_TEXT, "stop"), ("", "stop", CALL), ("answer", "stop"), reg=tools())
        self.assertEqual((out.stop_reason, out.final), ("done", "answer"))
        self.assertIn("not run", r.seen[1])
        self.assertEqual(len([m for m in out.messages if m["role"] == "tool"]), 1)

    def test_insisting_on_it_ends_in_strikes(self):
        _, out = run(*[(AS_TEXT, "stop")] * 3, reg=tools())
        self.assertEqual(out.stop_reason, "strikes")

    def test_an_example_or_an_unknown_name_is_an_ordinary_answer(self):
        for text in (f"Write it like this:{N}```{N}{AS_TEXT}{N}```", '<tool_call>{"name": "nope", "arguments": {}}</tool_call>'):
            _, out = run((text, "stop"), reg=tools())
            self.assertEqual((out.stop_reason, out.final), ("done", text))
        _, out = run((AS_TEXT, "stop"), reg=tools(), text_tool_calls=False)
        self.assertEqual(out.stop_reason, "done")


class LeakedReasoningTests(unittest.TestCase):
    def test_a_reasoning_block_that_opens_the_reply_is_removed(self):
        _, out = run((f"<think>41 or 42?</think>{N}42", "stop"))
        self.assertEqual(out.final, "42")

    def test_a_reply_that_is_only_cut_reasoning_is_not_an_answer(self):
        _, out = run(("<think>hmm", "length"), ("<think>hmm", "length"))
        self.assertEqual((out.stop_reason, out.final), ("truncated", ""))

    def test_text_that_merely_mentions_the_tag_is_left_alone(self):
        for text in ("Use <think>x</think> to mark reasoning.", "<think> is the tag that opens reasoning."):
            _, out = run((text, "stop"))
            self.assertEqual(out.final, text)


class PromiseTests(unittest.TestCase):
    def test_off_by_default(self):
        _, out = run((PROMISE, "stop"), reg=tools())
        self.assertEqual(out.stop_reason, "done")

    def test_when_on_the_model_is_asked_once_to_do_the_work(self):
        r, out = run((PROMISE, "stop"), ("", "stop", CALL), ("결과는 v 입니다.", "stop"), reg=tools(), promise_check=True)
        self.assertEqual((out.stop_reason, out.final), ("done", "결과는 v 입니다."))
        self.assertIn("announcing further work", r.seen[1])

    def test_when_on_a_second_promise_is_not_done(self):
        r, out = run((PROMISE, "stop"), (PROMISE, "stop"), reg=tools(), promise_check=True)
        self.assertEqual((out.stop_reason, out.final, len(r.seen)), ("truncated", PROMISE, 2))
        self.assertIn("announc", out.diagnosis)


class LoopWrittenLineTests(unittest.TestCase):
    def test_the_new_notices_are_not_taken_for_the_persons_words(self):
        from lacore.goal import promise_gate
        for line in (TEXT_CALL_NOTICE, promise_gate(PROMISE, None).feedback):
            msgs = [{"role": "user", "content": "the real question"}, {"role": "user", "content": line}]
            self.assertEqual(_live_question(msgs), "the real question")
            self.assertEqual(_typed_part(line).strip(), "")

    def test_a_subtask_with_ignored_calls_and_no_text_is_not_ok(self):
        self.assertFalse(SubResult("t", "", "tools_disabled_ignored", [], {}).ok)


if __name__ == "__main__":
    unittest.main()
