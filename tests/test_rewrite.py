"""KnowledgeBase.tool(rewrite=) and llm_rewriter. Fake router, no model server."""
import unittest

import test_core  # noqa: F401

from lacore.knowledge import KnowledgeBase, llm_rewriter


class FakeRes:
    def __init__(self, content):
        self.content = content


class FakeRouter:
    def __init__(self, reply=None, fail=False):
        self.reply, self.fail, self.calls = reply, fail, []

    def chat(self, role, messages, **kw):
        self.calls.append((role, messages))
        if self.fail:
            raise RuntimeError("down")
        return FakeRes(self.reply)


def kb():
    k = KnowledgeBase(":memory:")
    k.add("docs/backup.md", "etcd backup uses cluster-backup.sh on a control plane node.")
    k.add("docs/other.md", "firewall zones are listed with firewall-cmd.")
    return k


class Rewrite(unittest.TestCase):
    def test_default_output_is_unchanged(self):
        k = kb()
        plain = k.tool().fn("etcd backup")
        self.assertEqual(plain, k.tool(rewrite=None).fn("etcd backup"))

    def test_a_foreign_language_question_finds_the_document_through_the_variant(self):
        k = kb()
        q = "백업 절차 알려줘"
        self.assertIn("No match", k.tool().fn(q))
        out = k.tool(rewrite=lambda s: ["etcd backup cluster-backup.sh"]).fn(q)
        self.assertIn("docs/backup.md", out)

    def test_a_failing_rewrite_falls_back_to_the_plain_search(self):
        def boom(s):
            raise RuntimeError("x")
        self.assertIn("docs/backup.md", kb().tool(rewrite=boom).fn("etcd backup"))

    def test_junk_variants_are_ignored(self):
        self.assertIn("docs/backup.md", kb().tool(rewrite=lambda s: [None, "", 3]).fn("etcd backup"))

    def test_definitions_only_is_not_rewritten(self):
        calls = []
        kb().tool(rewrite=lambda s: calls.append(s) or ["x"]).fn("main", definitions_only=True)
        self.assertEqual(calls, [])


class LlmRewriter(unittest.TestCase):
    def test_returns_one_clean_line(self):
        r = FakeRouter("`etcd backup procedure`\nextra")
        self.assertEqual(llm_rewriter(r)("etcd 백업"), ["etcd backup procedure"])
        self.assertEqual(r.calls[0][0], "general")

    def test_failure_and_echo_give_nothing(self):
        self.assertEqual(llm_rewriter(FakeRouter(fail=True))("q"), [])
        self.assertEqual(llm_rewriter(FakeRouter("same words"))("Same Words"), [])
        self.assertEqual(llm_rewriter(FakeRouter(""))("q"), [])

    def test_long_output_is_cut(self):
        out = llm_rewriter(FakeRouter("x" * 900), max_chars=50)("q")
        self.assertEqual(len(out[0]), 50)


if __name__ == "__main__":
    unittest.main()
