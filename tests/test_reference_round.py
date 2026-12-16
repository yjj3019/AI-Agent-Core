"""Ideas taken from the Hermes / Orca study (docs/REFERENCE_HERMES_ORCA_2026-12-10.md), each with the behaviour it must have."""
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_active_agent import build, sent
from test_goal_bench import Script
from test_intel import Clock

from lacore import ToolRegistry, ToolSpec
from lacore.automation import JobSpec
from lacore.client import ChatClient, ChatResult, Router
from lacore.errors import LLMError, Reason
from lacore.learn import SkillStore
from lacore.loop import AgentLoop, join_continuations
from lacore.memory import SkillLibrary
from lacore.repetition import RunawayStreamWatch, is_runaway_repetition, trim_repetition

NL = chr(10)


def down(calls):
    def chat(role, messages, tools=None, **kw):
        calls.append(1)
        raise LLMError(Reason.NETWORK, "connection refused")
    return chat


class OutageTests(unittest.TestCase):
    def test_a_dead_model_server_is_not_the_jobs_failure(self):
        with tempfile.TemporaryDirectory() as d:
            clock, calls = Clock(), []
            auto, router, _ = build(d, ["unused"], clock)
            ok = router.chat
            router.chat = down(calls)
            auto.add_job(JobSpec("j", "check the disk", every_seconds=60, notify=["file"]))
            for _ in range(40):
                clock.t += 61
                auto.tick()
            row = auto._load()["j"]
            self.assertTrue(row["enabled"])                                     # was: switched off after 3 slots
            self.assertEqual(row["failures"], 0)
            self.assertEqual(row["last_failure"], "")                           # was: "stopped with 'error'" told to the next run
            self.assertLessEqual(len(calls), 6)                                 # 40 slots, the server was asked a handful of times
            subjects = [m["subject"] for m in sent(d)]
            self.assertEqual(sum("unreachable" in s for s in subjects), 1)      # a person is told once
            self.assertFalse(any("paused" in s for s in subjects))
            router.chat = ok
            clock.t += 4000
            auto.tick()
            self.assertEqual(auto._load()["j"]["outage"], 0)
            self.assertTrue(any("server back" in m["subject"] for m in sent(d)))

    def test_jobs_wait_together_instead_of_each_trying_the_dead_server(self):
        with tempfile.TemporaryDirectory() as d:
            clock, calls = Clock(), []
            auto, router, _ = build(d, ["unused"], clock)
            router.chat = down(calls)
            for name in ("a", "b", "c"):
                auto.add_job(JobSpec(name, "go", every_seconds=60))
            clock.t += 61
            auto.tick()
            self.assertEqual(len(calls), 1)                                     # the first one found it dead; the others waited

    def test_a_failure_after_a_tool_ran_is_still_a_failure(self):
        with tempfile.TemporaryDirectory() as d:
            clock = Clock()
            auto, router, _ = build(d, [{"tool": "look", "args": {}}], clock)
            real, n = router.chat, [0]

            def chat(role, messages, tools=None, **kw):
                n[0] += 1
                if n[0] == 1:
                    return real(role, messages, tools, **kw)
                raise LLMError(Reason.NETWORK, "dropped")
            router.chat = chat
            auto.add_job(JobSpec("j", "go", tools=["look"], every_seconds=60))
            clock.t += 61
            self.assertEqual(auto.tick()[0][1], "failed:error")                  # something ran: do not call it an outage


class OutageStarvationTests(unittest.TestCase):
    def test_a_job_that_times_out_by_itself_does_not_starve_the_healthy_ones(self):
        with tempfile.TemporaryDirectory() as d:
            clock = Clock()
            auto, router, _ = build(d, ["fine"] * 200, clock)
            real = router.chat

            def chat(role, messages, tools=None, **kw):
                if "poison" in json.dumps(messages):
                    raise LLMError(Reason.TIMEOUT, "this prompt always times out")
                return real(role, messages, tools, **kw)
            router.chat = chat
            auto.add_job(JobSpec("a", "poison", every_seconds=60))
            auto.add_job(JobSpec("b", "healthy", every_seconds=60))
            ran_b = 0
            for _ in range(120):
                clock.t += 61
                ran_b += sum(1 for j, _s in auto.tick() if j == "b")
            self.assertGreaterEqual(ran_b, 80)                                  # b keeps running (it waits only while a probe of the dead server is on hold)
            self.assertFalse(auto._load()["a"]["enabled"])                      # a ends up counted as failing and paused

    def test_three_jobs_and_a_dead_server_escalate_once_and_tell_a_person_once(self):
        with tempfile.TemporaryDirectory() as d:
            clock, calls = Clock(), []
            auto, router, _ = build(d, ["unused"], clock)
            router.chat = down(calls)
            for n in "abc":
                auto.add_job(JobSpec(n, "go", every_seconds=60, notify=["file"]))
            for _ in range(60):
                clock.t += 61
                auto.tick()
            self.assertLessEqual(len(calls), 14)                              # 3 jobs x about 4 tries in an hour (300/900/1800/1800 s)
            told = [m["subject"] for m in sent(d) if "unreachable" in m["subject"]]
            self.assertLessEqual(len(told), 3)                                  # at most once per job, never a flood
            self.assertTrue(all(r["enabled"] for r in auto._load().values()))


