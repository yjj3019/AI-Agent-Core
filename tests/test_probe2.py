import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from lacore import ChatClient
from lacore.probe import probe_model
from test_core import Stub


def tool_reply(args, finish="tool_calls", content=None):
    return 200, {"choices": [{"message": {"content": content, "tool_calls": [
        {"id": "c", "type": "function", "function": {"name": "probe_ping", "arguments": args}}]},
        "finish_reason": finish}]}, {}


def text_reply(text, finish="stop"):
    return 200, {"choices": [{"message": {"content": text}, "finish_reason": finish}]}, {}


class Probe2Tests(unittest.TestCase):
    def setUp(self):
        self.stub = Stub()
        self.client = ChatClient(self.stub.url, sleep=lambda s: None, max_retries=0)

    def tearDown(self):
        self.stub.close()

    def vision(self, text, finish="stop"):
        self.stub.responder = lambda req: text_reply(text, finish)
        return probe_model(self.client, "m")

    def tools(self, reply):
        self.stub.responder = reply
        return probe_model(self.client, "m", vision=False)

    def test_vision_whole_word(self):
        for t in ("red", "Red.", "The image is red", "빨강", "빨간색", "붉은색"):
            self.assertIs(self.vision(t).get("vision"), True, t)

    def test_vision_substring_rejected(self):
        for t in ("required", "hundred", "bored", "not red", "It isn't red", "I cannot tell", "no"):
            self.assertIs(self.vision(t).get("vision"), False, t)

    def test_vision_truncated_wrong_text_undetermined(self):
        r = self.vision("Let me think about the", finish="length")
        self.assertNotIn("vision", r)
        self.assertEqual(r["error"], "truncated")

    def test_vision_truncated_with_red_still_true(self):
        self.assertIs(self.vision("red, because", finish="length").get("vision"), True)

    def test_tool_empty_args_not_success(self):
        for a in ("{}", '{"value": ""}', '{"value": 3}', '{"other": "x"}', "[]", '{"value": "  "}'):
            r = self.tools(lambda req, a=a: tool_reply(a))
            self.assertIs(r["native_tools"], False, a)

    def test_tool_dict_args_ok(self):
        r = self.tools(lambda req: tool_reply({"value": "hi"}))
        self.assertIs(r["native_tools"], True)

    def test_tool_truncated_undetermined(self):
        for content in (None, "some text"):
            r = self.tools(lambda req, c=content: (200, {"choices": [{"message": {"content": c},
                                                                     "finish_reason": "length"}]}, {}))
            self.assertNotIn("native_tools", r)
            self.assertEqual(r["error"], "truncated")

    def test_tool_truncated_invalid_call_undetermined(self):
        r = self.tools(lambda req: tool_reply('{"value": "h', finish="length"))
        self.assertNotIn("native_tools", r)
        self.assertEqual(r["error"], "truncated")

    def test_tool_finished_without_call_false(self):
        r = self.tools(lambda req: text_reply("hello"))
        self.assertIs(r["native_tools"], False)


if __name__ == "__main__":
    unittest.main()
