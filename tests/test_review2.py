"""Regression tests for the second (re-)review: one per confirmed defect."""
import gc
import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import test_core  # noqa: F401  (sets up sys.path)
from test_core import Stub
from test_adaptive import ROLE_MAP, ok, tool_call
from test_regression import FakeTransport, READ_TOOL, has_tool_msg, router_for

from lacore import (AgentLoop, CancelToken, ChatClient, Delegator, LLMError, MCPManager, ModelSelector, PolicyGate,
                    Reason, Router, RunBudget, ServerConfig, ToolRegistry, ToolSpec)
from lacore.compress import PRUNED, compress
from lacore.tools import validate_args


def multi(*calls):
    return 200, {"choices": [{"message": {"content": None, "tool_calls": [
        {"id": f"c{i}", "type": "function", "function": {"name": n, "arguments": json.dumps(a)}}
        for i, (n, a) in enumerate(calls)]}, "finish_reason": "tool_calls"}], "usage": {"prompt_tokens": 3,
        "completion_tokens": 1}}, {}


def write_tool(name, ran):
    return ToolSpec(name, name, {"type": "object", "properties": {}}, fn=lambda: ran.append(name) or "done " + name,
                    readonly=False, kind="write")


class TextCallTests(unittest.TestCase):
    def test_json_inside_a_normal_answer_is_not_executed(self):
        stub = Stub()
        ran = []
        reg = ToolRegistry()
        reg.register(ToolSpec("lookup", "l", {"type": "object", "properties": {}}, fn=lambda: ran.append(1) or "x"))
        answer = 'Here is an example:\n```json\n{"name": "lookup", "id": 7}\n```'
        stub.responder = lambda req: ok(answer)
        try:
            res = AgentLoop(router_for(stub), reg).run("show an example")
            self.assertEqual(ran, [])
            self.assertEqual(res.final, answer)
        finally:
            stub.close()

    def test_tagged_unknown_tool_in_text_mode_counts_as_strike_not_final_answer(self):
        from lacore.models import Catalog, ModelProfile
        stub = Stub()
        stub.responder = lambda req: ok('<tool_call>{"name": "nope", "arguments": {}}</tool_call>')
        reg = ToolRegistry()
        reg.register(ToolSpec("echo", "e", {"type": "object", "properties": {}}, fn=lambda: "x"))
        try:
            cat = Catalog()
            cat.register(ModelProfile("m-gen", native_tools=False, context_window=32000))
            r = Router(ChatClient(stub.url, sleep=lambda s: None, max_retries=0), cat, ROLE_MAP)
            res = AgentLoop(r, reg).run("go")
            self.assertEqual(res.stop_reason, "strikes")
        finally:
            stub.close()

    def test_text_mode_instructions_are_added_to_an_existing_system_message(self):
        from lacore.models import Catalog, ModelProfile
        stub = Stub()
        stub.responder = lambda req: ok("hi")
        reg = ToolRegistry()
        reg.register(ToolSpec("echo", "e", {"type": "object", "properties": {}}, fn=lambda: "x"))
        try:
            cat = Catalog()
            cat.register(ModelProfile("m-gen", native_tools=False, context_window=32000))
            r = Router(ChatClient(stub.url, sleep=lambda s: None, max_retries=0), cat, ROLE_MAP)
            AgentLoop(r, reg).run("go", history=[{"role": "system", "content": "SYS"}])
            sys_msg = stub.requests[0]["messages"][0]["content"]
            self.assertIn("SYS", sys_msg)
            self.assertIn("tool_call", sys_msg)
        finally:
            stub.close()


class SseServer:
    """Raw SSE server: per-request behaviour chosen by `plan(model) -> list[str] data lines | None(drop)`."""

    def __init__(self, plan):
        outer = self
        self.models = []

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                outer.models.append(req["model"])
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Connection", "close")
                self.end_headers()
                for line in plan(req["model"]):
                    self.wfile.write(f"data: {line}\n\n".encode())
                    self.wfile.flush()
                self.close_connection = True
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.srv.server_port}/v1"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


def delta(text, finish=None):
    return json.dumps({"choices": [{"delta": {"content": text}, "finish_reason": finish}]})


