"""Opt-in learning and planning in task mode (TaskAgent reviewer= / skills= / plan=). Real GoalLoop; only the model is
scripted and the reviewer is a recording fake (the Reviewer itself is tested in test_learn)."""
import json
import tempfile
import threading
import unittest

from _review_fakes import reply
from lacore import ToolRegistry
from lacore.learn import SkillStore
from test_taskbot import Base, Model, dm, verdict


def call(tool, **args):
    return {"id": "c1", "type": "function", "function": {"name": tool, "arguments": json.dumps(args)}}


def after_tool(first_reply, second):
    """Worker script: the first call asks for a tool, the call after the tool result answers."""
    def step(messages):
        if messages[-1].get("role") == "tool":
            return reply(second)
        return reply(None, [first_reply], "tool_calls")
    return step


class FakeReviewer:
    def __init__(self, learn_from_failure=False, hold=None):
        self.calls, self.learn_from_failure, self.hold = [], learn_from_failure, hold
        self.entered = threading.Event()

    def review(self, messages, succeeded=True, allow_auto=True):
        self.entered.set()
        if self.hold is not None:
            self.hold.wait(10)
        self.calls.append({"n": len(messages), "succeeded": succeeded, "allow_auto": allow_auto,
                           "thread": threading.current_thread().name})
        return {"proposed": [], "applied": [], "rejected": [], "skipped": False}


class Reviewing(Base):
    def run_task(self, reviewer, work=("done it",), judge=None, **kw):
        m = Model(list(work), judge or [verdict("done", "proved")])
        agent, gw = self.build(m, reviewer=reviewer, **kw)
        gw.handle(dm("check the disk"))
        self.assertTrue(agent.wait_reviews(10))
        return agent, gw, m

    def test_a_finished_task_is_reviewed_in_the_background_and_nothing_is_applied_unseen(self):
        r = FakeReviewer()
        agent, gw, _ = self.run_task(r)
        self.assertTrue(self.last().startswith("[완료]"), self.last())
        self.assertEqual(len(r.calls), 1)
        self.assertIs(r.calls[0]["allow_auto"], False)
        self.assertIs(r.calls[0]["succeeded"], True)
        self.assertEqual(r.calls[0]["thread"], "task-review")             # not on the thread that answered
        self.assertGreater(r.calls[0]["n"], 1)

    def test_an_unverified_end_is_reviewed_but_not_as_a_success(self):
        r = FakeReviewer()
        self.run_task(r, judge=["not json at all"], judge_failures=1)
        self.assertEqual([c["succeeded"] for c in r.calls], [False])

    def test_a_failed_task_is_reviewed_only_when_the_reviewer_asks_for_it(self):
        from lacore.errors import LLMError, Reason
        for ask, expected in ((False, 0), (True, 1)):
            with self.subTest(learn_from_failure=ask):
                r = FakeReviewer(learn_from_failure=ask)
                self.setUp()
                m = Model([LLMError(Reason.AUTH, "bad key")], [verdict("done", "x")])
                agent, gw = self.build(m, reviewer=r)
                gw.handle(dm("do it"))
                agent.wait_reviews(10)
                self.assertEqual(agent.store.all()[0]["status"], "failed")
                self.assertEqual(len(r.calls), expected)
                self.tearDown()

    def test_tasks_that_did_not_end_are_not_reviewed(self):
        r = FakeReviewer()
        agent, gw, _ = self.run_task(r, judge=[verdict("wait", "later", wait=600)])
        self.assertEqual(agent.store.all()[0]["status"], "waiting")
        self.assertEqual(r.calls, [])
        gw.handle(dm("/cancel")) if False else None

    def test_one_review_at_a_time_and_a_review_never_delays_or_breaks_the_reply(self):
        hold = threading.Event()
        r = FakeReviewer(hold=hold)
        m = Model(["one"], [verdict("done", "ok")])
        agent, gw = self.build(m, reviewer=r)
        gw.handle(dm("first"))
        self.assertTrue(r.entered.wait(10))
        self.assertTrue(self.last().startswith("[완료]"))                  # answered while the review is still running
        gw.handle(dm("second"))
        self.assertTrue(self.last().startswith("[완료]"))
        hold.set()
        agent.wait_reviews(10)
        self.assertEqual(len(r.calls), 1)                                  # the second was skipped, not queued
        gw.handle(dm("third"))
        agent.wait_reviews(10)
        self.assertEqual(len(r.calls), 2)                                  # and the slot was given back afterwards

        class Broken:
            learn_from_failure = False

            def review(self, *a, **k):
                raise RuntimeError("boom")
        self.tearDown(); self.setUp()
        escaped = []
        old_hook, threading.excepthook = threading.excepthook, lambda a: escaped.append(a)
        self.addCleanup(setattr, threading, "excepthook", old_hook)
        agent, gw = self.build(Model(["x"], [verdict("done", "ok")]), reviewer=Broken())
        gw.handle(dm("go"))
        agent.wait_reviews(10)
        self.assertTrue(self.last().startswith("[완료]"), self.last())
        self.assertEqual(escaped, [])                                      # the failure stayed inside the review thread

    def test_without_any_of_the_options_nothing_changes(self):
        agent, gw, m = self.run_task(None)
        self.assertIsNone(agent.skills)
        self.assertIsNone(agent._plan)
        self.assertNotIn("Saved procedures", m.worker_systems[0])


