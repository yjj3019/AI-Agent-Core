"""A cut answer is resumed at a LINE boundary (found by measurement: docs/MEASUREMENT_CONTINUE_VS_ESCALATE_2026-12-12.md).
A model asked to continue starts with blank lines and often restarts the line it was writing, so splicing in the middle of a
line produced duplicated lines and split numbers that passed as a finished answer."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_reference_round

from lacore.errors import LLMError, Reason
from lacore.loop import AgentLoop

Cut = test_reference_round.ContinuationTests.Cut
N = chr(10)


def run(*answers, **kw):
    r = Cut(*answers)
    out = AgentLoop(r, **kw).run("write the lines")
    return r, out


class LineResumeTests(unittest.TestCase):
    def test_the_unfinished_last_line_is_dropped_before_the_model_is_asked_to_continue(self):
        r, out = run((f"146: a{N}147: yew{N}148: zinn", "length"), (f"{N}{N}148: zinnia{N}149: abacus", "stop"))
        self.assertEqual(out.final, f"146: a{N}147: yew{N}148: zinnia{N}149: abacus")
        sent = [m for m in r.seen[1] if m["role"] == "assistant"][-1]["content"]
        self.assertEqual(sent, f"146: a{N}147: yew{N}")                        # the model sees whole lines only
        self.assertIn("continue with that line, written again", r.seen[1][-1]["content"])

    def test_a_number_cut_in_half_is_written_again_in_one_piece(self):
        _, out = run((f"155: s{N}156: b{N}15", "length"), (f"{N}{N}157: sack{N}158: roll", "stop"))
        self.assertEqual(out.final, f"155: s{N}156: b{N}157: sack{N}158: roll")

    def test_a_last_complete_line_said_again_is_not_doubled(self):
        _, out = run((f"1: a{N}2: b{N}3: c{N}", "length"), (f"{N}{N}3: c{N}4: d", "stop"))
        self.assertEqual(out.final, f"1: a{N}2: b{N}3: c{N}4: d")

    def test_blank_lines_between_paragraphs_survive(self):
        _, out = run((f"Para one.{N}{N}Para two.{N}Para thr", "length"), (f"{N}{N}Para three.", "stop"))
        self.assertEqual(out.final, f"Para one.{N}{N}Para two.{N}{N}Para three.")

    def test_blank_lines_the_answer_merely_starts_with_are_not_a_paragraph_style(self):
        _, out = run((f"{N}{N}1: a{N}2: b{N}3: c", "length"), (f"{N}{N}3: c{N}4: d", "stop"))
        self.assertEqual(out.final, f"{N}{N}1: a{N}2: b{N}3: c{N}4: d")

    def test_indentation_of_the_next_line_is_kept(self):
        _, out = run((f"def f():{N}    a = 1{N}    b =", "length"), (f"{N}{N}    b = 2{N}    return a + b", "stop"))
        self.assertEqual(out.final, f"def f():{N}    a = 1{N}    b = 2{N}    return a + b")

    def test_text_without_lines_is_left_as_before(self):
        r, out = run(("one long paragraph that is cut in the mid", "length"), ("dle of a word.", "stop"))
        self.assertEqual(out.final, "one long paragraph that is cut in the middle of a word.")
        self.assertIn("Continue exactly where you stopped", r.seen[1][-1]["content"])

    def test_a_very_long_last_line_is_not_thrown_away(self):
        long = "word " * 200
        r, out = run((f"head{N}" + long, "length"), ("tail", "stop"))
        self.assertEqual(out.final, f"head{N}" + long + "tail")

    def test_if_the_continuation_never_comes_the_dropped_line_is_given_back(self):
        r = Cut((f"1: a{N}2: b{N}3: partial", "length"))
        real = r.chat

        def chat(role, messages, tools=None, **kw):
            if r.answers:
                return real(role, messages, tools, **kw)
            raise LLMError(Reason.NETWORK, "dropped")
        r.chat = chat
        out = AgentLoop(r).run("go")
        self.assertEqual((out.stop_reason, out.final), ("truncated", f"1: a{N}2: b{N}3: partial"))
        _, out = run((f"1: a{N}2: b{N}3: partial", "length"), ("", "stop"), ("", "stop"))
        self.assertEqual((out.stop_reason, out.final), ("truncated", f"1: a{N}2: b{N}3: partial"))

    def test_it_can_be_switched_off(self):
        _, out = run((f"147: y{N}148: zinn", "length"), (f"{N}148: zinnia", "stop"), line_resume=False)
        self.assertEqual(out.final, f"147: y{N}148: zinn{N}148: zinnia")

    def test_on_screen_the_rewritten_line_starts_on_its_own_line(self):
        shown = []

        class Streaming(Cut):
            def chat(self, role, messages, tools=None, on_delta=None, **kw):
                r = super().chat(role, messages, tools, **kw)
                if on_delta:
                    on_delta(r.content)
                return r
        r = Streaming((f"147: y{N}148: zinn", "length"), (f"148: zinnia", "stop"))
        out = AgentLoop(r).run("go", on_delta=shown.append)
        self.assertEqual(out.final, f"147: y{N}148: zinnia")
        self.assertEqual("".join(shown), f"147: y{N}148: zinn{N}148: zinnia")     # not "148: zinn148: zinnia"

    def test_the_history_keeps_one_answer(self):
        _, out = run((f"1: a{N}2: b{N}3: c", "length"), (f"{N}{N}3: c{N}4: d", "length"), (f"{N}{N}5: e", "stop"))
        self.assertEqual([m["role"] for m in out.messages if m["role"] == "assistant"], ["assistant"])
        self.assertEqual(out.messages[-1]["content"], out.final)


if __name__ == "__main__":
    unittest.main()
