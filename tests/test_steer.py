"""Steering (G4): what a person sends while a task is running goes into the next model request, and what cannot be placed is
handed on as the next turn, never lost. Real AgentLoop / GoalLoop / TaskAgent / Gateway; only the model is scripted."""
import json
import threading
import time
import unittest

from _review_fakes import ROLES, Scripted, reply
from lacore import PolicyGate, ToolRegistry, ToolSpec
from lacore.client import Router
from lacore.gateway import Gateway, Reply
from lacore.goal import GoalLoop
from lacore.loop import STEER_HEADER, STEER_MAX_CHARS, AgentLoop
from lacore.taskbot import TaskAgent
from test_taskbot import Base, Model, OWNER, dm, verdict


def tool_call(name="probe"):
    return {"id": "c1", "type": "function", "function": {"name": name, "arguments": "{}"}}


def registry():
    reg = ToolRegistry()
    reg.register(ToolSpec("probe", "Look at the host.", {"type": "object", "properties": {}}, lambda: "host is fine",
                          readonly=True, kind="read"))
    return reg


def alternates(messages):
    """No two user messages in a row, and every tool result follows the assistant message that asked for it."""
    roles = [m.get("role") for m in messages if m.get("role") != "system"]
    return all(not (a == "user" and b == "user") for a, b in zip(roles, roles[1:]))


def wait_until(fn, seconds=20.0):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if fn():
            return True
        time.sleep(0.02)
    return False


class InTheLoop(unittest.TestCase):
    def run_loop(self, inbox, steps):
        seen = []

        def model(name, messages, tools, **_):
            seen.append([dict(m) for m in messages])
            return steps.pop(0)(messages) if len(steps) > 1 else steps[0](messages)
        loop = AgentLoop(Router(Scripted(model), role_map=ROLES, cooldown_base=0.0), registry(), PolicyGate(), inbox=inbox)
        return loop.run("check the host", session_id="s1"), seen

    def test_a_message_sent_meanwhile_is_in_the_next_request_after_the_tool_result(self):
        pending = [[], ["use the second server"]]
        asked = []

        def inbox(session):
            asked.append(session)
            return pending.pop(0) if pending else []
        res, seen = self.run_loop(inbox, [lambda m: reply(None, [tool_call()], "tool_calls"), lambda m: reply("done")])
        self.assertEqual(res.final, "done")
        self.assertEqual(asked[:2], ["s1", "s1"])
        first, second = seen[0], seen[1]
        self.assertNotIn(STEER_HEADER, json.dumps(first))
        self.assertEqual(second[-1]["role"], "user")                       # after the tool result: a new user message
        self.assertIn(STEER_HEADER, second[-1]["content"])
        self.assertIn("use the second server", second[-1]["content"])
        self.assertEqual(second[-2]["role"], "tool")
        self.assertTrue(alternates(second))

    def test_when_the_last_message_is_the_users_the_text_is_joined_to_it(self):
        res, seen = self.run_loop(lambda s: ["actually, only the first server"], [lambda m: reply("ok")])
        msgs = seen[0]
        users = [m for m in msgs if m["role"] == "user"]
        self.assertEqual(len(users), 1)                                    # not two user turns in a row
        self.assertIn("check the host", users[0]["content"])
        self.assertIn("only the first server", users[0]["content"])
        self.assertTrue(alternates(msgs))

    def test_a_long_message_is_cut_and_a_failing_inbox_does_not_stop_the_run(self):
        res, seen = self.run_loop(lambda s: ["x" * (STEER_MAX_CHARS + 500)], [lambda m: reply("ok")])
        text = [m for m in seen[0] if m["role"] == "user"][0]["content"]
        self.assertIn("[cut]", text)
        self.assertLess(len(text), STEER_MAX_CHARS + 1000)

        def broken(session):
            raise RuntimeError("inbox down")
        res, seen = self.run_loop(broken, [lambda m: reply("fine")])
        self.assertEqual(res.final, "fine")

    def test_a_message_the_model_already_answered_is_not_handed_back_when_a_later_request_fails(self):
        from lacore.errors import LLMError, Reason
        pending, given_back, step = [["use the second server"], []], [], []

        def inbox(session):
            return pending.pop(0) if pending else []

        def model(name, messages, tools, **_):
            step.append(1)
            if len(step) == 1:
                return reply(None, [tool_call()], "tool_calls")              # request 1 carries the message and works
            raise LLMError(Reason.AUTH, "bad key")                            # request 2 fails, with nothing new from the inbox
        loop = AgentLoop(Router(Scripted(model), role_map=ROLES, cooldown_base=0.0), registry(), PolicyGate(), inbox=inbox,
                         on_unseen=lambda session, texts: given_back.append(texts))
        res = loop.run("check the host", session_id="s1")
        self.assertEqual(res.stop_reason, "error")
        self.assertEqual(given_back, [])                                      # the model answered request 1, which carried it

    def test_blank_messages_add_nothing(self):
        res, seen = self.run_loop(lambda s: ["", "   "], [lambda m: reply("ok")])
        self.assertNotIn(STEER_HEADER, json.dumps(seen[0]))

    def test_without_an_inbox_the_request_is_unchanged(self):
        res, seen = self.run_loop(None, [lambda m: reply("ok")])
        self.assertNotIn(STEER_HEADER, json.dumps(seen[0]))


