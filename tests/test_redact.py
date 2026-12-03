import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
from lacore.redact import redact, redact_json_text


class RedactTests(unittest.TestCase):
    def test_escaped_quotes(self):
        out = redact('{"password": "ab\\"cd", "x": 1}')
        self.assertNotIn("cd", out)
        self.assertNotIn("ab", out)
        self.assertIn('"x": 1', out)

    def test_cookie_headers(self):
        for h in ("Cookie: sid=abc123; other=zzz", "Set-Cookie: sid=abc123; Path=/", "X-API-Key: abcd1234efgh",
                  "x-auth-token: qwerty99"):
            out = redact("GET /\n" + h + "\nHost: a")
            self.assertNotIn("abc123", out)
            self.assertNotIn("qwerty99", out)
            self.assertNotIn("abcd1234efgh", out)
            self.assertIn("[REDACTED]", out)
            self.assertIn("Host: a", out)

    def test_json_text(self):
        s = json.dumps({"password": 'p"w d', "nested": {"api_key": "k1", "n": 3}, "path": "ok",
                        "note": "token=abc123xyz"}, ensure_ascii=False)
        out = redact_json_text(s)
        d = json.loads(out)
        self.assertEqual(d["password"], "[REDACTED]")
        self.assertEqual(d["nested"]["api_key"], "[REDACTED]")
        self.assertEqual(d["nested"]["n"], 3)
        self.assertEqual(d["path"], "ok")
        self.assertNotIn("abc123xyz", out)

    def test_json_text_fallback_and_unicode(self):
        self.assertEqual(redact_json_text("password=hunter2"), redact("password=hunter2"))
        self.assertIn("한글", redact_json_text('{"a": "한글"}'))
        self.assertEqual(redact_json_text(""), "")


if __name__ == "__main__":
    unittest.main()
