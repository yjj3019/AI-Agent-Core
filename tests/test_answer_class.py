"""Three-way answer classification (bench.answer_class). Synthetic strings only."""
import unittest

import test_core  # noqa: F401

from lacore.bench import answer_class, class_counts

DECLINE = "제공된 자료에는 해당 절차가 포함되어 있지 않습니다."


class AnswerClass(unittest.TestCase):
    def test_four_labels(self):
        self.assertEqual(answer_class(True, "`oc get nodes` 로 확인합니다."), "correct")
        self.assertEqual(answer_class(False, "엉뚱한 답"), "wrong")
        self.assertEqual(answer_class(False, DECLINE), "abstained")
        self.assertEqual(answer_class(None, "x"), "unscored")

    def test_a_pure_decline_that_hit_a_keyword_is_still_abstained(self):
        self.assertEqual(answer_class(True, DECLINE + " etcd 백업은 중요합니다."), "abstained")

    def test_a_decline_that_goes_on_to_assert_a_command_and_passed_is_correct(self):
        self.assertEqual(answer_class(True, DECLINE + " 일반적으로 `oc debug node/x` 를 씁니다."), "correct")

    def test_counts(self):
        c = class_counts([(True, "`oc get co`"), (False, DECLINE), (False, "x"), (None, "y")])
        self.assertEqual(c, {"correct": 1, "abstained": 1, "wrong": 1, "unscored": 1, "n": 4})


if __name__ == "__main__":
    unittest.main()