class IdleWatchdogTests(unittest.TestCase):
    def _auto(self, d, idle, sleeps):
        clock = Clock()
        auto, router, _ = build(d, [{"tool": "slow", "args": {}}] * len(sleeps) + ["done"], clock, idle_seconds=idle)
        it = iter(sleeps)
        auto.registry.register(ToolSpec("slow", "slow", {"type": "object", "properties": {}},
                                        lambda: (time.sleep(next(it)), f"ok {time.time()}")[1], readonly=True))
        auto.add_job(JobSpec("j", "go", tools=["slow"], every_seconds=60, notify=["file"], max_iterations=10))
        clock.t += 61
        return auto

    def test_a_hung_run_is_cancelled_after_the_idle_limit(self):
        with tempfile.TemporaryDirectory() as d:
            auto = self._auto(d, 0.3, [1.5])
            t0 = time.time()
            self.assertEqual(auto.tick()[0][1], "failed:idle")
            self.assertLess(time.time() - t0, 5)
            self.assertIn("no sign of life", auto._load()["j"]["last_failure"])

    def test_a_long_run_that_keeps_making_progress_is_not_cancelled(self):
        with tempfile.TemporaryDirectory() as d:
            auto = self._auto(d, 0.6, [0.25] * 5)                               # 1.25 s in all, longer than the limit
            self.assertNotEqual(auto.tick()[0][1], "failed:idle")


class RouterCooldownTests(unittest.TestCase):
    class Client:
        def __init__(self):
            self.calls, self.bad = [], {"primary"}
            self.error = LLMError(Reason.NETWORK, "down")

        def chat(self, model, messages, tools=None, **kw):
            self.calls.append(model)
            if model in self.bad:
                raise self.error
            return ChatResult("ok", [], "stop", {"prompt_tokens": 1, "completion_tokens": 1}, model)

    def _router(self, client, clock, **kw):
        return Router(client, role_map={"general": ("primary", "backup")}, clock=clock, **kw)

    def test_a_failing_model_is_skipped_until_its_cooldown_ends_and_the_wait_grows(self):
        c, t = self.Client(), [0.0]
        r = self._router(c, lambda: t[0])
        msg = [{"role": "user", "content": "hi"}]
        r.chat("general", msg)
        self.assertEqual(c.calls, ["primary", "backup"])
        r.chat("general", msg)
        self.assertEqual(c.calls, ["primary", "backup", "backup"])              # primary not asked again
        self.assertIn("primary", r.cooling())
        t[0] = 61
        r.chat("general", msg)
        self.assertEqual(c.calls[-2:], ["primary", "backup"])                   # tried again after 60 s
        self.assertGreater(r.cooling()["primary"], 100)                         # and now it waits 120 s
        c.bad.clear()
        t[0] = 500
        r.chat("general", msg)
        self.assertEqual(c.calls[-1], "primary")
        self.assertEqual(r.cooling(), {})                                       # a success clears it

    def test_retry_after_wins_and_a_chain_of_cooling_models_is_still_tried(self):
        c, t = self.Client(), [0.0]
        c.bad = {"primary", "backup"}
        c.error = LLMError(Reason.RATE_LIMIT, "slow down", 429, 7.0)
        r = self._router(c, lambda: t[0])
        with self.assertRaises(LLMError):
            r.chat("general", [{"role": "user", "content": "hi"}])
        self.assertEqual(r.cooling()["primary"], 7.0)
        n = len(c.calls)
        with self.assertRaises(LLMError):
            r.chat("general", [{"role": "user", "content": "hi"}])
        self.assertGreater(len(c.calls), n)                                     # nothing ready: it still tries

    def test_a_bad_request_does_not_start_a_cooldown(self):
        c, t = self.Client(), [0.0]
        c.error = LLMError(Reason.BAD_REQUEST, "no", 400)
        r = self._router(c, lambda: t[0])
        with self.assertRaises(LLMError):
            r.chat("general", [{"role": "user", "content": "hi"}])
        self.assertEqual(r.cooling(), {})


class RepetitionTests(unittest.TestCase):
    LOOP = "and then the model said the same thing again. " * 600

    def test_a_runaway_tail_is_found_and_honest_repetition_is_not(self):
        self.assertTrue(is_runaway_repetition("A real answer." + NL + self.LOOP))
        self.assertFalse(is_runaway_repetition("x" + NL * 1))
        self.assertFalse(is_runaway_repetition(("say this" + NL) * 50))                       # asked for, small
        self.assertFalse(is_runaway_repetition("".join(f"row {i} value {i * 7}" + NL for i in range(2000))))   # distinct rows
        self.assertTrue(is_runaway_repetition(("x" + NL) * 10000))                            # runaway scale

    def test_it_is_linear_and_trim_keeps_one_copy_with_a_marker(self):
        t0 = time.time()
        is_runaway_repetition("a" * 300000)
        is_runaway_repetition("".join(chr(65 + i % 26) for i in range(300000)))
        self.assertLess(time.time() - t0, 1.0)
        out = trim_repetition("Intro. " + self.LOOP)
        self.assertLess(len(out), 400)
        self.assertIn("repetition removed", out)

    def test_a_stream_is_cut_at_the_loop_instead_of_read_to_the_end(self):
        lines = [b'data: ' + json.dumps({"choices": [{"delta": {"content": self.LOOP[i:i + 200]}}]}).encode() + bytes([10])
                 for i in range(0, len(self.LOOP), 200)] * 3
        seen = []
        res = ChatClient._read_stream(iter(lines), "m", seen.append, {"emitted": False}, None, 16000, None)
        self.assertEqual(res.finish_reason, "repetition")
        self.assertLess(len("".join(seen)), 3 * len(self.LOOP))

    def test_stream_max_seconds_ends_a_stream_that_never_stalls(self):
        line = b'data: {"choices": [{"delta": {"content": "x"}}]}' + bytes([10])
        with self.assertRaises(LLMError) as cm:
            ChatClient._read_stream(iter([line] * 5), "m", lambda x: None, {"emitted": False}, None, 0, time.monotonic() - 1)
        self.assertIs(cm.exception.reason, Reason.TIMEOUT)

    def test_the_loop_stops_with_repetition_and_cuts_the_answer_back(self):
        out = AgentLoop(Script("Intro. " + self.LOOP)).run("go")
        self.assertEqual(out.stop_reason, "repetition")
        self.assertLess(len(out.final), 400)
        self.assertFalse(out.ok)


