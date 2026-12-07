"""Items that were deferred in docs/ADOPTION_LEDGER: recovery table, context-window lookup, checked memory write,
z-score fusion, empty-reply nudge. Synthetic data only; no model server."""
import tempfile
import unittest
from pathlib import Path

import test_core  # noqa: F401  (sets up sys.path)
from test_core import Stub

from lacore import AgentLoop, ChatClient, Router, ToolRegistry
from lacore.errors import RECOVERY, Reason, recovery_for
from lacore.knowledge import KnowledgeBase
from lacore.memory import MemoryStore


class RecoveryTests(unittest.TestCase):
    def test_every_reason_has_one_action(self):
        for r in Reason:
            self.assertIn(recovery_for(r), {"retry_backoff", "compress", "switch_model", "fix_request", "stop"}, r)
        self.assertEqual(set(RECOVERY), set(Reason))

    def test_specific_actions(self):
        self.assertEqual(recovery_for(Reason.CONTEXT_OVERFLOW), "compress")
        self.assertEqual(recovery_for(Reason.RATE_LIMIT), "retry_backoff")
        self.assertEqual(recovery_for(Reason.MODEL_NOT_FOUND), "switch_model")
        self.assertEqual(recovery_for(Reason.GRAMMAR_SCHEMA), "fix_request")
        self.assertEqual(recovery_for("not a reason"), "stop")


class ContextWindowTests(unittest.TestCase):
    def _client(self, payload):
        c = ChatClient("http://127.0.0.1:1")
        c.models_raw = lambda timeout=None: payload
        return c

    def test_reads_the_loaded_window_from_the_server(self):
        c = self._client({"data": [{"id": "m", "max_model_len": 32768}, {"id": "n", "context_length": "8192"}]})
        self.assertEqual(c.context_window("m"), 32768)
        self.assertEqual(c.context_window("n"), 8192)

    def test_unknown_or_bad_values_give_none(self):
        c = self._client({"data": [{"id": "m", "max_model_len": 0}, {"id": "k", "max_model_len": "x"}, "junk"]})
        for name in ("m", "k", "absent"):
            self.assertIsNone(c.context_window(name))
        self.assertIsNone(self._client({}).context_window("m"))
        self.assertIsNone(self._client({"data": [{"id": "m", "max_model_len": True}]}).context_window("m"))
        self.assertIsNone(self._client({"data": [{"id": "m", "max_model_len": float("inf")}]}).context_window("m"))


class MemoryCheckedTests(unittest.TestCase):
    def test_written_unchanged_unknown(self):
        with tempfile.TemporaryDirectory() as d:
            m = MemoryStore(Path(d) / "m.json")
            first = m.add_checked("the port is 8080", ["net"])
            self.assertEqual(first["outcome"], "written")
            again = m.add_checked("the port is 8080")
            self.assertEqual(again["outcome"], "unchanged")
            self.assertEqual(again["id"], first["id"])
            self.assertEqual(len(m.search("port")), 1)
            m._write = lambda notes: None                     # a write that silently does nothing
            self.assertEqual(m.add_checked("another fact")["outcome"], "unknown")

    def test_two_threads_adding_the_same_text_leave_one_note(self):
        import threading
        with tempfile.TemporaryDirectory() as d:
            m = MemoryStore(Path(d) / "m.json")
            out = []
            ts = [threading.Thread(target=lambda: out.append(m.add_checked("same fact")["outcome"])) for _ in range(6)]
            [t.start() for t in ts]
            [t.join() for t in ts]
            self.assertEqual(sorted(out), ["unchanged"] * 5 + ["written"])
            self.assertEqual(len(m.search("same fact", limit=10)), 1)


class ZScoreFusionTests(unittest.TestCase):
    def test_zscore_fusion_runs_and_orders(self):
        vecs = {"alpha": [1.0, 0.0], "beta": [0.0, 1.0]}
        embed = lambda texts: [vecs["alpha"] if "alpha" in t else vecs["beta"] for t in texts]   # noqa: E731
        kb = KnowledgeBase(embed=embed, fusion="zscore")
        kb.add("a.md", "alpha alpha text")
        kb.add("b.md", "beta beta text")
        kb.add("c.md", "gamma filler")
        hits = kb.search("alpha", limit=3)
        self.assertEqual(hits[0].path, "a.md")
        self.assertEqual(hits[0].score, 1.0)                 # min-max scaled: the best is exactly 1
        self.assertEqual(hits[-1].score, 0.0)                # and the worst exactly 0 (weighted fusion would not)

    def test_unknown_fusion_still_rejected(self):
        with self.assertRaises(ValueError):
            KnowledgeBase(fusion="nope")

    def test_a_list_member_outranks_an_id_missing_from_that_list(self):
        # one keyword hit (c.md) and a vector tie: being in the keyword list must still count
        vecs = {"gamma": [1.0, 0.0]}
        embed = lambda texts: [[1.0, 0.0] for _ in texts]        # noqa: E731  every chunk ties on meaning
        kb = KnowledgeBase(embed=embed, fusion="zscore")
        kb.add("b.md", "beta text")
        kb.add("c.md", "gamma text")
        hits = kb.search("gamma", limit=2)
        self.assertEqual(hits[0].path, "c.md")
        self.assertGreater(hits[0].score, hits[1].score)

    def test_weighted_default_is_not_zscore(self):
        self.assertEqual(KnowledgeBase().fusion, "weighted")


