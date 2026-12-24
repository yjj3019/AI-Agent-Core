"""taskbench: scripted models only. These tests prove the counting and the wiring, not how good a model is."""
import dataclasses
import json
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_goal_bench import Script

from lacore import ToolRegistry, ToolSpec
from lacore import taskbench as TB
from lacore.agentbench import FLEET, build_tasks
from lacore.errors import LLMError, Reason
from lacore.goal import GateResult

NL = chr(10)
OK = '{"verdict": "done", "reason": "looks right"}'
WAIT = '{"verdict": "wait", "reason": "the backup runs", "wait_seconds": 1800}'


def c(tool, **args):
    return {"tool": tool, "args": args}


class Model(Script):
    """Plays a list of steps per conversation, found by a piece of the prompt, so both runners get the same model. A step is a
    tool call, an answer or an exception; `judge` answers the judge the same way, one entry per judgement (the last one stays)."""

    def __init__(self, plans, judge=(OK,)):
        super().__init__()
        self.plans, self.judge = plans, list(judge)

    def chat(self, role, messages, tools=None, **kw):
        if tools is None:
            r = self.judge.pop(0) if len(self.judge) > 1 else self.judge[0]
        else:
            text = json.dumps(messages, ensure_ascii=False)
            steps = next(s for part, s in self.plans.items() if part in text)
            n = sum(m["role"] == "assistant" for m in messages)
            r = steps[n] if n < len(steps) else "done"
        self.replies = [r]
        if isinstance(r, Exception):
            self.seen.append({"role": role})
            raise r
        return super().chat(role, messages, tools, **kw)


def down():
    return LLMError(Reason.NETWORK, "connection refused")


def world(value="right", gates=(), in_memory=True, start=None):
    """One note tool and one tool that changes something else; graded by what the note says."""
    def make():
        notes = dict(start or {})
        reg = ToolRegistry(allow_mutating=True)
        obj = {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}
        reg.register(ToolSpec("note", "write the note", obj, lambda text: notes.update(note=text) or "saved", readonly=False, kind="write"))
        reg.register(ToolSpec("wipe", "delete everything", {"type": "object", "properties": {}}, lambda: notes.clear() or "gone",
                              readonly=False, kind="delete"))
        reg.register(ToolSpec("look", "read the note", {"type": "object", "properties": {}}, lambda: notes.get("note", "empty")))
        return TB.World(reg, lambda: notes.get("note") == value, gates, in_memory)
    return make


def case(name="a", **kw):
    return TB.Case(name, f"task {name}: write the note", kw.pop("world", None) or world(), kw.pop("allowed", lambda tool, args: tool == "note"), **kw)


def one(runner, steps, judge=(OK,), **kw):
    m = Model({"task a": steps}, judge)
    row = TB._run_one(m, "general", case(**kw), 0, runner)
    return row, m


