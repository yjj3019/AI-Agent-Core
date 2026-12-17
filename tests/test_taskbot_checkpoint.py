"""Mid-round persistence (G5): a task whose process died inside a turn continues from that turn's checkpoint instead of from
the end of its last finished round. Real GoalLoop, AgentLoop, CheckpointStore and TaskAgent; only the model is scripted and
"the process died" is an exception the loop does not catch."""
import json
import os
import sqlite3
import tempfile
import unittest

from _review_fakes import ROLES, Scripted, reply
from lacore import PolicyGate, ToolRegistry, ToolSpec
from lacore.client import Router
from lacore.gateway import Gateway
from lacore.goal import Contract, GoalLoop
from lacore.resume import CheckpointStore
from lacore.taskbot import NOTES, TaskAgent
from test_taskbot import Base, Clock, KEY, Model, OWNER, dm, verdict


class Crash(BaseException):
    """The process dying: not an Exception, so no handler in the loop treats it as a failed call."""


def call(tool, **args):
    return {"id": "c1", "type": "function", "function": {"name": tool, "arguments": json.dumps(args)}}


class Resume(Base):
    def setUp(self):
        super().setUp()
        self.db = os.path.join(self.d.name, "ckpt.db")
        self.writes = []
        self.seen = []                                              # the messages each model call received

    def registry(self, boom=False):
        def write(text):
            if boom:
                raise Crash()                                       # the process dies while the tool is running
            self.writes.append(text)
            return f"wrote {text}"
        reg = ToolRegistry(allow_mutating=True)
        reg.register(ToolSpec("write_note", "Write a note to the notebook.",
                               {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]},
                               write, readonly=False, kind="write"))
        return reg

    def agent(self, model, registry, store=None, **kw):
        store = store if store is not None else CheckpointStore(self.db)
        return self.build(model, registry=registry, gate=PolicyGate(approver=lambda s, a: "once"),
                          checkpoint=store, **kw)

    def record(self, then):
        """A model step that remembers what it was sent, then answers `then`."""
        def step(messages):
            self.seen.append([dict(m) for m in messages])
            if isinstance(then, BaseException):
                raise then
            return then(messages) if callable(then) else reply(then)
        return step

    def crash_after_the_write(self):
        """Turn 1: the model asks for a write, the write happens, then the process dies before the next model call."""
        def ask(messages):
            self.seen.append([dict(m) for m in messages])
            if messages[-1].get("role") == "tool":
                raise Crash()
            return reply(None, [call("write_note", text="disk is 41%")], "tool_calls")
        m = Model([ask], [verdict("done", "x")])
        agent, gw = self.agent(m, self.registry())
        with self.assertRaises(Crash):
            gw.handle(dm("write the disk usage into the notebook"))
        return agent

    def restarted(self, model, registry=None, **kw):
        self.sent.clear()
        return self.agent(model, registry or self.registry(), **kw)

    def test_a_tool_result_of_the_cut_short_turn_is_kept_and_the_write_is_not_repeated(self):
        self.crash_after_the_write()
        self.assertEqual(self.writes, ["disk is 41%"])
        self.assertEqual(self.statuses(), ["running"])               # the process died with the task still running
        resumed = []

        def after(messages):
            resumed.append([dict(m) for m in messages])
            return reply("the note was written: disk is 41%")
        m2 = Model([after], [verdict("done", "the tool result shows the note was written")])
        agent2, gw2 = self.restarted(m2)
        self.assertEqual(agent2.store.all()[0]["status"], "retry")
        self.assertEqual(gw2.tick(), ["started"])                    # the due task is woken by the gateway's tick
        self.assertTrue(self.last().startswith("[완료]"), self.last())
        sent_to_model = resumed[0]
        tool_results = [str(x.get("content")) for x in sent_to_model if x.get("role") == "tool"]
        self.assertIn("wrote disk is 41%", tool_results)             # the result of the first run survived the crash
        self.assertEqual(self.writes, ["disk is 41%"])               # and the write was not done a second time
        self.assertIn(NOTES["restart"], str(sent_to_model[-1].get("content")))

    def test_the_report_after_a_crash_still_says_something_was_changed(self):
        self.crash_after_the_write()                                  # the write was done in the cut-short first turn
        agent2, gw2 = self.restarted(Model([lambda m: reply("the note is there")], [verdict("done", "shown")]))
        self.assertEqual(gw2.tick(), ["started"])
        self.assertTrue(self.last().startswith("[완료]"), self.last())
        self.assertIn("변경 작업 실행됨", self.last())                   # the flag came back with the checkpoint, not as False

    def test_the_turn_that_runs_an_approved_write_is_checkpointed_too(self):
        approvals = []
        reg = ToolRegistry(allow_mutating=True)
        reg.register(ToolSpec("write_note", "Write a note.", {"type": "object", "properties": {"text": {"type": "string"}}},
                              lambda text="": (self.writes.append(text), f"wrote {text}")[1], readonly=False, kind="write"))
        step = []

        def ask(messages):
            self.seen.append([dict(m) for m in messages])
            if messages[-1].get("role") == "tool":
                raise Crash()                                          # dies right after the approved write ran
            return reply(None, [call("write_note", text="approved text")], "tool_calls")
        m = Model([ask], [verdict("done", "x")])
        agent, gw = self.build(m, registry=reg, gate=PolicyGate(approver=lambda s, a: "pending"), checkpoint=CheckpointStore(self.db))
        gw.handle(dm("write it"))
        self.assertIn("/approve", self.last())
        with self.assertRaises(Crash):
            gw.handle(dm("/approve"))
        self.assertEqual(self.writes, ["approved text"])
        store = CheckpointStore(self.db)
        tid = agent.store.all()[0]["id"]
        rows = [r for r in store.runs() if r.startswith(f"task:{tid}:")]
        self.assertEqual(len(rows), 2, rows)                           # the turn that asked and the turn that ran the write
        last = store.latest(sorted(rows)[-1])
        self.assertFalse(last["done"])
        self.assertTrue(any(str(x.get("content")) == "wrote approved text" for x in last["state"]["messages"] if x.get("role") == "tool"))
        self.assertTrue(last["state"]["mutated"])

    def statuses(self):
        from lacore.taskbot import TaskStore
        return [r["status"] for r in TaskStore(self.d.name).all()]

    def test_a_call_that_never_returned_is_marked_possibly_applied_and_not_run_again(self):
        def ask(messages):
            return reply(None, [call("write_note", text="restart the nightly job")], "tool_calls")
        m = Model([ask], [verdict("done", "x")])
        agent, gw = self.agent(m, self.registry(boom=True))
        with self.assertRaises(Crash):
            gw.handle(dm("write it"))
        resumed = []

        def after(messages):
            resumed.append([dict(x) for x in messages])
            return reply("I checked: the state is unknown, nothing was repeated")
        agent2, gw2 = self.restarted(Model([after], [verdict("done", "checked")]))
        self.assertEqual(gw2.tick(), ["started"])
        tool_msgs = [str(x.get("content")) for x in resumed[0] if x.get("role") == "tool"]
        self.assertEqual(len(tool_msgs), 1)
        self.assertIn("may or may not have taken effect", tool_msgs[0])   # filled in by resume.repair_history
        self.assertEqual(self.writes, [])                            # nothing executed again on its own

    def test_a_crash_after_a_saved_round_resumes_from_the_turn_that_followed_it(self):
        steps = []

        def work(messages):
            steps.append(len(steps))
            if len(steps) == 1:
                return reply(None, [call("write_note", text="first")], "tool_calls")
            if len(steps) == 2:
                return reply("round one done")
            if len(steps) == 3:                                      # round two: a write, then the process dies
                return reply(None, [call("write_note", text="second")], "tool_calls")
            raise Crash()
        m = Model([work], [verdict("continue", "one more step"), verdict("done", "x")])
        agent, gw = self.agent(m, self.registry(), max_turns=1, max_rounds=3)
        with self.assertRaises(Crash):
            gw.handle(dm("two writes please"))
        self.assertEqual(self.writes, ["first", "second"])
        resumed = []

        def after(messages):
            resumed.append([dict(x) for x in messages])
            return reply("both notes are written")
        agent2, gw2 = self.restarted(Model([after], [verdict("done", "both results are in the history")]))
        self.assertEqual(gw2.tick(), ["started"])
        texts = [str(x.get("content")) for x in resumed[0] if x.get("role") == "tool"]
        self.assertIn("wrote first", texts)
        self.assertIn("wrote second", texts)                         # the second round's result was not lost
        self.assertEqual(self.writes, ["first", "second"])

    def test_a_change_made_only_in_the_cut_short_later_round_is_still_reported(self):
        steps = []

        def work(messages):
            steps.append(len(steps))
            if len(steps) == 1:
                return reply("round one: nothing changed yet")        # the saved round changed nothing
            if len(steps) == 2:
                return reply(None, [call("write_note", text="late")], "tool_calls")
            raise Crash()
        m = Model([work], [verdict("continue", "write it now"), verdict("done", "x")])
        agent, gw = self.agent(m, self.registry(), max_turns=1, max_rounds=3)
        with self.assertRaises(Crash):
            gw.handle(dm("write the note"))
        self.assertEqual(self.writes, ["late"])
        self.assertFalse(agent.store.all()[0]["outcome"]["mutated"])
        agent2, gw2 = self.restarted(Model([lambda m_: reply("the note is written")], [verdict("done", "result in history")]))
        self.assertEqual(gw2.tick(), ["started"])
        self.assertIn("변경 작업 실행됨", self.last())

    def test_a_round_that_ended_normally_is_not_replaced_by_an_old_checkpoint(self):
        m = Model(["waiting for the nightly job"], [verdict("wait", "later", wait=600)])
        agent, gw = self.agent(m, self.registry())
        gw.handle(dm("watch the job"))
        rec = agent.store.all()[0]
        self.assertEqual(rec["status"], "waiting")
        saved = rec["outcome"]["state"].get("runs", 0)
        self.assertGreaterEqual(saved, 1)
        self.assertIsNone(agent._interrupted(rec, saved))            # that run is already in the saved outcome

    def test_a_failing_checkpoint_store_does_not_stop_the_task(self):
        store = CheckpointStore(self.db, on_error="ignore")

        def broken():
            raise sqlite3.OperationalError("disk I/O error")
        store._conn = broken
        m = Model(["done at once"], [verdict("done", "ok")])
        agent, gw = self.agent(m, self.registry(), store=store)
        gw.handle(dm("go"))
        self.assertTrue(self.last().startswith("[완료]"), self.last())
        self.assertIsNotNone(store.last_error)

    def test_the_checkpoints_of_a_finished_task_are_removed(self):
        store = CheckpointStore(self.db)
        def ask(messages):
            if messages[-1].get("role") == "tool":
                return reply("finished")
            return reply(None, [call("write_note", text="x")], "tool_calls")
        m = Model([ask], [verdict("done", "ok")])
        agent, gw = self.agent(m, self.registry(), store=store)
        gw.handle(dm("go"))
        self.assertTrue(self.last().startswith("[완료]"), self.last())
        self.assertEqual(store.runs(), [])

    def test_an_unreadable_store_at_restart_falls_back_to_the_saved_state(self):
        self.crash_after_the_write()
        store = CheckpointStore(self.db)

        def broken():
            raise sqlite3.OperationalError("database is locked")
        store.runs = broken
        agent2, gw2 = self.restarted(Model(["started over"], [verdict("done", "ok")]), store=store)
        self.assertEqual(gw2.tick(), ["started"])
        self.assertTrue(self.last().startswith("[완료]"), self.last())

    def test_starting_a_new_conversation_drops_the_cut_short_checkpoints(self):
        agent = self.crash_after_the_write()
        store = agent.checkpoint
        self.assertTrue(store.runs())
        agent.reset(KEY)
        self.assertEqual(store.runs(), [])

    def test_without_a_store_nothing_is_saved_and_a_restart_behaves_as_before(self):
        def ask(messages):
            if messages[-1].get("role") == "tool":
                raise Crash()
            return reply(None, [call("write_note", text="a")], "tool_calls")
        agent, gw = self.build(Model([ask], [verdict("done", "x")]), registry=self.registry(),
                               gate=PolicyGate(approver=lambda s, a: "once"))
        with self.assertRaises(Crash):
            gw.handle(dm("go"))
        self.assertIsNone(agent.checkpoint)
        self.assertIsNone(agent._interrupted(agent.store.all()[0], 0))
        resumed = []

        def again(messages):
            resumed.append([dict(x) for x in messages])
            return reply("started over")
        agent2, gw2 = self.build(Model([again], [verdict("done", "ok")]), registry=self.registry())
        self.assertEqual(gw2.tick(), ["started"])
        self.assertFalse([x for x in resumed[0] if x.get("role") == "tool"])    # no tool result carried over


