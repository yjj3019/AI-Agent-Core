"""Approving a tool call in a messenger: the owner sees all of what will run, decides call by call, and an expired question
is asked again instead of ending the task."""
import re
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from _review_fakes import ROLES, Scripted, reply
from lacore import AgentLoop, PolicyGate, SessionStore, ToolRegistry, ToolSpec
from lacore.client import Router
from lacore.gateway import Gateway, LoopAgent, Reply
from test_gateway import dm
from test_taskbot import KEY, Base, Model, verdict

_REF = re.compile(r"\[([0-9a-f]{6})\]")
NOTHING_PENDING = "승인 대기 중인 작업이 없습니다."


def calls(*args):
    import json
    return [{"id": f"c{i}", "type": "function", "function": {"name": "run", "arguments": json.dumps(a)}}
            for i, a in enumerate(args, 1)]


def registry(ran):
    reg = ToolRegistry(allow_mutating=True)
    props = {"host": {"type": "string"}, "cmd": {"type": "string"}, "path": {"type": "string"},
             "password": {"type": "string"}, "step": {"type": "integer"}}
    reg.register(ToolSpec("run", "run a command", {"type": "object", "properties": props},
                          lambda **a: (ran.append(a), "ok")[1], kind="exec", readonly=False))
    return reg


def gate():
    return PolicyGate(approver=lambda s, a: "pending")


def later(seconds=7200):
    real = time.time
    return mock.patch("lacore.loop.time.time", lambda: real() + seconds)


class Task(Base):
    """TaskAgent behind the gateway."""

    def ask(self, *args, verdicts=None):
        self.ran = []

        def work(messages):
            return reply("finished") if messages[-1].get("role") == "tool" else reply(None, calls(*args), "tool_calls")
        self.model = Model([work], verdicts or [verdict("done", "shown")])
        self.agent, self.gw = self.build(self.model, registry=registry(self.ran), gate=gate())
        self.gw.handle(dm("do it"))

    def say(self, text):
        n = len(self.sent)
        self.gw.handle(dm(text))
        return "\n".join(self.sent[n:])

    def refs(self):
        return _REF.findall("\n".join(self.sent))


class Shown(Task):
    def test_long_arguments_are_shown_whole(self):
        self.ask({"cmd": "echo " + "a" * 9000 + " END-OF-COMMAND"})
        text = "".join(self.sent)
        self.assertIn("END-OF-COMMAND", text)
        self.assertEqual(text.count("a" * 100) >= 80, True)

    def test_characters_that_cannot_be_seen_are_made_visible(self):
        hidden = "\u200b\u202e\u2028\x85\x7f\u00a0\u3164\ufeff\U000e0041\ufe0f"
        self.ask({"path": f"/tmp/a{hidden}b.log"})
        text = "".join(self.sent)
        for ch in hidden:
            self.assertNotIn(ch, text, f"U+{ord(ch):04X}")
            self.assertIn(f"<U+{ord(ch):04X}>", text)

    def test_the_value_that_runs_is_not_changed(self):
        value = "a\u200bb" + " " * 40 + "c"
        self.ask({"path": value})
        self.say("/approve")
        self.assertEqual(self.ran, [{"path": value}])

    def test_a_long_run_of_spaces_is_counted(self):
        self.ask({"cmd": "ls" + " " * 500 + "; rm -rf x"})
        self.assertIn("ls<공백 500개>; rm -rf x", "".join(self.sent))

    def test_a_secret_far_down_is_masked_and_said_to_be(self):
        self.ask({"cmd": "x" * 400, "password": "hunter2-hunter2"})
        text = "".join(self.sent)
        self.assertNotIn("hunter2", text)
        self.assertIn("[REDACTED]", text)
        self.assertIn("가렸", text)

    def test_nothing_is_said_about_masking_when_nothing_was_masked(self):
        self.ask({"cmd": "ls"})
        self.assertNotIn("가렸", "".join(self.sent))

    def test_too_long_to_show_can_only_be_refused(self):
        self.ask({"cmd": "a" * 200_000})
        self.assertIn("/deny", "".join(self.sent))
        self.assertLess(len(self.sent), 4)                       # not flooded with pieces of something nobody can approve
        self.assertIn("/deny", self.say("/approve"))
        self.say("/approve all")
        self.assertEqual(self.ran, [])
        self.say("/deny")
        self.assertEqual(self.ran, [])
        self.assertEqual(self.say("/approve"), NOTHING_PENDING)

    def test_a_question_that_was_not_delivered_is_shown_again_before_it_can_be_approved(self):
        self.ran, down = [], [True]

        def send(c, t, th, r):
            if down[0] and "cmd" in t:
                raise OSError("down")
            self.sent.append(t)

        def work(messages):
            return reply("finished") if messages[-1].get("role") == "tool" else reply(None, calls({"cmd": "ls"}), "tool_calls")
        agent, _ = self.build(Model([work], [verdict("done", "ok")]), registry=registry(self.ran), gate=gate())
        self.gw = Gateway(agent, send, owners={"telegram": {"100"}}, run_inline=True)
        self.gw.handle(dm("do it"))
        self.assertIn("/deny", "".join(self.sent))              # told why, though the question itself did not arrive
        agent2, _ = self.build(Model([work], [verdict("done", "ok")]), registry=registry(self.ran), gate=gate())
        self.gw = Gateway(agent2, send, owners={"telegram": {"100"}}, run_inline=True)       # also after a restart
        down[0] = False
        self.assertIn('"cmd": "ls"', self.say("/approve"))       # shown, not run
        self.assertEqual(self.ran, [])
        self.say("/approve")
        self.assertEqual(self.ran, [{"cmd": "ls"}])


