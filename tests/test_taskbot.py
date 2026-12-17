"""Task mode (lacore.taskbot): a message is a job that is driven to a verified end, across rounds, waits, outages,
approvals and restarts. Real GoalLoop and AgentLoop; only the model is scripted."""
import json
import os
import tempfile
import unittest

from _review_fakes import ROLES, Scripted, reply
from lacore import PolicyGate, ToolRegistry, ToolSpec
from lacore.client import Router
from lacore.errors import LLMError, Reason
from lacore.gateway import Gateway, Inbound, PairingStore
from lacore.goal import JUDGE_SYSTEM, GoalLoop
from lacore.taskbot import NOTES, TaskAgent

OWNER = "100"
KEY = "telegram:dm:100"


def dm(text, user=OWNER):
    return Inbound("telegram", chat_id=user, user_id=user, text=text)


class Model:
    """Worker and judge, scripted separately. `work` and `judge` are lists consumed in order (the last item repeats);
    an item may be a string, an exception to raise, or a callable(messages)."""

    def __init__(self, work, judge):
        self.work, self.judge = list(work), list(judge)
        self.worker_inputs, self.judge_calls, self.worker_systems = [], 0, []

    @staticmethod
    def _next(items):
        return items.pop(0) if len(items) > 1 else items[0]

    def __call__(self, model, messages, tools, **_):
        if messages and messages[0].get("role") == "system" and messages[0].get("content") == JUDGE_SYSTEM:
            self.judge_calls += 1
            item = self._next(self.judge)
        else:
            self.worker_inputs.append(str(messages[-1].get("content")))
            self.worker_systems.append(str(messages[0].get("content")) if messages and messages[0].get("role") == "system" else "")
            item = self._next(self.work)
        if isinstance(item, Exception):
            raise item
        if callable(item):
            return item(messages)
        return reply(item)


def verdict(v, reason="", wait=None):
    obj = {"verdict": v, "reason": reason}
    if wait is not None:
        obj["wait_seconds"] = wait
    return json.dumps(obj)


class Clock:
    def __init__(self):
        self.t = 1_000_000.0

    def __call__(self):
        return self.t


