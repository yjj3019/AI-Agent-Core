"""Per-requirement judging (G7): a goal with several requirements is done only when the judge says every one is met. Real
GoalLoop and AgentLoop; the worker and the judge are scripted."""
import json
import unittest

from _review_fakes import ROLES, Scripted, reply
from lacore import PolicyGate, ToolRegistry
from lacore.client import Router
from lacore.goal import (REQUIREMENTS_HEADER, REQUIREMENTS_UNMET, EXTRACT_SYSTEM, JUDGE_REQUIREMENTS_ADDENDUM, JUDGE_SYSTEM, Contract, GoalLoop, GoalOutcome)

REQS = ("the disk usage of db02 is reported", "the backup job status of db02 is reported", "the report names the time of the check")


def judged(verdict, met=None, reason="r", **extra):
    obj = {"verdict": verdict, "reason": reason, **extra}
    if met is not None:
        obj["requirements"] = [{"n": i, "met": m, "evidence": f"line {i}"} for i, m in enumerate(met, 1)]
    return json.dumps(obj)


class Script:
    """Worker answers one text per call; the judge answers from its own list. Records what each side was sent."""

    def __init__(self, judge, work=("report",), extract=None):
        self.judge, self.work, self.extract = list(judge), list(work), extract
        self.judge_systems, self.judge_bodies, self.worker_inputs, self.extract_calls = [], [], [], 0

    @staticmethod
    def _next(items):
        return items.pop(0) if len(items) > 1 else items[0]

    def __call__(self, model, messages, tools, **_):
        system = messages[0].get("content") if messages and messages[0].get("role") == "system" else ""
        if system == EXTRACT_SYSTEM:
            self.extract_calls += 1
            item = self.extract
            if isinstance(item, Exception):
                raise item
            return reply(item)
        if isinstance(system, str) and system.startswith(JUDGE_SYSTEM):
            self.judge_systems.append(system)
            self.judge_bodies.append(str(messages[-1].get("content")))
            return reply(self._next(self.judge))
        self.worker_inputs.append(str(messages[-1].get("content")))
        return reply(self._next(self.work))


def goal_loop(script, **kw):
    router = Router(Scripted(script), role_map=ROLES, cooldown_base=0.0)
    return GoalLoop(router, ToolRegistry(), PolicyGate(), max_turns=kw.pop("max_turns", 4), state_key=b"k" * 16, **kw)


def contract(reqs=REQS):
    return Contract(goal="check db02", verification="show the output", requirements=tuple(reqs))


class Judging(unittest.TestCase):
    def test_every_requirement_met_is_done(self):
        s = Script([judged("done", [True, True, True])])
        out = goal_loop(s).run(contract())
        self.assertEqual(out.status, "done")
        self.assertEqual(s.judge_systems, [JUDGE_SYSTEM + JUDGE_REQUIREMENTS_ADDENDUM])
        self.assertIn("1. the disk usage of db02 is reported", s.judge_bodies[0])      # the judge is shown them, numbered

    def test_one_unmet_requirement_is_not_done_and_the_next_turn_is_told_which(self):
        s = Script([judged("done", [True, False, True]), judged("done", [True, True, True])])
        out = goal_loop(s).run(contract())
        self.assertEqual(out.status, "done")
        self.assertEqual(out.turns, 2)
        self.assertEqual(out.history[0]["verdict"], "continue")
        self.assertIn("requirements not yet met", out.history[0]["reason"])
        self.assertIn("2. the backup job status of db02 is reported", out.history[0]["reason"])
        self.assertNotIn("1. the disk usage", out.history[0]["reason"].split("not yet met:")[1])    # only the unmet one
        self.assertIn("2. the backup job status", s.worker_inputs[1])                  # the second turn's request says what is missing

    def test_a_judge_that_says_done_for_nothing_met_is_still_not_done(self):
        s = Script([judged("done", [False, False, False])], work=("a", "b"))
        out = goal_loop(s, max_turns=2).run(contract())
        self.assertEqual(out.status, "max_turns")

    def test_an_answer_that_does_not_cover_every_requirement_is_unusable(self):
        bad = [judged("done"),                                              # no per-requirement answer at all
               judged("done", [True, True]),                                # one missing
               json.dumps({"verdict": "done", "reason": "r", "requirements": [{"n": 1, "met": True}, {"n": 1, "met": True},
                                                                              {"n": 3, "met": True}]}),    # a number twice
               json.dumps({"verdict": "done", "reason": "r", "requirements": [{"n": 9, "met": True}] * 3}),   # out of range
               json.dumps({"verdict": "done", "reason": "r", "requirements": [{"n": i, "met": "yes"} for i in (1, 2, 3)]}),
               json.dumps({"verdict": "done", "reason": "r", "requirements": "all met"}),
               # each of these has exactly the right count, so only the one guard it targets can reject it:
               json.dumps({"verdict": "done", "reason": "r", "requirements": [{"n": n, "met": True} for n in (1, 2, 4)]}),   # 4 > 3
               json.dumps({"verdict": "done", "reason": "r", "requirements": [{"n": n, "met": True} for n in (0, 2, 3)]}),   # 0 < 1
               json.dumps({"verdict": "done", "reason": "r", "requirements": [{"n": n, "met": True} for n in (1, 1, 2, 3)]}),  # twice
               json.dumps({"verdict": "done", "reason": "r", "requirements": [{"n": True, "met": True}, {"n": 2, "met": True},
                                                                              {"n": 3, "met": True}]})]                  # true is not 1
        for answer in bad:
            with self.subTest(answer=answer[:60]):
                out = goal_loop(Script([answer]), judge_failures=2).run(contract())
                self.assertEqual(out.status, "judge_unusable")                  # the existing "cannot be judged" handling

    def test_one_unusable_answer_is_retried_like_before(self):
        s = Script([judged("done"), judged("done", [True, True, True])])
        out = goal_loop(s, judge_failures=3).run(contract())
        self.assertEqual(out.status, "done")

    def test_blocked_and_wait_do_not_need_requirement_answers(self):
        self.assertEqual(goal_loop(Script([judged("blocked", reason="needs the user")])).run(contract()).status, "blocked")
        out = goal_loop(Script([judged("wait", reason="job running", wait_seconds=60)])).run(contract())
        self.assertEqual((out.status, out.wait_seconds), ("waiting", 60))

    def test_a_judge_that_says_continue_is_respected_even_if_all_look_met(self):
        s = Script([judged("continue", [True, True, True]), judged("done", [True, True, True])])
        self.assertEqual(goal_loop(s).run(contract()).turns, 2)