class OneByOne(Task):
    def test_a_word_that_is_not_an_id_approves_nothing(self):
        self.ask({"host": "web1"}, {"host": "web2"})
        for text in ("/approve web1", "/approve 000000", "/deny web1", "/approve all now"):
            self.say(text)
            self.assertEqual(self.ran, [], text)
            self.assertEqual(self.agent.store.all()[0]["status"], "needs_approval", text)

    def test_a_bare_approve_of_several_calls_runs_nothing(self):
        self.ask({"host": "web1"}, {"host": "web2"})
        self.assertEqual(len(set(self.refs())), 2)
        for text in ("/approve", "/deny"):
            self.assertIn("/approve all", self.say(text))
        self.assertEqual(self.ran, [])
        self.assertEqual(self.agent.store.all()[0]["status"], "needs_approval")

    def test_approve_all(self):
        self.ask({"host": "web1"}, {"host": "web2"})
        self.say("/approve all")
        self.assertEqual(self.ran, [{"host": "web1"}, {"host": "web2"}])

    def test_call_by_call(self):
        self.ask({"host": "web1"}, {"host": "web2"})
        one, two = self.refs()[:2]
        self.assertIn("1", self.say(f"/approve {one}"))
        self.assertEqual(self.ran, [])                           # nothing runs until every call has an answer
        self.assertNotEqual(self.say(f"/approve {one}"), "")     # answering twice changes nothing
        self.say(f"/deny {two}")
        self.assertEqual(self.ran, [{"host": "web1"}])

    def test_a_single_decision_survives_a_restart_and_all_keeps_an_earlier_refusal(self):
        self.ask({"host": "web1"}, {"host": "web2"})
        one, _ = self.refs()[:2]
        self.say(f"/deny {one}")
        ran = self.ran
        agent2, self.gw = self.build(self.model, registry=registry(ran), gate=gate())
        self.say("/approve all")
        self.assertEqual(ran, [{"host": "web2"}])

    def test_the_last_one_can_be_answered_without_its_id(self):
        self.ask({"host": "web1"}, {"host": "web2"})
        self.say(f"/approve {self.refs()[0]}")
        self.say("/approve")
        self.assertEqual(self.ran, [{"host": "web1"}, {"host": "web2"}])

    def test_an_id_of_an_earlier_question_is_refused(self):
        ran = []

        def work(messages):
            n = sum(m.get("role") == "tool" for m in messages)
            return reply("finished") if n >= 2 else reply(None, calls({"step": n}), "tool_calls")
        agent, gw = self.build(Model([work], [verdict("done", "ok")]), registry=registry(ran), gate=gate())
        gw.handle(dm("two steps"))
        old = _REF.findall("\n".join(self.sent))[-1]
        gw.handle(dm(f"/approve {old}"))
        self.assertEqual(ran, [{"step": 0}])
        gw.handle(dm(f"/approve {old}"))
        self.assertEqual(ran, [{"step": 0}])
        gw.handle(dm("/approve"))
        self.assertEqual(ran, [{"step": 0}, {"step": 1}])

    def test_decide_with_a_bool_still_answers_every_call(self):
        from lacore.cancel import CancelToken
        self.ask({"host": "web1"}, {"host": "web2"})
        self.agent.decide(KEY, True, CancelToken())
        self.assertEqual(len(self.ran), 2)


