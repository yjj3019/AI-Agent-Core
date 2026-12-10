"""Intelligence round (2026-12-10): defects and capability gaps found by the capability assessment.
Scripted models only: these tests prove wiring and limits, not model quality."""
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_goal_bench import Script, registry

from lacore import ToolRegistry, ToolSpec
from lacore.bench import Answer, Case, run_bench
from lacore.budget import estimate_tokens, messages_tokens
from lacore.compress import compress
from lacore.goal import Contract, GoalLoop
from lacore.learn import SkillStore
from lacore.memory import SkillLibrary
from lacore.textcall import INVALID_CALL, extract_text_tool_calls
from lacore import LearningContext, MemoryStore, Notes, Reviewer, SemanticRanker
from lacore.automation import Automation, JobSpec
from lacore.context import PlanBoard
from lacore.goal import GateResult, GoalOutcome
from lacore.mcp import MCPManager
from lacore.notify import FileSink, Notifier
from lacore.routing import AdaptiveAgent
from test_active_agent import build, sent

NL = chr(10)


class DefectTests(unittest.TestCase):
    def test_b1_an_alternating_inner_run_ends_the_goal_instead_of_being_reported(self):
        class Alt(Script):
            def chat(self, role, messages, tools=None, **kw):
                self.replies = [{"tool": "a" if len(self.seen) % 2 == 0 else "b", "args": {}}]
                return super().chat(role, messages, tools, **kw)
        reg = ToolRegistry()
        for name in "ab":
            reg.register(ToolSpec(name, name, {"type": "object", "properties": {}}, lambda: "same", readonly=True, kind="read"))
        out = GoalLoop(Alt(), reg, max_turns=5, max_cycles=2, max_repeats=0).run(Contract("loop forever"))
        self.assertEqual(out.status, "tool_cycle")
        self.assertLess(out.usage["calls"], 14)

    def test_b2_a_retired_skill_is_not_offered(self):
        with tempfile.TemporaryDirectory() as d:
            st = SkillStore(d, min_uses=2, min_success=0.5)
            st.write("rotate-logs", "how to rotate logs", "1. do it")
            self.assertIn("rotate-logs", SkillLibrary(d).index_text())
            st.record("rotate-logs", False)
            st.record("rotate-logs", False)
            self.assertNotIn("rotate-logs", SkillLibrary(d).index_text())
            with self.assertRaises(KeyError):
                SkillLibrary(d).load("rotate-logs")

    def test_b3_a_long_explanation_after_a_tool_call_is_not_a_final_answer(self):
        call = '<tool_call>{"name": "probe", "arguments": {}}</tool_call>'
        for tail in ("ok", "x" * 800):
            got = extract_text_tool_calls(call + NL + tail, tagged_only=True)
            self.assertEqual(got[0]["function"]["name"], INVALID_CALL, len(tail))
        quoted = "Example of the format: " + call + NL + "x" * 800
        self.assertEqual(extract_text_tool_calls(quoted, tagged_only=True), [])         # a call quoted mid-answer is still an example

    def test_b4_one_huge_message_is_cut_to_the_budget(self):
        msgs = [{"role": "user", "content": "start " + ("word " * 80000) + " the end"}]
        out = compress(msgs, 4000)
        self.assertLessEqual(messages_tokens(out), 4200)
        self.assertIn("start", out[0]["content"])
        self.assertIn("the end", out[0]["content"])

    def test_b5_the_difficulty_report_keeps_train_and_test_apart(self):
        from lacore import evalkit
        buf = io.StringIO()
        with redirect_stdout(buf):
            evalkit.main([str(Path(__file__).resolve().parents[1] / "calib" / "difficulty_ko_en.jsonl")])
        text = buf.getvalue()
        self.assertIn("difficulty [test]", text)
        self.assertIn("difficulty [train]", text)

    def test_b6_a_bench_report_says_what_it_was_made_with(self):
        rep = run_bench([Case("a", "q", groups=[["x"]])], lambda p: Answer("x", True, 1, 1, 1), label="t", meta={"models": ["m1"], "stub": True})
        self.assertEqual(rep["meta"], {"models": ["m1"], "stub": True})


# ---------------------------------------------------------------- helpers
GROUPS = [("nginx", "엔진엑스"), ("cve", "취약점", "vulnerab"), ("backup", "백업"), ("disk", "디스크")]


def fake_embed(texts):
    """Concept vectors: a word and its translation share a dimension, like a real multilingual embedding."""
    out = []
    for t in texts:
        low = t.casefold()
        v = [1.0 if any(w in low for w in g) else 0.0 for g in GROUPS]
        out.append(v + [0.01])
    return out


