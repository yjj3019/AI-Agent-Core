import dataclasses
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from _review_fakes import ROLES, Scripted, reply              # noqa: E402
from lacore.budget import ContextBudget                      # noqa: E402
from lacore.client import ChatClient, Router                 # noqa: E402
from lacore.delegate import AdaptiveLimiter                  # noqa: E402
from lacore.errors import LLMError, Reason                   # noqa: E402
from lacore.goal import VerifiedAgent                        # noqa: E402
from lacore.loop import AgentLoop                            # noqa: E402
from lacore.models import ModelProfile                       # noqa: E402
from lacore.team import AgentTeam                            # noqa: E402
from lacore.tools import ToolRegistry, ToolSpec              # noqa: E402


class ConsoleRouterTests(unittest.TestCase):
    def app(self):
        from lacore.webui.server import App
        app = App()
        self.addCleanup(app.close)
        app.client = ChatClient("http://127.0.0.1:1/v1")
        return app

    def test_the_console_keeps_one_router_so_a_cooldown_outlives_a_run(self):
        app = self.app()
        self.assertIs(app.router(), app.router())

    def test_a_new_server_connection_gets_a_new_router(self):
        app = self.app()
        first = app.router()
        app.client = ChatClient("http://127.0.0.1:2/v1")
        self.assertIsNot(app.router(), first)
        self.assertIs(app.router().client, app.client)


class VerifierConversationTests(unittest.TestCase):
    def checked(self, **kw):
        seen = []

        def script(model, messages, tools, **_):
            body = str(messages[-1]["content"])
            if "<draft>" in body:
                seen.append(body)
                return reply('{"verdict":"pass","issues":[]}')
            return reply("answer")
        router = Router(Scripted(script), role_map=ROLES)
        first = AgentLoop(router, ToolRegistry()).run("db02 disk is at 100%")
        second = AgentLoop(router, ToolRegistry()).run("why is that server full?", history=first.messages)
        VerifiedAgent(router, ToolRegistry(), **kw).check("why is that server full?", second)
        return seen[0]

    def test_with_the_switch_on_the_verifier_sees_the_earlier_turns_fenced(self):
        body = self.checked(conversation=True)
        head = body.split("<question>")[0]
        self.assertIn("<conversation>", head)
        self.assertIn("db02 disk is at 100%", head)
        self.assertNotIn("why is that server full?", head)

    def test_it_is_off_by_default(self):
        self.assertNotIn("<conversation>", self.checked())


class ConsoleVerifierTests(unittest.TestCase):
    def test_the_console_gives_the_verifier_the_earlier_turns(self):
        from lacore.webui import server
        from lacore.webui.server import App, Job
        app = App()
        self.addCleanup(app.close)
        app.client = ChatClient("http://127.0.0.1:1/v1")
        made = {}

        class Spy:
            def __init__(self, *a, **kw):
                made.update(kw)

            def check(self, question, r, **kw):
                from lacore.goal import VerifiedResult
                return VerifiedResult(r, "verified", [], 0, {})
        job = Job("chat")
        job.question, job.registry = "q", ToolRegistry()
        run = type("R", (), {"ok": True, "usage": {}})()
        original, server.VerifiedAgent = server.VerifiedAgent, Spy
        self.addCleanup(setattr, server, "VerifiedAgent", original)
        app._checked(job, run, ["general"], None, "c")
        self.assertIs(made.get("conversation"), True)


class RecallFloorTests(unittest.TestCase):
    def store(self, **kw):
        import tempfile
        from lacore.memory import MemoryStore
        from lacore.semantic import SemanticRanker
        vectors = {"near": [1.0, 0.0], "far": [0.3, 1.0], "shared word far": [0.3, 1.0]}

        def embed(texts):
            return [vectors.get(t.strip(), [1.0, 0.0]) for t in texts]
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        s = MemoryStore(Path(d.name) / "m.json", ranker=SemanticRanker(embed), **kw)
        for text in ("near", "shared word far"):
            s.add(text)
        return s

    def test_without_a_floor_a_shared_word_is_enough(self):
        self.assertIn("shared word far", self.store().recall("shared question"))

    def test_with_a_floor_an_unrelated_note_stays_out_of_the_prompt(self):
        text = self.store(recall_floor=0.48).recall("shared question")
        self.assertIn("near", text)
        self.assertNotIn("shared word far", text)

    def test_search_is_not_changed_by_the_floor(self):
        self.assertEqual(len(self.store(recall_floor=0.48).search("shared question")), 2)