class NudgeTests(unittest.TestCase):
    def _run(self, **kw):
        stub = Stub()
        self.addCleanup(stub.close)
        calls = []

        def responder(req):
            calls.append(req)
            text = None if len(calls) == 1 else "done"
            return 200, {"choices": [{"message": {"content": text}, "finish_reason": "stop"}], "usage": {}}, {}
        stub.responder = responder
        client = ChatClient(stub.url, sleep=lambda s: None, max_retries=0)
        out = AgentLoop(Router(client), ToolRegistry(), max_iterations=4, **kw).run("hello")
        return out, calls

    def test_default_retry_sends_the_same_conversation(self):
        out, calls = self._run()
        self.assertEqual(out.final, "done")
        self.assertEqual(len(calls[0]["messages"]), len(calls[1]["messages"]))

    def test_nudge_is_sent_once_and_never_stored(self):
        out, calls = self._run(empty_nudge="Please answer now.")
        self.assertEqual(out.final, "done")
        self.assertEqual(len(calls[1]["messages"]), len(calls[0]["messages"]))        # folded into the last user turn
        self.assertIn("Please answer now.", str(calls[1]["messages"][-1]["content"]))
        self.assertNotIn("Please answer now.", str(out.messages))                     # not in the saved history
        self.assertNotIn("Please answer now.", str(calls[0]["messages"]))


class NudgeUnitTests(unittest.TestCase):
    def _st(self, msgs, nudge="NUDGE-TEXT"):
        from types import SimpleNamespace
        return SimpleNamespace(msgs=msgs, nudge=nudge)

    def test_list_content_gets_a_text_part_not_a_second_user_message(self):
        msgs = [{"role": "user", "content": [{"type": "text", "text": "look"}, {"type": "image_url", "image_url": {"url": "x"}}]}]
        st = self._st(msgs)
        undo = AgentLoop._apply_nudge(st)
        self.assertEqual(len(st.msgs), 1)
        part = st.msgs[0]["content"][-1]
        self.assertEqual(part["type"], "text")
        self.assertTrue(part["text"].startswith("NUDGE-TEXT"))      # plus an invisible per-call mark
        undo()
        self.assertEqual(st.msgs, msgs)
        self.assertNotIn("NUDGE-TEXT", str(st.msgs))

    def test_after_an_assistant_turn_a_user_message_is_appended_and_removed(self):
        st = self._st([{"role": "user", "content": "q"}, {"role": "assistant", "content": "a"}])
        undo = AgentLoop._apply_nudge(st)
        self.assertEqual([m["role"] for m in st.msgs], ["user", "assistant", "user"])
        undo()
        self.assertEqual([m["role"] for m in st.msgs], ["user", "assistant"])

    def test_undo_still_strips_it_when_the_list_was_rewritten(self):
        st = self._st([{"role": "user", "content": "q1"}, {"role": "assistant", "content": "a"},
                       {"role": "user", "content": "q2"}])
        undo = AgentLoop._apply_nudge(st)
        st.msgs[:] = st.msgs[-1:]                       # overflow compression shrank the list in place
        undo()
        self.assertNotIn("NUDGE-TEXT", str(st.msgs))
        self.assertEqual(st.msgs[-1]["content"], "q2")

    def test_no_nudge_is_a_no_op(self):
        st = self._st([{"role": "user", "content": "q"}], nudge=None)
        AgentLoop._apply_nudge(st)()
        self.assertEqual(st.msgs, [{"role": "user", "content": "q"}])


class WebuiShowsComparisonWarningsTests(unittest.TestCase):
    def test_page_renders_warnings_and_outcomes(self):
        html = (Path(__file__).resolve().parent.parent / "src" / "lacore" / "webui" / "index.html").read_text("utf-8")
        for key in ("c.warnings", "c.dropped", "c.unscored", "outcomes"):
            self.assertIn(key, html)


if __name__ == "__main__":
    unittest.main()