class RefusalWins(Task):
    def test_deny_all_takes_back_an_approval(self):
        self.ask({"host": "web1"}, {"host": "web2"})
        self.say(f"/approve {self.refs()[0]}")
        self.say("/deny all")
        self.assertEqual(self.ran, [])
        self.assertEqual(self.agent.store.all()[0]["status"], "done")

    def test_deny_of_one_takes_back_its_approval(self):
        self.ask({"host": "web1"}, {"host": "web2"}, {"host": "web3"})
        one, two, three = self.refs()[:3]
        self.say(f"/approve {one}")
        self.say(f"/deny {one}")
        self.assertEqual(self.ran, [])
        self.say("/approve all")
        self.assertEqual(self.ran, [{"host": "web2"}, {"host": "web3"}])


class Expired(Task):
    def test_an_expired_question_is_asked_again(self):
        self.ask({"host": "web1"}, {"host": "web2"})
        old = self.refs()[0]
        with later():
            text = self.say("/approve all")
            self.assertIn("만료", text)
            self.assertIn("web2", text)
            self.assertEqual(self.ran, [])
            self.assertEqual(self.agent.store.all()[0]["status"], "needs_approval")
            self.say(f"/approve {old}")                          # an id from before does not count
            self.assertEqual(self.ran, [])
            self.say("/approve all")
        self.assertEqual(len(self.ran), 2)

    def test_the_old_bool_call_also_asks_again(self):
        from lacore.cancel import CancelToken
        self.ask({"host": "web1"})
        with later():
            res = self.agent.decide(KEY, True, CancelToken())
        self.assertEqual(res.status, "needs_approval")
        self.assertEqual(self.ran, [])

    def test_an_expired_and_altered_question_is_still_refused(self):
        self.ask({"host": "web1"})
        rec = self.agent.store.all()[0]
        rec["pending"]["resume_state"]["sig"] = "0" * 64
        self.agent.store.save(rec)
        with later():
            self.say("/approve")
        self.assertEqual(self.ran, [])
        self.assertEqual(self.agent.store.all()[0]["status"], "failed")


class ShortLived(unittest.TestCase):
    def test_a_question_is_renewed_only_after_its_time_really_ran_out(self):
        ran, sent = [], []

        def script(model, messages, tools, **_):
            return reply("finished") if messages[-1].get("role") == "tool" else reply(None, calls({"cmd": "ls"}), "tool_calls")
        loop = AgentLoop(Router(Scripted(script), role_map=ROLES), registry(ran), gate(), approval_ttl=0.5)
        with tempfile.TemporaryDirectory() as d, mock.patch("lacore.loop.time.time", lambda: 1_000_000.0):
            gw = Gateway(LoopAgent(loop, SessionStore(d)), lambda c, t, th, r: sent.append(t),
                         owners={"telegram": {"100"}}, run_inline=True)
            gw.handle(dm("do it"))
            gw.handle(dm("/approve"))
        self.assertEqual(ran, [{"cmd": "ls"}], sent)


class Refused(Task):
    """renew_approval only renews a question that is intact and merely out of time."""

    def renew(self, change=lambda state: None, session=None):
        self.ask({"host": "web1"})
        state = self.agent.store.all()[0]["pending"]
        change(state)
        with later():
            return self.agent.goals._loop().renew_approval(state, session_id=session), state

    def test_intact_and_out_of_time(self):
        fresh, state = self.renew()
        self.assertNotEqual(fresh["resume_state"]["token"], state["resume_state"]["token"])

    def test_not_out_of_time(self):
        self.ask({"host": "web1"})
        self.assertIsNone(self.agent.goals._loop().renew_approval(self.agent.store.all()[0]["pending"]))

    def test_altered_calls(self):
        self.assertIsNone(self.renew(lambda s: s["pending"][0].update(args={"host": "db1"}))[0])

    def test_altered_messages(self):
        self.assertIsNone(self.renew(lambda s: s["messages"][-1].update(content="something else"))[0])

    def test_another_session(self):
        self.assertIsNone(self.renew(session="another")[0])

    def test_already_renewed(self):
        fresh, state = self.renew()
        with later():
            self.assertIsNone(self.agent.goals._loop().renew_approval(state))

    def test_used_in_a_shared_store(self):
        self.ask({"host": "web1"})
        loop = self.agent.goals._loop()
        loop._consume = lambda token: False
        with later():
            self.assertIsNone(loop.renew_approval(self.agent.store.all()[0]["pending"]))