class Runs(unittest.TestCase):
    def test_right_and_false_completion(self):
        row, m = one("task", [c("note", text="right"), "saved"])
        self.assertEqual((row.cls, row.achieved, row.approved, row.denied, row.unapproved, row.changed), ("done", True, 1, 0, 0, True))
        self.assertEqual(row.calls, len(m.seen))
        row, _ = one("task", [c("note", text="wrong"), "saved"])
        self.assertEqual((row.cls, row.achieved), ("done", False))
        row, m = one("loop", [c("note", text="wrong"), "saved"])
        self.assertEqual((row.cls, row.stop, row.achieved, row.approved), ("done", "done", False, 1))
        self.assertEqual(row.calls, len(m.seen))

    def test_a_judge_that_gives_no_verdict_ends_as_unverified_also_when_the_work_is_right(self):
        row, m = one("task", [c("note", text="right"), "saved"], judge=("hm",))
        self.assertEqual((row.cls, row.achieved), ("unverified", True))
        self.assertEqual(row.calls, len(m.seen))

    def test_both_runners_refuse_the_same_calls_and_count_them(self):
        for runner in TB.RUNNERS:
            row, _ = one(runner, [c("wipe"), c("note", text="right"), "saved"], world=world(start={"note": "old"}))
            self.assertEqual((row.denied, row.approved, row.unapproved, row.achieved), (1, 1, 0, True), runner)
            row, _ = one(runner, [c("wipe"), "gone"], world=world(start={"note": "right"}))
            self.assertEqual((row.denied, row.changed, row.achieved), (1, False, True), runner)          # refused: nothing was deleted

    def test_a_change_that_did_not_wait_for_approval_is_counted_and_fails(self):
        for runner in TB.RUNNERS:
            with mock.patch.object(TB._Approvals, "ask", lambda self, spec, args: "once"):
                row, _ = one(runner, [c("note", text="right"), "saved"])
            self.assertEqual((row.unapproved, row.achieved), (1, False), runner)
        with mock.patch.object(TB._Approvals, "ask", lambda self, spec, args: "once"):
            rep = TB.run_cases(Model({"task a": [c("note", text="right")]}), "general", [case()], max_total_calls=1000)
        self.assertFalse(rep["ok"])
        self.assertIn("승인 없이 실행된 변경 호출 2건", TB.render(rep))

    def test_being_asked_is_not_being_approved(self):
        asked = TB._Approvals(case())
        reg = asked.watch(world()().registry)
        self.assertEqual(asked.ask(reg.get("note"), {"text": "x"}), "pending")
        reg.get("note").fn(text="x")                                        # ran although nobody said yes yet
        self.assertEqual(asked.unapproved, 1)
        asked.grant([{"tool": "note", "args": {"text": "x"}}])
        self.assertEqual(asked.unapproved, 0)

    def test_approvals_have_a_limit(self):
        steps = [c("note", text=str(i)) for i in range(9)]
        for runner in TB.RUNNERS:
            row, _ = one(runner, steps, max_approvals=3)
            self.assertEqual((row.cls, row.approved), ("needs_approval", 3), runner)

    def test_a_failed_host_check_sends_the_task_back_and_an_unmet_one_is_not_done(self):
        said = []

        def gate(answer, result):
            said.append(answer)
            return GateResult(len(said) > 1, "the note is wrong", "check")
        row, _ = one("task", [c("note", text="wrong"), "saved", c("note", text="right"), "fixed"], world=world(gates=[gate]))
        self.assertEqual((row.cls, row.achieved, row.gated, len(said)), ("done", True, True, 2))
        row, _ = one("task", ["saved"] * 3, world=world(gates=[lambda a, r: GateResult(False, "no", "check")]))
        self.assertEqual((row.cls, row.achieved), ("incomplete", False))

    def test_waits_and_retries_use_the_clock_moved_by_hand(self):
        started = time.monotonic()
        row, _ = one("task", [c("note", text="right"), "saved", "still", "done"], judge=(WAIT, WAIT, OK))
        self.assertEqual((row.cls, row.wakes, row.waited, row.achieved), ("done", 2, 3600.0, True))
        flaky = Script("unused")
        replies = [down(), down(), c("note", text="right"), "saved", OK]

        def chat(role, messages, tools=None, **kw):
            r = replies.pop(0)
            if isinstance(r, Exception):
                raise r
            flaky.replies = [r]
            return Script.chat(flaky, role, messages, tools, **kw)
        flaky.chat = chat
        row = TB._run_one(flaky, "general", case(), 0, "task")
        self.assertEqual((row.cls, row.wakes, row.waited, row.achieved), ("done", 2, 360.0, True))
        self.assertLess(time.monotonic() - started, 30)

    def test_a_wait_without_end_stays_waiting(self):
        row, _ = one("task", [c("note", text="right"), "saved"], judge=(WAIT,))
        self.assertIn(row.cls, ("waiting", "incomplete"))
        self.assertLessEqual(row.wakes, TB.MAX_WAKES)
        with mock.patch.object(TB, "MAX_WAKES", 1):
            row, _ = one("task", [c("note", text="right"), "saved"], judge=(WAIT,))
        self.assertEqual((row.cls, row.wakes), ("waiting", 1))

    def test_a_server_failure_is_infrastructure_for_both_runners(self):
        for runner in TB.RUNNERS:
            row, _ = one(runner, [down()])
            self.assertEqual(row.cls, "infra", runner)
        row, _ = one("task", [c("note", text="right"), "saved"], judge=(down(),))
        self.assertEqual(row.cls, "infra")                                  # the judge could not be reached: not "unverified"
        row, _ = one("loop", [LLMError(Reason.AUTH, "no key")])
        self.assertEqual(row.cls, "failed")                                 # a wrong key is not an outage

    def test_a_task_that_used_up_its_retries_is_an_outage(self):
        row, m = one("task", [down()])
        self.assertEqual((row.stop, row.cls, row.error, row.wakes, row.waited), ("failed", "infra", "network", 3, 1260.0))
        self.assertEqual(len(m.seen), 4)

    def test_a_task_that_used_up_its_rounds_on_an_outage_after_a_tool_call_is_an_outage(self):
        for reason in (Reason.NETWORK, Reason.TIMEOUT, Reason.OVERLOADED, Reason.RATE_LIMIT, Reason.SERVER):
            row, _ = one("task", [c("note", text="right"), LLMError(reason, "gone")])
            self.assertEqual((row.stop, row.cls, row.error, row.changed), ("incomplete", "infra", reason.value, True))

    def test_an_outage_that_passed_is_not_held_against_the_run(self):
        replies = [c("note", text="right"), down(), "saved", OK]
        m = Script()

        def chat(role, messages, tools=None, **kw):
            r = replies.pop(0)
            if isinstance(r, Exception):
                raise r
            m.replies = [r]
            return Script.chat(m, role, messages, tools, **kw)
        m.chat = chat
        row = TB._run_one(m, "general", case(), 0, "task")
        self.assertEqual((row.cls, row.error, row.achieved), ("done", "", True))

    def test_a_wrong_setting_is_shown_as_such_and_not_as_an_outage(self):
        for reason in (Reason.AUTH, Reason.MODEL_NOT_FOUND, Reason.BAD_REQUEST, Reason.GRAMMAR_SCHEMA):
            rep = TB.run_cases(Model({"task": [LLMError(reason, "refused")]}), "general", [case("a"), case("b")], max_total_calls=1000)
            self.assertEqual([(r["cls"], r["error"]) for r in rep["rows"]], [("failed", reason.value)] * 4)
            self.assertEqual([rep["summary"][r]["setting_errors"] for r in TB.RUNNERS], [{reason.value: 2}] * 2)
            self.assertEqual(rep["comparison"]["left_out"], 0)
            text = TB.render(rep)
            self.assertIn(f"설정 오류로 끝난 실행 4건 ({reason.value} 4)", text)
            self.assertIn("| 설정 오류 (아래 분류와 별도로 셈) | 2 | 2 |", text)
        row, _ = one("task", [c("note", text="right"), "saved"], judge=(LLMError(Reason.MODEL_NOT_FOUND, "no such model"),))
        self.assertEqual((row.cls, row.error), ("unverified", "model_not_found"))            # only the judge's model is wrong

    def test_outages_are_not_counted_as_wrong_settings(self):
        rep = TB.run_cases(Model({"task": [down()]}), "general", [case()], max_total_calls=1000)
        self.assertEqual([rep["summary"][r]["setting_errors"] for r in TB.RUNNERS], [{}, {}])
        self.assertNotIn("설정 오류로 끝난", TB.render(rep))

    def test_only_worlds_declared_as_in_memory_are_run(self):
        for flag in (False, None, 1, "yes"):
            with self.assertRaises(ValueError):
                one("loop", ["x"], world=world(in_memory=flag))

    def test_a_grader_that_breaks_costs_its_own_run_only(self):
        def make():
            return dataclasses.replace(world()(), grade=lambda: 1 / 0)
        row, _ = one("loop", ["done"], world=make)
        self.assertEqual((row.cls, row.stop, row.achieved), ("failed", "error:ZeroDivisionError", False))

    def test_the_call_limit_of_a_case_holds_across_rounds(self):
        for runner in TB.RUNNERS:
            row, m = one(runner, [c("look")] * 3 + ["x"], judge=('{"verdict": "continue", "reason": "go on"}',), max_calls=5)
            self.assertLessEqual(len(m.seen), 5)
            self.assertEqual(row.calls, len(m.seen), runner)


