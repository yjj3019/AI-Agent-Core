import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from lacore.client import ChatResult, Router            # noqa: E402
from lacore.errors import LLMError, Reason              # noqa: E402

KEY = "sk-" + "a1B2c3D4" * 4


class _Client:
    def __init__(self, fail: dict):
        self.fail, self.seen = fail, []

    def chat(self, model, messages, tools=None, **kw):
        self.seen.append(model)
        if model in self.fail:
            raise self.fail[model]
        return ChatResult(content="ok", tool_calls=[], finish_reason="stop", usage={}, model=model)


def _router(fail, **kw):
    clock = [0.0]
    r = Router(_Client(fail), role_map={"x": ("a", "b")}, clock=lambda: clock[0], **kw)
    return r, clock


class FailoverRecordTests(unittest.TestCase):
    def ask(self, router):
        return router.chat("x", [{"role": "user", "content": "hi"}])

    def test_a_replaced_model_is_recorded_with_its_cause_and_its_replacement(self):
        seen = []
        router, _ = _router({"a": LLMError(Reason.RATE_LIMIT, "slow down", 429, 5.0)}, on_failover=seen.append)
        self.assertEqual(self.ask(router).content, "ok")
        (e,) = seen
        self.assertEqual((e["kind"], e["role"], e["model"], e["reason"], e["status"], e["retry_after"], e["next"]),
                         ("failed", "x", "a", "rate_limit", 429, 5.0, "b"))
        self.assertIn("slow down", e["message"])
        self.assertEqual(list(router.failovers), seen)

    def test_a_model_passed_over_while_cooling_is_recorded(self):
        router, clock = _router({"a": LLMError(Reason.OVERLOADED, "busy", 503, 5.0)})
        self.ask(router)
        clock[0] = 1.0
        self.ask(router)
        last = router.failovers[-1]
        self.assertEqual((last["kind"], last["model"], last["reason"], last["next"]), ("skipped", "a", "overloaded", "b"))
        self.assertEqual(router.client.seen, ["a", "b", "b"])
        clock[0] = 10.0                                   # cooled down: tried again, nothing is "skipped"
        self.ask(router)
        self.assertEqual(router.client.seen[-2:], ["a", "b"])
        self.assertEqual([x["kind"] for x in router.failovers], ["failed", "skipped", "failed"])

    def test_repeated_skips_do_not_push_the_cause_out(self):
        router, _ = _router({"a": LLMError(Reason.OVERLOADED, "busy", 503, 500.0)})
        for _ in range(80):
            self.ask(router)
        self.assertEqual([e["kind"] for e in router.failovers], ["failed", "skipped"])
        self.assertEqual(router.failovers[0]["status"], 503)

    def test_a_cooling_model_in_the_middle_of_the_chain_is_recorded(self):
        router = Router(_Client({"a": LLMError(Reason.SERVER, "x", 500), "b": LLMError(Reason.SERVER, "y", 500)}),
                        role_map={"x": ("a", "b", "c")}, clock=lambda: 0.0)
        self.ask(router)
        self.ask(router)
        self.assertEqual([(e["model"], e["next"]) for e in router.failovers if e["kind"] == "skipped"],
                         [("a", "c"), ("b", "c")])

    def test_when_every_model_fails_the_last_record_has_no_next(self):
        router, _ = _router({m: LLMError(Reason.SERVER, "boom", 500) for m in "ab"})
        with self.assertRaises(LLMError):
            self.ask(router)
        self.assertEqual([(e["model"], e["next"]) for e in router.failovers], [("a", "b"), ("b", None)])

    def test_an_error_that_is_not_retried_elsewhere_has_no_next(self):
        router, _ = _router({"a": LLMError(Reason.BAD_REQUEST, "bad", 400)})
        with self.assertRaises(LLMError):
            self.ask(router)
        self.assertEqual([(e["model"], e["next"]) for e in router.failovers], [("a", None)])
        self.assertEqual(router.client.seen, ["a"])

    def test_the_message_is_masked_and_short_and_a_broken_observer_changes_nothing(self):
        def broken(_entry):
            raise RuntimeError("observer")
        router, _ = _router({"a": LLMError(Reason.SERVER, f"Authorization: Bearer {KEY} " + "x" * 900, 500)},
                            on_failover=broken)
        self.assertEqual(self.ask(router).content, "ok")
        message = router.failovers[0]["message"]
        self.assertNotIn(KEY, message)
        self.assertLessEqual(len(message), 300)


class ConsoleFailoverTests(unittest.TestCase):
    def test_the_console_keeps_records_across_routers_and_gives_each_run_its_own(self):
        from lacore.webui.server import App
        app = App()
        self.addCleanup(app.close)
        app.note_failover({"model": "a"})
        mark = app.failover_seq
        app.note_failover({"model": "b"})
        self.assertEqual([e["model"] for e in app.failovers_since(mark)], ["b"])
        self.assertEqual([e["model"] for e in app.failovers_since()], ["a", "b"])
        app.client = object()
        self.assertEqual(app.router().on_failover, app.note_failover)


if __name__ == "__main__":
    unittest.main()
