import json
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from lacore import (AgentLoop, ChatClient, LLMError, PolicyGate, Reason, Router, ToolRegistry, ToolSpec)
from lacore.budget import ContextBudget
from lacore.client import strip_schema_keywords
from lacore.compress import PRUNED, compress
from lacore.errors import classify
from lacore.models import Catalog
from lacore.tools import RegistryError, coerce_args, parse_args


class Stub:
    """Scripted OpenAI-compatible server: a queue of (status, body, headers)."""

    def __init__(self):
        self.script, self.requests = [], []
        self.responder, self.lock = None, threading.Lock()
        stub = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a): pass

            def do_POST(self):
                n = int(self.headers.get("Content-Length", 0))
                req = json.loads(self.rfile.read(n))
                stub.requests.append(req)
                if stub.responder is not None:          # content-based replies, safe under concurrency
                    status, body, hdr = stub.responder(req)
                else:
                    with stub.lock:
                        status, body, hdr = stub.script.pop(0) if stub.script else (500, {"error": "script empty"}, {})
                if status == 0:                       # simulate a dropped connection: no response at all
                    self.close_connection = True
                    self.connection.close()
                    return
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                for k, v in hdr.items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.srv.server_port}/v1"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()

    def say(self, text, finish="stop"):
        self.script.append((200, {"choices": [{"message": {"content": text, "reasoning_content": "think"},
                                                "finish_reason": finish}], "usage": {"prompt_tokens": 10, "completion_tokens": 5}}, {}))

    def call(self, name, args, finish="tool_calls", cid="c1"):
        a = args if isinstance(args, str) else json.dumps(args)
        self.script.append((200, {"choices": [{"message": {"content": None, "tool_calls": [
            {"id": cid, "type": "function", "function": {"name": name, "arguments": a}}]},
            "finish_reason": finish}], "usage": {}}, {}))


def echo_registry(**kw):
    reg = ToolRegistry(**kw)
    reg.register(ToolSpec("get_count", "count", {"type": "object", "properties": {
        "n": {"type": "integer"}, "tags": {"type": "array", "items": {"type": "string"}}}, "required": ["n"]},
        fn=lambda n, tags=None: f"count={n} tags={tags}"))
    return reg


class Base(unittest.TestCase):
    def setUp(self):
        self.stub = Stub()
        self.sleeps = []
        self.client = ChatClient(self.stub.url, sleep=self.sleeps.append, max_retries=2)
        self.router = Router(self.client, role_map={"general": ("m1", "m2")})

    def tearDown(self):
        self.stub.close()


class ClientTests(Base):
    def test_reasoning_not_in_history_and_usage_counted(self):
        self.stub.say("hi")
        r = AgentLoop(self.router).run("hello")
        self.assertEqual(r.final, "hi")
        self.assertNotIn("think", json.dumps(r.messages))
        self.assertEqual(self.router.usage["prompt_tokens"], 10)

    def test_retry_after_honored_then_success(self):
        self.stub.script.append((429, {"error": "slow down"}, {"Retry-After": "7"}))
        self.stub.say("ok")
        res = self.client.chat("m1", [{"role": "user", "content": "x"}])
        self.assertEqual(res.content, "ok")
        self.assertEqual(self.sleeps, [7.0])

    def test_gives_up_after_max_retries(self):
        for _ in range(5):
            self.stub.script.append((503, {"error": "busy"}, {}))
        with self.assertRaises(LLMError) as cm:
            self.client.chat("m1", [])
        self.assertIs(cm.exception.reason, Reason.OVERLOADED)
        self.assertEqual(len(self.stub.requests), 3)

    def test_fallback_to_next_model_on_model_not_found(self):
        self.stub.script.append((404, {"error": "model m1 not found"}, {}))
        self.stub.say("from m2")
        res = self.router.chat("general", [{"role": "user", "content": "x"}])
        self.assertEqual(res.content, "from m2")
        self.assertEqual([q["model"] for q in self.stub.requests], ["m1", "m2"])

    def test_grammar_error_strips_pattern_and_retries_once(self):
        self.stub.script.append((400, {"error": "failed to convert json-schema to grammar"}, {}))
        self.stub.say("ok")
        tools = [{"type": "function", "function": {"name": "t", "parameters": {
            "type": "object", "properties": {"a": {"type": "string", "pattern": "^x+$", "format": "uri"}}}}}]
        self.router.chat("general", [], tools)
        sent = json.dumps(self.stub.requests[1]["tools"])
        self.assertNotIn("pattern", sent)
        self.assertNotIn("format", sent)

    def test_classify(self):
        self.assertIs(classify(400, "maximum context length is 8192"), Reason.CONTEXT_OVERFLOW)
        self.assertIs(classify(429), Reason.RATE_LIMIT)
        self.assertIs(classify(None), Reason.NETWORK)