class Skills(Base):
    def store(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = SkillStore(tmp.name)
        store.write("check-disk", "How to check disk usage on a host", "Run df -h and read the Use% column.")
        return store

    def test_the_index_is_in_the_system_text_and_an_opened_skill_is_scored_when_the_task_ends(self):
        store = self.store()
        m = Model([after_tool(call("load_skill", name="check-disk"), "41% used")], [verdict("done", "df shows 41%")])
        agent, gw = self.build(m, skills=store)
        gw.handle(dm("check the disk"))
        self.assertIn("check-disk", m.worker_systems[0])
        self.assertTrue(self.last().startswith("[완료]"), self.last())
        entry = store._read()["check-disk"]
        self.assertEqual((entry["uses"], entry["successes"]), (1, 1))
        self.assertIn("check-disk", agent.store.all()[0]["system"])         # kept, so a resumed task has the same text

    def test_a_failed_task_scores_the_skill_it_opened_as_a_failure(self):
        from lacore.errors import LLMError, Reason
        store = self.store()

        def load_then_fail(messages):
            if messages[-1].get("role") == "tool":
                raise LLMError(Reason.AUTH, "bad key")
            return reply(None, [call("load_skill", name="check-disk")], "tool_calls")
        agent, gw = self.build(Model([load_then_fail], [verdict("done", "x")]), skills=store)
        gw.handle(dm("check the disk"))
        entry = store._read()["check-disk"]
        self.assertEqual((entry["uses"], entry["successes"]), (1, 0))

    def test_a_skill_that_was_not_opened_is_not_scored_and_a_cancelled_task_scores_nothing(self):
        store = self.store()
        agent, gw = self.build(Model(["done"], [verdict("done", "ok")]), skills=store)
        gw.handle(dm("check the disk"))
        self.assertEqual(store._read()["check-disk"]["uses"], 0)
        self.assertEqual(agent._loaded, {})

    def test_a_task_that_was_cancelled_or_is_still_open_scores_no_skill(self):
        store = self.store()
        agent, gw = self.build(Model(["done"], [verdict("done", "ok")]), skills=store)
        for status in ("cancelled", "blocked", "waiting"):
            agent._loaded["t1"] = ["check-disk"]
            agent._learn({"id": "t1", "turns": 1}, status, None)
            self.assertEqual(store._read()["check-disk"]["uses"], 0, status)
            self.assertEqual(agent._loaded, {})                              # and nothing is kept for it
        agent._loaded["t1"] = ["check-disk"]
        agent._learn({"id": "t1", "turns": 1}, "done", None)
        self.assertEqual(store._read()["check-disk"]["uses"], 1)

    def test_a_damaged_skill_store_does_not_stop_a_task(self):
        real = self.store()

        class Broken:
            def index_block(self):
                raise OSError("disk")

            def tool(self, on_load=None):
                return real.tool(on_load)

            def record(self, *a, **k):
                raise OSError("disk")
        m = Model([after_tool(call("load_skill", name="check-disk"), "41% used")], [verdict("done", "df shows 41%")])
        agent, gw = self.build(m, skills=Broken())
        gw.handle(dm("check the disk"))                                       # opens a skill, then scoring it fails
        self.assertTrue(self.last().startswith("[완료]"), self.last())
        self.assertEqual(agent.store.all()[0]["status"], "done")

    def test_an_empty_transcript_is_not_sent_to_the_reviewer(self):
        from types import SimpleNamespace
        r = FakeReviewer()
        agent, gw = self.build(Model(["x"], [verdict("done", "ok")]), reviewer=r)
        agent._learn({"id": "t1", "turns": 1}, "done", SimpleNamespace(state={"messages": []}))
        agent.wait_reviews(5)
        self.assertEqual(r.calls, [])


class Planning(Base):
    def test_each_task_gets_its_own_checklist_and_continuations_list_the_open_steps(self):
        steps = [{"text": "read df", "status": "done"}, {"text": "report", "status": "in_progress"}]
        m = Model([after_tool(call("update_plan", steps=steps), "partly"), "finished"],
                  [verdict("continue", "report missing"), verdict("done", "ok")])
        agent, gw = self.build(m, plan=True, max_turns=1, max_rounds=3)
        gw.handle(dm("check and report"))
        rec = agent.store.all()[0]
        self.assertEqual([s["text"] for s in agent._plan.get(f"task:{rec['id']}")], ["read df", "report"])
        self.assertTrue(any("Unfinished plan steps" in w and "report" in w for w in m.worker_inputs), m.worker_inputs)
        self.assertFalse(any("read df" in w and "Unfinished" in w and "[done]" in w for w in m.worker_inputs))
        gw.handle(dm("another job"))
        other = agent.store.all()[-1]
        self.assertNotEqual(other["id"], rec["id"])
        self.assertEqual(agent._plan.get(f"task:{other['id']}"), [])        # a separate list per task

    def test_without_plan_the_agent_has_no_update_plan_tool(self):
        m = Model(["x"], [verdict("done", "ok")])
        agent, gw = self.build(m)
        gw.handle(dm("go"))
        self.assertTrue(self.last().startswith("[완료]"), self.last())
        self.assertIsNone(agent._plan)
        self.assertNotIn("update_plan", agent.goals.registry.names())


if __name__ == "__main__":
    unittest.main()
