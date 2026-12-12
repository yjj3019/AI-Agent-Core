"""Checking calls made beside the agent loop: an empty reply gets one more try, a verdict is found after other JSON, and
"not verified" says why."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from lacore import goal
from lacore.client import ChatResult
from lacore.jsontext import parse_verdict
from lacore.models import Catalog
from lacore.review import ToolReviewer
from lacore.tools import ToolSpec

PASS = '{"verdict": "pass", "issues": []}'
REVISE = '{"verdict": "revise", "issues": ["wrong port"]}'


class Script:
    def __init__(self, *answers, model="deepseek-ai/DeepSeek-V4.1-Flash_high"):
        self.answers, self.kw, self.catalog, self.model = list(answers), [], Catalog(), model

    def chain(self, role):
        return (self.model,)

    def chat(self, role, messages, tools=None, **kw):
        self.kw.append(kw)
        text, fin = self.answers.pop(0)
        return ChatResult(text, [], fin, {"prompt_tokens": 5, "completion_tokens": 5}, "m")


def verify(r):
    usage = {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0}
    return goal.verify_answer(r, "reasoning", "q", "a", "", None, usage), usage


class SideCallTests(unittest.TestCase):
    def test_a_reply_cut_while_thinking_is_asked_again_with_more_room(self):
        r = Script(("", "length"), (PASS, "stop"))
        v, usage = verify(r)
        self.assertEqual((v.status, usage["calls"]), ("pass", 2))
        first, second = (k["max_tokens"] for k in r.kw)
        self.assertEqual(first, 4096)
        self.assertGreater(second, first)
        self.assertLessEqual(second, 16384)

    def test_an_empty_stop_is_asked_again_with_the_same_room_and_only_once(self):
        r = Script(("", "stop"), ("", "stop"), (PASS, "stop"))
        v, _ = verify(r)
        self.assertEqual((v.status, len(r.kw)), ("unusable", 2))
        self.assertEqual(r.kw[0]["max_tokens"], r.kw[1]["max_tokens"])

    def test_a_small_unknown_model_never_gets_less_than_before(self):
        r = Script(("", "length"), (PASS, "stop"), model="some/unknown-model")
        verify(r)
        self.assertEqual([k["max_tokens"] for k in r.kw], [4096, 4096])

    def test_a_reply_with_text_is_not_repeated(self):
        r = Script(("no json here", "stop"))
        v, _ = verify(r)
        self.assertEqual((v.status, len(r.kw)), ("unusable", 1))

    def test_the_tool_reviewer_has_room_to_think(self):
        r = Script(('{"allow": true, "risk": "low", "confidence": 0.9, "reason": "asked for"}', "stop"))
        ok, _ = ToolReviewer(r, request=lambda: "restart it")(ToolSpec("restart", "d", {"type": "object"}, lambda: ""), {})
        self.assertTrue(ok)
        self.assertEqual(r.kw[0]["max_tokens"], 4096)


class VerdictTests(unittest.TestCase):
    def test_another_object_before_the_verdict_does_not_hide_it(self):
        v, _ = verify(Script(('Checking {"draft": 1} ... ' + REVISE, "stop")))
        self.assertEqual((v.status, v.issues), ("revise", ["wrong port"]))

    def test_two_verdicts_that_disagree_count_as_none(self):
        v, _ = verify(Script((f"The draft says {PASS}. My answer: {REVISE}", "stop")))
        self.assertEqual(v.status, "unusable")
        self.assertEqual(parse_verdict(f"{PASS} {PASS}")["verdict"], "pass")
        self.assertIsNone(parse_verdict('{"note": 1}'))

    def test_unverified_says_why(self):
        r = Script(("draft", "stop"), ("", "stop"), ("", "stop"))
        v = goal.VerifiedAgent(r).run("q")
        self.assertEqual(v.status, "unverified")
        self.assertIn("no usable verdict", v.why)


if __name__ == "__main__":
    unittest.main()
