"""KnowledgeBase.search_many (query variants fused by RRF) and neighbors (adjacent chunks). Synthetic texts only."""
import unittest

from lacore.knowledge import KnowledgeBase


def _kb():
    kb = KnowledgeBase()
    kb.add("a.md", "alpha beta gamma\n\n" + "filler words here\n" * 40 + "\nsecond block about delta epsilon\n" * 3)
    kb.add("b.md", "alpha only note about zeta")
    kb.add("c.md", "unrelated text about omega")
    return kb


class SearchManyTests(unittest.TestCase):
    def test_variants_are_fused_and_deduplicated(self):
        kb = _kb()
        hits = kb.search_many(["alpha", "zeta", "omega"], limit=5)
        keys = [(h.path, h.start) for h in hits]
        self.assertEqual(len(keys), len(set(keys)))
        self.assertTrue({"a.md", "b.md", "c.md"} <= {h.path for h in hits})

    def test_a_hit_found_by_two_variants_ranks_first(self):
        kb = _kb()
        hits = kb.search_many(["zeta", "alpha note", "omega"], limit=5)
        self.assertEqual(hits[0].path, "b.md")

    def test_variant_count_is_capped(self):
        kb = _kb()
        calls = []
        orig = kb.search
        kb.search = lambda q, *a, **k: (calls.append(q), orig(q, *a, **k))[1]
        kb.search_many(["a", "b", "c", "d", "e"], limit=3, max_queries=2)
        self.assertEqual(len(calls), 2)

    def test_blank_and_empty_input(self):
        self.assertEqual(_kb().search_many([], limit=3), [])
        self.assertEqual(_kb().search_many(["  ", ""], limit=3), [])


class NeighborsTests(unittest.TestCase):
    def test_adjacent_chunks_in_order_around_a_hit(self):
        kb = KnowledgeBase()
        kb.add("long.md", "\n\n".join(f"paragraph {i} " + "word " * 120 for i in range(12)))
        hit = kb.search("paragraph 6", limit=1)[0]
        ctx = kb.neighbors(hit, before=1, after=1)
        self.assertEqual(len(ctx), 3)                        # one before, the hit, one after
        self.assertEqual([c.start for c in ctx], sorted(c.start for c in ctx))
        self.assertIn((hit.start, hit.end), [(c.start, c.end) for c in ctx])
        self.assertTrue(all(c.path == "long.md" for c in ctx))

    def test_zero_window_is_just_the_hit(self):
        kb = _kb()
        hit = kb.search("alpha", limit=1)[0]
        self.assertEqual([(c.start, c.end) for c in kb.neighbors(hit, 0, 0)], [(hit.start, hit.end)])

    def test_unknown_hit_returns_itself(self):
        kb = _kb()
        from lacore.knowledge import Hit
        ghost = Hit("nope.md", 1, 2, "x", 0.0, "")
        self.assertEqual(kb.neighbors(ghost, 1, 1), [ghost])


if __name__ == "__main__":
    unittest.main()