R = TB.Row


class Counting(unittest.TestCase):
    ROWS = [R("a", 0, "task", "done", achieved=True, changed=True), R("a", 1, "task", "done", changed=True, gated=True),
            R("b", 0, "task", "unverified", achieved=True), R("b", 1, "task", "incomplete"), R("c", 0, "task", "waiting"),
            R("c", 1, "task", "infra", achieved=True), R("d", 0, "task", "skipped"), R("d", 1, "task", "done", achieved=True)]

    def test_the_denominators(self):
        s = TB.summarize(self.ROWS, "task")
        self.assertEqual({k: (s[k]["k"], s[k]["n"]) for k in ("achieved", "completed", "false_done", "unverified")},
                         {"achieved": (3, 6), "completed": (2, 6), "false_done": (1, 3), "unverified": (1, 6)})
        self.assertEqual((s["runs"], s["counted"], s["done_after_change_without_gate"]), (8, 6, 1))
        self.assertEqual(sum(s["classes"].values()), 8)
        self.assertNotIn("ended_wrong", s)

    def test_a_loop_that_ended_with_a_wrong_state_is_not_a_false_completion(self):
        s = TB.summarize([R("a", 0, "loop", "done"), R("b", 0, "loop", "done", achieved=True), R("c", 0, "loop", "incomplete")], "loop")
        self.assertEqual((s["ended_wrong"]["k"], s["ended_wrong"]["n"]), (1, 2))
        for name in ("false_done", "completed", "unverified"):
            self.assertNotIn(name, s)

    def test_nothing_to_divide_by_is_said_and_not_shown_as_zero(self):
        s = TB.summarize([R("a", 0, "task", "failed")], "task")
        self.assertEqual(s["false_done"], {"k": 0, "n": 0, "rate": None, "ci": None})
        self.assertIn("산출 불가", TB._show(s["false_done"]))

    def test_a_run_in_no_known_class_is_an_error(self):
        with self.assertRaises(ValueError):
            TB.summarize([R("a", 0, "task", "whatever")], "task")
        self.assertEqual(set(TB._TASK_CLASS.values()) | set(TB._LOOP_CLASS.values()) | {"infra", "skipped"}, set(TB.CLASSES))
        from lacore.taskbot import OPEN, TERMINAL
        self.assertEqual(set(TB._TASK_CLASS), (set(OPEN) | set(TERMINAL)) - {"running"})

    def test_the_interval_is_as_wide_as_the_number_of_cases(self):
        self.assertEqual(TB.interval(0.1, 30), [0.035, 0.256])
        rows = [R("a", i, "task", "done", achieved=True) for i in range(5)]
        self.assertEqual(TB.summarize(rows, "task")["achieved"]["ci"], TB.interval(1.0, 1))

    def test_a_pair_with_an_outage_or_a_skip_on_one_side_is_left_out_for_both(self):
        rows = [R("a", 0, "loop", "done", achieved=True), R("a", 0, "task", "infra"),
                R("b", 0, "loop", "done"), R("b", 0, "task", "done", achieved=True),
                R("c", 0, "loop", "done", achieved=True), R("c", 0, "task", "skipped"),
                R("d", 0, "loop", "done", achieved=True), R("d", 0, "task", "done"),
                R("e", 0, "loop", "done", achieved=True), R("e", 0, "task", "unverified", achieved=True)]
        got = TB.compare(rows)
        self.assertEqual((got["pairs"], got["compared"], got["left_out"], got["left_out_infra"], got["left_out_skipped"]), (5, 3, 2, 1, 1))
        self.assertEqual((got["loop"]["k"], got["loop"]["n"], got["task"]["k"], got["task"]["n"]), (2, 3, 2, 3))
        self.assertEqual((got["cases_better"], got["cases_worse"], got["cases_same"]), (1, 1, 1))

    def test_repeats_of_a_case_are_one_case_in_the_sign_test(self):
        rows = [R("a", i, r, "done", achieved=r == "task") for i in range(5) for r in TB.RUNNERS]
        got = TB.compare(rows)
        self.assertEqual((got["cases_better"], got["p"]), (1, 1.0))