class StreamingTests(unittest.TestCase):
    def test_stream_cut_off_without_finish_is_an_error_not_success(self):
        srv = SseServer(lambda m: [delta("The answer is")])            # no finish_reason, no [DONE]
        try:
            got = []
            with self.assertRaises(LLMError) as cm:
                ChatClient(srv.url, sleep=lambda s: None, max_retries=0).chat("m", [], on_delta=got.append)
            self.assertIs(cm.exception.reason, Reason.NETWORK)
            self.assertEqual(got, ["The answer is"])
        finally:
            srv.close()

    def test_complete_streams_still_work(self):
        srv = SseServer(lambda m: [delta("Hel"), delta("lo", "stop"), "[DONE]"])
        srv2 = SseServer(lambda m: [delta("Hi"), "[DONE]"])
        try:
            got = []
            r = ChatClient(srv.url, max_retries=0).chat("m", [], on_delta=got.append)
            self.assertEqual((r.content, r.finish_reason, got), ("Hello", "stop", ["Hel", "lo"]))
            self.assertEqual(ChatClient(srv2.url, max_retries=0).chat("m", [], on_delta=lambda t: None).content, "Hi")
        finally:
            srv.close()
            srv2.close()

    def test_no_failover_after_partial_output_was_streamed(self):
        srv = SseServer(lambda m: [delta("partial")] if m == "m1" else [delta("full", "stop")])
        try:
            got = []
            r = Router(ChatClient(srv.url, sleep=lambda s: None, max_retries=0), role_map={"general": ("m1", "m2")})
            with self.assertRaises(LLMError):
                r.chat("general", [{"role": "user", "content": "x"}], on_delta=got.append)
            self.assertEqual(srv.models, ["m1"])          # m2 never asked: no duplicated text
            self.assertEqual(got, ["partial"])
        finally:
            srv.close()

    def test_failover_before_any_output_still_happens(self):
        srv = SseServer(lambda m: [] if m == "m1" else [delta("full", "stop")])
        try:
            r = Router(ChatClient(srv.url, sleep=lambda s: None, max_retries=0), role_map={"general": ("m1", "m2")})
            self.assertEqual(r.chat("general", [{"role": "user", "content": "x"}], on_delta=lambda t: None).content,
                             "full")
        finally:
            srv.close()


class ResumeTests(unittest.TestCase):
    def setUp(self):
        self.stub = Stub()
        self.ran = []
        self.reg = ToolRegistry(allow_mutating=True)
        self.reg.register(write_tool("set_a", self.ran))
        self.reg.register(write_tool("set_b", self.ran))
        self.stub.responder = lambda req: ok("all done") if has_tool_msg(req) else multi(("set_a", {}))

    def tearDown(self):
        self.stub.close()

    def loop(self, approver=lambda s, a: "pending", **kw):
        return AgentLoop(router_for(self.stub), self.reg, PolicyGate(approver=approver), state_key=b"k" * 16, **kw)

    def test_resume_is_single_use_and_carries_usage(self):
        loop = self.loop()
        r1 = loop.run("go", session_id="u1")
        cid = r1.pending[0]["call_id"]
        r2 = loop.resume(r1, {cid: "once"})
        self.assertEqual(self.ran, ["set_a"])
        self.assertEqual(r2.usage["calls"], 2)               # first run's call is not forgotten
        with self.assertRaises(ValueError):
            loop.resume(r1, {cid: "once"})                    # replay refused
        self.assertEqual(self.ran, ["set_a"])

    def test_resume_is_bound_to_the_original_session(self):
        loop = self.loop()
        r1 = loop.run("go", session_id="u1")
        with self.assertRaises(ValueError):
            loop.resume(r1, {r1.pending[0]["call_id"]: "session"}, session_id="someone-else")
        self.assertEqual(self.ran, [])

    def test_state_is_json_serializable_and_tamper_evident(self):
        r1 = self.loop().run("go", session_id="u1")
        state = json.loads(json.dumps(r1.to_state()))
        other_worker = self.loop()                            # same key, fresh instance (new process in real life)
        bad = json.loads(json.dumps(state))
        bad["resume_state"]["calls"][0]["function"]["name"] = "set_b"
        with self.assertRaises(ValueError):
            other_worker.resume_from_state(bad, {r1.pending[0]["call_id"]: "once"})
        res = other_worker.resume_from_state(state, {r1.pending[0]["call_id"]: "once"})
        self.assertEqual(res.final, "all done")
        self.assertEqual(self.ran, ["set_a"])

    def test_already_approved_sibling_is_not_asked_again(self):
        asked = []

        def approver(spec, args):
            asked.append(spec.name)
            return "once" if spec.name == "set_a" else "pending"
        self.stub.responder = lambda req: ok("fin") if has_tool_msg(req) else multi(("set_a", {}), ("set_b", {}))
        loop = self.loop(approver)
        r1 = loop.run("go", session_id="u1")
        self.assertEqual(self.ran, [])                        # nothing runs until the whole batch is decided
        loop.resume(r1, {c["call_id"]: "once" for c in r1.pending}, )
        self.assertEqual(asked.count("set_a"), 1)
        self.assertEqual(sorted(self.ran), ["set_a", "set_b"])


