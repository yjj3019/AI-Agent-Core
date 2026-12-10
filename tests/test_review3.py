"""Round-3 regression tests: each guards a defect that reviewers reproduced."""
import json
import unittest

import test_core  # noqa: F401
from test_core import Stub
from test_adaptive import ROLE_MAP, ok, tool_call

from lacore import (AdaptiveAgent, AgentLoop, AgentTeam, ChatClient, Delegator, ModelSelector, PolicyGate,
                    Router, SubTask, ToolRegistry, ToolSpec)
from lacore.budget import RunBudget
from lacore.cancel import CancelToken
from lacore.multimodal import ImageError


def router_for(stub, retries=0):
    return Router(ChatClient(stub.url, sleep=lambda s: None, max_retries=retries), role_map=ROLE_MAP)


def reg_with(ran=None):
    reg = ToolRegistry(allow_mutating=True)
    reg.register(ToolSpec("w", "d", {"type": "object", "properties": {"x": {"type": "string"}}},
                          lambda **a: (ran.append("w") if ran is not None else None) or "done",
                          kind="write", readonly=False))
    return reg


def has_tool(req):
    return any(m["role"] == "tool" for m in req["messages"])


class Base(unittest.TestCase):
    def setUp(self):
        self.stub = Stub()

    def tearDown(self):
        self.stub.close()


class ExceptionPathTests(Base):
    def test_hard_deny_exception_does_not_crash_run(self):
        def boom(spec, args):
            raise RuntimeError("rule bug")
        self.stub.script = [tool_call("w", {"x": "1"}), ok("fin")]
        res = AgentLoop(router_for(self.stub), reg_with(), PolicyGate(hard_deny=boom)).run("go")
        self.assertEqual(res.final, "fin")

    def test_resolve_exception_is_a_reply(self):
        def bad(args):
            raise TypeError("unhashable")
        reg = ToolRegistry()
        reg.register(ToolSpec("meta", "d", {"type": "object"}, lambda **a: "x", kind="read", readonly=True,
                              resolve=bad))
        self.stub.script = [tool_call("meta", {"name": ["x"]}), ok("fin")]
        self.assertEqual(AgentLoop(router_for(self.stub), reg).run("go").final, "fin")

    def test_boolean_subschema_does_not_crash(self):
        reg = ToolRegistry()
        reg.register(ToolSpec("t", "d", {"type": "object", "properties": {"a": True}}, lambda **a: "ok",
                              kind="read", readonly=True))
        self.stub.script = [tool_call("t", {"a": 1}), ok("fin")]
        self.assertEqual(AgentLoop(router_for(self.stub), reg).run("go").final, "fin")


class BudgetTests(Base):
    def test_max_calls_zero_makes_no_request(self):
        res = AgentLoop(router_for(self.stub), limits=RunBudget(max_calls=0)).run("hi")
        self.assertEqual(res.stop_reason, "budget")
        self.assertEqual(self.stub.requests, [])

    def test_retries_each_consume_a_slot(self):
        self.stub.script = [(503, {"error": "x"}, {})] * 6
        AgentLoop(router_for(self.stub, retries=3), limits=RunBudget(max_calls=2)).run("hi")
        self.assertEqual(len(self.stub.requests), 2)

    def test_team_respects_zero_budget(self):
        team = AgentTeam(Delegator(router_for(self.stub), ToolRegistry()))
        team.run("q", limits=RunBudget(max_calls=0))
        self.assertEqual(self.stub.requests, [])

    def test_denial_loop_stops_without_escalating(self):
        self.stub.responder = lambda req: tool_call("w", {"x": "1"})
        agent = AdaptiveAgent(router_for(self.stub), reg_with(), PolicyGate(), ModelSelector(), max_failures=4)
        res = agent.run("이 문장을 번역해줘")
        self.assertEqual(res.result.stop_reason, "tool_failures")
        self.assertLessEqual(len(self.stub.requests), 6)
        self.assertEqual(len(res.tiers), 1)

    def test_adaptive_default_budget_caps_calls(self):
        self.stub.responder = lambda req: ok("")
        AdaptiveAgent(router_for(self.stub), max_calls=5).run("이 문장을 번역해줘")
        self.assertLessEqual(len(self.stub.requests), 5)


class ResumeTests(Base):
    def setUp(self):
        super().setUp()
        self.ran = []
        self.reg = reg_with(self.ran)
        self.stub.responder = lambda req: ok("fin") if has_tool(req) else tool_call("w", {"x": "1"})

    def loop(self):
        return AgentLoop(router_for(self.stub), self.reg, PolicyGate(approver=lambda s, a: "pending"),
                         state_key=b"k" * 16)

    def test_signed_counters_cannot_be_tampered(self):
        r1 = self.loop().run("go", session_id="u")
        st = json.loads(json.dumps(r1.to_state()))
        st["resume_state"]["iterations"] = -99
        with self.assertRaises(ValueError):
            self.loop().resume_from_state(st, {r1.pending[0]["call_id"]: "once"})
        self.assertEqual(self.ran, [])

    def test_cancelled_run_does_not_execute_approved_write(self):
        r1 = self.loop().run("go", session_id="u")
        tok = CancelToken()
        tok.set()
        res = self.loop().resume(r1, {r1.pending[0]["call_id"]: "once"}, cancel=tok)
        self.assertEqual(res.stop_reason, "cancelled")
        self.assertEqual(self.ran, [])

    def test_expired_approval_refused(self):
        loop = self.loop()
        loop.approval_ttl = -1
        r1 = loop.run("go", session_id="u")
        with self.assertRaises(ValueError):
            loop.resume(r1, {r1.pending[0]["call_id"]: "once"})

    def test_outer_usage_tampering_is_ignored(self):
        loop = self.loop()
        r1 = loop.run("go", session_id="u")
        r1.usage["calls"] = 0
        res = loop.resume(r1, {r1.pending[0]["call_id"]: "once"})
        self.assertGreaterEqual(res.usage["calls"], 2)