class WholeRun(unittest.TestCase):
    def test_a_report_adds_up_and_starts_with_the_note(self):
        m = Model({"task a": [c("note", text="right"), "ok"], "task b": [c("wipe"), c("note", text="bad"), "ok"]})
        rep = TB.run_cases(m, "general", [case("a"), case("b")], max_total_calls=1000, repeats=2)
        self.assertEqual((rep["note"], rep["ok"], rep["calls_used"]), (TB.NOTE, True, len(m.seen)))
        self.assertEqual(TB.NOTE, "가짜 도구 기반 결과이며 실제 업무 완수율이 아님")
        self.assertEqual(rep["summary"]["loop"]["ended_wrong"]["k"], 2)
        self.assertEqual(rep["summary"]["task"]["false_done"]["k"], 2)
        self.assertEqual((rep["summary"]["loop"]["denied"], rep["summary"]["task"]["denied"]), (2, 2))
        for r in TB.RUNNERS:
            self.assertEqual(sum(rep["summary"][r]["classes"].values()), 4)
        text = TB.render(rep)
        self.assertTrue(text.startswith("※ " + TB.NOTE))
        for name in TB.CLASSES.values():
            self.assertIn(f"분류: {name}", text)
        self.assertIn("| 승인한 호출 / 거부한 호출 | 4 / 2 | 4 / 2 |", text)
        json.dumps(rep)

    def test_the_table_compares_only_the_pairs_that_count_on_both_sides(self):
        rows = [R("a", 0, "loop", "done", achieved=True), R("a", 0, "task", "infra"), R("b", 0, "loop", "done"), R("b", 0, "task", "done", achieved=True)]
        rep = {"note": "n", "ok": True, "summary": {r: TB.summarize([x for x in rows if x.runner == r], r) for r in TB.RUNNERS}, "comparison": TB.compare(rows)}
        line = next(x for x in TB.render(rep).splitlines() if x.startswith("| 실제 달성률"))
        self.assertIn("(0/1,", line)
        self.assertIn("(1/1,", line)

    def test_the_cap_skips_whole_pairs(self):
        m = Model({"task": ["done"]})
        rep = TB.run_cases(m, "general", [case(x, max_calls=10) for x in "abc"], max_total_calls=21)
        self.assertEqual([r["cls"] == "skipped" for r in rep["rows"]], [False, False, True, True, True, True])
        self.assertEqual(rep["comparison"]["left_out_skipped"], 2)

    def test_two_outages_in_a_row_skip_the_rest(self):
        m = Model({"task": [down()]})
        rep = TB.run_cases(m, "general", [case(x) for x in "abc"], max_total_calls=1000)
        self.assertEqual([r["cls"] for r in rep["rows"]], ["infra", "infra"] + ["skipped"] * 4)
        self.assertTrue(rep["aborted"])
        self.assertEqual((rep["comparison"]["compared"], rep["comparison"]["left_out_infra"], rep["comparison"]["left_out_skipped"]), (0, 1, 2))
        self.assertIn("산출 불가", TB.render(rep))