class Steered(Base):
    def setUp(self):
        super().setUp()
        self.entered, self.go = threading.Event(), threading.Event()
        self.requests = []

    def build_live(self, model, steer=True, busy="steer", registry_=None):
        router = Router(Scripted(model), role_map=ROLES, cooldown_base=0.0)
        goals = GoalLoop(router, registry_ or ToolRegistry(), PolicyGate(), max_turns=3, state_key=b"k" * 16)
        agent = TaskAgent(goals, self.d.name, clock=self.clock, steer=steer)
        gw = Gateway(agent, lambda c, t, th, r: self.sent.append(t), owners={"telegram": {OWNER}}, run_inline=False,
                     busy=busy, owner_notice=lambda s, t: None)
        return agent, gw

    def blocking_worker(self, then):
        """First worker call: announce, wait for the test, then do `then`."""
        def step(messages):
            self.requests.append([dict(m) for m in messages])
            if len(self.requests) == 1:
                self.entered.set()
                self.go.wait(20)
            return then(messages, len(self.requests))
        return step

    def finished(self, count=1):
        return wait_until(lambda: sum(1 for s in self.sent if s.startswith("[완료]")) >= count)

    def test_a_message_sent_during_a_task_reaches_its_next_request(self):
        def then(messages, n):
            if n == 1:
                return reply(None, [tool_call()], "tool_calls")
            return reply("both servers checked")
        m = Model([self.blocking_worker(then)], [verdict("done", "ok")])
        agent, gw = self.build_live(m, registry_=registry())
        self.assertEqual(gw.handle(dm("check the host")), "started")
        self.assertTrue(self.entered.wait(10))
        self.assertEqual(gw.handle(dm("also check db03")), "steered")
        self.assertIn(gw.texts["busy_steered"], self.sent)
        self.go.set()
        self.assertTrue(self.finished(), self.sent)
        second = self.requests[1]
        self.assertTrue(any("also check db03" in str(x.get("content")) and STEER_HEADER in str(x.get("content"))
                            for x in second), second)
        self.assertTrue(alternates(second))
        self.assertEqual(len([s for s in self.sent if s.startswith("[완료]")]), 1)    # one task, not a second one

    def test_a_message_the_task_never_saw_becomes_the_next_turn(self):
        def then(messages, n):
            return reply("first answer" if n == 1 else "second answer")
        m = Model([self.blocking_worker(then)], [verdict("done", "ok")])
        agent, gw = self.build_live(m)
        gw.handle(dm("first job"))
        self.assertTrue(self.entered.wait(10))
        self.assertEqual(gw.handle(dm("also this other thing")), "steered")      # accepted while the only request runs
        self.go.set()
        self.assertTrue(self.finished(2), self.sent)                              # the unseen message was run, not dropped
        self.assertTrue(any("also this other thing" in str(x.get("content")) for x in self.requests[-1]))
        self.assertFalse(agent.steer("telegram:dm:100", "too late, nothing runs"))     # the turn is over: not accepted

    def test_without_steer_enabled_the_message_waits_in_the_queue_as_before(self):
        m = Model([self.blocking_worker(lambda messages, n: reply(f"answer {n}"))], [verdict("done", "ok")])
        agent, gw = self.build_live(m, steer=False)
        gw.handle(dm("first job"))
        self.assertTrue(self.entered.wait(10))
        self.assertEqual(gw.handle(dm("second thing")), "queued")
        self.assertIn(gw.texts["busy_queued"], self.sent)
        self.go.set()
        self.assertTrue(self.finished(2), self.sent)

    def test_an_agent_without_steer_gets_the_queue(self):
        entered, go, calls = threading.Event(), threading.Event(), []

        class Plain:
            def turn(self, key, text, cancel):
                calls.append(text)
                if len(calls) == 1:
                    entered.set()
                    go.wait(20)
                return Reply(f"answer to {text}")
        sent = []
        gw = Gateway(Plain(), lambda c, t, th, r: sent.append(t), owners={"telegram": {OWNER}}, busy="steer")
        gw.handle(dm("one"))
        self.assertTrue(entered.wait(10))
        self.assertEqual(gw.handle(dm("two")), "queued")
        go.set()
        self.assertTrue(wait_until(lambda: calls == ["one", "two"]), calls)

    def test_steer_is_refused_when_nothing_runs_or_too_much_is_waiting(self):
        agent, gw = self.build_live(Model(["x"], [verdict("done", "ok")]))
        self.assertFalse(agent.steer("telegram:dm:100", "nothing is running"))
        self.assertEqual(agent.take_steered("telegram:dm:100"), [])
        with agent._lock:
            agent._turning.add("k")
        self.assertTrue(all(agent.steer("k", f"m{i}") for i in range(20)))
        self.assertFalse(agent.steer("k", "one too many"))
        self.assertEqual(len(agent.take_steered("k")), 20)
        self.assertEqual(agent.take_steered("k"), [])

    def test_a_message_read_for_a_request_that_then_fails_is_not_lost(self):
        from lacore.errors import LLMError, Reason
        left = [4]                                                            # enough failures in a row to end one attempt

        def then(messages, n):
            if n == 1:
                return reply(None, [tool_call()], "tool_calls")
            if left[0] > 0:
                left[0] -= 1
                raise LLMError(Reason.NETWORK, "model server unreachable")      # the requests that carried the message fail
            return reply("done after the retry")
        m = Model([self.blocking_worker(then)], [verdict("done", "ok")])
        agent, gw = self.build_live(m, registry_=registry())
        gw.handle(dm("check the host"))
        self.assertTrue(self.entered.wait(10))
        self.assertEqual(gw.handle(dm("also check db03")), "steered")
        self.go.set()
        self.assertTrue(self.finished(), self.sent)                             # the next round of the same task got there
        failed_requests = [r for r in self.requests[1:] if not any("done after the retry" in str(x.get("content")) for x in r)]
        self.assertGreaterEqual(len(self.requests), 4)                          # several requests failed before one worked
        last = [str(x.get("content")) for x in self.requests[-1]]
        self.assertEqual(sum("also check db03" in c for c in last), 1)         # after the failures the model still gets it, once

    def test_a_steer_that_raises_falls_back_to_the_queue(self):
        m = Model([self.blocking_worker(lambda messages, n: reply(f"answer {n}"))], [verdict("done", "ok")])
        agent, gw = self.build_live(m)
        agent.steer = lambda key, text: (_ for _ in ()).throw(RuntimeError("boom"))
        gw.handle(dm("first job"))
        self.assertTrue(self.entered.wait(10))
        self.assertEqual(gw.handle(dm("second thing")), "queued")
        self.go.set()
        self.assertTrue(self.finished(2), self.sent)

    def test_an_approval_decision_counts_as_a_running_turn_for_steering(self):
        agent, gw = self.build_live(Model(["x"], [verdict("done", "ok")]))
        inside = []
        agent._decide = lambda key, approve, cancel: inside.append(key in agent._turning)
        agent.decide("k", True, None)
        self.assertEqual(inside, [True])
        self.assertNotIn("k", agent._turning)

    def test_the_busy_mode_is_validated(self):
        with self.assertRaises(ValueError):
            Gateway(object(), lambda *a: None, owners={}, busy="shout")


if __name__ == "__main__":
    unittest.main()