class PerRunStateTests(unittest.TestCase):
    def test_cancel_and_limits_are_per_run_not_per_loop(self):
        stub = Stub()
        stub.responder = lambda req: ok("fine")
        try:
            loop = AgentLoop(router_for(stub))
            stopped = CancelToken()
            stopped.set()
            self.assertEqual(loop.run("a", cancel=stopped).stop_reason, "cancelled")
            self.assertEqual(loop.run("b").stop_reason, "done")           # other sessions are unaffected
            self.assertEqual(loop.run("c", limits=RunBudget(max_calls=0)).stop_reason, "budget")
            self.assertEqual(loop.run("d").stop_reason, "done")
            seen = []
            loop.run("e", on_delta=seen.append)
            self.assertEqual(loop.run("f").stop_reason, "done")      # the callback is per run, not sticky
            self.assertFalse(any(not isinstance(x, str) for x in seen))
        finally:
            stub.close()

    def test_text_mode_tool_results_are_pruned_by_compression(self):
        big = "x" * 3000
        msgs = [{"role": "system", "content": "s"}, {"role": "user", "content": "task"},
                {"role": "assistant", "content": "call"},
                {"role": "user", "content": f"<tool_result id=c1 name=t>\n{big}\n</tool_result>"}]
        for i in range(10):
            msgs += [{"role": "assistant", "content": f"a{i}"}, {"role": "user", "content": f"u{i}"}]
        out = compress(msgs, 300)
        self.assertEqual(out[3]["content"], PRUNED)


