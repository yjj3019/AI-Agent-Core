"""Nothing legitimate may disappear where two pieces of a continued answer meet (found by an offline reproduction: a
repeated closing tag and repeated table rows were removed as if the model had said them twice)."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_line_resume

from lacore.loop import AgentLoop

N = chr(10)
run, Cut = test_line_resume.run, test_line_resume.Cut
ROW = "| 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 |" + N


class Streaming(Cut):
    def chat(self, role, messages, tools=None, on_delta=None, **kw):
        r = super().chat(role, messages, tools, **kw)
        if on_delta:
            on_delta(r.content)
        return r


class SeamLossTests(unittest.TestCase):
    def test_a_repeated_closing_tag_is_kept(self):
        head = f"<ul>{N}</ul>{N}</div>{N}"
        _, out = run((head + "</di", "length"), (f"</div>{N}</div>{N}<p>end</p>", "stop"))
        self.assertEqual(out.final, head + f"</div>{N}</div>{N}<p>end</p>")

    def test_identical_rows_are_all_kept(self):
        _, out = run(("T" + N + ROW * 5 + "| 0", "length"), (ROW * 5 + "END", "stop"))
        self.assertEqual(out.final, "T" + N + ROW * 10 + "END")

    def test_the_screen_keeps_them_too(self):
        shown = []
        r = Streaming(("T" + N + ROW * 5, "length"), (ROW * 5 + "END", "stop"))
        out = AgentLoop(r).run("go", on_delta=shown.append)
        self.assertEqual(out.final, "T" + N + ROW * 10 + "END")
        self.assertEqual("".join(shown), out.final)

    def test_one_line_said_again_is_still_removed_on_screen_and_in_the_answer(self):
        shown = []
        r = Streaming((f"1: a{N}2: b{N}3: c{N}", "length"), (f"{N}{N}3: c{N}4: d", "stop"))
        out = AgentLoop(r).run("go", on_delta=shown.append)
        self.assertEqual(out.final, f"1: a{N}2: b{N}3: c{N}4: d")
        self.assertEqual("".join(shown), out.final)

    def test_several_distinct_lines_said_again_are_removed(self):
        lines = f"1: the first item of the list{N}2: the second item of the list{N}3: the third item of the list{N}"
        _, out = run(("0: start" + N + lines, "length"), (lines + "4: d", "stop"))
        self.assertEqual(out.final, "0: start" + N + lines + "4: d")

    def test_a_long_line_without_a_boundary_still_loses_the_repeated_overlap(self):
        seam = "the shared sentence that the model repeats at the seam of two pieces. "
        _, out = run(("Part one. " + seam, "length"), (seam + "Part two.", "stop"))
        self.assertEqual(out.final, "Part one. " + seam + "Part two.")


if __name__ == "__main__":
    unittest.main()