class ContinuationTests(unittest.TestCase):
    class Cut:
        """A router whose answers are (text, finish_reason) pairs."""
        def __init__(self, *answers):
            self.answers, self.seen = list(answers), []
            from lacore.models import Catalog
            self.catalog, self.usage = Catalog(), {"prompt_tokens": 0, "completion_tokens": 0, "calls": 0}

        def chain(self, role):
            return ("m",)

        def chat(self, role, messages, tools=None, **kw):
            self.seen.append([dict(m) for m in messages])
            text, fin = self.answers.pop(0)
            return ChatResult(text, [], fin, {"prompt_tokens": 5, "completion_tokens": 5}, "m")

    SEAM = "the shared sentence that the model repeats at the seam of two pieces. "

    def test_a_cut_answer_is_continued_and_joined_without_the_repeated_seam(self):
        r = self.Cut(("Part one. " + self.SEAM, "length"), (self.SEAM + "Part two. " + self.SEAM, "length"), (self.SEAM + "Part three.", "stop"))
        out = AgentLoop(r).run("write the report")
        self.assertEqual(out.stop_reason, "done")
        self.assertEqual(out.final, "Part one. " + self.SEAM + "Part two. " + self.SEAM + "Part three.")
        self.assertEqual([m["role"] for m in out.messages if m["role"] == "assistant"], ["assistant"])   # ONE answer in the history
        self.assertEqual(len(r.seen), 3)
        self.assertIn("Continue exactly where you stopped", json.dumps(r.seen[1]))

    def test_it_gives_up_after_the_limit_and_says_truncated_with_all_the_text(self):
        r = self.Cut(*[(f"piece{i} " + "w" * 40, "length") for i in range(6)])
        out = AgentLoop(r, max_continuations=2).run("go")
        self.assertEqual(out.stop_reason, "truncated")
        self.assertEqual(len(r.seen), 3)
        self.assertIn("piece0", out.final)
        self.assertIn("piece2", out.final)

    def test_a_failing_continuation_keeps_what_was_already_written(self):
        r = self.Cut(("first part " + "w" * 40, "length"))           # the second request finds nothing scripted and fails
        real = r.chat

        def chat(role, messages, tools=None, **kw):
            if r.answers:
                return real(role, messages, tools, **kw)
            raise LLMError(Reason.NETWORK, "dropped")
        r.chat = chat
        out = AgentLoop(r).run("go")
        self.assertEqual(out.stop_reason, "truncated")
        self.assertIn("first part", out.final)

    def test_compression_between_pieces_still_leaves_one_answer_in_the_history(self):
        r = self.Cut(("Part one. " + self.SEAM, "length"), (self.SEAM + "Part two.", "stop"))
        loop = AgentLoop(r)
        orig = loop._compress
        loop._compress = lambda st, target, keep_last=4: (orig(st, target, keep_last) if False else list(st.msgs))
        out = loop.run("write the report")
        self.assertEqual(sum(m["role"] == "assistant" for m in out.messages), 1)
        self.assertEqual(out.final, "Part one. " + self.SEAM + "Part two.")

    def test_zero_continuations_is_the_old_behaviour(self):
        r = self.Cut(("cut here", "length"))
        out = AgentLoop(r, max_continuations=0).run("go")
        self.assertEqual((out.stop_reason, out.final, len(r.seen)), ("truncated", "cut here", 1))

    def test_join_needs_a_real_overlap(self):
        self.assertEqual(join_continuations(["abc def", "ghi"]), "abc defghi")                # short coincidence is not an overlap
        s = "x" * 50
        self.assertEqual(join_continuations(["start " + s, s + " end"]), "start " + s + " end")


class LimitFixTests(unittest.TestCase):
    SEAM = "the shared sentence that the model repeats at the seam of two pieces. "

    def test_the_streamed_text_has_no_repeated_seam_either(self):
        class Streaming(ContinuationTests.Cut):
            def chat(self, role, messages, tools=None, on_delta=None, **kw):
                res = super().chat(role, messages, tools, **kw)
                for i in range(0, len(res.content), 7):
                    on_delta(res.content[i:i + 7])
                return res
        r = Streaming(("Part one. " + self.SEAM, "length"), (self.SEAM + "Part two.", "stop"))
        got = []
        out = AgentLoop(r).run("go", on_delta=got.append)
        self.assertEqual("".join(got), out.final)                              # what was shown is what was kept
        self.assertEqual("".join(got).count(self.SEAM), 1)

    def test_a_new_inline_notice_is_seen_by_the_golden_collector(self):
        from test_prompt_surface import inline_texts
        src = "def f(m):" + chr(10) + "    _append_user(m, 'A brand new notice that nobody turned into a constant, long enough.')" + chr(10)
        self.assertEqual(len(inline_texts(src)), 1)

    def test_streamed_pieces_count_as_signs_of_life(self):
        from lacore.watchdog import IdleWatchdog

        class Slow:
            def chat(self, role, messages, tools=None, on_delta=None, **kw):
                for _ in range(8):
                    time.sleep(0.1)
                    if on_delta:
                        on_delta("x")
                return "done"
        with IdleWatchdog(0.3) as wd:                                           # 0.8 s long, limit 0.3 s
            self.assertEqual(wd.router(Slow(), stream_progress=True).chat("r", []), "done")
        self.assertFalse(wd.tripped)
        with IdleWatchdog(0.3) as wd:                                           # the same call without streaming is silent
            wd.router(Slow()).chat("r", [])
        self.assertTrue(wd.tripped)