class BudgetTests(unittest.TestCase):
    def test_reserve_is_an_atomic_hard_call_limit(self):
        b = RunBudget(max_calls=3)
        results = []
        barrier = threading.Barrier(20)

        def work():
            barrier.wait()
            results.append(b.reserve())
        ts = [threading.Thread(target=work) for _ in range(20)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual(results.count(None), 3)
        b.spend({"prompt_tokens": 1, "completion_tokens": 1, "calls": 1}, reserved=True)
        self.assertEqual(b.calls, 3)                          # reserved calls are not double counted

    def test_grace_call_respects_exhausted_budget(self):
        stub = Stub()
        stub.responder = lambda req: multi(("noop", {}))
        reg = ToolRegistry()
        reg.register(ToolSpec("noop", "n", {"type": "object", "properties": {}}, fn=lambda: "x"))
        try:
            res = AgentLoop(router_for(stub), reg, max_iterations=2, limits=RunBudget(max_calls=2)).run("go")
            self.assertEqual(len(stub.requests), 2)           # no extra grace call past the hard limit
            self.assertEqual(res.stop_reason, "budget")
        finally:
            stub.close()


class PolicyTests(unittest.TestCase):
    def test_selector_ceiling_defaults_to_explicit_max_tier(self):
        self.assertEqual(ModelSelector(max_tier="general").up("general"), "general")
        self.assertEqual(ModelSelector().up("reasoning"), "escalation")        # default keeps the retry tier

    def test_deferred_inner_tool_goes_through_the_gate_and_audit(self):
        reg = ToolRegistry()
        ft = FakeTransport([READ_TOOL])
        MCPManager(reg).add_server(ServerConfig("rh", trust_annotations=True, url="http://x"), ft, deferred=True)
        stub = Stub()
        stub.responder = lambda req: ok("end") if has_tool_msg(req) else \
            tool_call("mcp_call_tool", {"name": "mcp__rh__get_ticket", "arguments": {}})
        try:
            gate = PolicyGate(hard_deny=lambda s, a: "forbidden" if s.name == "mcp__rh__get_ticket" else None)
            AgentLoop(router_for(stub), reg, gate).run("go")
            self.assertEqual(ft.calls, [])                    # the inner tool never ran
            self.assertTrue(any(e.tool == "mcp__rh__get_ticket" and e.decision == "deny" for e in gate.events))
        finally:
            stub.close()

    def test_children_do_not_inherit_meta_tools_when_narrowed(self):
        reg = ToolRegistry()
        MCPManager(reg).add_server(ServerConfig("rh", trust_annotations=True, url="http://x"), FakeTransport([READ_TOOL]), deferred=True)
        d = Delegator(Router(ChatClient("http://127.0.0.1:1"), role_map=ROLE_MAP), reg, max_depth=3)
        from lacore import SubTask
        grand = d._child_registry(SubTask("t"), 1, "s", allowed=("mcp_call_tool", "mcp_search_tools"))
        self.assertNotIn("mcp_call_tool", grand.names())

    def test_approver_exception_denies_instead_of_crashing(self):
        def boom(spec, args):
            raise RuntimeError("ui died")
        ran = []
        reg = ToolRegistry(allow_mutating=True)
        reg.register(write_tool("set_a", ran))
        gate = PolicyGate(approver=boom)
        from lacore.policy import Decision
        self.assertIs(gate.check(reg.get("set_a"), {}, "s")[0], Decision.DENY)


class DelegationTests(unittest.TestCase):
    def test_overload_hooks_do_not_leak_when_delegators_are_dropped(self):
        client = ChatClient("http://127.0.0.1:1")
        router = Router(client, role_map=ROLE_MAP)
        for _ in range(5):
            Delegator(router, ToolRegistry())
        gc.collect()
        self.assertEqual(len(client.overload_hooks), 0)        # cleaned on collection, no overload event needed

    def test_delegate_tool_charges_the_parents_budget(self):
        stub = Stub()

        def responder(req):
            u = next((m["content"] for m in reversed(req["messages"]) if m["role"] == "user"), "")
            if "sub-" in u:
                return ok("sub done")
            return ok("parent done") if has_tool_msg(req) else tool_call("delegate_task", {"tasks": ["sub-1", "sub-2"]})
        stub.responder = responder
        try:
            budget = RunBudget(max_calls=100)
            d = Delegator(router_for(stub), ToolRegistry())
            reg = ToolRegistry()
            reg.register(d.tool())
            res = AgentLoop(router_for(stub), reg, limits=budget).run("go")
            self.assertEqual(res.final, "parent done")
            self.assertEqual(budget.calls, 4)                 # parent x2 + two children, exactly
        finally:
            stub.close()

    def test_delegate_tool_stops_when_the_parent_is_cancelled(self):
        stub = Stub()
        stub.responder = lambda req: ok("sub done")
        try:
            cancel = CancelToken()
            cancel.set()
            d = Delegator(router_for(stub), ToolRegistry())
            from lacore.cancel import RUN_CONTEXT
            tok = RUN_CONTEXT.set((cancel, None))
            try:
                out = d.tool().fn(tasks=["x"])
            finally:
                RUN_CONTEXT.reset(tok)
            self.assertIn("cancelled", out)
            self.assertEqual(stub.requests, [])
        finally:
            stub.close()


class ValidationTests(unittest.TestCase):
    def test_every_array_element_is_validated(self):
        schema = {"type": "object", "properties": {"xs": {"type": "array", "items": {"type": "integer"}}}}
        self.assertTrue(validate_args(schema, {"xs": [1] * 300 + ["bad"]}))
        self.assertEqual(validate_args(schema, {"xs": list(range(300))}), [])


class ProbeTests(unittest.TestCase):
    def probe(self, responder):
        from lacore.probe import probe_model
        stub = Stub()
        stub.responder = responder
        try:
            return probe_model(ChatClient(stub.url, sleep=lambda s: None, max_retries=0), "m")
        finally:
            stub.close()

    def test_thinking_model_that_runs_out_of_tokens_is_undetermined_not_unsupported(self):
        cut = lambda req: (200, {"choices": [{"message": {"content": ""}, "finish_reason": "length"}], "usage": {}}, {})
        r = self.probe(cut)
        self.assertNotIn("native_tools", r)
        self.assertNotIn("vision", r)
        self.assertEqual(r["error"], "truncated")

    def test_vision_requires_the_answer_to_match_the_image(self):
        def make(answer):
            def responder(req):
                if isinstance(req["messages"][0]["content"], list):
                    return ok(answer)
                return tool_call("probe_ping", {"value": "hi"})
            return responder
        self.assertIs(self.probe(make("I cannot see any image"))["vision"], False)
        self.assertIs(self.probe(make("a cat"))["vision"], False)
        self.assertIs(self.probe(make("Red."))["vision"], True)


if __name__ == "__main__":
    unittest.main()