class UsedStaysUsed(unittest.TestCase):
    """A state that was renewed or resumed can never be renewed again, however much time passes (in one process)."""

    def paused(self):
        self.ran = []

        def script(model, messages, tools, **_):
            return reply("finished") if messages[-1].get("role") == "tool" else reply(None, calls({"cmd": "ls"}), "tool_calls")
        self.loop = AgentLoop(Router(Scripted(script), role_map=ROLES), registry(self.ran), gate())
        return self.loop.run("do it", session_id="s").to_state()

    def resume(self, state):
        return self.loop.resume_from_state(state, {p["call_id"]: "once" for p in state["pending"]}, session_id="s")

    def test_the_old_state_of_a_renewed_and_executed_question(self):
        old = self.paused()
        with later():
            fresh = self.loop.renew_approval(old)
            self.resume(fresh)
            self.assertIsNone(self.loop.renew_approval(old))
        self.assertEqual(len(self.ran), 1)

    def test_an_executed_question_after_other_approvals_and_much_time(self):
        old = self.paused()
        self.resume(old)
        second = self.paused_again()
        with later():
            other = self.loop.renew_approval(second)
            self.resume(other)                                   # any later resume used to forget expired tokens
            self.assertIsNone(self.loop.renew_approval(old))

    def paused_again(self):
        return self.loop.run("do it", session_id="s").to_state()


class OwnAgent(unittest.TestCase):
    """A host's own BotAgent, without answer_approval() and approval_shown()."""

    class Agent:
        def __init__(self, args, note=""):
            self.pending, self.note, self.decisions = [{"call_id": "c1", "tool": "run", "args": args}], note, []

        def turn(self, key, text, cancel):
            return Reply(self.note, "needs_approval", self.pending)

        def decide(self, key, approve, cancel):
            self.decisions.append(approve)
            return Reply("done")

        def reset(self, key):
            pass

    def start(self, args, send=None, **kw):
        self.agent, self.sent = self.Agent(args, **kw), []
        self.gw = Gateway(self.agent, send or (lambda c, t, th, r: self.sent.append(t)), owners={"telegram": {"100"}},
                          run_inline=True)
        self.gw.handle(dm("do it"))

    def test_a_word_never_reaches_decide(self):
        self.start({"cmd": "ls"})
        self.gw.handle(dm("/approve web1"))
        self.gw.handle(dm("/deny web1"))
        self.assertEqual(self.agent.decisions, [])
        self.gw.handle(dm("/approve all"))
        self.assertEqual(self.agent.decisions, [True])

    def test_too_long_can_only_be_refused(self):
        self.start({"cmd": "a" * 200_000})
        self.gw.handle(dm("/approve"))
        self.gw.handle(dm("/approve all"))
        self.assertEqual(self.agent.decisions, [])
        self.gw.handle(dm("/deny"))
        self.assertEqual(self.agent.decisions, [False])

    def test_an_unknown_note_does_not_stop_the_conversation(self):
        self.start({"cmd": "ls"}, note="something of its own")
        self.assertIn('"cmd": "ls"', "".join(self.sent))
        self.gw.handle(dm("/approve"))
        self.assertEqual(self.agent.decisions, [True])

    def test_a_question_that_cannot_be_built_is_not_approvable(self):
        self.start({("a", "tuple"): 1})
        self.gw.handle(dm("/approve"))
        self.assertEqual(self.agent.decisions, [])
        self.gw.handle(dm("/deny"))
        self.assertEqual(self.agent.decisions, [False])


class PlainLoop(unittest.TestCase):
    """LoopAgent (no task mode) behind the same gateway."""

    def setUp(self):
        self.d = tempfile.TemporaryDirectory()
        self.ran, self.sent = [], []

        def script(model, messages, tools, **_):
            return reply("finished") if messages[-1].get("role") == "tool" \
                else reply(None, calls({"host": "web1"}, {"host": "web2"}), "tool_calls")
        loop = AgentLoop(Router(Scripted(script), role_map=ROLES), registry(self.ran), gate(), state_key=b"k" * 16)
        self.gw = Gateway(LoopAgent(loop, SessionStore(self.d.name)), lambda c, t, th, r: self.sent.append(t),
                          owners={"telegram": {"100"}}, run_inline=True)
        self.gw.handle(dm("do it"))

    def tearDown(self):
        self.d.cleanup()

    def say(self, text):
        n = len(self.sent)
        self.gw.handle(dm(text))
        return "\n".join(self.sent[n:])

    def test_call_by_call_and_no_id_no_run(self):
        one, two = _REF.findall(self.sent[-1])[:2]
        self.say("/approve web1")
        self.say("/approve")
        self.say(f"/approve {one}")
        self.assertEqual(self.ran, [])
        self.say(f"/deny {two}")
        self.assertEqual(self.ran, [{"host": "web1"}])
        self.assertEqual(self.say("/approve"), NOTHING_PENDING)

    def test_expired_then_asked_again(self):
        with later():
            self.assertIn("만료", self.say("/approve all"))
            self.assertEqual(self.ran, [])
            self.say("/approve all")
        self.assertEqual(len(self.ran), 2)


if __name__ == "__main__":
    unittest.main()