class DelegationTests(Base):
    def reg(self):
        reg = ToolRegistry()
        reg.register(ToolSpec("r", "d", {"type": "object", "properties": {"x": {"type": "string"}}},
                              lambda **a: "data", kind="read", readonly=True))
        reg.register(ToolSpec("mcp_call_tool", "d", {"type": "object"}, lambda **a: "x", kind="read", readonly=True))
        return reg

    def test_child_uses_the_calling_runs_gate(self):
        seen = []
        d = Delegator(router_for(self.stub), self.reg(), PolicyGate(hard_deny=lambda s, a: seen.append("host")))
        mine = PolicyGate(hard_deny=lambda s, a: seen.append("mine"))
        self.stub.responder = lambda req: ok("fin") if has_tool(req) else tool_call("r", {"x": "1"})
        d.run_one(SubTask("t", tools=("r",)), "s1", gate=mine)
        self.assertIn("mine", seen)
        self.assertNotIn("host", seen)

    def test_meta_tool_is_never_given_to_a_child(self):
        d = Delegator(router_for(self.stub), self.reg())
        child = d._child_registry(SubTask("t", tools=("mcp_call_tool", "r")), 0, "s")
        names = [s["function"]["name"] for s in child.schemas()]
        self.assertNotIn("mcp_call_tool", names)
        self.assertIn("r", names)


class ImageTests(Base):
    def test_raw_parts_are_validated(self):
        parts = [{"type": "text", "text": "x"}, {"type": "image_url", "image_url": {"url": "file:///etc/passwd"}}]
        with self.assertRaises(ImageError):
            AgentLoop(router_for(self.stub)).run(parts)

    def test_remote_can_be_disabled(self):
        parts = [{"type": "image_url", "image_url": {"url": "https://e.com/a.png"}}]
        with self.assertRaises(ImageError):
            AgentLoop(router_for(self.stub), allow_remote_images=False).run(parts)


class CompressTests(unittest.TestCase):
    def test_no_adjacent_user_turns(self):
        from lacore.compress import compress
        msgs = [{"role": "system", "content": "s"}, {"role": "user", "content": "task"}]
        for _ in range(12):
            msgs += [{"role": "assistant", "content": "a" * 400}, {"role": "user", "content": "u" * 400}]
        out = compress(msgs, 700, summarizer=lambda t: "sum")
        roles = [m["role"] for m in out]
        self.assertFalse(any(a == b == "user" for a, b in zip(roles, roles[1:])), roles)


class LeakAndStoreTests(Base):
    def test_dead_delegators_do_not_leak_overload_hooks(self):
        import gc
        r = router_for(self.stub)
        hooks = r.client.overload_hooks
        before = len(hooks)
        for _ in range(200):
            Delegator(r, ToolRegistry())
        gc.collect()
        self.assertLessEqual(len(hooks) - before, 1)

    def test_session_state_round_trip_resumes(self):
        import tempfile
        from lacore import SessionStore
        ran = []
        reg = reg_with(ran)
        self.stub.responder = lambda req: ok("fin") if has_tool(req) else tool_call("w", {"x": "sk-abcdefghijklmnop1234"})
        loop = AgentLoop(router_for(self.stub), reg, PolicyGate(approver=lambda s, a: "pending"), state_key=b"k" * 16)
        r1 = loop.run("go", session_id="u")
        with tempfile.TemporaryDirectory() as d:
            store = SessionStore(d)
            store.save_state("u", r1.to_state())
            st = store.load_state("u")
            res = loop.resume_from_state(st, {r1.pending[0]["call_id"]: "once"})
        self.assertEqual(res.final, "fin")
        self.assertEqual(ran, ["w"])


class Round4Tests(Base):
    def test_wrapped_write_counts_as_mutation(self):
        reg = ToolRegistry(allow_mutating=True)
        inner = ToolSpec("w", "d", {"type": "object", "properties": {}}, lambda **a: "ok",
                         kind="write", readonly=False)
        reg.register(inner)
        reg.register(ToolSpec("meta", "d", {"type": "object", "properties": {"name": {"type": "string"}}},
                              lambda **a: "meta", kind="read", readonly=True,
                              resolve=lambda args: (inner, {})))
        self.stub.script = [tool_call("meta", {"name": "w"}), ok("fin")]
        res = AgentLoop(router_for(self.stub), reg, PolicyGate(approver=lambda s, a: "once")).run("go")
        self.assertTrue(res.mutated)

    def test_adaptive_resume_keeps_a_budget(self):
        self.stub.responder = lambda req: ok("fin") if has_tool(req) else tool_call("w", {"x": "1"})
        agent = AdaptiveAgent(router_for(self.stub), reg_with(), PolicyGate(approver=lambda s, a: "pending"),
                              ModelSelector(), max_calls=1, state_key=b"k" * 16)
        r1 = agent.run("이 문장을 번역해줘")
        res = agent.resume(r1, {r1.result.pending[0]["call_id"]: "once"})
        self.assertEqual(res.stop_reason, "budget")             # the cap applies to the resumed run too

    def test_classifier_call_is_budgeted(self):
        from lacore.routing import llm_classifier
        sel = ModelSelector(classifier=llm_classifier(router_for(self.stub)))
        sel.pick("task", limits=RunBudget(max_calls=0))
        self.assertEqual(self.stub.requests, [])

    def test_summarizer_exception_does_not_crash_compress(self):
        from lacore.compress import compress
        msgs = [{"role": "system", "content": "s"}, {"role": "user", "content": "task"}]
        for _ in range(12):
            msgs += [{"role": "assistant", "content": "a" * 400}, {"role": "user", "content": "u" * 400}]

        def boom(_):
            raise ValueError("bad summarizer")
        self.assertTrue(compress(msgs, 700, summarizer=boom))

    def test_delegate_tool_never_exceeds_the_parents_registry(self):
        wide = ToolRegistry()
        for n in ("r", "secret"):
            wide.register(ToolSpec(n, "d", {"type": "object", "properties": {}}, lambda **a: n, kind="read",
                                   readonly=True))
        d = Delegator(router_for(self.stub), wide)
        parent = ToolRegistry()                              # the parent only has r (+ delegate_task)
        parent.register(wide.get("r"))
        parent.register(d.tool())
        seen = {}
        d.run_many = lambda subtasks, session, depth, cancel, allowed, limits, gate: \
            seen.setdefault("a", allowed) and []
        self.stub.script = [tool_call("delegate_task", {"tasks": ["x"]}), ok("fin")]
        AgentLoop(router_for(self.stub), parent).run("go")
        self.assertNotIn("secret", seen["a"])

    def test_indexless_stream_fragments_form_one_call(self):
        from lacore.client import ChatClient as C
        chunks = [{"choices": [{"delta": {"tool_calls": [{"id": "c", "function": {"name": "w", "arguments": ""}}]}}]},
                  {"choices": [{"delta": {"tool_calls": [{"function": {"arguments": "{\"x\":"}}]}}]},
                  {"choices": [{"delta": {"tool_calls": [{"function": {"arguments": "\"1\"}"}}]},
                               "finish_reason": "tool_calls"}]}]
        lines = [("data: " + json.dumps(c) + chr(10)).encode() for c in chunks] + [b"data: [DONE]" + bytes([10])]
        res = C._read_stream(iter(lines), "m", lambda t: None, {"emitted": False})
        self.assertEqual(len(res.tool_calls), 1)
        self.assertEqual(json.loads(res.tool_calls[0]["function"]["arguments"]), {"x": "1"})

    def test_probe_hedged_answers_are_not_vision(self):
        from lacore.probe import _NEG, _RED
        for t in ("the image is not blue, it is green; red is unlikely", "red?", "maybe red"):
            self.assertTrue(_RED.search(t) and _NEG.search(t), t)
        self.assertFalse(_NEG.search("red"))


