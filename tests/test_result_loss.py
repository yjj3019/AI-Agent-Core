"""Tool results must not vanish on the way to whoever reads them next: the summarizer, the verifier, the model itself."""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from lacore import goal
from lacore.budget import estimate_tokens
from lacore.compress import compress
from lacore.context import ResultVault


def talk(n=8, body="filler " * 400):
    msgs = [{"role": "system", "content": "s"}, {"role": "user", "content": "find the port"}]
    for i in range(n):
        msgs += [{"role": "assistant", "content": None, "tool_calls": [
                     {"id": f"c{i}", "type": "function", "function": {"name": "look", "arguments": "{}"}}]},
                 {"role": "tool", "tool_call_id": f"c{i}", "content": f"FACT-{i}: port is {8000 + i}. " + body}]
    return msgs


class SummaryInputTests(unittest.TestCase):
    def test_the_summarizer_reads_the_results_not_the_placeholders(self):
        seen = {}

        def summarize(ms):
            seen["text"] = "\n".join(str(m.get("content")) for m in ms)
            return "summary"
        compress(talk(), 1500, summarizer=summarize)
        self.assertIn("FACT-0: port is 8000", seen["text"])
        self.assertLess(len(seen["text"]), 4 * 4 * 700)          # excerpts, not the whole outputs

    def test_the_recall_ids_survive_the_summary_and_a_second_one(self):
        kept = []

        def keep(text):
            kept.append(f"r{len(kept):08x}")
            return kept[-1]
        out = compress(talk(), 1500, summarizer=lambda ms: "summary", keep_output=keep)
        text = "\n".join(str(m.get("content")) for m in out)
        for ref in kept:
            self.assertIn(ref, text)
        again = compress(out + talk()[2:], 1500, summarizer=lambda ms: "summary two", keep_output=keep)
        text = "\n".join(str(m.get("content")) for m in again)
        self.assertIn(kept[0], text)

    def test_ids_from_an_earlier_summary_in_the_middle_are_carried_on(self):
        first = compress(talk(), 1500, summarizer=lambda ms: "summary", keep_output=lambda t: "r0000abcd")
        note = next(str(m["content"]) for m in first if "recall_result" in str(m.get("content")))
        msgs = [{"role": "system", "content": "s"}, {"role": "user", "content": "q"},
                {"role": "assistant", "content": "ok"}, {"role": "user", "content": note[note.index("[Summary"):]},
                *talk()[2:]]
        out = compress(msgs, 1500, summarizer=lambda ms: "summary two")
        self.assertIn("r0000abcd", "\n".join(str(m.get("content")) for m in out))


class EvidenceTests(unittest.TestCase):
    def test_one_large_result_may_use_the_whole_allowance(self):
        big = "HEAD " + "x " * 3000 + "NEEDLE " + "y " * 3000 + "TAIL"
        ev = goal.evidence_of([{"role": "tool", "tool_call_id": "c", "content": big}])
        self.assertIn("NEEDLE", ev)

    def test_small_results_are_still_whole_beside_a_huge_one(self):
        msgs = [{"role": "tool", "tool_call_id": "a", "content": "small one A"},
                {"role": "tool", "tool_call_id": "b", "content": "z " * 100000}]
        ev = goal.evidence_of(msgs, 2000)
        self.assertIn("small one A", ev)
        self.assertLessEqual(estimate_tokens(ev), 2100)


class VaultTests(unittest.TestCase):
    def test_a_session_can_be_dropped(self):
        v = ResultVault()
        a, b = v.put("one", "aaa"), v.put("two", "bbb")
        v.drop("one")
        self.assertEqual((v.get("one", a), v.get("two", b)), (None, "bbb"))

    def test_the_console_keeps_cut_output_and_forgets_it_with_the_conversation(self):
        from lacore.webui.server import App
        with tempfile.TemporaryDirectory() as d:
            app = App(settings_path=Path(d) / "settings.json")
            try:
                app.client = object()                # enough to build an agent; nothing is called
                self.assertIsNotNone(app.registry.get("recall_result"))
                self.assertIs(app._agent().loop_kwargs.get("vault"), app.vault)
                ref = app.vault.put("c1", "kept")
                app.forget_conversation("c1")
                self.assertIsNone(app.vault.get("c1", ref))
            finally:
                app.close()

    def test_reading_a_kept_result_needs_no_approval(self):
        from lacore.policy import Decision, PolicyGate
        gate = PolicyGate(approver=lambda spec, args: "pending")
        self.assertEqual(gate.check(ResultVault().tool(), {"id": "r1"})[0], Decision.ALLOW)

    def test_a_resumed_run_keeps_the_note_about_earlier_attempts(self):
        from lacore.loop import RunResult
        from lacore.routing import AdaptiveResult
        from lacore.webui.server import App, Job
        app = App()
        try:
            job = Job("chat")
            job.adaptive = AdaptiveResult(RunResult("", [], 1, "needs_approval"), ["general"], [], note="NOTE")
            app._finish_run(job, None, RunResult("ok", [], 1, "done"), "c", 0)
            self.assertEqual(job.adaptive.note, "NOTE")
        finally:
            app.close()


if __name__ == "__main__":
    unittest.main()
