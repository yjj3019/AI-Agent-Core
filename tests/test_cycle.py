"""Opt-in cycle detection (AgentLoop(max_cycles=)). No model server; scripted replies."""
import itertools
import unittest

import test_core  # noqa: F401
from test_goal_bench import Script

from lacore import AgentLoop, ToolRegistry, ToolSpec


def reg():
    r = ToolRegistry()
    n = itertools.count()
    for name in ("a", "b", "c"):
        r.register(ToolSpec(name, name, {"type": "object", "properties": {}}, lambda name=name: f"result {name}",
                            readonly=True, kind="read"))
    r.register(ToolSpec("poll", "p", {"type": "object", "properties": {}}, lambda: f"tick {next(n)}", readonly=True, kind="read"))
    return r


def calls(*names, final="done"):
    return [{"tool": n} for n in names] + [final]


class Cycle(unittest.TestCase):
    def test_off_by_default(self):
        r = AgentLoop(Script(*calls(*("a", "b") * 8)), reg()).run("go")
        self.assertEqual(r.stop_reason, "done")

    def test_alternating_pair_is_nudged_then_stopped(self):
        sc = Script(*calls(*("a", "b") * 10))
        r = AgentLoop(sc, reg(), max_cycles=2).run("go")
        self.assertEqual(r.stop_reason, "tool_cycle")
        self.assertEqual(r.iterations, 8)                       # 4 full repeats of (a, b)
        notes = [m for m in r.messages if isinstance(m.get("content"), str) and "short sequence of calls" in m["content"]]
        self.assertEqual(len(notes), 1)                         # nudged once

    def test_three_step_cycle(self):
        r = AgentLoop(Script(*calls(*("a", "b", "c") * 10)), reg(), max_cycles=2).run("go")
        self.assertEqual(r.stop_reason, "tool_cycle")

    def test_identical_calls_are_left_to_max_repeats(self):
        r = AgentLoop(Script(*calls(*("a",) * 6)), reg(), max_cycles=2, max_repeats=0).run("go")
        self.assertEqual(r.stop_reason, "done")

    def test_works_with_max_repeats_off(self):
        r = AgentLoop(Script(*calls(*("a", "b") * 10)), reg(), max_cycles=2, max_repeats=0).run("go")
        self.assertEqual(r.stop_reason, "tool_cycle")
        self.assertFalse([m for m in r.messages if "same result three times" in str(m.get("content"))])

    def test_one_is_clamped_so_normal_work_is_not_flagged(self):
        r = AgentLoop(Script(*calls("a", "b", "a", "c")), reg(), max_cycles=1).run("go")
        self.assertEqual(r.stop_reason, "done")

    def test_large_thresholds_can_still_stop(self):
        r = AgentLoop(Script(*calls(*("a", "b", "c") * 20)), reg(), max_cycles=5, max_iterations=60).run("go")
        self.assertEqual(r.stop_reason, "tool_cycle")

    def test_changing_results_are_not_a_cycle(self):
        r = AgentLoop(Script(*calls(*("poll", "a") * 8)), reg(), max_cycles=2).run("go")
        self.assertEqual(r.stop_reason, "done")

    def test_a_short_alternation_below_the_threshold_is_fine(self):
        r = AgentLoop(Script(*calls("a", "b", "a", "b")), reg(), max_cycles=3).run("go")
        self.assertEqual(r.stop_reason, "done")

    def test_a_fresh_run_starts_clean(self):
        loop = AgentLoop(Script(*calls("a", "b", "a", "b", final="x"), *calls("a", "b", "a", "b", final="y")), reg(),
                         max_cycles=3)
        self.assertEqual(loop.run("1").stop_reason, "done")
        self.assertEqual(loop.run("2").stop_reason, "done")


if __name__ == "__main__":
    unittest.main()


class Canonical(unittest.TestCase):
    def _loop(self, *replies):
        r = ToolRegistry()
        r.register(ToolSpec("t", "t", {"type": "object", "properties": {"x": {"type": "integer"}, "y": {"type": "integer"}}},
                            lambda **kw: "same", readonly=True, kind="read"))
        r.register(ToolSpec("u", "u", {"type": "object", "properties": {}}, lambda: "other", readonly=True, kind="read"))
        return AgentLoop(Script(*replies), r, max_cycles=2, max_repeats=0)

    def test_argument_key_order_does_not_hide_a_cycle(self):
        a, b = {"tool": "t", "args": {"x": 1, "y": 2}}, {"tool": "t", "args": {"y": 2, "x": 1}}
        u = {"tool": "u"}
        r = self._loop(*[a, u, b, u] * 5, "done").run("go")
        self.assertEqual(r.stop_reason, "tool_cycle")

    def test_a_second_cycle_after_a_break_is_nudged_again(self):
        loop = self._loop(*[{"tool": "t", "args": {"x": 1}}, {"tool": "u"}] * 2,     # first cycle: nudged
                          {"tool": "t", "args": {"x": 9}},                                # breaks it
                          *[{"tool": "t", "args": {"x": 2}}, {"tool": "u"}] * 2, "done")  # second cycle: nudged again
        r = loop.run("go")
        notes = [m for m in r.messages if "short sequence of calls" in str(m.get("content"))]
        self.assertEqual(len(notes), 2)
