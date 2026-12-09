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


class TerminalSafeText(unittest.TestCase):
    def test_strip_removes_sequences_keeps_text(self):
        from lacore import textsafe as t
        raw = "a\x1b[31mred\x1b[0m\x1b]0;evil\x07b\x1b]8;;http://x\x1b\link\x1b]8;;\x1b\ \r\nc\x07d\x9b1m"
        self.assertEqual(t.strip(raw), "aredblink \ncd")

    def test_identity_when_clean_and_unterminated_string_keeps_payload(self):
        from lacore import textsafe as t
        s = "plain\ttext\nline"
        self.assertIs(t.strip(s), s)
        self.assertEqual(t.strip("tail \x1b]0;unterminated"), "tail 0;unterminated")

    def test_terminal_output_keeps_colour_and_resolves_cr(self):
        from lacore import textsafe as t
        out = t.terminal_output("\x1b[32mok\x1b[0m\nprogress 10%\rprogress 50%\rprogress 100%\n\x1b]0;x\x07z\x1b[2J")
        self.assertEqual(out, "\x1b[32mok\x1b[0m\nprogress 100%\nz")

    def test_title_and_link(self):
        from lacore import textsafe as t
        self.assertEqual(t.title("a\nb\x07  c"), "a b c")
        self.assertEqual(len(t.title("x" * 500)), 120)
        self.assertIsNone(t.safe_link("javascript:alert(1)"))
        self.assertIsNone(t.safe_link("https://a.b/\x1b[0m"))
        self.assertEqual(t.safe_link("https://a.b/c"), "https://a.b/c")

    def test_deep_keeps_identity_and_other_types(self):
        from lacore import textsafe as t
        d = {"a": ["ok", 1], "b": None}
        self.assertIs(t.sanitize_deep(d), d)
        self.assertEqual(t.sanitize_deep({"a": ["x\x1b[1m"]}), {"a": ["x"]})

    def test_registry_sanitizes_results_by_default(self):
        from lacore.tools import ToolRegistry, ToolSpec
        spec = ToolSpec("ls", "list", {"type": "object", "properties": {}}, lambda: "\x1b[1mfile\x1b[0m\x1b]0;t\x07")
        reg = ToolRegistry()
        reg.register(spec)
        self.assertEqual(reg.call(spec, {}, 1000).content, "file")
        raw = ToolRegistry(sanitize_output=False)
        raw.register(spec)
        self.assertIn("\x1b", raw.call(spec, {}, 1000).content)


class EmptyEvalIsNotZero(unittest.TestCase):
    def test_report_marks_empty_set_not_measured(self):
        from lacore.evalkit import eval_difficulty, report
        text = report({"difficulty": eval_difficulty([])})
        self.assertIn("n/a (no cases)", text)
        self.assertNotIn("0.000", text)