class Naming(unittest.TestCase):
    def test_every_turn_of_a_goal_has_its_own_run_id_across_continuations(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
            store = CheckpointStore(os.path.join(d, "c.db"))
            m = Model(["step"], [verdict("continue", "again"), verdict("continue", "again"), verdict("done", "ok")])
            router = Router(Scripted(m), role_map=ROLES, cooldown_base=0.0)
            goals = GoalLoop(router, ToolRegistry(), PolicyGate(), max_turns=2, checkpoint=store, run_prefix="g1",
                             state_key=b"k" * 16)
            out = goals.run(Contract(goal="g", verification="v"), session_id="s")
            self.assertEqual(out.status, "max_turns")
            self.assertEqual(sorted(store.runs()), ["g1:1", "g1:2"])
            out2 = goals.continue_(out, "go on")
            self.assertEqual(out2.status, "done")
            self.assertEqual(sorted(store.runs()), ["g1:1", "g1:2", "g1:3"])     # the counter was not reset by the round

    def test_the_session_id_is_the_default_prefix_and_no_store_means_no_run_id(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
            store = CheckpointStore(os.path.join(d, "c.db"))
            router = Router(Scripted(Model(["ok"], [verdict("done", "ok")])), role_map=ROLES, cooldown_base=0.0)
            GoalLoop(router, ToolRegistry(), PolicyGate(), checkpoint=store, state_key=b"k" * 16).run(
                Contract(goal="g", verification="v"), session_id="sess")
            self.assertEqual(store.runs(), ["sess:1"])


if __name__ == "__main__":
    unittest.main()