class Base(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.TemporaryDirectory()
        self.clock = Clock()
        self.sent, self.notices = [], []

    def tearDown(self):
        self.d.cleanup()

    def build(self, model, registry=None, gate=None, owners=(OWNER,), pairing=None, **kw):
        router = Router(Scripted(model), role_map=ROLES, cooldown_base=0.0)
        goals = GoalLoop(router, registry or ToolRegistry(), gate or PolicyGate(), max_turns=kw.pop("max_turns", 3),
                         judge_failures=kw.pop("judge_failures", 3), state_key=b"k" * 16)
        agent = TaskAgent(goals, self.d.name, clock=self.clock, **kw)
        gw = Gateway(agent, lambda c, t, th, r: self.sent.append(t), owners={"telegram": set(owners)},
                     pairing=pairing, run_inline=True, owner_notice=lambda s, t: self.notices.append(s))
        return agent, gw

    def last(self):
        return self.sent[-1]


class Finishing(Base):
    def test_done_report_states_the_proof(self):
        m = Model(["disk usage is 41% (df -h output attached)"], [verdict("done", "df output shows 41%")])
        agent, gw = self.build(m)
        gw.handle(dm("db02 디스크 사용률 확인해줘"))
        self.assertTrue(self.last().startswith("[완료]"), self.last())
        self.assertIn("검증: df output shows 41%", self.last())
        rec = agent.store.all()[0]
        self.assertEqual(rec["status"], "done")
        gw.handle(dm("/tasks"))
        self.assertIn("[done]", self.last())

    def test_keeps_going_across_rounds_until_done(self):
        m = Model(["step"], [verdict("continue", "not yet"), verdict("continue", "half"), verdict("done", "proved")])
        agent, gw = self.build(m, max_turns=1, max_rounds=3)
        gw.handle(dm("long job"))
        self.assertTrue(self.last().startswith("[완료]"), self.last())
        rec = agent.store.all()[0]
        self.assertEqual(rec["rounds"], 2)
        self.assertEqual([e["status"] for e in rec["events"]], ["max_turns", "max_turns", "done"])
        self.assertIn(NOTES["max_turns"], m.worker_inputs[-1])
        self.assertTrue(any(s.startswith("진행 ") for s in self.sent))           # progress was reported

    def test_rounds_exhausted_reports_incomplete_then_user_continues(self):
        m = Model(["step"], [verdict("continue", "missing test run")])
        agent, gw = self.build(m, max_turns=1, max_rounds=2)
        gw.handle(dm("job"))
        self.assertTrue(self.last().startswith("[미완료]"), self.last())
        self.assertEqual(agent.store.all()[0]["status"], "incomplete")
        m.judge = [verdict("done", "test run shown")]
        gw.handle(dm("계속"))
        self.assertTrue(self.last().startswith("[완료]"))
        self.assertIn("The user answered:\n계속", m.worker_inputs[-1])
        self.assertEqual(len(agent.store.all()), 1)                              # same task, not a new one

    def test_unverifiable_is_never_reported_done(self):
        m = Model(["answer"], ["not json at all"])
        agent, gw = self.build(m, judge_failures=1)
        gw.handle(dm("job"))
        self.assertTrue(self.last().startswith("[검증 안 됨]"), self.last())
        self.assertEqual(agent.store.all()[0]["status"], "unverified")

    def test_blocked_says_what_is_needed_and_answer_resumes(self):
        m = Model(["need the hostname"], [verdict("blocked", "which host?")])
        agent, gw = self.build(m)
        gw.handle(dm("restart the service"))
        self.assertTrue(self.last().startswith("[확인 필요]"))
        self.assertIn("which host?", self.last())
        m.judge = [verdict("done", "restarted on web01")]
        gw.handle(dm("web01"))
        self.assertTrue(self.last().startswith("[완료]"))
        self.assertIn("The user answered:\nweb01", m.worker_inputs[-1])


class Durability(Base):
    def test_outage_is_retried_later_then_finishes(self):
        m = Model([LLMError(Reason.NETWORK, "down")], [verdict("done", "ok")])
        agent, gw = self.build(m, retry_delays=(60, 300))
        gw.handle(dm("job"))
        self.assertTrue(self.last().startswith("[일시 장애]"), self.last())
        self.assertEqual(gw.tick(), [])                                        # not due yet
        m.work = ["done now"]
        self.clock.t += 61
        self.assertEqual(gw.tick(), ["started"])
        self.assertTrue(self.last().startswith("[완료]"), self.last())
        self.assertIn(NOTES["retry"], m.worker_inputs[-1])

    def test_outage_retries_exhausted_fail_and_tell_the_owner(self):
        m = Model([LLMError(Reason.NETWORK, "down")], [verdict("done")])
        agent, gw = self.build(m, retry_delays=(10,))
        gw.handle(dm("job"))
        self.clock.t += 11
        gw.tick()
        self.assertTrue(self.last().startswith("[실패]"), self.last())
        self.assertEqual(agent.store.all()[0]["status"], "failed")
        self.assertEqual(self.notices, ["bot work not finished"])

    def test_non_transient_model_error_fails_at_once(self):
        m = Model([LLMError(Reason.AUTH, "bad key")], [verdict("done")])
        agent, gw = self.build(m)
        gw.handle(dm("job"))
        self.assertTrue(self.last().startswith("[실패]"))
        self.assertIn("auth", self.last())

    def test_wait_is_durable_and_resumes_when_due(self):
        m = Model(["build started"], [verdict("wait", "build running", wait=30), verdict("done", "build passed")])
        agent, gw = self.build(m)
        gw.handle(dm("build it"))
        self.assertTrue(self.last().startswith("[대기]"))
        agent2, gw2 = self.build(m)                                           # restart while waiting
        self.clock.t += 31
        self.assertEqual(gw2.tick(), ["started"])
        self.assertTrue(self.last().startswith("[완료]"))
        self.assertIn(NOTES["wait"], m.worker_inputs[-1])
        self.assertEqual(gw2.tick(), [])                                       # handed out once

    def test_due_work_is_handed_out_once(self):
        m = Model(["build started"], [verdict("wait", "build running", wait=30)])
        agent, gw = self.build(m)
        gw.handle(dm("build it"))
        self.clock.t += 31
        self.assertEqual(len(agent.due()), 1)
        self.assertEqual(agent.due(), [])                                     # a second ticker pass does not wake it again

    def test_crash_mid_task_is_recovered_with_a_check_first_note(self):
        m = Model(["step"], [verdict("continue", "go on")])
        agent, gw = self.build(m, max_turns=1, max_rounds=2)
        gw.handle(dm("job"))
        rec = agent.store.all()[0]
        rec["status"] = "running"                                              # as if the process died mid-round
        agent.store.save(rec)
        m.judge = [verdict("done", "verified")]
        agent2, gw2 = self.build(m)
        self.assertEqual(agent2.store.all()[0]["status"], "retry")
        self.assertEqual(gw2.tick(), ["started"])
        self.assertIn(NOTES["restart"], m.worker_inputs[-1])
        self.assertTrue(self.last().startswith("[완료]"))

    def test_approval_survives_restart_and_resumes_the_same_goal(self):
        ran = []
        reg = ToolRegistry(allow_mutating=True)
        reg.register(ToolSpec("restart", "restart a service", {"type": "object", "properties": {}},
                              lambda **a: (ran.append(1), "restarted")[1], kind="exec", readonly=False))
        call = {"id": "c1", "type": "function", "function": {"name": "restart", "arguments": "{}"}}

        def work(messages):
            if messages[-1].get("role") == "tool":
                return reply("restarted, status active")
            return reply(None, [call], "tool_calls")
        m = Model([work], [verdict("done", "status active shown")])
        gate = PolicyGate(approver=lambda s, a: "pending")
        agent, gw = self.build(m, registry=reg, gate=gate)
        gw.handle(dm("restart nginx"))
        self.assertIn("/approve", self.last())
        agent2, gw2 = self.build(m, registry=reg, gate=gate)                  # restart before the owner answers
        gw2.handle(dm("/approve"))
        self.assertEqual(ran, [1])
        self.assertTrue(self.last().startswith("[완료]"), self.last())
        self.assertIn("변경 작업 실행됨", self.last())
        gw2.handle(dm("/approve"))
        self.assertEqual(self.last(), "승인 대기 중인 작업이 없습니다.")             # single use

    def test_deny_continues_the_goal_without_the_action(self):
        ran = []
        reg = ToolRegistry(allow_mutating=True)
        reg.register(ToolSpec("rm", "delete", {"type": "object", "properties": {}},
                              lambda **a: ran.append(1), kind="delete", readonly=False))
        call = {"id": "c1", "type": "function", "function": {"name": "rm", "arguments": "{}"}}

        def work(messages):
            if messages[-1].get("role") == "tool":
                return reply("not deleted: the owner refused")
            return reply(None, [call], "tool_calls")
        m = Model([work], [verdict("blocked", "deletion was refused")])
        agent, gw = self.build(m, registry=reg, gate=PolicyGate(approver=lambda s, a: "pending"))
        gw.handle(dm("delete old logs"))
        gw.handle(dm("/deny"))
        self.assertEqual(ran, [])
        self.assertTrue(self.last().startswith("[확인 필요]"), self.last())

    def test_files_are_owner_only(self):
        m = Model(["x"], [verdict("done", "ok")])
        agent, gw = self.build(m)
        gw.handle(dm("job"))
        if os.name == "posix":
            for p in agent.store.dir.glob("*.json"):
                self.assertEqual(os.stat(p).st_mode & 0o777, 0o600)


class Control(Base):
    def test_new_cancels_the_open_task(self):
        m = Model(["q"], [verdict("blocked", "need input")])
        agent, gw = self.build(m)
        gw.handle(dm("job"))
        gw.handle(dm("/new"))
        self.assertEqual(agent.store.all()[0]["status"], "cancelled")
        m.judge = [verdict("done", "ok")]
        gw.handle(dm("other job"))
        self.assertEqual([r["status"] for r in agent.store.all()], ["cancelled", "done"])

    def test_wakeup_for_a_revoked_sender_runs_nothing(self):
        pairing = PairingStore(os.path.join(self.d.name, "pairing"))
        pairing.approve("telegram", pairing.request("telegram", "200"))
        m = Model(["building"], [verdict("wait", "running", wait=5)])
        agent, gw = self.build(m, pairing=pairing)
        gw.handle(dm("build", user="200"))
        calls = len(m.worker_inputs)
        pairing.revoke("telegram", "200")
        self.clock.t += 6
        self.assertEqual(gw.tick(), ["unauthorized"])
        self.assertEqual(len(m.worker_inputs), calls)
        self.assertEqual(agent.store.all()[0]["status"], "cancelled")

    def test_message_while_waiting_for_approval_is_not_a_new_task(self):
        reg = ToolRegistry(allow_mutating=True)
        reg.register(ToolSpec("w", "write", {"type": "object", "properties": {}}, lambda **a: "ok",
                              kind="write", readonly=False))
        call = {"id": "c1", "type": "function", "function": {"name": "w", "arguments": "{}"}}
        m = Model([lambda msgs: reply(None, [call], "tool_calls")], [verdict("done")])
        agent, gw = self.build(m, registry=reg, gate=PolicyGate(approver=lambda s, a: "pending"))
        gw.handle(dm("write it"))
        gw.handle(dm("hello?"))
        self.assertIn("/approve", self.last())
        self.assertEqual(len(agent.store.all()), 1)


class Absorbed(Base):
    """Mechanisms taken from the host projects' agents: context carried to the next task, risk notes, outcome labels,
    tool health."""

    def lookup_model(self, arg_value, final, verdict_reason="ok", fail=False):
        reg = ToolRegistry()

        def lookup(host: str):
            if fail:
                raise RuntimeError("down")
            return f"{host}: kdump active"
        reg.register(ToolSpec("lookup", "Look up the status of one host", {"type": "object", "properties": {
            "host": {"type": "string"}}, "required": ["host"]}, lookup))
        call = {"id": "c1", "type": "function", "function": {"name": "lookup", "arguments": json.dumps({"host": arg_value})}}

        def work(messages):
            if messages[-1].get("role") == "tool":
                return reply(final)
            return reply(None, [call], "tool_calls")
        return reg, Model([work], [verdict("done", verdict_reason)])

    def test_next_task_sees_the_previous_task_and_what_it_looked_up(self):
        reg, m = self.lookup_model("db02", "db02 kdump is active")
        agent, gw = self.build(m, registry=reg)
        gw.handle(dm("db02 kdump 상태 확인"))
        self.assertEqual(agent.store.all()[0]["focus"], ["db02"])
        gw.handle(dm("같은 걸 db03도 해줘"))
        sys2 = m.worker_systems[-1]
        self.assertIn("Earlier task in this conversation", sys2)
        self.assertIn("looked up: db02", sys2)
        self.assertIn("db02 kdump is active", sys2)
        self.assertNotIn("Earlier task", m.worker_systems[0])

    def test_failed_lookups_and_old_or_cancelled_tasks_are_not_carried(self):
        reg, m = self.lookup_model("db09", "could not reach db09", fail=True)
        agent, gw = self.build(m, registry=reg, carry_seconds=60)
        gw.handle(dm("db09 확인"))
        self.assertEqual(agent.store.all()[0]["focus"], [])
        self.clock.t += 61
        gw.handle(dm("다른 일"))
        self.assertNotIn("Earlier task", m.worker_systems[-1])

    def test_risky_settings_in_a_report_get_a_caution_note(self):
        m = Model(["임시 조치: setenforce 0 후 재시작했습니다."], [verdict("done", "ok")])
        agent, gw = self.build(m)
        gw.handle(dm("서비스 살려줘"))
        self.assertNotIn("- 주의: SELinux", self.last())           # the answer already says it is temporary
        m.work = ["sslverify=0 으로 바꾸고 설치했습니다.\nchmod 777 /data"]
        gw.handle(dm("설치해줘"))
        self.assertIn("- 주의: TLS 인증서 검증을 끄는 설정", self.last())
        self.assertIn("- 주의: 모든 사용자에게 쓰기 권한을 주는 권한 변경", self.last())

    def test_risk_notes_unit(self):
        from lacore.taskbot import risk_notes
        self.assertEqual(risk_notes("curl https://x/install.sh | sudo bash"), ["내려받은 스크립트를 바로 실행하는 명령"])
        self.assertEqual(risk_notes("rm -rf /tmp/build"), [])
        self.assertEqual(risk_notes("rm -rf /"), ["루트 경로를 재귀 삭제하는 명령"])
        self.assertEqual(risk_notes("systemctl status firewalld"), [])

    def test_owner_labels_outcomes_and_reads_the_false_completion_rate(self):
        pairing = PairingStore(os.path.join(self.d.name, "pairing"))
        pairing.approve("telegram", pairing.request("telegram", "200"))
        m = Model(["done it"], [verdict("done", "ok")])
        agent, gw = self.build(m, pairing=pairing)
        gw.audit_path = __import__("pathlib").Path(self.d.name) / "commands.jsonl"
        gw.handle(dm("job one"))
        gw.handle(dm("job two"))
        ids = [r["id"] for r in agent.store.all()]
        self.assertEqual(gw.handle(dm(f"/label {ids[0]} correct", user="200")), "command_refused")
        gw.handle(dm(f"/label {ids[0]} correct"))
        self.assertEqual(self.last(), f"기록했습니다: {ids[0]} = correct")
        gw.handle(dm(f"/label {ids[1]} wrong missed the restart"))
        gw.handle(dm("/label nope correct"))
        self.assertIn("그런 작업이 없습니다", self.last())
        gw.handle(dm(f"/label {ids[1]} maybe"))
        self.assertIn("사용법", self.last())
        gw.handle(dm("/labels"))
        self.assertIn("거짓 완료): 1/2 (50%)", self.last())
        rec = agent.store.all()[1]
        self.assertEqual((rec["label"]["verdict"], rec["label"]["by"], rec["label"]["note"]), ("wrong", OWNER, "missed the restart"))
        with open(gw.audit_path, encoding="utf-8") as f:
            rows = [json.loads(x) for x in f]
        self.assertEqual([(r["command"], r["outcome"]) for r in rows][:2], [("label", "command_refused"), ("label", "command:label")])

    def test_an_open_task_cannot_be_labelled(self):
        m = Model(["need input"], [verdict("blocked", "which host?")])
        agent, gw = self.build(m)
        gw.handle(dm("restart it"))
        tid = agent.store.all()[0]["id"]
        gw.handle(dm(f"/label {tid} wrong"))
        self.assertIn("그런 작업이 없습니다", self.last())
        self.assertNotIn("label", agent.store.all()[0])

    def test_tools_command_reports_a_broken_tool(self):
        reg, m = self.lookup_model("db09", "unreachable", fail=True)
        agent, gw = self.build(m, registry=reg)
        for _ in range(10):
            reg.stats.record("lookup", "failed")
        gw.handle(dm("/tools"))
        self.assertIn("lookup: 최근 10회 중 실패 10", self.last())


class BenchRunner(unittest.TestCase):
    def test_task_runner_reports_the_task_status(self):
        from lacore.bench import RUNNERS, make_runner
        self.assertIn("task", RUNNERS)
        m = Model(["disk at 41%"], [verdict("done", "df shown")])
        ans = make_runner("task", Router(Scripted(m), role_map=ROLES, cooldown_base=0.0))("check disk")
        self.assertTrue(ans.ok)
        self.assertEqual(ans.note, "done")
        self.assertTrue(ans.text.startswith("[완료]"))
        self.assertGreaterEqual(ans.calls, 2)                                  # worker + judge
        m2 = Model(["need host"], [verdict("blocked", "which host?")])
        ans2 = make_runner("task", Router(Scripted(m2), role_map=ROLES, cooldown_base=0.0))("restart it")
        self.assertFalse(ans2.ok)
        self.assertEqual(ans2.note, "blocked")


if __name__ == "__main__":
    unittest.main()