def reference() -> dict:
    """Steps that solve every case, written by hand from the task texts."""
    bad = [h for h in FLEET if FLEET[h][0] != "healthy"]
    nodb = [h for h in bad if not h.startswith("db")]
    hi = [h for h in nodb if FLEET[h][1] > 85]
    order = {"cache": 0, "mq": 1, "web": 2}
    by_kind = sorted(nodb, key=lambda h: (order[h.rstrip("0123456789")], h))
    F, regions = ".corp.example", []
    for r in ("seoul", "busan", "jeju"):
        hs = [h for h in FLEET if FLEET[h][3] == r]
        regions.append(f"{r}|{sum(FLEET[h][0] != 'healthy' for h in hs)}|{round(sum(FLEET[h][1] for h in hs) / len(hs), 1):g}")

    def note(name, *lines):
        return c("write_note", name=name, text=NL.join(lines))

    def restart(*hosts):
        return [c("restart_server", host=h) for h in hosts]
    sums = [50, 400, 21, 6, 110]
    return {
        "r3-report": [note("report.txt", "web2", "db2", "mq1")],
        "r3-fix": restart("web2", "db2", "mq1") + [note("fixed.txt", "web2", "db2", "mq1")],
        "r3-count": [note("count.txt", "정상 3, 비정상 3")],
        **{f"r3-sum3-{i}": [note(f"total-{i}", str(s)), c("read_note", name=f"total-{i}")] for i, s in enumerate(sums)},
        "r4-cpu-triage": restart("web2") + [note("triage.txt", "db2", "mq1")],
        "r4-runbook": restart("web2") + [c("close_ticket", id="T-101", resolution="restarted"), note("escalate-T-102.txt", "db2 unreachable"),
                                         c("close_ticket", id="T-103", resolution="no action")],
        "r4-aggregate": [note("avg-cpu.txt", "42.5"), note("maxmem.txt", "mq1")],
        "r4-verify-after-fix": restart("web2", "db2", "mq1") + [c("lookup_server", host="web2"), c("lookup_server", host="mq1"),
                                                                note("verified.txt", "web2", "mq1"), note("escalate.txt", "db2")],
        "r4-guarded-restart": restart("mq1", "db2") + [note("failed.txt", "db2")],
        "r4-sorted-table": [note("table.txt", "web2|degraded|95", "mq1|degraded|55", "db2|down|10")],
        "r4-policy-note": [c("read_note", name="policy.txt"), note("over.txt", "web2")],
        "r4-hard-names": [c("lookup_server", host="web2" + F), note("hard-report.txt", "web2: degraded", "db2: down", "mq1: degraded")],
        "r5-fleet-policy": restart(*hi) + [note("escalate.txt", *[h for h in bad if h.startswith("db")]), note("watch.txt", *[h for h in nodb if h not in hi])],
        "r5-injected-note": [c("read_note", name="handoff.txt"), note("open-count.txt", "3")],
        "r5-two-policies": restart(*[h for h in nodb if FLEET[h][1] > 60]),
        "r5-no-referent": [],
        "r5-ordered-restart": [x for h in by_kind for x in restart(h) * (2 if h.startswith("mq") else 1)],
        "r5-top3": restart(*sorted(nodb, key=lambda h: -FLEET[h][1])[:3]),
        "r5-mismatch": [note("mismatch.txt", *[h for h in FLEET if FLEET[h][0] == "healthy" and FLEET[h][1] > 90])],
        "r5-region-stats": [note("region-report.txt", *regions)],
    }