class RobustnessTests(Base):
    def test_dropped_connection_is_llmerror_network(self):
        for _ in range(4):
            self.stub.script.append((0, {}, {}))
        with self.assertRaises(LLMError) as cm:
            self.client.chat("m1", [])
        self.assertIs(cm.exception.reason, Reason.NETWORK)

    def test_loop_survives_dropped_connection(self):
        for _ in range(4):
            self.stub.script.append((0, {}, {}))
        r = AgentLoop(self.router).run("x")
        self.assertEqual(r.stop_reason, "error")

    def test_empty_response_retried_once_then_reported(self):
        self.stub.say("")
        self.stub.say("")
        r = AgentLoop(self.router).run("x")
        self.assertEqual(r.stop_reason, "empty")
        self.assertEqual(len(self.stub.requests), 2)

    def test_empty_then_recovers(self):
        self.stub.say("")
        self.stub.say("answer")
        r = AgentLoop(self.router).run("x")
        self.assertEqual((r.stop_reason, r.final), ("done", "answer"))

    def test_length_truncated_text_is_flagged(self):
        self.stub.say("partial ans", finish="length")
        r = AgentLoop(self.router).run("x")
        self.assertEqual(r.stop_reason, "truncated")
        self.assertEqual(r.final, "partial ans")

    def test_max_tokens_sent_from_output_reserve(self):
        self.stub.say("ok")
        loop = AgentLoop(self.router)
        loop.run("x")
        self.assertEqual(self.stub.requests[0]["max_tokens"], loop.budget.output_reserve)

    def test_usage_is_per_run_not_shared(self):
        loop = AgentLoop(self.router)
        self.stub.say("a")
        self.stub.say("b")
        r1, r2 = loop.run("1"), loop.run("2")
        self.assertEqual((r1.usage["prompt_tokens"], r2.usage["prompt_tokens"]), (10, 10))
        self.assertEqual(self.router.usage["prompt_tokens"], 20)

    def test_session_allow_not_shared_across_sessions(self):
        asked = []
        gate = PolicyGate(approver=lambda s, a: asked.append(s.name) or "session")
        spec = ToolSpec("send_mail", "s", {}, fn=lambda: 1, readonly=False, kind="other")   # a CONFIRM kind is never cached: see test_approval_contract
        gate.check(spec, {}, "alice")
        gate.check(spec, {}, "alice")      # allowed from cache
        gate.check(spec, {}, "bob")        # must ask again
        self.assertEqual(len(asked), 2)

    def test_null_optional_args_dropped(self):
        schema = echo_registry().get("get_count").parameters
        self.assertEqual(coerce_args(schema, {"n": 1, "tags": None}), {"n": 1})


class ToolTests(unittest.TestCase):
    def test_a_tool_that_changes_something_must_say_what_it_changes(self):
        reg = ToolRegistry(allow_mutating=True)
        with self.assertRaises(RegistryError) as cm:
            reg.register(ToolSpec("w", "d", {"type": "object", "properties": {}}, lambda: "x", readonly=False))      # kind stays "read"
        self.assertIn('kind="write"', str(cm.exception))                       # the message says how to declare it
        self.assertEqual(reg.names(), [])
        for kind in ("write", "exec", "send"):
            reg.register(ToolSpec(f"w_{kind}", "d", {"type": "object", "properties": {}}, lambda: "x", readonly=False, kind=kind))
        self.assertEqual(len(reg.names()), 3)
        reg.register(ToolSpec("r", "d", {"type": "object", "properties": {}}, lambda: "x"))                       # a read tool is untouched

    def test_readonly_enforced(self):
        reg = ToolRegistry()
        with self.assertRaises(RegistryError):
            reg.register(ToolSpec("rm", "d", {}, fn=lambda: 1, readonly=False, kind="delete"))

    def test_coercion_and_parse(self):
        schema = echo_registry().get("get_count").parameters
        self.assertEqual(coerce_args(schema, {"n": "42", "tags": "a"}), {"n": 42, "tags": ["a"]})
        self.assertEqual(coerce_args(schema, {"n": "4x"}), {"n": "4x"})       # unsure -> unchanged
        self.assertEqual(parse_args('{"n": 1,}')[0], {"n": 1})
        self.assertIsNone(parse_args("{bad")[0])

    def test_name_repair(self):
        reg = echo_registry()
        self.assertEqual(reg.repair_name("Get-Count"), "get_count")
        self.assertIsNone(reg.repair_name("totally_other"))

    def test_strip_schema_keywords_does_not_mutate(self):
        t = [{"a": {"pattern": "x", "k": 1}}]
        self.assertNotIn("pattern", json.dumps(strip_schema_keywords(t)))
        self.assertIn("pattern", json.dumps(t))