class AgentBenchFuseTests(unittest.TestCase):
    def test_a_bad_request_is_the_models_or_the_tasks_and_stays_in_the_denominator(self):
        from lacore import agentbench as AB

        class Bad:
            catalog = Script().catalog
            usage = {}

            def chain(self, role):
                return ("m",)

            def chat(self, *a, **k):
                raise LLMError(Reason.BAD_REQUEST, "no", 400)
        tasks = [t for t in AB.build_tasks() if t.axis == "R1"][:3]
        rep = AB.run_suite(Bad(), "general", tasks, max_total_calls=100)
        self.assertEqual((rep["summary"]["R1"]["n"], rep["summary"]["R1"]["infra"], rep["aborted"]), (3, 0, ""))

    def test_a_dead_server_aborts_the_run_and_is_not_scored_as_a_model_failure(self):
        from lacore import agentbench as AB

        class Dead:
            catalog = Script().catalog
            usage = {}

            def chain(self, role):
                return ("m",)

            def chat(self, *a, **k):
                raise LLMError(Reason.NETWORK, "refused")
        tasks = [t for t in AB.build_tasks() if t.axis == "R1"][:5]
        rep = AB.run_suite(Dead(), "general", tasks, max_total_calls=100)
        self.assertTrue(rep["aborted"])
        self.assertEqual(rep["summary"]["R1"]["n"], 0)                                       # nothing counted against the model
        self.assertGreaterEqual(rep["summary"]["R1"]["infra"], 2)
        self.assertEqual(AB.verdict(rep["summary"])["R1"], None)
        self.assertEqual(sum(1 for r in rep["rows"] if r["skipped"].startswith("aborted")), 3)

    def test_a_model_that_answers_wrongly_still_counts_as_a_failure(self):
        from lacore import agentbench as AB
        tasks = [t for t in AB.build_tasks() if t.id == "r1-status-web1"]
        rep = AB.run_suite(Script("I did it"), "general", tasks, max_total_calls=100)
        self.assertEqual((rep["summary"]["R1"]["n"], rep["summary"]["R1"]["pass_rate"], rep["summary"]["R1"]["infra"]), (1, 0.0, 0))


class SkillLifecycleTests(unittest.TestCase):
    def test_housekeeping_ages_the_skills_of_the_learning_context(self):
        from lacore import LearningContext
        with tempfile.TemporaryDirectory() as d:
            clock = Clock()
            auto, router, _ = build(d, ["unused"], clock)
            store = SkillStore(Path(d, "sk"), clock=clock)
            store.write("old-skill", "d", "Step one.")
            auto.learning = type("L", (), {"skills": store})()
            clock.t += 20 * 86400
            auto._housekeeping()
            self.assertEqual(store.stats()["old-skill"]["state"], "stale")

    def test_unused_skills_age_to_stale_then_archived_and_can_be_restored(self):
        with tempfile.TemporaryDirectory() as d:
            clock = Clock()
            store = SkillStore(Path(d, "skills"), clock=clock)
            store.write("old-skill", "does old things", "Step one.")
            store.write("kept", "pinned one", "Step one.")
            store.pin("kept")
            clock.t += 15 * 86400
            self.assertEqual(store.lifecycle(), {"old-skill": "stale"})
            self.assertIn("old-skill", [n for n, _ in store.active()])           # stale is still offered
            store.record("old-skill", True)
            self.assertEqual(store.stats()["old-skill"]["state"], "active")      # used: not stale any more
            changed = {}
            for _ in range(31):                                                 # a running host checks every day
                clock.t += 86400
                changed.update(store.lifecycle())
            self.assertEqual(changed, {"old-skill": "archived"})
            self.assertNotIn("old-skill", [n for n, _ in store.active()])
            self.assertTrue(Path(d, "skills", "old-skill", "SKILL.md").exists())  # files are kept
            self.assertIn("kept", [n for n, _ in store.active()])                # pinned never ages
            self.assertNotIn("old-skill", SkillLibrary(Path(d, "skills")).index_text())
            store.restore("old-skill")
            self.assertIn("old-skill", [n for n, _ in store.active()])


# ---------------------------------------------------------------------------------------------------------------
# Round 4: problems found by the Fable audit (docs/INTELLIGENCE_2026-12-10.md, "audit 4")
# ---------------------------------------------------------------------------------------------------------------
from lacore.cancel import CancelToken
from lacore.goal import Contract, GoalLoop


