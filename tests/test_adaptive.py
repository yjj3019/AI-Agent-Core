import json
import threading
import time
import unittest

import test_core  # noqa: F401  (sets up sys.path)
from test_core import Stub

from lacore import (AdaptiveAgent, AdaptiveLimiter, AgentLoop, AgentTeam, ChatClient, Delegator, ModelSelector,
                    PolicyGate, Reason, Router, SubTask, ToolRegistry, ToolSpec, assess)
from lacore.routing import TIERS
from lacore.team import extract_json

ROLE_MAP = {"fast": ("m-fast",), "general": ("m-gen",), "team": ("m-team",), "reasoning": ("m-reason",),
            "escalation": ("m-esc",), "review": ("m-rev",), "subagent": ("m-gen",)}
HARD = "장애 원인을 분석하고 설계를 비교해서 최적화 방안을 설계해줘"
EASY = "이 문장을 번역해줘"


def ok(text, finish="stop"):
    return 200, {"choices": [{"message": {"content": text}, "finish_reason": finish}],
                 "usage": {"prompt_tokens": 5, "completion_tokens": 2}}, {}


def tool_call(name, args):
    return 200, {"choices": [{"message": {"content": None, "tool_calls": [
        {"id": "c1", "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}]},
        "finish_reason": "tool_calls"}], "usage": {}}, {}


def sys_of(req):
    return next((m["content"] for m in req["messages"] if m["role"] == "system"), "")


def user_of(req):
    return next((m["content"] for m in reversed(req["messages"]) if m["role"] == "user"), "")


class Base(unittest.TestCase):
    def setUp(self):
        self.stub = Stub()
        self.router = Router(ChatClient(self.stub.url, sleep=lambda s: None, max_retries=0), role_map=ROLE_MAP)
        self.models = []
        self._lock = threading.Lock()
        self.active = self.peak = 0

    def tearDown(self):
        self.stub.close()

    def track(self, req, delay=0.0):
        with self._lock:
            self.models.append(req["model"])
            self.active += 1
            self.peak = max(self.peak, self.active)
        time.sleep(delay)
        with self._lock:
            self.active -= 1


class DifficultyTests(unittest.TestCase):
    def test_tiers_from_text(self):
        self.assertEqual(assess(EASY).tier, "fast")
        self.assertEqual(assess(HARD).tier, "reasoning")
        self.assertIn(assess("서버 상태를 확인하고 로그를 요약해줘").tier, ("fast", "general"))

    def test_hint_overrides_and_selector_clamps(self):
        self.assertEqual(assess(EASY, hint="team").tier, "team")
        sel = ModelSelector(max_tier="general")
        self.assertEqual(sel.pick(HARD).tier, "general")
        self.assertEqual(ModelSelector(min_tier="team").pick(EASY).tier, "team")

    def test_up_down_bounds(self):
        self.assertEqual(ModelSelector().up("escalation"), "escalation")
        self.assertEqual(ModelSelector.down("fast"), "fast")
        self.assertEqual(ModelSelector().up("fast"), "general")
        self.assertEqual(ModelSelector(retry_ceiling="general").up("general"), "general")

    def test_initial_tier_is_never_escalation(self):
        self.assertNotEqual(assess(HARD * 20).tier, "escalation")
        self.assertIn("escalation", TIERS)


class AdaptiveAgentTests(Base):
    def test_easy_goes_cheap_hard_goes_strong(self):
        self.stub.responder = lambda req: (self.track(req), ok("fine"))[1]
        AdaptiveAgent(self.router).run(EASY)
        AdaptiveAgent(self.router).run(HARD)
        self.assertEqual(self.models, ["m-fast", "m-reason"])

    def test_attached_file_text_does_not_raise_the_difficulty(self):
        self.stub.responder = lambda req: (self.track(req), ok("fine"))[1]
        log = chr(10).join("DEBUG trace stack error analysis root cause investigate" for _ in range(40))
        AdaptiveAgent(self.router).run("로그 요약해줘" + chr(10) + f'<attachment name="app.log">{log}</attachment>')
        self.assertEqual(self.models, ["m-fast"])                                    # it started on the reasoning tier before

    def test_escalates_when_cheap_model_returns_nothing(self):
        self.stub.responder = lambda req: (self.track(req), ok("" if req["model"] == "m-fast" else "good"))[1]
        r = AdaptiveAgent(self.router).run(EASY)
        self.assertEqual(r.tiers, ["fast", "general"])
        self.assertEqual(r.result.final, "good")
        self.assertIn("fast -> general", r.reasons[1])
        self.assertEqual(r.usage["calls"], 3)       # 2 empty attempts on fast + 1 on general

    def test_verifier_rejection_escalates_and_is_bounded(self):
        self.stub.responder = lambda req: (self.track(req), ok("bad"))[1]
        r = AdaptiveAgent(self.router, verifier=lambda res: False, max_escalations=2).run(EASY)
        self.assertEqual(r.tiers, ["fast", "general", "team"])

    def test_auth_error_does_not_escalate(self):
        self.stub.responder = lambda req: (self.track(req), (401, {"error": "no"}, {}))[1]
        r = AdaptiveAgent(self.router).run(EASY)
        self.assertEqual(r.tiers, ["fast"])
        self.assertIs(r.result.error_reason, Reason.AUTH)

    def test_parallel_tool_calls_run_concurrently_and_keep_order(self):
        reg = ToolRegistry()
        reg.register(ToolSpec("slow", "s", {"type": "object", "properties": {"i": {"type": "integer"}},
                                            "required": ["i"]}, fn=lambda i: (time.sleep(0.2), f"r{i}")[1]))
        calls = [{"id": f"c{i}", "type": "function", "function": {"name": "slow", "arguments": json.dumps({"i": i})}}
                 for i in range(3)]
        n = {"v": 0}

        def responder(req):
            n["v"] += 1
            if n["v"] == 1:
                return 200, {"choices": [{"message": {"content": None, "tool_calls": calls},
                                          "finish_reason": "tool_calls"}], "usage": {}}, {}
            return ok("done")
        self.stub.responder = responder
        t0 = time.monotonic()
        r = AgentLoop(self.router, reg, parallel_tools=3).run("x")
        self.assertLess(time.monotonic() - t0, 0.5)               # sequential would be >= 0.6
        tool_msgs = [m["content"] for m in r.messages if m["role"] == "tool"]
        self.assertEqual(tool_msgs, ["r0", "r1", "r2"])


class DelegatorTests(Base):
    def test_parallel_fanout_preserves_order_and_overlaps(self):
        def responder(req):
            self.track(req, 0.2)
            return ok("ans:" + user_of(req))
        self.stub.responder = responder
        d = Delegator(self.router, max_concurrent=4)
        t0 = time.monotonic()
        res = d.run_many([SubTask(f"item {i}") for i in range(4)])
        self.assertLess(time.monotonic() - t0, 0.7)            # sequential would be >= 0.8
        self.assertGreaterEqual(self.peak, 3)
        self.assertEqual([r.final for r in res], [f"ans:item {i}" for i in range(4)])

    def test_each_subtask_gets_its_own_tier_capped(self):
        self.stub.responder = lambda req: (self.track(req), ok("x"))[1]
        d = Delegator(self.router, max_concurrent=1, child_max_tier="general")
        res = d.run_many([SubTask(EASY), SubTask(HARD), SubTask(EASY, hint="escalation")])
        self.assertEqual([r.tiers[0] for r in res], ["fast", "general", "general"])

    def test_limiter_aimd(self):
        lim = AdaptiveLimiter(initial=4, maximum=6)
        lim.acquire()
        lim.release(overloaded=True)
        self.assertEqual(lim.limit, 2)
        for _ in range(2):
            lim.acquire()
            lim.release()
        self.assertEqual(lim.limit, 3)

    def test_overload_in_child_shrinks_concurrency(self):
        self.stub.responder = lambda req: (429, {"error": "busy"}, {})
        d = Delegator(self.router, max_concurrent=4)
        d.run_many([SubTask("a")])
        self.assertEqual(d.limiter.limit, 2)

    def test_children_are_read_only_leaves(self):
        reg = ToolRegistry(allow_mutating=True)
        reg.register(ToolSpec("look", "l", {"type": "object", "properties": {}}, fn=lambda: "seen"))
        reg.register(ToolSpec("wipe", "w", {"type": "object", "properties": {}}, fn=lambda: "gone",
                              readonly=False, kind="delete"))
        d = Delegator(self.router, reg, max_depth=1)
        child = d._child_registry(SubTask("t"), 0, "s")
        self.assertEqual(child.names(), ["look"])                # no mutating tool, no delegate at max depth
        d2 = Delegator(self.router, reg, max_depth=2)
        self.assertEqual(d2._child_registry(SubTask("t"), 0, "s").names(), ["look", "delegate_task"])
        self.assertEqual(d2._child_registry(SubTask("t"), 1, "s").names(), ["look"])
        self.assertEqual(d._child_registry(SubTask("t", tools=("nope",)), 0, "s").names(), [])

    def test_deadline_cancels_unstarted_work(self):
        self.stub.responder = lambda req: (self.track(req, 0.3), ok("x"))[1]
        d = Delegator(self.router, max_concurrent=1, deadline_s=0.1)
        res = d.run_many([SubTask("a"), SubTask("b"), SubTask("c")])
        self.assertEqual(res[0].stop_reason, "done")
        self.assertEqual([r.stop_reason for r in res[1:]], ["cancelled", "cancelled"])

    def test_model_can_delegate_via_tool(self):
        def responder(req):
            self.track(req)
            if req["messages"][-1]["role"] == "tool":
                return ok("synthesized: " + req["messages"][-1]["content"].replace("\n", " ")[:400])
            if "PARENT" in user_of(req):
                return tool_call("delegate_task", {"tasks": ["probe one", "probe two"]})
            return ok("child saw " + user_of(req))
        self.stub.responder = responder
        d = Delegator(self.router, max_concurrent=2)
        reg = ToolRegistry()
        reg.register(d.tool())
        r = AgentLoop(self.router, reg, role="team").run("PARENT please fan out")
        self.assertIn("child saw probe one", r.final)
        self.assertIn("child saw probe two", r.final)


class TeamTests(Base):
    def team_responder(self, critic_ok=False, child_status=200):
        def responder(req):
            self.track(req)
            s = sys_of(req)
            if "independent investigation tasks" in s:
                return ok('Sure! Plan: ["check metrics", "check logs", "  "] done.')
            if "Reply with JSON only" in s:
                return ok(json.dumps({"ok": True}) if critic_ok else '{"ok": false, "issues": ["no source"]}')
            if "Answer the question using ONLY" in s:
                return ok("revised answer" if "Fix these problems" in user_of(req) else "first draft")
            return (child_status, {"error": "x"}, {}) if child_status != 200 else ok("found " + user_of(req))
        return responder

    def test_full_team_flow_with_revision(self):
        self.stub.responder = self.team_responder()
        team = AgentTeam(Delegator(self.router, max_concurrent=2), router=self.router)
        r = team.run(HARD)
        self.assertEqual((r.mode, r.final, r.revised), ("team", "revised answer", True))
        self.assertEqual(r.plan, ["check metrics", "check logs"])
        self.assertEqual([f.final for f in r.findings], ["found check metrics", "found check logs"])
        self.assertIn("m-team", self.models)       # planner
        self.assertIn("m-rev", self.models)        # critic
        self.assertIn("m-fast", self.models)       # cheap workers
        self.assertGreater(r.usage["calls"], 4)

    def test_critique_ok_keeps_draft(self):
        self.stub.responder = self.team_responder(critic_ok=True)
        r = AgentTeam(Delegator(self.router), router=self.router).run(HARD)
        self.assertEqual((r.final, r.revised), ("first draft", False))

    def test_trivial_question_skips_team(self):
        self.stub.responder = self.team_responder()
        r = AgentTeam(Delegator(self.router), router=self.router).run(EASY)
        self.assertEqual(r.mode, "solo")
        self.assertEqual(self.models, ["m-fast"])

    def test_all_workers_failing_degrades_without_synthesis(self):
        self.stub.responder = self.team_responder(child_status=401)
        r = AgentTeam(Delegator(self.router), router=self.router).run(HARD)
        self.assertEqual(r.mode, "degraded")
        self.assertNotIn("m-reason", self.models)

    def test_unusable_plan_falls_back_to_single_task(self):
        def responder(req):
            self.track(req)
            if "independent investigation tasks" in sys_of(req):
                return ok("I cannot plan this")
            return ok("answer")
        self.stub.responder = responder
        r = AgentTeam(Delegator(self.router), router=self.router, critique=False).run(HARD)
        self.assertEqual(r.plan, [HARD])
        self.assertIn("planner output unusable", " ".join(r.notes))

    def test_extract_json(self):
        self.assertEqual(extract_json('x ["a", "b"] y', "["), ["a", "b"])
        self.assertEqual(extract_json('no json', "["), None)
        self.assertEqual(extract_json('pre {"ok": false, "issues": ["a"]} post', "{")["ok"], False)


if __name__ == "__main__":
    unittest.main()