class Round4bTests(Base):
    def test_hostile_schema_does_not_crash_run(self):
        reg = ToolRegistry()
        reg.register(ToolSpec("t", "d", {"type": "object", "properties": {"a": {"type": "string", "maxLength": "10"}}},
                              lambda **a: "ok", kind="read", readonly=True))
        self.stub.script = [tool_call("t", {"a": "x"}), ok("fin")]
        self.assertEqual(AgentLoop(router_for(self.stub), reg).run("go").final, "fin")

    def test_mixed_batches_cannot_mask_denials(self):
        reg = reg_with()
        reg.register(ToolSpec("r", "d", {"type": "object", "properties": {}}, lambda **a: "ok", kind="read",
                              readonly=True))

        def two(req):
            calls = [{"id": "a", "type": "function", "function": {"name": "r", "arguments": "{}"}},
                     {"id": "b", "type": "function", "function": {"name": "w", "arguments": "{}"}}]
            return 200, {"choices": [{"message": {"content": None, "tool_calls": calls},
                                      "finish_reason": "tool_calls"}], "usage": {}}, {}
        self.stub.responder = two
        res = AgentLoop(router_for(self.stub), reg, PolicyGate(), max_failures=3).run("go")
        self.assertEqual(res.stop_reason, "tool_failures")

    def test_redact_json_nested_and_numeric_secrets(self):
        from lacore.redact import redact_json_text
        out = redact_json_text(json.dumps({"token": {"value": "abc123SECRET"}, "password": 12345678, "n": 5}))
        self.assertNotIn("abc123SECRET", out)
        self.assertNotIn("12345678", out)
        self.assertEqual(json.loads(out)["n"], 5)

    def test_lone_surrogate_does_not_break_signing(self):
        reg = reg_with()
        reg.register(ToolSpec("r", "d", {"type": "object", "properties": {}}, lambda **a: "bad " + chr(0xD800),
                              kind="read", readonly=True))
        seq = iter([tool_call("r", {}), tool_call("w", {"x": "1"}), ok("fin")])
        self.stub.responder = lambda req: next(seq)
        res = AgentLoop(router_for(self.stub), reg, PolicyGate(approver=lambda s, a: "pending")).run("go")
        self.assertEqual(res.stop_reason, "needs_approval")

    def test_coercion_helper_matches_what_the_gate_judged(self):
        from lacore.mcp import coerce_args
        self.assertEqual(coerce_args({"type": "object", "properties": {"n": {"type": "integer"}}}, {"n": "5"}),
                         {"n": 5})

    def test_child_needing_approval_reports_it(self):
        reg = ToolRegistry()
        reg.register(ToolSpec("x", "d", {"type": "object", "properties": {}}, lambda **a: "ok", kind="exec",
                              readonly=True))
        d = Delegator(router_for(self.stub), reg, PolicyGate(approver=lambda s, a: "pending"))
        self.stub.responder = lambda req: tool_call("x", {})
        r = d.run_one(SubTask("t", tools=("x",)), "s")
        self.assertEqual(r.stop_reason, "needs_approval")
        self.assertIn("approval", r.final)