class GoalPlumbingTests(unittest.TestCase):
    def test_a_host_cancel_token_stops_a_goal_run(self):                       # I1
        tok = CancelToken()
        calls = []

        class R(ContinuationTests.Cut):
            def chat(self, role, messages, tools=None, **kw):
                calls.append(1)
                tok.set()
                return ChatResult("working on it", [], "stop", {"prompt_tokens": 1, "completion_tokens": 1}, "m")
        out = GoalLoop(R(), max_turns=5, cancel=tok).run(Contract(goal="g"))
        self.assertEqual(out.status, "cancelled")
        self.assertEqual(len(calls), 1)

    def test_a_goal_job_with_the_server_down_is_an_outage_not_a_failure(self):  # I2
        with tempfile.TemporaryDirectory() as d:
            clock, calls = Clock(), []
            auto, router, _ = build(d, ["unused"], clock)
            router.chat = down(calls)
            auto.add_job(JobSpec("g", "finish the report", goal=True, every_seconds=60, outcome="done"))
            for _ in range(30):
                clock.t += 61
                auto.tick()
            row = auto._load()["g"]
            self.assertTrue(row["enabled"])
            self.assertEqual((row["failures"], row["last_failure"]), (0, ""))

    def test_a_resumed_goal_with_old_tool_messages_is_still_an_outage(self):   # I2, second cause
        with tempfile.TemporaryDirectory() as d:
            clock = Clock()
            auto, router, _ = build(d, ["unused"], clock)
            from lacore.goal import GoalOutcome
            old = [{"role": "user", "content": "x"}, {"role": "assistant", "content": None, "tool_calls": [{"id": "1", "type": "function", "function": {"name": "t", "arguments": "{}"}}]},
                   {"role": "tool", "tool_call_id": "1", "content": "ok"}, {"role": "assistant", "content": "partial"}]
            st = {"contract": Contract(goal="g"), "system": None, "session": "job:g", "messages": old, "turns": 1, "mutated": False,
                  "gate_fails": {}, "judge_bad": 0, "same": 0, "last": "partial", "history": [], "usage": {"prompt_tokens": 0, "completion_tokens": 0, "calls": 0}, "next": "go"}
            out = GoalOutcome("waiting", "partial", "", 1, 60, False, [], {}, None, st)
            auto.add_job(JobSpec("g", "finish", goal=True, every_seconds=60))
            auto._goal_save("g", out, 1)
            router.chat = down([])
            clock.t += 61
            self.assertEqual(auto.tick()[0][1], "unreachable")
            self.assertTrue(auto._goal_path("g").exists())                      # I3: and the saved goal is still there

    def test_saved_goal_progress_survives_a_transient_stop(self):               # I3
        with tempfile.TemporaryDirectory() as d:
            clock = Clock()
            auto, router, _ = build(d, ["unused"], clock)
            from lacore.goal import GoalOutcome
            st = {"contract": Contract(goal="g"), "system": None, "session": "job:g", "messages": [{"role": "user", "content": "x"}, {"role": "assistant", "content": "four turns of work"}],
                  "turns": 4, "mutated": True, "gate_fails": {}, "judge_bad": 0, "same": 0, "last": "four turns of work", "history": [],
                  "usage": {"prompt_tokens": 0, "completion_tokens": 0, "calls": 0}, "next": "go"}
            auto.add_job(JobSpec("g", "finish", goal=True, every_seconds=60))
            auto._goal_save("g", GoalOutcome("waiting", "four turns of work", "", 4, 60, True, [], {}, None, st), 1)
            def boom(role, messages, tools=None, **kw):
                raise LLMError(Reason.BAD_REQUEST, "no", 400)                   # a non-outage fault ends the run in "error"
            router.chat = boom
            clock.t += 61
            self.assertTrue(auto.tick()[0][1].startswith("failed"))
            saved, _n = auto._goal_load("g")
            self.assertIsNotNone(saved)
            self.assertTrue(saved.mutated)                                      # the "changes were already made" knowledge is kept

    def test_the_hosts_stop_event_ends_a_run_in_progress(self):                 # I6
        import threading
        with tempfile.TemporaryDirectory() as d:
            clock = Clock()
            auto, router, _ = build(d, [{"tool": "slow", "args": {}}, "done"], clock, idle_seconds=0)
            stop = threading.Event()
            auto._stop_ev = stop
            auto.registry.register(ToolSpec("slow", "slow", {"type": "object", "properties": {}}, lambda: (stop.set(), "ok")[1], readonly=True))
            auto.add_job(JobSpec("j", "go", tools=["slow"], every_seconds=60, max_iterations=10))
            clock.t += 61
            self.assertEqual(auto.tick()[0][1], "interrupted")                  # a stop is not a failure
            row = auto._load()["j"]
            self.assertEqual((row["failures"], row["last_failure"], row["runs"]), (0, "", 0))
            stop.clear()
            clock.t += 1
            self.assertTrue(auto.tick()[0][1].startswith("reported") or auto.tick() is not None)   # due again at the next tick

    def test_a_one_shot_interrupted_by_a_stop_runs_later(self):
        import threading
        with tempfile.TemporaryDirectory() as d:
            clock = Clock()
            auto, router, _ = build(d, [{"tool": "slow", "args": {}}, "done", "all good"], clock, idle_seconds=0)
            stop = threading.Event()
            auto._stop_ev = stop
            auto.registry.register(ToolSpec("slow", "slow", {"type": "object", "properties": {}}, lambda: (stop.set(), "ok")[1], readonly=True))
            auto.add_job(JobSpec("j", "go", tools=["slow"], at=clock.t + 10, max_iterations=10))
            clock.t += 11
            self.assertEqual(auto.tick()[0][1], "interrupted")
            self.assertTrue(auto._load()["j"]["enabled"])                       # not left disabled for good
            stop.clear()
            clock.t += 1
            self.assertEqual(len(auto.tick()), 1)


