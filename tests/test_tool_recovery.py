"""Tool alternatives named after a failed or empty result, tool health, near-duplicate descriptions."""
import unittest

from lacore.tools import RECOVERY_HINT, ToolRegistry, ToolSpec, similar_descriptions

OBJ = {"type": "object", "properties": {"q": {"type": "string"}}, "required": ["q"]}


def spec(name, fn, desc=None, **kw):
    return ToolSpec(name, desc or f"tool {name} with its own purpose number {name}", OBJ, fn, **kw)


class Recovery(unittest.TestCase):
    def setUp(self):
        self.reg = ToolRegistry()

    def test_failure_names_registered_alternatives_only(self):
        def boom(q):
            raise RuntimeError("upstream down")
        self.reg.register(spec("exact", boom, alternatives=("fuzzy", "missing")))
        self.reg.register(spec("fuzzy", lambda q: "hit"))
        res = self.reg.call(self.reg.get("exact"), {"q": "x"}, max_tokens=500)
        self.assertFalse(res.ok)
        self.assertIn("this call failed", res.content)
        self.assertIn("instead: fuzzy]", res.content)
        self.assertNotIn("missing", res.content)

    def test_empty_result_names_alternatives(self):
        self.reg.register(spec("exact", lambda q: [], alternatives=("fuzzy",)))
        self.reg.register(spec("fuzzy", lambda q: "hit"))
        res = self.reg.call(self.reg.get("exact"), {"q": "x"}, max_tokens=500)
        self.assertTrue(res.ok)
        self.assertIn("found nothing", res.content)
        ok = self.reg.call(self.reg.get("fuzzy"), {"q": "x"}, max_tokens=500)
        self.assertEqual(ok.content, "hit")

    def test_custom_empty_rule_and_no_alternatives(self):
        self.reg.register(spec("a", lambda q: "0 rows", alternatives=("b",), is_empty=lambda t: t.startswith("0 rows")))
        self.reg.register(spec("b", lambda q: []))
        self.assertIn("instead: b]", self.reg.call(self.reg.get("a"), {"q": "x"}, 500).content)
        self.assertEqual(self.reg.call(self.reg.get("b"), {"q": "x"}, 500).content, "[]")

    def test_hint_text_is_the_published_constant(self):
        self.assertTrue(RECOVERY_HINT.startswith("[recovery:"))


class Health(unittest.TestCase):
    def test_unhealthy_after_mostly_failed_calls_and_shared_with_derived(self):
        reg = ToolRegistry()

        def boom(q):
            raise RuntimeError("x")
        reg.register(spec("flaky", boom))
        reg.register(spec("fine", lambda q: "ok"))
        child = reg.derive()
        for _ in range(9):
            child.call(child.get("flaky"), {"q": "x"}, 100)
        self.assertEqual(reg.stats.unhealthy(), [])                 # below the minimum number of calls
        reg.call(reg.get("flaky"), {"q": "x"}, 100)
        reg.call(reg.get("fine"), {"q": "x"}, 100)
        self.assertEqual([u["tool"] for u in reg.stats.unhealthy()], ["flaky"])


class Descriptions(unittest.TestCase):
    def test_similar_pairs(self):
        a = ToolSpec("cve_get", "Look up one CVE by its identifier and return severity", OBJ, lambda q: 1)
        b = ToolSpec("cve_find", "Look up one CVE by its identifier and return the severity", OBJ, lambda q: 1)
        c = ToolSpec("disk", "Report filesystem usage of a host", OBJ, lambda q: 1)
        pairs = similar_descriptions([a, b, c])
        self.assertEqual([(x, y) for x, y, _ in pairs], [("cve_get", "cve_find")])

    def test_registration_warns_once_not_on_derive(self):
        reg = ToolRegistry()
        reg.register(ToolSpec("cve_get", "Look up one CVE by its identifier and return severity", OBJ, lambda q: 1))
        with self.assertLogs("lacore.tools", level="WARNING") as cm:
            reg.register(ToolSpec("cve_find", "Look up one CVE by its identifier and return the severity", OBJ, lambda q: 1))
        self.assertIn("near-identical", cm.output[0])
        import logging
        logger = logging.getLogger("lacore.tools")
        seen = []
        h = logging.Handler()
        h.emit = lambda r: seen.append(r)
        logger.addHandler(h)
        try:
            reg.derive()
        finally:
            logger.removeHandler(h)
        self.assertEqual(seen, [])


if __name__ == "__main__":
    unittest.main()