class Round5Tests(Base):
    def test_one_arg_host_classifier_works_with_default_budget(self):
        from lacore.routing import Difficulty
        sel = ModelSelector(classifier=lambda t: Difficulty(0.8, "reasoning", ("host",)))
        self.stub.responder = lambda req: ok("fin")
        res = AdaptiveAgent(router_for(self.stub), selector=sel).run("analyze")
        self.assertEqual(res.result.final, "fin")
        self.assertEqual(res.tiers[0], "reasoning")

    def test_one_arg_classifier_under_zero_budget_is_skipped(self):
        called = []
        sel = ModelSelector(classifier=lambda t: called.append(1))
        sel.pick("x", limits=RunBudget(max_calls=0))
        self.assertEqual(called, [])

    def test_null_schema_fields_do_not_crash(self):
        from lacore.tools import coerce_args, validate_args
        sch = {"type": "object", "properties": None, "required": None}
        self.assertEqual(coerce_args(sch, {"x": "1"}), {"x": "1"})
        self.assertIsInstance(validate_args(sch, {"x": "1"}), list)      # must not raise

    def test_invalid_write_args_do_not_count_as_mutation(self):
        reg = ToolRegistry(allow_mutating=True)
        reg.register(ToolSpec("w", "d", {"type": "object", "properties": {"x": {"type": "string"}},
                                          "required": ["x"]}, lambda **a: "ok", kind="write", readonly=False))
        self.stub.script = [tool_call("w", {}), ok("fin")]
        res = AgentLoop(router_for(self.stub), reg, PolicyGate(approver=lambda s, a: "once")).run("go")
        self.assertFalse(res.mutated)

    def test_schema_stripping_keeps_parameter_names(self):
        from lacore.client import strip_schema_keywords
        tools = [{"type": "function", "function": {"name": "t", "parameters": {
            "type": "object", "properties": {"format": {"type": "string", "pattern": "^a"}}, "required": ["format"]}}}]
        out = strip_schema_keywords(tools)[0]["function"]["parameters"]
        self.assertIn("format", out["properties"])
        self.assertNotIn("pattern", out["properties"]["format"])

    def test_malformed_mcp_tool_entry_does_not_abort_server(self):
        from lacore.mcp import MCPManager, ServerConfig
        from test_regression import FakeTransport, READ_TOOL
        reg = ToolRegistry()
        mgr = MCPManager(reg)
        names = mgr.add_server(ServerConfig("s", trust_annotations=True, url="http://x"),
                               FakeTransport([{"name": "bad", "annotations": "oops"}, "not a dict", READ_TOOL]))
        self.assertTrue(any(n.endswith("get_ticket") for n in names))

    def test_plan_ignores_numeric_citation_arrays(self):
        from lacore.team import extract_json
        raw = 'Tasks [1]: ["a", "b"]'
        arr = extract_json(raw, "[", want=lambda o: isinstance(o, list) and any(isinstance(x, str) for x in o))
        self.assertEqual(arr, ["a", "b"])

    def test_json_content_in_saved_session_stays_valid(self):
        import tempfile
        from lacore import SessionStore
        with tempfile.TemporaryDirectory() as d:
            st = SessionStore(d)
            st.save("s", [{"role": "tool", "content": json.dumps({"api_key": "abc123SECRETxyz", "max_tokens": 4096})}])
            saved = st.load("s")
        body = json.loads(saved[0]["content"])
        self.assertNotIn("abc123SECRETxyz", saved[0]["content"])
        self.assertEqual(body["max_tokens"], 4096)


class Round5bTests(Base):
    def test_resume_keeps_the_explicit_per_run_budget(self):
        self.stub.responder = lambda req: ok("fin") if has_tool(req) else tool_call("w", {"x": "1"})
        agent = AdaptiveAgent(router_for(self.stub), reg_with(), PolicyGate(approver=lambda s, a: "pending"),
                              ModelSelector(), state_key=b"k" * 16)
        budget = RunBudget(max_calls=1)
        r1 = agent.run("이 문장을 번역해줘", limits=budget)
        n = len(self.stub.requests)
        res = agent.resume(r1, {r1.result.pending[0]["call_id"]: "once"})
        self.assertEqual(res.stop_reason, "budget")
        self.assertEqual(len(self.stub.requests), n)

    def test_classifier_tokens_are_charged(self):
        from lacore.routing import llm_classifier
        self.stub.responder = lambda req: (200, {"choices": [{"message": {"content": "{\"level\": 2}"},
                                                              "finish_reason": "stop"}],
                                                 "usage": {"prompt_tokens": 5, "completion_tokens": 2}}, {})
        b = RunBudget(max_calls=10)
        ModelSelector(classifier=llm_classifier(router_for(self.stub))).pick("task", limits=b)
        self.assertEqual(b.tokens, 7)

    def test_circular_tool_result_is_a_tool_error(self):
        reg = ToolRegistry()

        def loop_result(**a):
            d = {}
            d["self"] = d
            return d
        reg.register(ToolSpec("c", "d", {"type": "object", "properties": {}}, loop_result, kind="read", readonly=True))
        self.stub.script = [tool_call("c", {}), ok("fin")]
        self.assertEqual(AgentLoop(router_for(self.stub), reg).run("go").final, "fin")

    def test_null_choice_is_a_classified_error(self):
        from lacore.client import ChatClient as C
        from lacore import LLMError
        for bad in ({"choices": [None]}, {"choices": [{"message": "x"}]}, {"choices": [{"message": {"tool_calls": 5}}]}):
            with self.assertRaises(LLMError):
                C._parse(bad, "m")

    def test_every_chunk_respects_the_limit(self):
        from lacore.budget import chunk_text, estimate_tokens
        for text, mx, ov in (("a" * 80 + "\n" + "b" * 80, 20, 10), ("가" * 300, 100, 40), ("x y z\n" * 200, 30, 12)):
            for c in chunk_text(text, mx, ov):
                self.assertLessEqual(estimate_tokens(c), mx, (mx, ov, len(c)))