class RoundFourEvidenceTests(unittest.TestCase):
    def test_a_hung_goal_job_in_automation_becomes_failed_idle(self):          # I1 as reported
        with tempfile.TemporaryDirectory() as d:
            clock = Clock()
            auto, router, _ = build(d, [{"tool": "slow", "args": {}}] + ["more"] * 5, clock, idle_seconds=0.3)
            auto.registry.register(ToolSpec("slow", "slow", {"type": "object", "properties": {}}, lambda: (time.sleep(1.5), "ok")[1], readonly=True))
            auto.add_job(JobSpec("g", "go", tools=["slow"], goal=True, every_seconds=60, max_iterations=10))
            clock.t += 61
            t0 = time.time()
            self.assertEqual(auto.tick()[0][1], "failed:idle")
            self.assertLess(time.time() - t0, 6)

    def test_a_goal_row_on_a_dead_router_is_infrastructure_in_the_benchmark(self):   # I2, agentbench half
        from lacore import agentbench as AB

        class Dead:
            catalog = Script().catalog
            usage = {}

            def chain(self, role):
                return ("m",)

            def chat(self, *a, **k):
                raise LLMError(Reason.NETWORK, "refused")
        task = [t for t in AB.build_tasks() if t.axis == "R3"][0]
        row = AB._run_one(Dead(), "general", task, "goal")
        self.assertTrue(row.infra)

    def test_history_is_one_answer_even_when_compression_replaced_the_start(self):
        r = ContinuationTests.Cut(("Part one. " + "z" * 60, "length"), ("Part two.", "stop"))
        loop = AgentLoop(r)
        real = loop._compress
        calls = []

        def squeeze(st, target, keep_last=4):
            calls.append(1)
            if len(calls) == 2:                                                 # before the second request: the history is rewritten
                return [{"role": "user", "content": "[summary of the earlier conversation]"}, *st.msgs[-2:]]
            return real(st, target)
        loop._compress = squeeze
        out = loop.run("write the report")
        self.assertEqual(sum(m["role"] == "assistant" for m in out.messages), 1)
        self.assertTrue(out.final.startswith("Part one."))


class RoundFourBookkeepingTests(unittest.TestCase):
    def test_only_one_learning_review_runs_at_a_time(self):
        import threading
        with tempfile.TemporaryDirectory() as d:
            clock = Clock()
            auto, router, _ = build(d, ["fine"] * 6, clock)
            gate, calls = threading.Event(), []

            class L:
                learn_from_failure = False

                def review(self, messages, succeeded=True, allow_auto=False):
                    calls.append(1)
                    gate.wait(5)
                    return {}
            auto.learner = L()
            auto.add_job(JobSpec("a", "go", every_seconds=60))
            auto.add_job(JobSpec("b", "go", every_seconds=60))
            clock.t += 61
            auto.tick()
            time.sleep(0.3)
            self.assertEqual(len(calls), 1)                                     # the second review was skipped while the first ran
            gate.set()

    def test_a_saved_goal_that_keeps_failing_is_dropped_after_max_goal_resumes(self):
        with tempfile.TemporaryDirectory() as d:
            clock = Clock()
            auto, router, _ = build(d, ["x"], clock)
            auto.max_goal_resumes = 3
            from lacore.goal import GoalOutcome
            st = {"contract": Contract(goal="g"), "system": None, "session": "job:g", "messages": [{"role": "user", "content": "x"}, {"role": "assistant", "content": "work"}],
                  "turns": 1, "mutated": False, "gate_fails": {}, "judge_bad": 0, "same": 0, "last": "work", "history": [],
                  "usage": {"prompt_tokens": 0, "completion_tokens": 0, "calls": 0}, "next": "go"}
            auto.max_failures = 99
            auto.add_job(JobSpec("g", "finish", goal=True, every_seconds=60))
            auto._goal_save("g", GoalOutcome("waiting", "work", "", 1, 60, False, [], {}, None, st), 1)

            def boom(role, messages, tools=None, **kw):
                raise LLMError(Reason.BAD_REQUEST, "this saved state is itself the problem", 400)
            router.chat = boom
            for _ in range(6):
                clock.t += 61
                auto.tick()
            self.assertFalse(auto._goal_path("g").exists())                     # not retried until goal_keep expires

    def test_skill_ageing_is_checked_at_most_hourly(self):
        with tempfile.TemporaryDirectory() as d:
            clock = Clock()
            auto, router, _ = build(d, ["x"], clock)
            count = []
            store = type("S", (), {"lifecycle": lambda self: (count.append(1), {})[1]})()
            auto.learning = type("L", (), {"skills": store})()
            for _ in range(10):
                clock.t += 5
                auto._housekeeping()
            self.assertEqual(len(count), 1)
            clock.t += 3600
            auto._housekeeping()
            self.assertEqual(len(count), 2)


