import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from lacore import ChatClient
from lacore.models import Catalog
from lacore.probe import make_png, probe_catalog, probe_model, write_lock
from test_core import Stub


def has_image(req):
    return any(isinstance(m.get("content"), list) for m in req["messages"])


def ok_reply(req):
    if req.get("tools"):
        return 200, {"choices": [{"message": {"content": None, "tool_calls": [
            {"id": "c", "type": "function",
             "function": {"name": "probe_ping", "arguments": '{"value": "hi"}'}}]},
            "finish_reason": "tool_calls"}]}, {}
    return 200, {"choices": [{"message": {"content": "red"}, "finish_reason": "stop"}]}, {}


class ProbeTests(unittest.TestCase):
    def setUp(self):
        self.stub = Stub()
        self.client = ChatClient(self.stub.url, sleep=lambda s: None, max_retries=0)

    def tearDown(self):
        self.stub.close()

    def test_png_is_valid_signature(self):
        self.assertTrue(make_png().startswith(b"\x89PNG\r\n\x1a\n"))

    def test_tool_call_success_and_vision(self):
        self.stub.responder = ok_reply
        r = probe_model(self.client, "m")
        self.assertIs(r["native_tools"], True)
        self.assertIs(r["vision"], True)
        self.assertIn("latency_ms", r)
        self.assertNotIn("error", r)
        img = [q for q in self.stub.requests if has_image(q)][0]
        self.assertIn("data:image/png;base64,", json.dumps(img))

    def test_plain_text_means_no_native_tools(self):
        self.stub.responder = lambda req: (200, {"choices": [{"message": {
            "content": '{"name": "probe_ping"}'}, "finish_reason": "stop"}]}, {})
        r = probe_model(self.client, "m", vision=False)
        self.assertIs(r["native_tools"], False)
        self.assertNotIn("vision", r)

    def test_bad_json_arguments_rejected(self):
        self.stub.responder = lambda req: (200, {"choices": [{"message": {"content": None, "tool_calls": [
            {"id": "c", "type": "function", "function": {"name": "probe_ping", "arguments": "{oops"}}]},
            "finish_reason": "tool_calls"}]}, {})
        self.assertIs(probe_model(self.client, "m", vision=False)["native_tools"], False)

    def test_400_on_image_means_no_vision(self):
        def resp(req):
            if has_image(req):
                return 400, {"error": "image input not supported"}, {}
            return ok_reply(req)
        self.stub.responder = resp
        r = probe_model(self.client, "m")
        self.assertIs(r["native_tools"], True)
        self.assertIs(r["vision"], False)

    def test_llmerror_never_escapes(self):
        for status in (401, 404, 503, 500, 0):
            self.stub.responder = lambda req, s=status: (s, {"error": "x"}, {})
            r = probe_model(self.client, "m")
            self.assertIn("error", r)
            self.assertNotIn("native_tools", r)
            self.assertNotIn("vision", r)
        dead = ChatClient("http://127.0.0.1:1/v1", max_retries=0, sleep=lambda s: None)
        self.assertIn(probe_model(dead, "m", timeout=2)["error"], ("network", "timeout"))   # Windows retries a refused connect until the timeout

    def test_catalog_skip_and_lock_roundtrip(self):
        self.stub.responder = ok_reply
        res = probe_catalog(self.client, ["chat-a", "BAAI/bge-m3"], skip=["BAAI/bge-m3"])
        self.assertEqual(res, {"models": {"chat-a": {"native_tools": True, "vision": True}}})
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "lock.json")
            write_lock(path, res)
            self.assertEqual(os.listdir(d), ["lock.json"])        # no temp leftovers
            cat = Catalog()
            self.assertEqual(cat.apply_lock(path), ["chat-a"])
            self.assertTrue(cat.get("chat-a").native_tools)
            self.assertTrue(cat.get("chat-a").vision)

    def test_lock_false_values_applied(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "lock.json")
            write_lock(path, {"models": {"x": {"native_tools": False, "vision": False}}})
            cat = Catalog()
            cat.apply_lock(path)
            self.assertFalse(cat.get("x").native_tools)
            self.assertFalse(cat.get("x").vision)


if __name__ == "__main__":
    unittest.main()