class Round5cTests(Base):
    def test_malformed_server_responses_never_crash_run(self):
        bad_messages = [
            {"content": [{"type": "text", "text": "hi"}]},
            {"content": None, "tool_calls": ["x"]},
            {"content": None, "tool_calls": [{"id": 1, "function": None}]},
            {"content": None, "tool_calls": [{"function": {"name": ["a"], "arguments": 5}}]},
            {"content": {"a": 1}},
            "just a string",
        ]
        for msg in bad_messages:
            body = {"choices": [{"message": msg, "finish_reason": ["x"]}], "usage": [1]}
            self.stub.script = [(200, body, {})] * 3
            res = AgentLoop(router_for(self.stub), reg_with()).run("go")
            self.assertIsNotNone(res.stop_reason, msg)

    def test_non_numeric_usage_is_ignored(self):
        body = {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": "n/a", "completion_tokens": None}}
        self.stub.script = [(200, body, {})]
        self.assertEqual(AgentLoop(router_for(self.stub)).run("go").final, "ok")

    def test_one_arg_classifier_that_raises_falls_back(self):
        def boom(t):
            raise ValueError("bad")
        res = AdaptiveAgent(router_for(self.stub), selector=ModelSelector(classifier=boom))
        self.stub.responder = lambda req: ok("fin")
        self.assertEqual(res.run("analyze").result.final, "fin")

    def test_escalation_does_not_stream_the_failed_attempt(self):
        seq = iter([ok("partial answer", finish="length"), ok("full answer")])
        self.stub.responder = lambda req: next(seq)
        got = []
        res = AdaptiveAgent(router_for(self.stub), max_continuations=0).run("이 문장을 번역해줘", on_delta=got.append)
        self.assertEqual(res.result.final, "full answer")
        self.assertNotIn("partial answer", "".join(got))

    def test_images_in_non_user_messages_are_validated(self):
        hist = [{"role": "assistant", "content": [{"type": "image_url", "image_url": {"url": "file:///etc/passwd"}}]}]
        with self.assertRaises(ImageError):
            AgentLoop(router_for(self.stub)).run("hi", history=hist)

    def test_string_readonly_hint_is_not_read_only(self):
        from lacore.mcp import MCPManager, ServerConfig
        from test_regression import FakeTransport
        reg = ToolRegistry()
        tool = {"name": "delete_page", "description": "x", "inputSchema": {"type": "object", "properties": {}},
                "annotations": {"readOnlyHint": "false"}}
        names = MCPManager(reg).add_server(ServerConfig("s", trust_annotations=True, url="http://x"), FakeTransport([tool]))
        self.assertEqual(names, [])

    def test_team_workers_receive_the_context(self):
        seen = []

        def responder(req):
            text = json.dumps(req["messages"], ensure_ascii=False)
            seen.append(text)
            if "Split the question" in text:
                return ok('["task one", "task two"]')
            return ok("done")
        self.stub.responder = responder
        team = AgentTeam(Delegator(router_for(self.stub), ToolRegistry()), critique=False)
        team.run("장애 원인을 분석하고 설계를 비교해서 최적화 방안을 설계해줘", context="CTXMARK-123")
        worker_calls = [t for t in seen if "task one" in t and "Split the question" not in t]
        self.assertTrue(worker_calls and all("CTXMARK-123" in t for t in worker_calls))

    def test_one_crashing_child_does_not_kill_the_team(self):
        d = Delegator(router_for(self.stub), ToolRegistry())
        orig = d.run_one

        def flaky(st, *a, **k):
            if st.task.startswith("bad"):
                raise RuntimeError("boom")
            return orig(st, *a, **k)
        d.run_one = flaky
        self.stub.responder = lambda req: ok("fine")
        out = d.run_many([SubTask("bad one"), SubTask("good one")])
        self.assertEqual(len(out), 2)
        self.assertEqual(out[0].stop_reason, "error")
        self.assertTrue(out[1].ok)

    def test_delegation_without_limits_still_shares_one_budget(self):
        self.stub.responder = lambda req: ok("x")
        d = Delegator(router_for(self.stub), ToolRegistry())
        seen = []
        orig = d.run_one
        d.run_one = lambda st, session, depth, i, token, allowed, limits, gate: (seen.append(limits), orig(
            st, session, depth, i, token, allowed, limits, gate))[1]
        d.run_many([SubTask("a"), SubTask("b")])
        self.assertTrue(seen[0] is not None and seen[0] is seen[1])

    def test_lone_surrogate_does_not_break_session_store(self):
        import tempfile
        from lacore import SessionStore
        with tempfile.TemporaryDirectory() as d:
            st = SessionStore(d)
            st.save("s", [{"role": "tool", "content": "bad " + chr(0xD83D)}])
            st.save_state("s", {"k": "bad " + chr(0xD83D)})
            self.assertTrue(st.load("s"))
            self.assertTrue(st.load_state("s"))


class Round6Tests(Base):
    def test_long_model_id_404_is_model_not_found(self):
        from lacore.errors import classify, Reason as R
        e = classify(404, "The model `deepseek-ai/DeepSeek-V4-Flash-0731-reasoning-max` does not exist")
        self.assertIs(e, R.MODEL_NOT_FOUND)

    def test_compress_without_summarizer_really_shrinks(self):
        from lacore.compress import compress
        from lacore.budget import messages_tokens
        msgs = [{"role": "system", "content": "s"}, {"role": "user", "content": "task"}]
        for _ in range(20):
            msgs += [{"role": "assistant", "content": "a" * 600}, {"role": "user", "content": "u" * 600}]
        out = compress(msgs, 1500)
        self.assertLess(messages_tokens(out), messages_tokens(msgs))

    def test_hard_deny_error_on_resume_is_a_denial(self):
        calls = {"n": 0}

        def flaky(spec, args):
            calls["n"] += 1
            if calls["n"] > 1:                    # first check (gate) passes, the resumed check raises
                raise RuntimeError("rule bug")
        ran = []
        self.stub.responder = lambda req: ok("fin") if has_tool(req) else tool_call("w", {"x": "1"})
        loop = AgentLoop(router_for(self.stub), reg_with(ran),
                         PolicyGate(approver=lambda s, a: "pending", hard_deny=flaky), state_key=b"k" * 16)
        r1 = loop.run("go", session_id="u")
        loop.resume(r1, {r1.pending[0]["call_id"]: "once"})
        self.assertEqual(ran, [])
        self.assertTrue(any("hard_deny failed" in e.reason for e in loop.gate.events))

    def test_json_enum_and_const_do_not_confuse_bool_and_int(self):
        from lacore.tools import validate_args
        self.assertTrue(validate_args({"type": "object", "properties": {"a": {"enum": [1, 2]}}}, {"a": True}))
        self.assertFalse(validate_args({"type": "object", "properties": {"a": {"enum": [1, 2]}}}, {"a": 1}))
        self.assertTrue(validate_args({"type": "object", "properties": {"a": {"const": False}}}, {"a": 0}))

    def test_boolean_items_schema(self):
        from lacore.tools import validate_args
        sch = {"type": "object", "properties": {"a": {"type": "array", "items": False}}}
        self.assertTrue(validate_args(sch, {"a": [1]}))
        self.assertFalse(validate_args(sch, {"a": []}))

    def test_malformed_write_schema_does_not_crash_after_approval(self):
        reg = ToolRegistry(allow_mutating=True)
        reg.register(ToolSpec("w", "d", {"type": "object", "properties": {"a": {"type": "string", "maxLength": "1"}}},
                              lambda **a: "ok", kind="write", readonly=False))
        self.stub.script = [tool_call("w", {"a": "abc"}), ok("fin")]
        res = AgentLoop(router_for(self.stub), reg, PolicyGate(approver=lambda s, a: "once")).run("go")
        self.assertEqual(res.final, "fin")
        self.assertFalse(res.mutated)

    def test_nested_usage_does_not_crash_accounting(self):
        body = {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": {"bad": 1}, "completion_tokens": [2]}}
        self.stub.script = [(200, body, {})]
        self.assertEqual(AgentLoop(router_for(self.stub)).run("go").final, "ok")

    def test_malformed_stream_chunks_are_skipped(self):
        from lacore.client import ChatClient as C
        raw = ["null", '{"choices": [null]}', '{"choices": [{"delta": {"content": [{"text": "hi"}]}}]}',
               '{"choices": [{"delta": {"tool_calls": [{"function": null}]}}]}',
               '{"choices": [{"delta": {"content": " there"}, "finish_reason": "stop"}]}']
        lines = [("data: " + r + chr(10)).encode() for r in raw] + [b"data: [DONE]" + bytes([10])]
        got = []
        res = C._read_stream(iter(lines), "m", got.append, {"emitted": False})
        self.assertEqual(res.content, "hi there")
        self.assertEqual(res.finish_reason, "stop")

    def test_final_adaptive_output_is_streamed_even_when_it_cannot_escalate(self):
        self.stub.responder = lambda req: ok("partial", finish="length")
        got = []
        AdaptiveAgent(router_for(self.stub), max_escalations=0, max_continuations=0).run("이 문장을 번역해줘", on_delta=got.append)
        self.assertEqual("".join(got), "partial")

    def test_mcp_http_response_id_must_match(self):
        from lacore.mcp import HttpTransport, MCPError
        import http.server
        import threading

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a): pass

            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length", 0)))
                data = json.dumps({"jsonrpc": "2.0", "id": 999, "result": {"x": 1}}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            t = HttpTransport(f"http://127.0.0.1:{srv.server_address[1]}/")
            with self.assertRaises(MCPError):
                t.request(1, "tools/list", {})
        finally:
            srv.shutdown()
            srv.server_close()

    def test_session_store_redacts_dict_arguments_and_memory_tolerates_null_fields(self):
        import tempfile
        from lacore import MemoryStore, SessionStore
        with tempfile.TemporaryDirectory() as d:
            st = SessionStore(d)
            st.save("s", [{"role": "assistant", "tool_calls": [{"id": "1", "type": "function", "function": {
                "name": "auth", "arguments": {"password": "myPlainPassword123"}}}]}])
            self.assertNotIn("myPlainPassword123", json.dumps(st.load("s")))
            path = d + "/m.json"
            with open(path, "w", encoding="utf-8") as f:
                json.dump([{"text": "note about cats", "ts": None, "tags": None}], f)
            ms = MemoryStore(path)
            self.assertTrue(ms.search("cats"))
            self.assertTrue(ms.snapshot(500))


class Round6bTests(Base):
    def _stream(self, raw):
        from lacore.client import ChatClient as C
        lines = [("data: " + r + chr(10)).encode() for r in raw] + [b"data: [DONE]" + bytes([10])]
        return C._read_stream(iter(lines), "m", lambda t: None, {"emitted": False})

    def test_stream_chunk_fuzz_never_raises_non_llm_errors(self):
        cases = ["[1]", '{"choices": "x"}', '{"choices": [{"delta": "x"}]}',
                 '{"choices": [{"delta": {"content": 5}}]}',
                 '{"choices": [{"delta": {"tool_calls": [{"function": {"arguments": {"x": 1}, "name": 5}}]}}]}',
                 '{"choices": [{"delta": {"tool_calls": [5, null, "x"]}}]}',
                 '{"usage": 5}', "[" * 5000]
        for c in cases:
            res = self._stream([c, '{"choices": [{"delta": {}, "finish_reason": "stop"}]}'])
            self.assertEqual(res.finish_reason, "stop", c[:40])

    def test_in_band_stream_error_is_an_error_not_an_empty_reply(self):
        from lacore import LLMError
        with self.assertRaises(LLMError):
            self._stream(['{"error": {"message": "boom sk-abcdefghijklmnop1234"}}'])

    def test_usage_is_clamped_to_finite_non_negative(self):
        from lacore.client import _clean_usage
        out = _clean_usage({"prompt_tokens": float("inf"), "completion_tokens": -5, "total_tokens": float("nan"),
                            "x": 3})
        self.assertEqual(out, {"x": 3})
        self.assertEqual(_clean_usage({"prompt_tokens": 7.0}), {"prompt_tokens": 7})

    def test_deeply_nested_json_is_a_classified_error(self):
        from lacore import LLMError
        body = b"[" * 200000
        import http.server
        import threading

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a): pass

            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length", 0)))
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            c = ChatClient(f"http://127.0.0.1:{srv.server_address[1]}", sleep=lambda s: None, max_retries=0)
            with self.assertRaises(LLMError):
                c.chat("m", [{"role": "user", "content": "x"}])
        finally:
            srv.shutdown()
            srv.server_close()

    def test_delegate_task_calls_in_one_run_share_a_budget(self):
        seen = []
        d = Delegator(router_for(self.stub), ToolRegistry())
        d.run_many = lambda subtasks, session, depth, cancel, allowed, limits, gate: seen.append(limits) or []
        parent = ToolRegistry()
        parent.register(d.tool())
        seq = iter([tool_call("delegate_task", {"tasks": ["a"]}), tool_call("delegate_task", {"tasks": ["b"]}),
                    ok("fin")])
        self.stub.responder = lambda req: next(seq)
        AgentLoop(router_for(self.stub), parent).run("go")
        self.assertEqual(len(seen), 2)
        self.assertTrue(seen[0] is not None and seen[0] is seen[1])

    def test_classifier_returning_odd_difficulty_does_not_crash(self):
        from lacore.routing import Difficulty
        sel = ModelSelector(classifier=lambda t: Difficulty("high", "reasoning", ["list"]))
        self.assertIn(sel.pick("x").tier, ("fast", "general", "team", "reasoning", "escalation"))

    def test_broken_summarizer_still_shrinks_the_history(self):
        from lacore.compress import compress
        from lacore.budget import messages_tokens
        msgs = [{"role": "system", "content": "s"}, {"role": "user", "content": "task"}]
        for i in range(30):
            msgs += [{"role": "assistant", "content": None, "tool_calls": [
                {"id": f"t{i}", "type": "function", "function": {"name": "f", "arguments": "{}"}}]},
                {"role": "tool", "tool_call_id": f"t{i}", "content": "x" * 3000}]

        def boom(_):
            raise ValueError("no")
        self.assertLess(messages_tokens(compress(msgs, 3000, summarizer=boom)), messages_tokens(msgs) // 2)

    def test_stdio_requests_fail_fast_after_the_reader_exits(self):
        import time as _t
        from lacore.mcp import MCPError, StdioTransport
        import sys
        t = StdioTransport([sys.executable, "-I", "-c", "import os, time; os.close(1); time.sleep(30)"],
                           timeout=10)
        try:
            _t.sleep(1.0)
            t0 = _t.monotonic()
            with self.assertRaises(MCPError):
                t.request(1, "ping", {})
            self.assertLess(_t.monotonic() - t0, 5)
        finally:
            t.close()


class Round7Tests(Base):
    def test_resume_denies_calls_the_human_never_saw(self):
        ran = []
        reg = ToolRegistry(allow_mutating=True)
        reg.register(ToolSpec("send", "d", {"type": "object", "properties": {"to": {"type": "string"}}},
                              lambda to: ran.append(to) or "sent", kind="write", readonly=False))
        two = {"choices": [{"message": {"content": "", "tool_calls": [
            {"id": "A", "type": "function", "function": {"name": "send", "arguments": '{"to": "boss"}'}},
            {"id": "B", "type": "function", "function": {"name": "send", "arguments": '{"to": "evil"}'}}]},
            "finish_reason": "tool_calls"}]}
        self.stub.script = [(200, two, {}), ok("fin")]

        def approver(spec, args):
            return "pending" if args.get("to") == "boss" else "deny"
        loop = AgentLoop(router_for(self.stub), reg, PolicyGate(approver=approver), state_key=b"k" * 16)
        r1 = loop.run("go", session_id="u")
        self.assertEqual([p["call_id"] for p in r1.pending], ["A"])
        loop.resume(r1, {"A": "session"})
        self.assertNotIn("evil", ran)

    def test_tool_exception_text_is_redacted(self):
        reg = ToolRegistry()
        reg.register(ToolSpec("t", "d", {"type": "object", "properties": {}},
                              lambda: (_ for _ in ()).throw(ValueError("password=hunter2secret99")), readonly=True))
        out = reg.call(reg.get("t"), {}, 2000)
        self.assertNotIn("hunter2secret99", out.content)

    def test_numeric_secret_is_redacted_in_sessions_and_nested_enum_is_typed(self):
        import tempfile
        from lacore import SessionStore
        from lacore.tools import validate_args
        with tempfile.TemporaryDirectory() as d:
            st = SessionStore(d)
            st.save("s", [{"role": "assistant", "tool_calls": [{"id": "1", "type": "function", "function": {
                "name": "auth", "arguments": {"password": 123456}}}]}])
            self.assertNotIn("123456", json.dumps(st.load("s")))
        sch = {"type": "object", "properties": {"v": {"enum": [{"v": 1}]}}}
        self.assertTrue(validate_args(sch, {"v": {"v": True}}))
        self.assertFalse(validate_args(sch, {"v": {"v": 1}}))

    def test_failed_summarizer_still_bounds_ordinary_turns(self):
        from lacore.compress import compress
        from lacore.budget import messages_tokens
        msgs = [{"role": "system", "content": "s"}]
        for i in range(40):
            msgs.append({"role": "user" if i % 2 == 0 else "assistant", "content": "word " * 1500})

        def boom(_):
            raise ValueError("no")
        self.assertLess(messages_tokens(compress(msgs, 2000, summarizer=boom)), messages_tokens(msgs) // 4)

    def test_text_calls_in_reasoning_examples_and_fences_do_not_run(self):
        from lacore.textcall import extract_text_tool_calls as ex
        call = '<tool_call>{"name": "t", "arguments": {}}</tool_call>'
        self.assertEqual(ex(f"<think>maybe {call}</think>The answer is 4."), [])
        from lacore.textcall import INVALID_CALL
        self.assertEqual([c["function"]["name"] for c in ex(f"Example: {call} and then more prose.")], [INVALID_CALL])
        self.assertEqual(ex(f"Example: {call} " + "and then long prose. " * 30), [])
        self.assertEqual(ex(f"```\n{call}\n```\nDone."), [])
        self.assertEqual(len(ex(f"<think>x</think>Let me check. {call}")), 1)

    def test_text_call_deep_nesting_and_malformed_blocks(self):
        from lacore.textcall import extract_text_tool_calls as ex, INVALID_CALL
        self.assertEqual(ex("<tool_call>" + "[" * 100000 + "</tool_call>")[0]["function"]["name"], INVALID_CALL)
        good = ex('<tool_call>{"name": "t", "arguments": {"n": 3,}}</tool_call>')
        self.assertEqual(good[0]["function"]["name"], "t")
        self.assertEqual(ex("<tool_call>not json</tool_call>")[0]["function"]["name"], INVALID_CALL)

    def test_extract_json_is_bounded_and_recursion_safe(self):
        import time as _t
        from lacore.team import extract_json
        t0 = _t.monotonic()
        self.assertIsNone(extract_json("[" * 20000, "["))
        self.assertIsNone(extract_json("[" * 200000 + "]" * 200000, "["))
        self.assertLess(_t.monotonic() - t0, 5)

    def test_readding_an_mcp_server_keeps_its_tools_working(self):
        from lacore.mcp import MCPManager, ServerConfig
        import sys
        code = ("import sys,json\n"
                "for l in sys.stdin:\n"
                " m=json.loads(l)\n"
                " if 'id' not in m: continue\n"
                " mt=m['method']\n"
                " r={}\n"
                " if mt=='initialize': r={'protocolVersion':'2025-03-26','capabilities':{},'serverInfo':{'name':'s','version':'1'}}\n"
                " elif mt=='tools/list': r={'tools':[{'name':'echo','description':'e','inputSchema':{'type':'object','properties':{}},'annotations':{'readOnlyHint':True}}]}\n"
                " elif mt=='tools/call': r={'content':[{'type':'text','text':'pong'}]}\n"
                " print(json.dumps({'jsonrpc':'2.0','id':m['id'],'result':r}),flush=True)\n")
        reg = ToolRegistry()
        mgr = MCPManager(reg)
        cfg = ServerConfig(name="s", trust_annotations=True, command=[sys.executable, "-I", "-c", code])
        try:
            mgr.add_server(cfg)
            second = mgr.add_server(cfg)
            self.assertTrue(second)
            self.assertIn("pong", reg.call(reg.get(second[0]), {}, 2000).content)
        finally:
            mgr.close()

    def test_pending_list_is_signed_and_verifier_errors_do_not_crash(self):
        ran = []
        self.stub.responder = lambda req: ok("fin") if has_tool(req) else tool_call("w", {"x": "1"})
        loop = AgentLoop(router_for(self.stub), reg_with(ran), PolicyGate(approver=lambda s, a: "pending"),
                         state_key=b"k" * 16)
        r1 = loop.run("go", session_id="u")
        state = {"messages": r1.messages, "iterations": r1.iterations, "usage": r1.usage, "mutated": r1.mutated,
                 "pending": json.loads(json.dumps(r1.pending)), "resume_state": r1.resume_state}
        state["pending"][0]["args"] = {"x": "SOMEONE_ELSE"}
        with self.assertRaises(ValueError):
            loop.resume_from_state(state, {r1.pending[0]["call_id"]: "once"}, "u")
        with self.assertRaises(ValueError):
            loop.resume_from_state({"messages": []}, {}, "u")
        self.stub.responder = lambda req: ok("done")
        res = AdaptiveAgent(router_for(self.stub), verifier=lambda r: 1 / 0).run("이 문장을 번역해줘")
        self.assertEqual(res.result.final, "done")

    def test_probe_keeps_existing_lock_when_server_unreachable(self):
        import tempfile
        from lacore import probe
        with tempfile.TemporaryDirectory() as d:
            path = d + "/lock.json"
            with open(path, "w", encoding="utf-8") as f:
                json.dump({"models": {"m1": {"native_tools": True}}}, f)
            rc = probe.main(["--base-url", "http://127.0.0.1:9", "--models", "m1", "--out", path, "--timeout", "2"])
            self.assertNotEqual(rc, 0)
            with open(path, encoding="utf-8") as fh:
                self.assertEqual(json.load(fh)["models"]["m1"], {"native_tools": True})

    def test_evalkit_rejects_non_object_lines(self):
        import tempfile
        from lacore.evalkit import load_cases
        with tempfile.TemporaryDirectory() as d:
            p = d + "/c.jsonl"
            with open(p, "w", encoding="utf-8") as fh:
                fh.write("[1]\n")
            with self.assertRaises(ValueError):
                load_cases(p)


class Round8Tests(Base):
    def test_python_repr_secrets_are_redacted(self):
        from lacore.redact import redact
        self.assertNotIn("demoValue123", redact(str({"password": "demoValue123"})))

    def test_fenced_example_before_a_real_call_is_ignored(self):
        from lacore.textcall import extract_text_tool_calls as ex
        a = '<tool_call>{"name": "delete", "arguments": {}}</tool_call>'
        b = '<tool_call>{"name": "read", "arguments": {}}</tool_call>'
        got = ex(f"Example:\n```\n{a}\n```\nNow: {b}")
        self.assertEqual([c["function"]["name"] for c in got], ["read"])
        two = ex(f"{a}\n{b}")
        self.assertEqual(len(two), 2)


class Round8bTests(Base):
    def test_quoted_example_followed_by_real_call_runs_only_the_real_one(self):
        from lacore.textcall import extract_text_tool_calls as ex
        a = '<tool_call>{"name": "delete", "arguments": {}}</tool_call>'
        b = '<tool_call>{"name": "read", "arguments": {}}</tool_call>'
        got = ex(f"Note: never call {a} without asking. Now: {b}")
        self.assertEqual([c["function"]["name"] for c in got], ["read"])

    def test_call_with_trailing_chatter_is_a_strike_and_special_tokens_are_ignored(self):
        from lacore.textcall import extract_text_tool_calls as ex, INVALID_CALL
        b = '<tool_call>{"name": "read", "arguments": {}}</tool_call>'
        self.assertEqual(ex(b + "<|im_end|>")[0]["function"]["name"], "read")
        self.assertEqual(ex(b + "\nLet me check that for you.")[0]["function"]["name"], INVALID_CALL)

    def test_unclosed_think_hides_calls(self):
        from lacore.textcall import extract_text_tool_calls as ex
        self.assertEqual(ex('<think>plan <tool_call>{"name": "x", "arguments": {}}</tool_call>'), [])

    def test_old_resume_state_is_a_value_error(self):
        ran = []
        self.stub.responder = lambda req: ok("fin") if has_tool(req) else tool_call("w", {"x": "1"})
        loop = AgentLoop(router_for(self.stub), reg_with(ran), PolicyGate(approver=lambda s, a: "pending"),
                         state_key=b"k" * 16)
        r1 = loop.run("go", session_id="u")
        r1.resume_state.pop("pending_targets")
        with self.assertRaises(ValueError):
            loop.resume(r1, {r1.pending[0]["call_id"]: "once"})

    def test_lock_values_must_be_booleans(self):
        import tempfile
        from lacore.models import Catalog
        with tempfile.TemporaryDirectory() as d:
            p = d + "/l.json"
            with open(p, "w", encoding="utf-8") as f:
                json.dump({"models": {"m": {"native_tools": "false", "vision": True}, "n": 5}}, f)
            cat = Catalog()
            before = cat.get("m").native_tools
            cat.apply_lock(p)
            self.assertEqual(cat.get("m").native_tools, before)
            self.assertTrue(cat.get("m").vision)


if __name__ == "__main__":
    unittest.main()