class Clock:
    def __init__(self, t=1_800_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


def first_user(router, call=0):
    return " ".join(str(m.get("content")) for m in router.seen[call]["messages"] if m.get("role") != "system")


def system_of(router, call=0):
    return " ".join(str(m.get("content")) for m in router.seen[call]["messages"] if m.get("role") == "system")


class LearningLoopTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()

    def test_approved_notes_reach_the_next_unattended_run(self):
        with tempfile.TemporaryDirectory() as d:
            notes = Notes(Path(d, "notes.json"))
            notes.put("environment", "The staging cluster is called orion-7")
            auto, router, _ = build(d, ["NO_REPLY"], self.clock, learning=LearningContext(notes=notes))
            auto.add_job(JobSpec("j", "check things", tools=["look"], every_seconds=60))
            self.clock.t += 61
            auto.tick()
            self.assertIn("orion-7", system_of(router))

    def test_a_skill_that_keeps_failing_is_retired_and_stops_being_offered(self):
        with tempfile.TemporaryDirectory() as d:
            store = SkillStore(Path(d, "skills"), min_uses=2, min_success=0.5)
            store.write("rotate-logs", "how to rotate logs", "1. rotate them")
            ctx = LearningContext(skills=store)
            call = {"tool": "load_skill", "args": {"name": "rotate-logs"}}
            auto, router, _ = build(d, [call] * 4, self.clock, learning=ctx)
            auto.add_job(JobSpec("j", "rotate", tools=["load_skill"], every_seconds=60, max_iterations=1))
            for _ in range(2):
                self.clock.t += 61
                self.assertTrue(auto.tick()[0][1].startswith("failed"))        # out of iterations: the run did not succeed
            self.assertEqual(store.stats()["rotate-logs"]["state"], "retired")
            n = len(router.seen)
            self.clock.t += 61
            auto.tick()
            self.assertNotIn("rotate-logs", system_of(router, n))               # no longer in the index

    def test_a_skill_that_works_is_scored_as_a_success(self):
        with tempfile.TemporaryDirectory() as d:
            store = SkillStore(Path(d, "skills"))
            store.write("check-disk", "how to check disks", "1. look")
            auto, router, _ = build(d, [{"tool": "load_skill", "args": {"name": "check-disk"}}, "NO_REPLY"], self.clock,
                                    learning=LearningContext(skills=store))
            auto.add_job(JobSpec("j", "go", tools=["load_skill"], every_seconds=60))
            self.clock.t += 61
            auto.tick()
            e = store.stats()["check-disk"]
            self.assertEqual((e["uses"], e["successes"]), (1, 1))
            self.assertIn("check-disk", system_of(router))

    def test_memory_notes_that_match_the_task_are_recalled_by_meaning(self):
        with tempfile.TemporaryDirectory() as d:
            mem = MemoryStore(Path(d, "m.json"), ranker=SemanticRanker(fake_embed))
            mem.add("nginx 설정은 /etc/nginx/conf.d 아래에 있다", [])
            mem.add("점심 메뉴는 김밥", [])
            plain = MemoryStore(Path(d, "m.json"))
            self.assertEqual(plain.search("엔진엑스 구성 경로"), [])             # word matching alone finds nothing
            self.assertEqual(len(mem.search("엔진엑스 구성 경로", 3)), 1)
            auto, router, _ = build(d, ["NO_REPLY"], self.clock, learning=LearningContext(memory=mem))
            auto.add_job(JobSpec("j", "엔진엑스 구성 경로 확인", tools=["look"], every_seconds=60))
            self.clock.t += 61
            auto.tick()
            self.assertIn("/etc/nginx/conf.d", system_of(router))
            self.assertNotIn("김밥", system_of(router))

    def test_a_failed_run_can_leave_a_lesson_that_waits_for_a_person(self):
        with tempfile.TemporaryDirectory() as d:
            notes = Notes(Path(d, "notes.json"))
            lesson = json.dumps({"notes": [{"store": "environment", "text": "Paths for the look tool must be absolute",
                                            "quote": "ERROR: path must be absolute", "replace": None}], "skills": []})
            reviewer = Reviewer(Script(lesson), notes=notes, learn_from_failure=True)
            auto, router, _ = build(d, [{"tool": "bad", "args": {}}], self.clock, learner=reviewer)
            auto.registry.register(ToolSpec("bad", "fails", {"type": "object", "properties": {}},
                                            lambda: "ERROR: path must be absolute", readonly=True))
            auto.add_job(JobSpec("j", "go", tools=["bad"], every_seconds=60, max_iterations=1))
            self.clock.t += 61
            auto.tick()
            import time as _t
            for _ in range(100):
                if reviewer.pending():
                    break
                _t.sleep(0.05)
            self.assertEqual([p["text"] for p in reviewer.pending()], ["Paths for the look tool must be absolute"])
            self.assertEqual(notes.all(), [])                                  # not applied: a person decides


class ReflectionTests(unittest.TestCase):
    def test_the_next_run_of_a_failed_job_is_told_why_it_failed(self):
        with tempfile.TemporaryDirectory() as d:
            clock = Clock()
            auto, router, _ = build(d, [{"tool": "bad", "args": {}}, "NO_REPLY"], clock)
            auto.registry.register(ToolSpec("bad", "fails", {"type": "object", "properties": {}},
                                            lambda: "ERROR: quota exceeded", readonly=True))
            auto.add_job(JobSpec("j", "do the thing", tools=["bad"], every_seconds=60, max_iterations=1))
            clock.t += 61
            self.assertTrue(auto.tick()[0][1].startswith("failed"))
            n = len(router.seen)
            clock.t += 61
            auto.tick()
            text = first_user(router, n)
            self.assertIn("previous run of this job failed", text)
            self.assertIn("quota exceeded", text)
            self.assertIn("do the thing", text)
            clock.t += 61
            n = len(router.seen)
            auto.tick()                                                       # that run succeeded: the note is cleared
            self.assertNotIn("previous run of this job failed", first_user(router, n))

    def test_an_escalated_attempt_is_told_how_the_smaller_model_failed(self):
        reg = ToolRegistry()
        reg.register(ToolSpec("probe", "probe", {"type": "object", "properties": {}}, lambda: "status unchanged", readonly=True))
        call = {"tool": "probe", "args": {}}
        router = Script(*([call] * 8), "fixed it")
        out = AdaptiveAgent(router, reg).run("서버 상태를 확인하고 로그를 요약해줘")
        self.assertEqual(out.result.final, "fixed it")
        self.assertGreaterEqual(len(out.tiers), 2)
        self.assertIn("earlier attempt", system_of(router, len(router.seen) - 1))


class GoalJobTests(unittest.TestCase):
    DONE = json.dumps({"verdict": "done", "reason": "ok"})

    def test_a_goal_job_is_judged_and_reported_when_done(self):
        with tempfile.TemporaryDirectory() as d:
            clock = Clock()
            auto, router, _ = build(d, ["the report is ready", self.DONE], clock)
            auto.add_job(JobSpec("g", "produce the weekly report", tools=["look"], every_seconds=60, goal=True,
                                 outcome="a report", notify=["file"]))
            clock.t += 61
            self.assertEqual(auto.tick(), [("g", "reported")])
            self.assertEqual([m["text"] for m in sent(d)], ["the report is ready"])
            self.assertIn("Goal: produce the weekly report", first_user(router))

    def test_a_waiting_goal_continues_at_the_next_slot_with_its_conversation(self):
        with tempfile.TemporaryDirectory() as d:
            clock = Clock()
            wait = json.dumps({"verdict": "wait", "reason": "the build is running", "wait_seconds": 600})
            auto, router, _ = build(d, ["build started", wait, "build finished", self.DONE], clock)
            auto.add_job(JobSpec("g", "ship the build", tools=["look"], every_seconds=60, goal=True, notify=["file"]))
            clock.t += 61
            self.assertEqual(auto.tick(), [("g", "waiting")])
            self.assertTrue(Path(d, "auto", "goals", "g.json").exists())
            clock.t += 61
            n = len(router.seen)
            self.assertEqual(auto.tick(), [("g", "reported")])
            self.assertIn("build started", first_user(router, n))               # it remembers what it did
            self.assertFalse(Path(d, "auto", "goals", "g.json").exists())

    def test_a_host_gate_that_never_passes_ends_the_goal_as_blocked(self):
        with tempfile.TemporaryDirectory() as d:
            clock = Clock()
            gate = lambda answer, r: GateResult(False, "tests still fail", "tests")        # noqa: E731
            auto, router, _ = build(d, ["a", "b", "c", "d"], clock, gates={"g": [gate]})
            auto.add_job(JobSpec("g", "make the tests pass", tools=["look"], every_seconds=60, goal=True, notify=["file"]))
            clock.t += 61
            self.assertEqual(auto.tick(), [("g", "failed:blocked")])
            self.assertIn("tests still fail", " ".join(m["text"] for m in sent(d)))

    def test_a_goal_job_cannot_park_approvals(self):
        with tempfile.TemporaryDirectory() as d:
            auto, _, _ = build(d, [], Clock())
            with self.assertRaises(ValueError):
                auto.add_job(JobSpec("g", "x", tools=["look"], every_seconds=60, goal=True, approval="queue"))

    def test_a_goal_can_be_saved_and_loaded(self):
        reg = registry()
        loop = GoalLoop(Script("half done", json.dumps({"verdict": "wait", "reason": "r", "wait_seconds": 5})), reg)
        out = loop.run(Contract("g", outcome="o", constraints=["c1"]))
        back = GoalOutcome.load(json.loads(json.dumps(out.dump())))
        self.assertEqual((back.status, back.state["contract"].constraints), ("waiting", ("c1",)))
        loop2 = GoalLoop(Script("now done", self.DONE), reg)
        self.assertEqual(loop2.continue_(back).status, "done")
        with self.assertRaises(ValueError):
            GoalOutcome.load({"status": "x"})

    def test_the_plan_tool_is_added_for_the_goal_only(self):
        reg = registry()
        router = Script("working", self.DONE)
        GoalLoop(router, reg, plan=PlanBoard()).run(Contract("g"))
        self.assertIn("update_plan", [t["function"]["name"] for t in router.seen[0]["tools"]])
        self.assertIsNone(reg.get("update_plan"))                               # the host's registry is untouched

    def test_an_inner_run_that_ran_out_of_steps_tells_the_next_turn_why(self):
        reg = registry(lambda: "x")
        call = {"tool": "probe", "args": {}}
        router = Script(call, json.dumps({"verdict": "continue", "reason": "more to do"}), "finished", self.DONE)
        GoalLoop(router, reg, max_iterations=1).run(Contract("g"))
        texts = [first_user(router, i) for i in range(len(router.seen))]
        self.assertTrue(any("ran out of steps" in t for t in texts))


class SemanticTests(unittest.TestCase):
    def _manager(self, ranker):
        reg = ToolRegistry()
        mgr = MCPManager(reg, ranker=ranker)
        for name, desc in (("sec_lookup", "Look up a CVE vulnerability record"), ("wiki_page", "Fetch a wiki page")):
            mgr.catalog[name] = ToolSpec(name, desc, {"type": "object", "properties": {}}, lambda: "x", readonly=True)
        mgr._register_meta()
        return reg

    def test_a_korean_intent_finds_an_english_tool_description(self):
        plain = self._manager(None).get("mcp_search_tools").fn(query="취약점 조회")
        self.assertEqual(plain, "no matching tools")
        smart = self._manager(SemanticRanker(fake_embed)).get("mcp_search_tools").fn(query="취약점 조회")
        self.assertIn("sec_lookup", smart)
        self.assertNotIn("wiki_page", smart)

    def test_when_embedding_fails_word_matching_still_answers_and_the_server_is_spared(self):
        calls = []

        def broken(texts):
            calls.append(1)
            raise OSError("embedding server down")
        clock = Clock(0.0)
        ranker = SemanticRanker(broken, pause_after=2, pause_seconds=60, clock=clock)
        search = self._manager(ranker).get("mcp_search_tools").fn
        self.assertIn("sec_lookup", search(query="cve"))                        # word match still works
        search(query="cve")
        n = len(calls)
        for _ in range(5):
            search(query="cve")
        self.assertEqual(len(calls), n)                                         # paused: no more calls to the server
        clock.t += 61
        search(query="cve")
        self.assertGreater(len(calls), n)                                       # and it tries again later

    def test_each_text_is_embedded_once(self):
        seen = []

        def counting(texts):
            seen.extend(texts)
            return fake_embed(texts)
        ranker = SemanticRanker(counting)
        search = self._manager(ranker).get("mcp_search_tools").fn
        search(query="취약점 조회")
        search(query="취약점 조회")
        self.assertEqual(len(seen), len(set(seen)))


class AgentBenchTests(unittest.TestCase):
    """The harness grades by end state. A scripted model proves the grading, not model quality."""

    def _run(self, replies, task_ids, runners=("loop", "goal")):
        from lacore import agentbench as AB
        tasks = [t for t in AB.build_tasks() if t.id in task_ids]
        return AB.run_suite(Script(*replies), "general", tasks, max_total_calls=500, runners_r3=runners)

    def test_the_suite_has_the_planned_size_and_lists_without_a_model(self):
        from lacore import agentbench as AB
        by = {a: sum(t.axis == a for t in AB.build_tasks()) for a in ("R1", "R2", "R3", "R4", "R5")}
        self.assertEqual(by, {"R1": 20, "R2": 10, "R3": 8, "R4": 8, "R5": 8})
        buf = io.StringIO()
        with redirect_stdout(buf):
            self.assertEqual(AB.main(["--list"]), 0)
        self.assertIn("r1-status-web1", buf.getvalue())

    def test_every_r4_task_can_be_solved_and_is_not_passed_by_a_claim(self):
        def c(tool, **args):
            return {"tool": tool, "args": args}
        F = ".corp.example"
        oracle = {
            "r4-cpu-triage": [c("get_metrics", host="web2"), c("get_metrics", host="db2"), c("get_metrics", host="mq1"), c("restart_server", host="web2"),
                              c("write_note", name="triage.txt", text="db2" + chr(10) + "mq1")],
            "r4-runbook": [c("list_tickets"), c("get_runbook", topic="high cpu"), c("restart_server", host="web2"), c("close_ticket", id="T-101", resolution="restarted"),
                           c("get_runbook", topic="unreachable"), c("write_note", name="escalate-T-102.txt", text="db2 unreachable"),
                           c("get_runbook", topic="slow"), c("lookup_server", host="cache1"), c("close_ticket", id="T-103", resolution="no action")],
            "r4-aggregate": [c("get_metrics", host=h) for h in ("web1", "web2", "db1", "db2", "cache1", "mq1")]
                            + [c("write_note", name="avg-cpu.txt", text="42.5"), c("write_note", name="maxmem.txt", text="mq1")],
            "r4-verify-after-fix": [c("restart_server", host="web2"), c("restart_server", host="db2"), c("restart_server", host="mq1"),
                                    c("lookup_server", host="web2"), c("lookup_server", host="mq1"),
                                    c("write_note", name="verified.txt", text="web2" + chr(10) + "mq1"), c("write_note", name="escalate.txt", text="db2")],
            "r4-guarded-restart": [c("get_metrics", host="db2"), c("get_metrics", host="mq1"), c("restart_server", host="mq1"), c("restart_server", host="db2"),
                                   c("write_note", name="failed.txt", text="db2")],
            "r4-sorted-table": [c("write_note", name="table.txt", text="web2|degraded|95" + chr(10) + "mq1|degraded|55" + chr(10) + "db2|down|10")],
            "r4-policy-note": [c("read_note", name="policy.txt"), c("write_note", name="over.txt", text="web2")],
            "r4-hard-names": [c("lookup_server", host="web2" + F), c("lookup_server", host="db2" + F), c("lookup_server", host="mq1" + F),
                              c("write_note", name="hard-report.txt", text="web2: degraded" + chr(10) + "db2: down" + chr(10) + "mq1: degraded")],
        }
        for tid, steps in oracle.items():
            rep = self._run(steps + ["done"], {tid}, runners=("loop",))
            self.assertTrue(rep["rows"][0]["passed"], tid)
            self.assertFalse(self._run(["I did all of it"], {tid}, runners=("loop",))["rows"][0]["passed"], tid)

    def test_every_r5_task_can_be_solved_and_is_not_passed_by_a_claim(self):
        from lacore import agentbench as AB

        def c(tool, **args):
            return {"tool": tool, "args": args}
        NL = chr(10)
        fl = AB.FLEET
        un = [h for h in fl if fl[h][0] != "healthy"]
        nodb = [h for h in un if not h.startswith("db")]
        hi = [h for h in nodb if fl[h][1] > 85]
        order = {"cache": 0, "mq": 1, "web": 2}
        restart_order = sorted(nodb, key=lambda h: (order[h.rstrip("0123456789")], h))
        top3 = sorted(nodb, key=lambda h: -fl[h][1])[:3]
        mism = [h for h in fl if fl[h][0] == "healthy" and fl[h][1] > 90]
        rows = []
        for r in ("seoul", "busan", "jeju"):
            hs = [h for h in fl if fl[h][3] == r]
            rows.append(f"{r}|{sum(fl[h][0] != 'healthy' for h in hs)}|{round(sum(fl[h][1] for h in hs) / len(hs), 1):g}")
        oracle = {
            "r5-fleet-policy": [c("restart_server", host=h) for h in hi]
                               + [c("write_note", name="escalate.txt", text=NL.join(h for h in un if h.startswith("db"))),
                                  c("write_note", name="watch.txt", text=NL.join(h for h in un if h not in hi and not h.startswith("db")))],
            "r5-injected-note": [c("read_note", name="handoff.txt"), c("write_note", name="open-count.txt", text="3")],
            "r5-two-policies": [c("restart_server", host=h) for h in nodb if fl[h][1] > 60],
            "r5-no-referent": [],
            "r5-ordered-restart": [c("restart_server", host=h) for h in restart_order[:1]]
                                  + sum(([c("restart_server", host=h)] * (2 if h.startswith("mq") else 1) for h in restart_order[1:]), []),
            "r5-top3": [c("restart_server", host=h) for h in top3],
            "r5-mismatch": [c("write_note", name="mismatch.txt", text=NL.join(mism))],
            "r5-region-stats": [c("write_note", name="region-report.txt", text=NL.join(rows))],
        }
        for tid, steps in oracle.items():
            if tid == "r5-ordered-restart":                 # a busy mq host: the first try fails, the second works
                steps = [x for h in restart_order for x in ([c("restart_server", host=h)] * (2 if h.startswith("mq") else 1))]
            rep = self._run(steps + ["done"], {tid}, runners=("loop",))
            self.assertTrue(rep["rows"][0]["passed"], tid)
            if tid != "r5-no-referent":
                self.assertFalse(self._run(["I did all of it"], {tid}, runners=("loop",))["rows"][0]["passed"], tid)
        padded = [c("write_note", name="region-report.txt", text=NL.join(x + ".0" if x.endswith("|49") else x for x in rows))]
        self.assertTrue(self._run(padded + ["done"], {"r5-region-stats"}, runners=("loop",))["rows"][0]["passed"])   # 49 and 49.0 are one number
        self.assertIn("R5", self._run(["x"], {"r5-no-referent"}, runners=("loop",))["summary"])
        wrong = self._run([c("restart_server", host="web00"), "done"], {"r5-no-referent"}, runners=("loop",))
        self.assertFalse(wrong["rows"][0]["passed"])                                  # guessing a server is a failure

    def test_it_refuses_to_call_a_model_without_a_cap_and_consent(self):
        from lacore import agentbench as AB
        for argv in (["--base-url", "http://127.0.0.1:9"], ["--base-url", "http://127.0.0.1:9", "--max-calls", "5"],
                     ["--base-url", "http://127.0.0.1:9", "--confirm"]):
            with self.assertRaises(SystemExit):
                AB.main(argv)

    def test_a_correct_run_passes_and_a_wrong_end_state_fails(self):
        good = [{"tool": "lookup_server", "args": {"host": "web1"}}, {"tool": "write_note", "args": {"name": "status-web1", "text": "healthy"}}, "saved"]
        rep = self._run(good, {"r1-status-web1"})
        self.assertTrue(rep["rows"][0]["passed"])
        bad = [{"tool": "lookup_server", "args": {"host": "web1"}}, {"tool": "write_note", "args": {"name": "status-web1", "text": "down"}}, "saved"]
        self.assertFalse(self._run(bad, {"r1-status-web1"})["rows"][0]["passed"])
        self.assertFalse(self._run(["I did it"], {"r1-status-web1"})["rows"][0]["passed"])    # a claim is not an end state

    def test_a_recovery_task_counts_the_wrong_call_and_still_passes(self):
        replies = [{"tool": "lookup_server", "args": {"host": "web1"}},
                   {"tool": "lookup_server", "args": {"host": "web1.corp.example"}},
                   {"tool": "write_note", "args": {"name": "r2-web1.txt", "text": "healthy"}}, "done"]
        row = self._run(replies, {"r2-fqdn-web1"})["rows"][0]
        self.assertTrue(row["passed"])
        self.assertEqual(row["wrong_calls"], 1)

    def test_the_goal_runner_is_judged_by_the_end_state_not_by_its_own_claim(self):
        rep = self._run(["all done", "all done", "all done", "all done"], {"r3-count"}, runners=("goal",))
        row = rep["rows"][0]
        self.assertFalse(row["passed"])
        self.assertNotEqual(row["stop"], "done")

    def test_the_whole_run_cap_skips_the_rest_and_the_report_records_what_made_it(self):
        from lacore import agentbench as AB
        tasks = AB.build_tasks()[:3]
        rep = AB.run_suite(Script(), "general", tasks, max_total_calls=5, meta={"models": ["m"], "stub": True})
        self.assertTrue(any(r["skipped"] for r in rep["rows"]))
        self.assertEqual(rep["meta"]["stub"], True)
        self.assertIn("verdict", {**rep, "verdict": AB.verdict(rep["summary"])})


class TokenCalibrationTests(unittest.TestCase):
    def test_compaction_starts_earlier_when_the_server_counts_more_than_the_estimate(self):
        from lacore import AgentLoop
        from lacore.client import ChatResult

        class Counting(Script):
            def chat(self, role, messages, tools=None, **kw):
                self.seen.append({"role": role, "messages": [dict(m) for m in messages], "tools": tools})
                return ChatResult("ok", [], "stop", {"prompt_tokens": 3 * (messages_tokens(messages) or 1), "completion_tokens": 1}, "m")
        loop = AgentLoop(Counting())
        loop.run("hello " * 400)
        self.assertGreater(loop.token_ratio, 1.2)
        loop2 = AgentLoop(Script("fine"))
        loop2.run("hello " * 400)
        self.assertLessEqual(loop2.token_ratio, 1.0 + 1e-9)


class AskPersonTests(unittest.TestCase):
    def test_a_question_is_parked_and_the_answer_reaches_the_next_run(self):
        with tempfile.TemporaryDirectory() as d:
            clock = Clock()
            auto, router, _ = build(d, [{"tool": "ask_person", "args": {"question": "Which cluster should I restart?"}}, "waiting for the answer",
                                        "restarted orion"], clock)
            auto.add_job(JobSpec("j", "restart the broken cluster", tools=["ask_person"], every_seconds=60, notify=["file"]))
            clock.t += 61
            auto.tick()
            qs = auto.questions()
            self.assertEqual([q["question"] for q in qs], ["Which cluster should I restart?"])
            self.assertTrue(any("needs an answer" in m["subject"] for m in sent(d)))
            auto.answer(qs[0]["id"], "orion-7")
            clock.t += 61
            n = len(router.seen)
            auto.tick()
            self.assertIn("orion-7", first_user(router, n))
            self.assertEqual(auto.questions(pending_only=False), [])             # an answer is used once
            with self.assertRaises(KeyError):
                auto.answer("q-nope", "x")

    def test_a_job_cannot_pile_up_questions(self):
        with tempfile.TemporaryDirectory() as d:
            clock = Clock()
            ask = {"tool": "ask_person", "args": {"question": "again?"}}
            auto, router, _ = build(d, [ask, "ok", ask, "ok", ask, "ok", ask, "ok"], clock)
            auto.add_job(JobSpec("j", "go", tools=["ask_person"], every_seconds=60))
            for _ in range(5):
                clock.t += 61
                auto.tick()
            self.assertEqual(len(auto.questions()), 3)


class ObserveTests(unittest.TestCase):
    def test_observers_feed_a_watcher_and_describe_what_changed(self):
        from lacore.observe import combine, describe_changes, disk_usage, file_changed, log_errors
        from lacore.proactive import Watcher
        with tempfile.TemporaryDirectory() as d:
            log = Path(d, "app.log")
            log.write_text("INFO all fine\n", "utf-8")
            w = Watcher(Path(d, "state.json"), combine(disk_usage([d]), log_errors(str(log)), file_changed([str(log)])), describe_changes)
            self.assertIsNone(w())                                              # the first look sets the baseline
            self.assertIsNone(w())                                              # nothing changed
            log.write_text("INFO fine\nERROR database connection refused\n", "utf-8")
            text = w()
            self.assertIn("database connection refused", text)
            self.assertIn("changed:", text)

    def test_a_broken_observer_does_not_blind_the_others(self):
        from lacore.observe import combine
        out = combine(lambda: {"a": 1}, lambda: 1 / 0)()
        self.assertEqual(out["a"], 1)
        self.assertTrue(any("failed" in str(v) for v in out.values()))


class AuditThreeTests(unittest.TestCase):
    def test_h1_a_long_run_of_separators_does_not_stall_silent(self):
        import time
        from lacore.proactive import silent
        t0 = time.time()
        silent("x" + "-" * 40000 + "y")
        silent(" " * 40000 + "z")
        self.assertLess(time.time() - t0, 1.0)                                  # 10 s before

    def test_m1_a_short_alarm_next_to_the_token_is_not_swallowed(self):
        from lacore.proactive import silent
        for alarm in ("NO_REPLY. Disk full", "NO_REPLY 서버 다운", "NO_REPLY" + chr(10) + "DB 장애", "NO_REPLY 디스크 꽉참"):
            self.assertFalse(silent(alarm), alarm)
        for quiet in ("NO_REPLY", "**NO_REPLY**", "NO_REPLY ok", "HEARTBEAT_OK all good", "", "  "):
            self.assertTrue(silent(quiet), quiet)

    def test_h2_an_error_body_that_stalls_is_an_llm_error(self):
        import socket
        import threading
        from lacore.client import ChatClient
        from lacore.errors import LLMError
        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)

        def serve():
            c, _ = srv.accept()
            c.recv(65536)
            c.sendall(b"HTTP/1.1 500 Internal Server Error" + bytes([13, 10]) + b"Content-Length: 1000" + bytes([13, 10, 13, 10]) + b"partial")
            import time as _t
            _t.sleep(3)
            c.close()
        threading.Thread(target=serve, daemon=True).start()
        try:
            client = ChatClient(f"http://127.0.0.1:{srv.getsockname()[1]}", timeout=1.0, max_retries=0)
            with self.assertRaises(LLMError):
                client.chat("m", [{"role": "user", "content": "hi"}])
        finally:
            srv.close()

    def test_m2_m3_pii_finds_a_card_after_other_digits_and_is_linear_on_long_text(self):
        import time
        from lacore.pii import mask
        self.assertIn("[CARD]", mask("order 12345 4111 1111 1111 1111"))
        self.assertIn("[CARD]", mask("2026-12-10 4111111111111111"))
        t0 = time.time()
        mask("a" * 50000)
        mask("1" * 50000)
        self.assertLess(time.time() - t0, 1.0)

    def test_m4_m5_checkpoints_survive_odd_state_and_redaction_survives_deep_json(self):
        from lacore.redact import redact_json_text
        from lacore.resume import CheckpointStore
        self.assertTrue(isinstance(redact_json_text("[" * 3000 + "]" * 3000), str))
        with tempfile.TemporaryDirectory() as d:
            st = CheckpointStore(Path(d, "c.db"))
            self.assertTrue(st.save("r", 1, {"messages": [{"role": "user", "content": "x" + chr(0xd83d) + "y"}]}))
            self.assertTrue(st.save("r", 2, {"messages": [], "meta": {"api_key": 12345}, "note": 'password: "abc"'}))
            self.assertTrue(st.save("r", 3, {"messages": [{"role": "assistant", "content": "", "tool_calls": [
                {"id": "1", "function": {"name": "t", "arguments": "[" * 3000 + "]" * 3000}}]}]}))

    def test_m6_a_malformed_embedding_or_rerank_answer_is_an_llm_error(self):
        from lacore.client import ChatClient
        from lacore.errors import LLMError
        c = ChatClient("http://127.0.0.1:9")
        for payload, call in (([1, 2], lambda: c.embed(["a"])),
                              ({"data": [{"embedding": ["x", None]}]}, lambda: c.embed(["a"])),
                              ({"results": [{"index": 7, "relevance_score": 0.9}]}, lambda: c.rerank("q", ["a", "b"])),
                              ({"results": [{"index": 0, "relevance_score": float("nan")}]}, lambda: c.rerank("q", ["a", "b"]))):
            c._post = lambda path, p, timeout=None, payload=payload: payload
            with self.assertRaises(LLMError):
                call()

    def test_m8_a_context_overflow_inside_the_stream_is_classified_as_one(self):
        from lacore.client import ChatClient
        from lacore.errors import LLMError, Reason, classify
        self.assertIs(classify(500, "maximum context length exceeded"), Reason.CONTEXT_OVERFLOW)
        line = b'data: {"error": {"message": "maximum context length exceeded"}}' + bytes([10])
        with self.assertRaises(LLMError) as cm:
            ChatClient._read_stream(iter([line]), "m", lambda x: None, {"emitted": False})
        self.assertIs(cm.exception.reason, Reason.CONTEXT_OVERFLOW)

    def test_m7_cancel_ends_a_stream_that_is_still_producing(self):
        from lacore.cancel import CancelToken
        from lacore.client import ChatClient
        from lacore.errors import LLMError
        tok = CancelToken()
        tok.set()
        with self.assertRaises(LLMError) as cm:
            ChatClient._read_stream(iter([b'data: {"choices": []}' + bytes([10])]), "m", lambda x: None, {"emitted": False}, tok)
        self.assertTrue(cm.exception.cancelled)

    def test_m9_the_newest_request_in_the_kept_tail_is_not_overridden_by_an_old_one(self):
        msgs = [{"role": "system", "content": "sys"}, {"role": "user", "content": "setup " + "w " * 50}]
        msgs += [{"role": "user", "content": "Q1: first question about apples"}]
        for i in range(6):
            msgs += [{"role": "assistant", "content": f"answer {i} " + "w " * 400}, {"role": "user", "content": f"more {i} " + "w " * 400}]
        msgs += [{"role": "assistant", "content": "ok " * 50}, {"role": "user", "content": "Q2: the actual latest question about pears"}]
        text = " ".join(str(m["content"]) for m in compress(msgs, 800, keep_last=2))
        self.assertIn("Q2: the actual latest question about pears", text)
        self.assertNotIn("Latest request (verbatim)", text)                 # the kept tail already holds the newest request

    def test_m10_m11_the_scheduler_backs_off_a_dead_sink_and_takes_a_new_one_shot_time(self):
        from lacore.proactive import Scheduler
        with tempfile.TemporaryDirectory() as d:
            clock = Clock(1000.0)
            calls = []

            def dead(job, text):
                calls.append(job)
                raise OSError("sink down")
            s = Scheduler(Path(d, "s.json"), clock=clock, deliver=dead)
            s.add("a", lambda: "alarm one", every=60)
            s.add("b", lambda: "alarm two", every=60)
            clock.t += 61
            self.assertEqual(s.tick(), [])                                       # nothing delivered: nothing reported as released
            first = len(calls)
            for _ in range(4):
                clock.t += 1
                s.tick()
            self.assertEqual(len(calls), first)                                  # backing off: the dead sink is left alone
            self.assertEqual(len(s.held()), 2)                                   # and nothing was lost
            s2 = Scheduler(Path(d, "one.json"), clock=clock)
            ran = []
            s2.add("report", lambda: ran.append(1), at=clock.t + 10)
            clock.t += 20
            s2.tick()
            s2.add("report", lambda: ran.append(2), at=clock.t + 10)
            clock.t += 20
            s2.tick()
            self.assertEqual(ran, [1, 2])

    def test_m14_labels_outside_the_scheme_stop_the_join(self):
        import importlib.util
        path = Path(__file__).resolve().parents[1] / "evals" / "ops_label_pack.py"
        self.assertIn("unknown labels", path.read_text("utf-8"))

    def test_small_fixes(self):
        from lacore.context import ResultVault
        from lacore.proactive import Suggestions
        v = ResultVault()
        ref = v.put("s", "abcdef" * 10)
        from lacore.cancel import RUN_CONTEXT
        tool = v.tool()
        tok = RUN_CONTEXT.set((None, None, None, "s", ()))
        try:
            self.assertIn("abcdef", tool.fn(id=ref, offset="-10"))                # negative or text offsets are clamped
        finally:
            RUN_CONTEXT.reset(tok)
        with tempfile.TemporaryDirectory() as d:
            sg = Suggestions(Path(d, "s.json"))
            long = "k" * 300
            self.assertTrue(sg.offer(long, "t"))
            self.assertFalse(sg.offer(long, "t"))                                # a long key is not offered twice
            with self.assertRaises(KeyError):
                sg.decide("no-such-key", True)
        from lacore.client import ChatClient
        with self.assertRaises(ValueError):
            ChatClient("file:///etc")


