import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from _review_fakes import ROLES, server                       # noqa: E402
from lacore.client import Router                             # noqa: E402
from lacore.errors import LLMError                           # noqa: E402
from lacore.routing import AdaptiveAgent                     # noqa: E402
from lacore.tools import ToolRegistry, ToolSpec              # noqa: E402
from lacore.watchdog import IdleWatchdog                     # noqa: E402


class HeldStreamTests(unittest.TestCase):
    """A streamed reply that is held back (AdaptiveAgent) has shown nothing: it may be retried on another model."""

    def make(self, handle):
        client, srv = server(handle)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return Router(client, role_map=ROLES)

    def test_a_cut_stream_is_answered_by_the_backup_and_only_its_text_is_shown(self):
        def handle(body, send):
            if body["model"] == "a":
                send({"content": "Hel"})
                return False
            send({"content": "from b"}, "stop")
        shown = []
        r = AdaptiveAgent(self.make(handle), ToolRegistry()).run("hi", on_delta=shown.append).result
        self.assertEqual((r.stop_reason, r.final, "".join(shown)), ("done", "from b", "from b"))

    def test_a_cut_after_a_tool_call_does_not_run_the_tool_again(self):
        ran = []

        def handle(body, send):
            if not any(m["role"] == "tool" for m in body["messages"]):
                send({"tool_calls": [{"index": 0, "id": "c1", "function": {"name": "ping", "arguments": "{}"}}]},
                     "tool_calls")
            elif body["model"] == "a":
                send({"content": "Hel"})
                return False
            else:
                send({"content": "pong seen"}, "stop")
        reg = ToolRegistry()
        reg.register(ToolSpec("ping", "p", {"type": "object", "properties": {}},
                              lambda: ran.append(1) or "pong", readonly=True))
        shown = []
        r = AdaptiveAgent(self.make(handle), reg).run("hi", on_delta=shown.append).result
        self.assertEqual((r.final, "".join(shown), len(ran)), ("pong seen", "pong seen", 1))

    def test_when_no_model_finishes_the_last_partial_text_is_still_delivered(self):
        def handle(body, send):
            send({"content": body["model"] + "-part"})
            return False
        shown = []
        r = AdaptiveAgent(self.make(handle), ToolRegistry()).run("hi", on_delta=shown.append).result
        self.assertEqual((r.stop_reason, "".join(shown)), ("error", "b-part"))

    def test_a_live_caller_is_still_not_failed_over_after_text_was_shown(self):
        def handle(body, send):
            send({"content": "Hel"})
            return False
        router, shown = self.make(handle), []
        with self.assertRaises(LLMError) as ctx:
            router.chat("general", [{"role": "user", "content": "hi"}], on_delta=shown.append)
        self.assertTrue(ctx.exception.partial)
        self.assertEqual(shown, ["Hel"])


class IdleProgressTests(unittest.TestCase):
    def run_watched(self, delta_key, value):
        def handle(body, send):
            for _ in range(8):
                send({delta_key: value})
                time.sleep(0.15)
            send({"content": "done"}, "stop")
        client, srv = server(handle)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        wd = IdleWatchdog(0.6)
        with wd:
            router = wd.router(Router(client, role_map=ROLES), stream_progress=True)
            res = router.chat("general", [{"role": "user", "content": "hi"}], cancel=wd.cancel)
        return res, wd

    def test_thinking_is_a_sign_of_life(self):
        res, wd = self.run_watched("reasoning_content", "thinking ")
        self.assertEqual((res.content, wd.tripped), ("done", False))

    def test_writing_tool_arguments_is_a_sign_of_life(self):
        res, wd = self.run_watched("tool_calls", [{"index": 0, "function": {"arguments": " "}}])
        self.assertEqual((res.content, wd.tripped), ("done", False))

    def test_a_silent_listener_does_not_block_failover(self):
        def handle(body, send):
            if body["model"] == "a":
                send({"content": "Hel"})
                return False
            send({"content": "from b"}, "stop")
        client, srv = server(handle)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        with IdleWatchdog(5) as wd:
            router = wd.router(Router(client, role_map=ROLES), stream_progress=True)
            res = router.chat("general", [{"role": "user", "content": "hi"}])
        self.assertEqual(res.content, "from b")


if __name__ == "__main__":
    unittest.main()
