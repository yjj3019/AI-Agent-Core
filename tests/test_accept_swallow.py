"""accept: a server that strips <tool_call> text must be reported as a server property, not a model failure."""
import json
import unittest

import test_core  # noqa: F401  (sets up sys.path)
from test_core import Stub

from lacore import ChatClient
from lacore.accept import run_accept


def _tool_reply(req):
    name = req["tools"][0]["function"]["name"]
    return 200, {"choices": [{"message": {"content": None, "tool_calls": [
        {"id": "c1", "type": "function", "function": {"name": name, "arguments": json.dumps({"value": "pong"})}}]},
        "finish_reason": "tool_calls"}], "usage": {"completion_tokens": 9}}, {}


def _empty_reply():
    # generated 31 tokens, but the server removed the <tool_call> block: content is null
    return 200, {"choices": [{"message": {"content": None}, "finish_reason": "stop"}],
                 "usage": {"completion_tokens": 31}}, {}


class SwallowedToolCallTests(unittest.TestCase):
    def setUp(self):
        self.stub = Stub()

    def tearDown(self):
        self.stub.close()

    def run_checks(self, native_works: bool):
        def responder(req):
            if req.get("tools"):
                return _tool_reply(req) if native_works else (
                    200, {"choices": [{"message": {"content": "no tools here"}, "finish_reason": "stop"}],
                          "usage": {"completion_tokens": 3}}, {})
            return _empty_reply()
        self.stub.responder = responder
        client = ChatClient(self.stub.url, sleep=lambda s: None, max_retries=0)
        rep = run_accept(client, models=["m1"], checks=["tools_native", "tools_text"], timeout=10)
        return {r["id"]: r for r in rep["results"]}, rep["summary"]

    def test_swallowed_text_call_is_skip_when_native_tools_pass(self):
        res, summary = self.run_checks(native_works=True)
        self.assertEqual(res["tools_native"]["status"], "pass")
        self.assertEqual(res["tools_text"]["status"], "skip")
        self.assertIn("strips <tool_call>", res["tools_text"]["detail"])
        self.assertEqual(summary["fail"], 0)

    def test_swallowed_text_call_still_fails_when_native_tools_fail_too(self):
        res, _ = self.run_checks(native_works=False)
        self.assertNotEqual(res["tools_native"]["status"], "pass")
        self.assertEqual(res["tools_text"]["status"], "fail")
        self.assertIn("cannot call tools", res["tools_text"]["detail"])


class DefaultCatalogTests(unittest.TestCase):
    def test_every_default_role_model_is_in_the_catalog_with_a_real_window(self):
        from lacore.models import DEFAULT_CATALOG, DEFAULT_ROLE_MAP, Catalog
        cat = Catalog()
        for role, chain in DEFAULT_ROLE_MAP.items():
            for mid in chain:
                self.assertIn(mid, DEFAULT_CATALOG, f"{role}: {mid} would get a guessed 8K window")
                self.assertTrue(cat.get(mid).known)
                self.assertGreaterEqual(cat.get(mid).context_window, 128 * 1024)

    def test_default_chains_do_not_use_the_retired_0731_models(self):
        from lacore.models import DEFAULT_ROLE_MAP
        self.assertFalse([m for c in DEFAULT_ROLE_MAP.values() for m in c if "0731" in m])


class LoopDiagnosisTests(unittest.TestCase):
    def setUp(self):
        self.stub = Stub()

    def tearDown(self):
        self.stub.close()

    def run_loop(self, body, text_mode):
        from lacore import AgentLoop, Router, ToolRegistry
        from lacore.accept import _adder
        from lacore.models import Catalog
        self.stub.responder = lambda req: (200, body, {})
        cat = Catalog()
        cat.profiles["m1"] = cat.get("m1").with_(native_tools=not text_mode)
        reg = ToolRegistry()
        _adder(reg)
        client = ChatClient(self.stub.url, sleep=lambda s: None, max_retries=0)
        return AgentLoop(Router(client, cat, role_map={"x": ("m1",)}), reg, role="x", max_iterations=4,
                         text_tool_calls=True if text_mode else None).run("add 1 and 2")

    def test_empty_text_mode_reply_with_generated_tokens_is_diagnosed(self):
        body = {"choices": [{"message": {"content": None}, "finish_reason": "stop"}],
                "usage": {"completion_tokens": 31, "prompt_tokens": 5}}
        r = self.run_loop(body, text_mode=True)
        self.assertEqual(r.stop_reason, "empty")
        self.assertIn("tool-call parser", r.diagnosis)

    def test_empty_reply_without_generated_tokens_has_no_diagnosis(self):
        body = {"choices": [{"message": {"content": None}, "finish_reason": "stop"}], "usage": {}}
        r = self.run_loop(body, text_mode=True)
        self.assertEqual((r.stop_reason, r.diagnosis), ("empty", ""))

    def test_normal_answer_has_no_diagnosis(self):
        body = {"choices": [{"message": {"content": "3"}, "finish_reason": "stop"}], "usage": {"completion_tokens": 1}}
        r = self.run_loop(body, text_mode=False)
        self.assertEqual((r.stop_reason, r.diagnosis), ("done", ""))


class ConcurrencyCheckTests(unittest.TestCase):
    def setUp(self):
        self.stub = Stub()

    def tearDown(self):
        self.stub.close()

    def run_cc(self, responder):
        self.stub.responder = responder
        client = ChatClient(self.stub.url, sleep=lambda s: None, max_retries=0)
        rep = run_accept(client, models=["m1"], checks=["concurrency"], timeout=10)
        return rep["results"][0]

    def test_all_parallel_requests_ok(self):
        r = self.run_cc(lambda req: (200, {"choices": [{"message": {"content": "OK"}, "finish_reason": "stop"}],
                                           "usage": {}}, {}))
        self.assertEqual(r["status"], "pass")
        self.assertIn("baseline=", r["detail"])

    def test_a_failed_parallel_request_fails_the_check(self):
        seen = []

        def responder(req):
            seen.append(1)
            if len(seen) == 3:                           # baseline + one of the four fails
                return 500, {"error": "boom"}, {}
            return 200, {"choices": [{"message": {"content": "OK"}, "finish_reason": "stop"}], "usage": {}}, {}
        r = self.run_cc(responder)
        self.assertEqual(r["status"], "fail")


if __name__ == "__main__":
    unittest.main()