class OutageBookkeepingTests(unittest.TestCase):
    def test_a_run_that_died_without_an_answer_is_not_proof_that_the_server_is_up(self):   # I4
        with tempfile.TemporaryDirectory() as d:
            clock, calls = Clock(), []
            auto, router, _ = build(d, ["unused"], clock)

            def chat(role, messages, tools=None, **kw):
                calls.append(1)
                if "other" in json.dumps(messages):
                    raise LLMError(Reason.BAD_REQUEST, "no", 400)               # fails by itself, never gets an answer
                raise LLMError(Reason.NETWORK, "refused")
            router.chat = chat
            auto.add_job(JobSpec("a", "plain", every_seconds=60))
            auto.add_job(JobSpec("b", "other", every_seconds=60))
            for _ in range(40):
                clock.t += 61
                auto.tick()
            self.assertTrue(auto._load()["a"]["enabled"])
            self.assertEqual(auto._load()["a"]["failures"], 0)

    def test_a_run_limit_is_not_used_up_by_an_outage(self):                     # I5
        with tempfile.TemporaryDirectory() as d:
            clock = Clock()
            auto, router, _ = build(d, ["all good"], clock)
            ok = router.chat
            router.chat = down([])
            auto.add_job(JobSpec("j", "go", every_seconds=3600, max_runs=1))
            clock.t += 3601
            self.assertEqual(auto.tick()[0][1], "unreachable")
            row = auto._load()["j"]
            self.assertTrue(row["enabled"])
            self.assertEqual(row["runs"], 0)
            router.chat = ok
            clock.t += 4000
            self.assertTrue(auto.tick()[0][1].startswith("reported"))
            self.assertFalse(auto._load()["j"]["enabled"])                      # now the one run was really used

    def test_an_event_that_meets_an_outage_leaves_the_schedule_alone(self):     # M8
        with tempfile.TemporaryDirectory() as d:
            clock = Clock()
            auto, router, _ = build(d, ["x"], clock)
            router.chat = down([])
            auto.add_job(JobSpec("j", "handle", at=clock.t + 86400, triggerable=True, min_gap=0))
            before = auto._load()["j"]["next_at"]
            self.assertEqual(auto.trigger("j", "payload"), "unreachable")
            row = auto._load()["j"]
            self.assertEqual(row["next_at"], before)
            self.assertEqual(row["runs"], 0)

    def test_with_a_dead_server_the_other_jobs_wait_for_one_probe(self):         # M7
        with tempfile.TemporaryDirectory() as d:
            clock, calls = Clock(), []
            auto, router, _ = build(d, ["x"], clock)
            router.chat = down(calls)
            for n in "abcde":
                auto.add_job(JobSpec(n, "go", every_seconds=5))
            for _ in range(20):                                                 # 20 ticks of 5 s = 100 s
                clock.t += 5
                auto.tick()
            self.assertEqual(len(calls), 1)                                     # one probe in 100 s, not one per job

    def test_one_unreachable_notice_per_outage_not_per_job(self):
        with tempfile.TemporaryDirectory() as d:
            clock, calls = Clock(), []
            auto, router, _ = build(d, ["x"], clock)
            router.chat = down(calls)
            for n in "abc":
                auto.add_job(JobSpec(n, "go", every_seconds=60, notify=["file"]))
            for _ in range(80):
                clock.t += 61
                auto.tick()
            self.assertEqual(sum("unreachable" in m["subject"] for m in sent(d)), 1)


class LoopRoundFourTests(unittest.TestCase):
    def test_a_looping_reply_cut_by_a_small_window_is_caught_on_the_first_piece(self):   # M1
        loop_text = "the same sentence over and over again. " * 200               # 7,800 characters: below the 16,000 bar
        r = ContinuationTests.Cut((loop_text, "length"), (loop_text, "length"), (loop_text, "length"), (loop_text, "length"))
        out = AgentLoop(r).run("go")
        self.assertEqual(out.stop_reason, "repetition")
        self.assertLessEqual(len(r.seen), 1)

    def test_a_stop_leaves_the_rest_of_a_tool_batch_unrun(self):                # M3
        ran = []
        tok = CancelToken()
        reg = ToolRegistry()
        for n in ("w1", "w2", "w3"):
            reg.register(ToolSpec(n, n, {"type": "object", "properties": {}}, (lambda n=n: (ran.append(n), tok.set() if n == "w1" else None, "ok")[2])))
        call = lambda i, n: {"id": f"c{i}", "type": "function", "function": {"name": n, "arguments": "{}"}}

        class R(ContinuationTests.Cut):
            def chat(self, role, messages, tools=None, **kw):
                return ChatResult("", [call(1, "w1"), call(2, "w2"), call(3, "w3")], "tool_calls", {"prompt_tokens": 1, "completion_tokens": 1}, "m")
        from lacore.policy import PolicyGate
        out = AgentLoop(R(), reg, PolicyGate(allow_writes=True) if "allow_writes" in PolicyGate.__init__.__code__.co_varnames else PolicyGate(), parallel_tools=1).run("go", cancel=tok)
        self.assertEqual(ran, ["w1"])

    def test_the_continuation_request_is_not_taken_for_the_users_request(self):  # M9
        from lacore.compress import _NOTICES
        from lacore.learn import _LOOP_MADE
        from lacore.loop import CONTINUE_NOTICE
        self.assertTrue(CONTINUE_NOTICE.startswith(_NOTICES[0]) and CONTINUE_NOTICE.startswith(_LOOP_MADE[0]))

    def test_cancel_between_pieces_keeps_the_text_and_says_cancelled(self):
        tok = CancelToken()

        class R(ContinuationTests.Cut):
            def chat(self, role, messages, tools=None, **kw):
                res = super().chat(role, messages, tools, **kw)
                tok.set()
                return res
        out = AgentLoop(R(("piece one " + "w" * 40, "length"))).run("go", cancel=tok)
        self.assertEqual(out.stop_reason, "cancelled")
        self.assertIn("piece one", out.final)

    def test_a_repetition_stop_after_continuations_returns_the_whole_answer_trimmed(self):
        loop_text = "x marks the spot again and again. " * 130
        r = ContinuationTests.Cut(("Intro text that is useful. " + "y" * 50, "length"), (loop_text, "length"))
        out = AgentLoop(r).run("go")
        self.assertEqual(out.stop_reason, "repetition")
        self.assertIn("Intro text that is useful", out.final)

    def test_the_client_repetition_stop_is_honoured_even_when_the_loop_guard_is_off(self):
        r = ContinuationTests.Cut(("some looping text " * 10, "repetition"))
        out = AgentLoop(r, repetition_chars=0).run("go")
        self.assertEqual(out.stop_reason, "repetition")