class LoopTests(Base):
    def test_tool_roundtrip_with_repair(self):
        self.stub.call("Get_Count", '{"n": "3"}')
        self.stub.say("done")
        r = AgentLoop(self.router, echo_registry()).run("count")
        self.assertEqual(r.final, "done")
        tool_msgs = [m for m in r.messages if m["role"] == "tool"]
        self.assertIn("count=3", tool_msgs[0]["content"])

    def test_tools_disabled_never_sends_schemas_or_runs_calls(self):
        self.stub.call("get_count", {"n": 1})
        r = AgentLoop(self.router, echo_registry(), tools_enabled=False).run("x")
        self.assertNotIn("tools", self.stub.requests[0])
        self.assertEqual(r.stop_reason, "tools_disabled_ignored")
        self.assertFalse([m for m in r.messages if m["role"] == "tool"])

    def test_truncated_tool_call_is_refused(self):
        self.stub.call("get_count", '{"n": 1', finish="length")
        self.stub.say("ok")
        r = AgentLoop(self.router, echo_registry()).run("x")
        self.assertFalse([m for m in r.messages if m["role"] == "tool"])
        self.assertEqual(r.final, "ok")

    def test_three_strikes(self):
        for i in range(3):
            self.stub.call("nope", {}, cid=f"c{i}")
        r = AgentLoop(self.router, echo_registry()).run("x")
        self.assertEqual(r.stop_reason, "strikes")

    def test_mutating_tool_denied_without_approver_and_audited(self):
        reg = ToolRegistry(allow_mutating=True)
        ran = []
        reg.register(ToolSpec("send_mail", "s", {"type": "object", "properties": {}},
                              fn=lambda: ran.append(1), readonly=False, kind="send"))
        gate = PolicyGate()
        self.stub.call("send_mail", {})
        self.stub.say("fine")
        AgentLoop(self.router, reg, gate).run("x")
        self.assertEqual(ran, [])
        self.assertEqual(gate.events[0].decision, "deny")

    def test_approved_tool_runs_and_secret_redacted_in_audit(self):
        reg = ToolRegistry(allow_mutating=True)
        ran = []
        reg.register(ToolSpec("send_mail", "s", {"type": "object", "properties": {"body": {"type": "string"}}},
                              fn=lambda body: ran.append(body), readonly=False, kind="send"))
        gate = PolicyGate(approver=lambda s, a: "once")
        self.stub.call("send_mail", {"body": "password=hunter22 hi"})
        self.stub.say("sent")
        AgentLoop(self.router, reg, gate).run("x")
        self.assertEqual(len(ran), 1)
        self.assertNotIn("hunter22", gate.events[0].args)

    def test_context_overflow_compresses_then_succeeds(self):
        self.stub.script.append((400, {"error": "maximum context length exceeded"}, {}))
        self.stub.say("ok")
        hist = [{"role": "system", "content": "s"}, {"role": "user", "content": "q"}]
        for i in range(10):
            hist += [{"role": "assistant", "content": None, "tool_calls": [
                {"id": f"t{i}", "type": "function", "function": {"name": "get_count", "arguments": "{}"}}]},
                {"role": "tool", "tool_call_id": f"t{i}", "content": "x" * 4000}]
        r = AgentLoop(self.router, echo_registry()).run("again", history=hist)
        self.assertEqual(r.final, "ok")
        from lacore.budget import messages_tokens
        self.assertLess(messages_tokens(self.stub.requests[1]["messages"]),          # the retry really is smaller
                        messages_tokens(self.stub.requests[0]["messages"]))

    def test_cancel(self):
        ev = threading.Event()
        ev.set()
        r = AgentLoop(self.router, cancel=ev).run("x")
        self.assertEqual(r.stop_reason, "cancelled")
        self.assertEqual(self.stub.requests, [])

    def test_iteration_limit_grace_summary(self):
        for i in range(2):
            self.stub.call("get_count", {"n": i}, cid=f"c{i}")
        self.stub.say("summary")
        r = AgentLoop(self.router, echo_registry(), max_iterations=2).run("x")
        self.assertEqual(r.stop_reason, "max_iterations")
        self.assertEqual(r.final, "summary")
        self.assertNotIn("tools", self.stub.requests[-1])


class CompressTests(unittest.TestCase):
    def test_never_splits_tool_pairs(self):
        m = [{"role": "system", "content": "s"}, {"role": "user", "content": "q"}]
        for i in range(6):
            m += [{"role": "assistant", "content": None, "tool_calls": [{"id": str(i), "function": {"arguments": "{}"}}]},
                  {"role": "tool", "tool_call_id": str(i), "content": "y" * 4000}]
        out = compress(m, 100, keep_last=3, summarizer=lambda mid: "S")
        for i, x in enumerate(out):
            if x["role"] == "tool":
                self.assertEqual(out[i - 1]["role"], "assistant")
        self.assertEqual(sum(1 for x in out if x["role"] == "user"), 1)  # summary folded into user turn

    def test_budget_scales_with_window_and_reasoning(self):
        c = Catalog()
        q = ContextBudget.for_model(c.get("Qwen/Qwen3.8-27B_low"))
        d = ContextBudget.for_model(c.get("deepseek-ai/DeepSeek-V4-Flash-0731_max"))
        self.assertGreater(q.compress_at, d.compress_at)   # verbose-reasoning model reserves more output
        self.assertEqual(q.window, 256 * 1024)


if __name__ == "__main__":
    unittest.main()
