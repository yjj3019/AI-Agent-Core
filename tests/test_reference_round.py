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
            for _ in range(40):
                clock.t += 61
                ran_b += sum(1 for j, _s in auto.tick() if j == "b")
            self.assertGreaterEqual(ran_b, 30)                                  # b keeps running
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
            clock.t += 31 * 86400
            self.assertEqual(store.lifecycle(), {"old-skill": "archived"})
            self.assertNotIn("old-skill", [n for n, _ in store.active()])
            self.assertTrue(Path(d, "skills", "old-skill", "SKILL.md").exists())  # files are kept
            self.assertIn("kept", [n for n, _ in store.active()])                # pinned never ages
            self.assertNotIn("old-skill", SkillLibrary(Path(d, "skills")).index_text())
            store.restore("old-skill")
            self.assertIn("old-skill", [n for n, _ in store.active()])


if __name__ == "__main__":
    unittest.main()
