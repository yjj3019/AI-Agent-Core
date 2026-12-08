import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from lacore.resume import drop_orphan_tool_results, repair_history
from lacore.tools import parse_args


class ParseArgsLenient(unittest.TestCase):
    def test_fenced_object(self):
        self.assertEqual(parse_args('```json\n{"a": 1}\n```'), ({"a": 1}, ""))

    def test_double_encoded_once(self):
        self.assertEqual(parse_args('"{\\"a\\": 1}"'), ({"a": 1}, ""))

    def test_python_literal_dict(self):
        self.assertEqual(parse_args("{'a': True, 'b': None}"), ({"a": True, "b": None}, ""))

    def test_literal_never_evaluates_code(self):
        args, err = parse_args('{"a": __import__("os").getcwd()}')
        self.assertIsNone(args)
        self.assertTrue(err)

    def test_big_literal_is_refused(self):
        args, err = parse_args("{'a': '" + "x" * 70000 + "'}")
        self.assertIsNone(args)

    def test_not_an_object_and_too_deep(self):
        self.assertEqual(parse_args("[1]")[0], None)
        self.assertEqual(parse_args('{"a":' + "[" * 40 + "]" * 40 + "}")[1], "arguments are nested too deeply")
        self.assertEqual(parse_args({"a": 1}), ({"a": 1}, ""))

    def test_previous_behaviour_kept(self):
        self.assertEqual(parse_args('{"a":1,}'), ({"a": 1}, ""))
        self.assertEqual(parse_args(""), ({}, ""))
        self.assertEqual(parse_args("{"), (None, "arguments are not valid JSON"))


class OrphanToolResults(unittest.TestCase):
    CALL = {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "f", "arguments": "{}"}}]}

    def test_orphans_dropped_pairs_kept(self):
        msgs = [{"role": "user", "content": "q"},
                {"role": "tool", "tool_call_id": "gone", "content": "x"},       # answers nothing
                self.CALL,
                {"role": "tool", "tool_call_id": "c1", "content": "ok"},
                {"role": "tool", "tool_call_id": "other", "content": "y"},      # not a call of the message above
                {"role": "user", "content": "next"}]
        out, dropped = drop_orphan_tool_results(msgs)
        self.assertEqual(dropped, ["gone", "other"])
        self.assertEqual([m["role"] for m in out], ["user", "assistant", "tool", "user"])
        self.assertEqual(len(msgs), 6)                                             # input untouched

    def test_repair_history_drops_orphans_and_still_fills_missing(self):
        msgs = [{"role": "tool", "tool_call_id": "z", "content": "x"}, self.CALL]
        out, filled = repair_history(msgs)
        self.assertEqual(filled, ["c1"])
        self.assertEqual([m["role"] for m in out], ["assistant", "tool"])


if __name__ == "__main__":
    unittest.main()