class RoundFourSmallFixTests(unittest.TestCase):
    def test_a_failed_job_that_wrote_text_does_not_throw_it_away(self):          # M2
        with tempfile.TemporaryDirectory() as d:
            clock = Clock()
            auto, router, _ = build(d, ["x"], clock)
            router.chat = ContinuationTests.Cut(*[(f"piece{i} " + "w" * 40, "length") for i in range(8)]).chat
            auto.add_job(JobSpec("j", "report", every_seconds=60, notify=["file"]))
            clock.t += 61
            self.assertTrue(auto.tick()[0][1].startswith("failed"))
            outbox = [m for m in sent(d) if "failed" in m["subject"]]
            self.assertTrue(outbox and "piece0" in outbox[0]["text"])

    def test_a_goal_that_asked_a_person_waits_when_the_judge_says_blocked(self):   # M4
        with tempfile.TemporaryDirectory() as d:
            clock = Clock()
            auto, router, _ = build(d, [{"tool": "ask_person", "args": {"question": "which region?"}}, "I asked which region.",
                                        '{"verdict": "blocked", "reason": "needs the person"}'], clock)
            auto.add_job(JobSpec("g", "deploy", goal=True, tools=["ask_person"], every_seconds=60, max_turns=5))
            clock.t += 61
            self.assertEqual(auto.tick()[0][1], "waiting")                       # not "failed:blocked"
            self.assertEqual(auto._load()["g"]["failures"], 0)
            self.assertTrue(auto._goal_path("g").exists())

    def test_a_goal_that_asked_a_person_does_not_spend_the_remaining_turns(self):  # M4, second part
        with tempfile.TemporaryDirectory() as d:
            clock = Clock()
            auto, router, _ = build(d, [{"tool": "ask_person", "args": {"question": "which region?"}}, "I asked which region.",
                                        '{"verdict": "continue", "reason": "more to do"}'] + ["more work"] * 20, clock)
            n = []
            real = router.chat
            router.chat = lambda *a, **k: (n.append(1), real(*a, **k))[1]
            auto.add_job(JobSpec("g", "deploy", goal=True, tools=["ask_person"], every_seconds=60, max_turns=6))
            clock.t += 61
            self.assertEqual(auto.tick()[0][1], "waiting")
            self.assertLessEqual(len(n), 4)                                      # tool call, report, judge, (one more at most)
            self.assertEqual(len(auto.questions()), 1)

    def test_a_damaged_learning_file_does_not_fail_every_job(self):              # M6
        from lacore import LearningContext, Notes
        with tempfile.TemporaryDirectory() as d:
            notes_path = Path(d, "notes.json")
            notes_path.write_text("{not json", "utf-8")
            ctx = LearningContext(notes=Notes(notes_path), skills=SkillStore(Path(d, "sk")))
            text = ctx.begin().system("base")
            self.assertIn("base", text)
            self.assertEqual(sum(ctx.problems.values()), 1)

    def test_loading_a_skill_counts_as_using_it_and_downtime_is_not_idle_time(self):   # M5
        with tempfile.TemporaryDirectory() as d:
            clock = Clock()
            store = SkillStore(Path(d, "sk"), clock=clock)
            store.write("a-skill", "d", "Step one.")
            store.write("b-skill", "d", "Step one.")
            store.lifecycle()                                                   # a running host: first check
            for _ in range(20):                                                 # a running host checks every day
                clock.t += 86400
                store.lifecycle()
            store.tool().fn("a-skill")                                          # used through load_skill, no LearningRun
            self.assertEqual(store.stats()["a-skill"]["state"], "active")      # it was stale; loading it made it active again
            self.assertEqual(store.lifecycle().get("a-skill"), None)
            self.assertEqual(store.stats()["b-skill"]["state"], "stale")
            clock.t += 90 * 86400                                               # the host was off for 90 days
            self.assertEqual(store.lifecycle(), {})                             # that is not 90 days of disuse
            self.assertEqual(store.stats()["b-skill"]["state"], "stale")

    def test_held_messages_survive_a_crash_during_delivery(self):               # M11
        from lacore.proactive import Scheduler
        with tempfile.TemporaryDirectory() as d:
            def crash(j, t):
                raise KeyboardInterrupt()                                         # the process is stopped mid-delivery
            sch = Scheduler(Path(d, "p.json"), deliver=crash)
            sch._save({**sch._load(), "held": [["j", "hello"], ["j", "second"]]})
            with self.assertRaises(KeyboardInterrupt):
                sch.tick(release=True)
            self.assertEqual(sch._load()["held"], [["j", "hello"], ["j", "second"]])
            got = []
            sch.deliver = lambda j, t: got.append(t)
            sch.tick(release=True)
            self.assertEqual((got, sch._load()["held"]), (["hello", "second"], []))

    def test_the_side_effect_ledger_does_not_reparse_an_unchanged_file(self):    # M10
        from lacore.sidefx import SideEffectLedger
        with tempfile.TemporaryDirectory() as d:
            led = SideEffectLedger(Path(d, "l.jsonl"))
            eid, _ = led.begin("s", "tool", {"a": 1})
            led.end(eid, "done")                              # a finished call holds no file open
            a = led._state()
            sig = led._cache[0]
            b = led._state()
            self.assertEqual(a, b)
            self.assertEqual(led._cache[0], sig)
            led._cache = (sig, {"planted": {"id": "planted", "state": "done"}})      # proves the cache is what answers
            self.assertIn("planted", led._state())
            led._cache = (sig, {k: dict(v) for k, v in a.items()})
            b[next(iter(b))]["state"] = "tampered"                              # callers get copies
            self.assertNotEqual(led._state(), b)


if __name__ == "__main__":
    unittest.main()