class TeamBlankAnswerTests(unittest.TestCase):
    def team(self, synth, critic='{"ok":true}', **kw):
        answers = list(synth)

        def script(model, messages, tools, **_):
            system = messages[0]["content"]
            if system.startswith("Split"):
                return reply('["a","b"]')
            if "ritic" in system or '"ok"' in system:
                return reply(critic)
            return reply(answers.pop(0) if answers else "")

        class Finding:
            ok, final, stop_reason, usage, error_reason = True, "fact", "done", {}, None

        class Names:
            def names(self):
                return []

        class Delegator:
            router = Router(Scripted(script), role_map=ROLES)
            limiter, limits, cancel, selector, registry = AdaptiveLimiter(2), None, None, None, Names()

            def run_many(self, tasks, *a, **k):
                return [Finding() for _ in tasks]

        class Pick:
            def pick(self, *a, **k):
                return type("D", (), {"tier": "team", "score": 0.6})()
        return AgentTeam(Delegator(), Delegator.router, selector=Pick(), **kw).run("q")

    def test_a_blank_synthesis_is_asked_again(self):
        t = self.team(["", "the answer"], critique=False)
        self.assertEqual((t.mode, t.final), ("team", "the answer"))

    def test_two_blank_syntheses_return_the_findings_instead(self):
        t = self.team(["", ""], critique=False)
        self.assertEqual(t.mode, "degraded")
        self.assertIn("fact", t.final)

    def test_a_blank_revision_keeps_the_draft(self):
        t = self.team(["good draft", "", ""], critic='{"ok":false,"issues":["x"]}')
        self.assertEqual((t.final, t.revised), ("good draft", False))


class OutputReserveTests(unittest.TestCase):
    def test_the_reserve_fits_the_smallest_window_of_the_chain(self):
        big = ModelProfile("big", 262144, verbose_reasoning=True)
        for window in (8192, 32768):
            b = ContextBudget.for_chain([ModelProfile("s", window), big])
            self.assertLess(b.output_reserve + b.compress_at, b.window)

    def test_chains_with_one_window_size_are_unchanged(self):
        quiet, loud = ModelProfile("q", 262144), ModelProfile("l", 262144, verbose_reasoning=True)
        self.assertEqual(ContextBudget.for_chain([quiet, loud]).output_reserve, 65536)
        self.assertEqual(ContextBudget.for_chain([quiet]).output_reserve, 26214)


class OverflowResendTests(unittest.TestCase):
    def test_a_request_that_cannot_be_shortened_is_not_sent_twice(self):
        sent = []

        def script(model, messages, tools, **_):
            sent.append(1)
            raise LLMError(Reason.CONTEXT_OVERFLOW, "too long", 400)
        router = Router(Scripted(script), role_map={r: ("a",) for r in ROLES})
        r = AgentLoop(router, ToolRegistry()).run("hi", system="rule " * 40000)
        self.assertEqual((r.stop_reason, len(sent)), ("error", 1))


class CutTextToolCallTests(unittest.TestCase):
    def test_a_text_tool_call_split_by_the_output_limit_is_not_reported_as_done(self):
        parts = [reply('<tool_call>\n{"name": "ping",\n', finish="length"), reply(' "arguments": {}}\n</tool_call>')]
        ran = []

        def script(model, messages, tools, **_):
            return parts.pop(0) if parts else reply("ok")
        reg = ToolRegistry()
        reg.register(ToolSpec("ping", "p", {"type": "object", "properties": {}},
                              lambda: ran.append(1) or "pong", readonly=True))
        loop = AgentLoop(Router(Scripted(script), role_map=ROLES), reg, text_tool_calls=True)
        r = loop.run("hi")
        self.assertNotEqual(r.stop_reason, "done")
        self.assertEqual(ran, [])
        self.assertFalse(r.ok)


if __name__ == "__main__":
    unittest.main()