class WithoutRequirements(unittest.TestCase):
    def test_the_judge_text_and_the_contract_text_are_exactly_what_they_were(self):
        s = Script([json.dumps({"verdict": "done", "reason": "ok"})])
        c = Contract(goal="check db02", verification="show the output")
        out = goal_loop(s).run(c)
        self.assertEqual(out.status, "done")
        self.assertEqual(s.judge_systems, [JUDGE_SYSTEM])                     # byte for byte
        self.assertNotIn("Requirements", c.text())
        self.assertNotIn("Requirements", s.judge_bodies[0])
        self.assertEqual(c.requirements, ())

    def test_done_from_a_plain_judge_stays_done_even_if_it_adds_stray_requirement_fields(self):
        s = Script([json.dumps({"verdict": "done", "reason": "ok", "requirements": [{"n": 1, "met": False}]})])
        self.assertEqual(goal_loop(s).run(Contract(goal="g")).status, "done")

    def test_the_judge_system_text_is_unchanged(self):
        self.assertTrue(JUDGE_SYSTEM.startswith("You decide whether an agent has finished a user's goal."))
        self.assertNotIn("requirements", JUDGE_SYSTEM)


class ShortTexts(unittest.TestCase):
    """The two short texts the model reads are under the golden file's length floor, so they are pinned here."""

    def test_the_short_model_texts_are_exactly_these(self):
        self.assertEqual(REQUIREMENTS_HEADER, "Requirements (every one must be met):")
        self.assertEqual(REQUIREMENTS_UNMET, "requirements not yet met: ")
        self.assertIn(REQUIREMENTS_HEADER + "\n1. a", Contract(goal="g", requirements=("a",)).text())


class Persistence(unittest.TestCase):
    def test_requirements_survive_dump_and_load_and_the_text_lists_them(self):
        c = contract()
        self.assertIn("Requirements (every one must be met):\n1. the disk usage of db02 is reported", c.text())
        out = goal_loop(Script([judged("continue", [True, False, True])]), max_turns=1).run(c)
        again = GoalOutcome.load(json.loads(json.dumps(out.dump())))
        self.assertEqual(tuple(again.state["contract"].requirements), REQS)


class Splitting(unittest.TestCase):
    def test_off_by_default_no_extra_call(self):
        s = Script([json.dumps({"verdict": "done", "reason": "ok"})], extract=json.dumps({"requirements": ["a", "b"]}))
        goal_loop(s).run(Contract(goal="g1 and g2"))
        self.assertEqual(s.extract_calls, 0)

    def test_when_on_the_goal_is_split_and_judged_per_requirement(self):
        s = Script([judged("done", [True, False]), judged("done", [True, True])],
                   extract=json.dumps({"requirements": ["report the disk usage", "report the backup status"]}))
        out = goal_loop(s, extract_requirements=True).run(Contract(goal="report disk usage and backup status"))
        self.assertEqual(s.extract_calls, 1)
        self.assertEqual(out.turns, 2)                                          # the unmet second requirement held it back
        self.assertEqual(tuple(out.state["contract"].requirements), ("report the disk usage", "report the backup status"))

    def test_a_goal_that_already_has_requirements_is_not_split_again(self):
        s = Script([judged("done", [True, True, True])], extract=json.dumps({"requirements": ["x", "y"]}))
        goal_loop(s, extract_requirements=True).run(contract())
        self.assertEqual(s.extract_calls, 0)

    def test_a_failed_or_useless_split_leaves_the_goal_as_it_was(self):
        for extract in (RuntimeError("down"), "not json", json.dumps({"requirements": []}), json.dumps({"requirements": ["only one"]}),
                        json.dumps({"requirements": "nope"})):
            with self.subTest(extract=str(extract)[:30]):
                s = Script([json.dumps({"verdict": "done", "reason": "ok"})], extract=extract)
                out = goal_loop(s, extract_requirements=True).run(Contract(goal="g"))
                self.assertEqual(out.status, "done")
                self.assertEqual(tuple(out.state["contract"].requirements), ())
                self.assertEqual(s.judge_systems, [JUDGE_SYSTEM])

    def test_the_split_is_bounded(self):
        many = {"requirements": [f"requirement number {i} " + "x" * 400 for i in range(30)]}
        s = Script([json.dumps({"verdict": "done", "reason": "ok"})], extract=json.dumps(many))
        out = goal_loop(s, extract_requirements=True).run(Contract(goal="g"))
        reqs = out.state["contract"].requirements
        self.assertEqual(len(reqs), 8)
        self.assertTrue(all(len(r) <= 200 for r in reqs))


if __name__ == "__main__":
    unittest.main()
