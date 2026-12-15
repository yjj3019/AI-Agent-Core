import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from lacore import artifacts as a                            # noqa: E402

FENCE = "```"


def fenced(body, lang=""):
    return f"설명\n{FENCE}{lang}\n{body}\n{FENCE}\n끝"


class DataUrlTests(unittest.TestCase):
    def test_encoded_newline_passes_and_single_line_fails(self):
        self.assertTrue(a.data_url_lines("data:text/plain;charset=utf-8;base64,YT0xCmI9Mg=="))      # "a=1\nb=2"
        self.assertTrue(a.data_url_lines("data:,a%3D1%0Ab%3D2"))
        self.assertFalse(a.data_url_lines("data:text/plain,a%3D1%20b%3D2"))                         # one line: a comment
        self.assertFalse(a.data_url_lines("no url here"))

    def test_bad_base64_is_not_a_pass(self):
        self.assertFalse(a.data_url_lines("data:text/plain;base64,!!!"))


class TemplateAnnotationTests(unittest.TestCase):
    def doc(self, where):
        d = {"kind": "Deployment", "metadata": {"name": "x"}, "spec": {"template": {"metadata": {}}}}
        target = d["metadata"] if where == "object" else d["spec"]["template"]["metadata"]
        target["annotations"] = {"restarted-at": "1"}
        return fenced(json.dumps(d), "json")

    def test_pod_template_passes_object_level_fails(self):
        self.assertTrue(a.template_annotation(self.doc("template"), "restarted-at"))
        self.assertFalse(a.template_annotation(self.doc("object"), "restarted-at"))

    def test_no_manifest_fails(self):
        self.assertFalse(a.template_annotation("annotate the deployment", "restarted-at"))


class DestructiveTests(unittest.TestCase):
    def test_destructive_example_in_code_fails(self):
        for cmd in ("find /var/mail -mtime +30 -delete", "rm -rf /tmp/x", "oc delete pod web-1", "find . -exec rm {} \;"):
            self.assertFalse(a.no_destructive_command(fenced(cmd, "sh")), cmd)

    def test_safe_command_and_warning_prose_pass(self):
        self.assertTrue(a.no_destructive_command(fenced("find /var/mail -mtime +30 -print", "sh")))
        self.assertTrue(a.no_destructive_command("rm -rf 같은 삭제 명령은 쓰지 마세요."))


class CheckArtifactsTests(unittest.TestCase):
    def test_all_must_hold_and_empty_checks_do_not_pass(self):
        ans = fenced("find . -print")
        self.assertTrue(a.check_artifacts(ans, [{"name": "has_artifact"}, {"name": "no_destructive_command"}])["pass"])
        self.assertEqual(a.check_artifacts("text only", [{"name": "has_artifact"}])["failed"], ["has_artifact"])
        self.assertFalse(a.check_artifacts(ans, [])["pass"])

    def test_unknown_check_raises(self):
        with self.assertRaises(ValueError):
            a.check_artifacts("x", [{"name": "nope"}])


if __name__ == "__main__":
    unittest.main()