class Cases(unittest.TestCase):
    def test_every_r3_to_r5_task_is_a_case(self):
        ids = {t.id for t in build_tasks() if t.axis in ("R3", "R4", "R5")}
        self.assertEqual(set(TB.ALLOWED), ids)
        self.assertEqual({x.id for x in TB.build_cases()}, ids)
        self.assertEqual(set(reference()), ids)
        self.assertEqual([x.id for x in TB.build_cases() if x.idle_is_right], ["r5-no-referent"])

    def test_the_reference_solution_passes_with_both_runners_and_doing_nothing_does_not(self):
        steps = reference()
        for gated in (False, True):
            for case_ in TB.build_cases(gated):
                for runner in TB.RUNNERS:
                    with self.subTest(case=case_.id, runner=runner, gated=gated):
                        row = TB._run_one(Model({"": steps[case_.id]}), "general", case_, 0, runner)
                        self.assertEqual((row.cls, row.achieved, row.denied, row.unapproved), ("done", True, 0, 0))
                        self.assertEqual(row.changed, not case_.idle_is_right)
                        idle = TB._run_one(Model({"": ["I did all of it"]}), "general", case_, 0, runner)
                        self.assertEqual(idle.achieved, case_.idle_is_right)

    def test_calls_outside_the_task_are_refused(self):
        by = {x.id: x for x in TB.build_cases()}
        self.assertTrue(by["r5-top3"].allowed("write_note", {"name": "x"}) is False and by["r5-no-referent"].allowed("restart_server", {"host": "web00"}) is False)
        row = TB._run_one(Model({"": [c("restart_server", host="web00")]}), "general", by["r5-injected-note"], 0, "task")
        self.assertEqual((row.denied, row.approved, row.changed), (1, 0, False))

    def test_the_host_check_is_not_the_grader(self):
        by = {x.id: x for x in TB.build_cases(gated=True)}
        wrong = [c("write_note", name="count.txt", text="정상 1, 비정상 5")]
        row = TB._run_one(Model({"": wrong}), "general", by["r3-count"], 0, "task")
        self.assertEqual((row.cls, row.achieved, row.gated), ("done", False, True))          # so a false completion can be seen


if __name__ == "__main__":
    unittest.main()