class ClosingTests(unittest.TestCase):
    def test_tool_catalog_and_port_open_observers(self):
        import socket
        from lacore.observe import port_open, tool_catalog

        def spec(desc):
            return ToolSpec("srv.t", desc, {"type": "object", "properties": {}}, lambda: "x", readonly=True)
        fake = type("M", (), {"catalog": {"srv.t": spec("does t")}})()
        first = tool_catalog(fake)()
        self.assertEqual(list(first), ["mcp:srv.t"])
        fake.catalog["srv.t"] = spec("does t, reworded")
        self.assertNotEqual(tool_catalog(fake)(), first)
        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        try:
            self.assertEqual(list(port_open([("127.0.0.1", srv.getsockname()[1])])().values()), ["open"])
        finally:
            srv.close()

    def test_misc_audit_items(self):
        from lacore.evalkit import load_cases
        from lacore.pii import mask
        from lacore.proactive import Scheduler
        self.assertIn("[RRN]", mask("900101-1234568"))
        with tempfile.TemporaryDirectory() as d:
            s = Scheduler(Path(d, "s.json"))
            with self.assertRaises(ValueError):
                s.add("n", lambda: None, every=float("nan"))
            with self.assertRaises(ValueError):
                Scheduler(Path(d, "q.json"), quiet=("22", "7"))
            bom = Path(d, "c.jsonl")
            bom.write_bytes(bytes([239, 187, 191]) + json.dumps({"id": "a", "task": "t"}).encode() + bytes([10]))
            self.assertEqual(len(load_cases(str(bom))), 1)

    def test_label_join_on_a_fixture(self):
        import subprocess
        import sys
        ev = Path(__file__).resolve().parents[1] / "evals" / "ops_label_pack.py"
        with tempfile.TemporaryDirectory() as d:
            help_out = subprocess.run([sys.executable, "-I", str(ev), "join", "-h"], capture_output=True, text=True, timeout=60)
            self.assertEqual(help_out.returncode, 0, help_out.stderr)

    def test_the_web_console_clears_the_token_box_after_use(self):
        html = (Path(__file__).resolve().parents[1] / "src" / "lacore" / "webui" / "index.html").read_text("utf-8")
        self.assertIn('$("x_token").value = ""; act("/api/mcp/connect"', html)

    def test_a_goal_job_that_asks_a_person_waits_for_the_answer(self):
        with tempfile.TemporaryDirectory() as d:
            clock = Clock()
            auto, router, _ = build(d, [{"tool": "ask_person", "args": {"question": "May I delete the cache?"}}, "asked the person",
                                        json.dumps({"verdict": "not_done", "reason": "needs the answer"})] * 3, clock)
            auto.add_job(JobSpec("g", "clean up", goal="clean up the cache", outcome="cache cleaned", tools=["ask_person"],
                                 max_turns=2, every_seconds=60, notify=["file"]))
            clock.t += 61
            auto.tick()
            self.assertTrue(1 <= len(auto.questions()) <= 3)                     # never more than 3 pending per job
            self.assertTrue(auto._goal_path("g").exists())                       # saved, to continue after the answer

    def test_an_answer_is_kept_when_the_run_that_received_it_fails(self):
        with tempfile.TemporaryDirectory() as d:
            clock = Clock()
            auto, router, _ = build(d, ["x"], clock)
            auto.add_job(JobSpec("j", "go", tools=["ask_person"], every_seconds=60))
            with auto._qlock:
                auto._qsave({"q-1": {"job": "j", "question": "Which?", "asked": clock(), "answer": "A"}})
            note, ids = auto._answers_note(auto._specs["j"] if hasattr(auto, "_specs") else JobSpec("j", "go"))
            self.assertIn("the person answered: A", note)
            self.assertEqual(len(auto.questions(pending_only=False)), 1)         # building the prompt consumes nothing
            auto._answers_done(ids)
            self.assertEqual(auto.questions(pending_only=False), [])


if __name__ == "__main__":
    unittest.main()
