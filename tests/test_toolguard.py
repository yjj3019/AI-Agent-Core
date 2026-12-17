"""lacore.toolguard: cache, single flight, circuit breaker with one test call, its own time bound. A fake clock drives the
timing, so nothing here sleeps for seconds."""
import dataclasses
import threading
import time
import unittest

from lacore import ToolRegistry, ToolSpec
from lacore.toolguard import ToolBlocked, guard

SCHEMA = {"type": "object", "properties": {"q": {"type": "string"}}, "required": ["q"]}


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t

    def advance(self, s):
        self.t += s


class Backend:
    """The outside system: counts calls, can fail, can be held."""

    def __init__(self):
        self.calls = []
        self.fail = False
        self.gate = None                      # an Event the call waits for
        self.entered = threading.Event()
        self.answer = "answer"

    def __call__(self, q):
        self.calls.append(q)
        self.entered.set()
        if self.gate is not None:
            self.gate.wait(10)
        if self.fail:
            raise ConnectionError("backend down")
        return f"{self.answer}:{q}"


def make(backend, clock=None, **kw):
    clock = clock or Clock()
    spec = ToolSpec("lookup", "Look something up.", SCHEMA, backend, kind="read")
    return guard(spec, clock=clock, **kw), clock


class Cache(unittest.TestCase):
    def test_the_same_arguments_again_come_from_the_cache_until_it_expires(self):
        b = Backend()
        g, clock = make(b, ttl=100)
        self.assertEqual(g.fn(q="a"), "answer:a")
        self.assertEqual(g.fn(q="a"), "answer:a")
        self.assertEqual(b.calls, ["a"])                      # second call: cache
        self.assertEqual(g.fn(q="b"), "answer:b")             # other arguments: not shared
        self.assertEqual(b.calls, ["a", "b"])
        clock.advance(101)
        b.answer = "newer"
        self.assertEqual(g.fn(q="a"), "newer:a")              # expired: asked again
        self.assertEqual(b.calls, ["a", "b", "a"])

    def test_argument_order_does_not_matter_for_the_key(self):
        calls = []
        spec = ToolSpec("t", "d", {"type": "object", "properties": {}}, lambda **kw: calls.append(kw) or "x", kind="read")
        g = guard(spec, clock=Clock())
        g.fn(a=1, b=2)
        g.fn(b=2, a=1)
        self.assertEqual(len(calls), 1)

    def test_an_answer_that_found_nothing_is_kept_only_for_the_negative_time(self):
        n = []
        spec2 = ToolSpec("lookup", "d", SCHEMA, lambda q: n.append(q) or "[]", kind="read")
        g = guard(spec2, ttl=1000, negative_ttl=10, clock=(clock := Clock()))
        g.fn(q="x")
        g.fn(q="x")
        self.assertEqual(len(n), 1)
        clock.advance(11)
        g.fn(q="x")
        self.assertEqual(len(n), 2)                           # "nothing" is not trusted for the long time

    def test_the_cache_is_bounded(self):
        b = Backend()
        g, clock = make(b, max_entries=3)
        for i in range(10):
            g.fn(q=str(i))
        self.assertLessEqual(g.fn.stats()["cached"], 3)

    def test_ttl_zero_means_no_caching(self):
        b = Backend()
        g, clock = make(b, ttl=0)
        g.fn(q="a")
        g.fn(q="a")
        self.assertEqual(b.calls, ["a", "a"])


class Breaker(unittest.TestCase):
    def fail_n(self, g, n, b, prefix="x"):
        b.fail = True
        for i in range(n):
            with self.assertRaises(ConnectionError):
                g.fn(q=f"{prefix}{i}")                        # different arguments: the cache is not what stops them

    def test_three_failures_in_a_row_block_the_tool_without_calling_it(self):
        b = Backend()
        g, clock = make(b, fail_threshold=3, open_seconds=60)
        self.fail_n(g, 3, b)
        before = len(b.calls)
        with self.assertRaises(ToolBlocked) as e:
            g.fn(q="fresh")
        self.assertIn("retry in", str(e.exception))
        self.assertEqual(len(b.calls), before)                # the system was not touched
        self.assertTrue(g.fn.stats()["open"])

    def test_two_failures_do_not_block_and_a_success_resets_the_count(self):
        b = Backend()
        g, clock = make(b, fail_threshold=3)
        self.fail_n(g, 2, b)
        b.fail = False
        self.assertEqual(g.fn(q="ok"), "answer:ok")
        self.fail_n(g, 2, b, prefix="y")                      # 2 more: still below 3 because the success reset the count
        b.fail = False
        self.assertEqual(g.fn(q="again"), "answer:again")

    def test_after_the_open_time_exactly_one_test_call_goes_through_and_success_closes_it(self):
        b = Backend()
        g, clock = make(b, fail_threshold=2, open_seconds=30)
        self.fail_n(g, 2, b)
        clock.advance(31)
        b.fail = False
        b.gate = threading.Event()
        b.entered.clear()
        results, errors = [], []

        def probe():
            try:
                results.append(g.fn(q="probe"))
            except Exception as e:
                errors.append(e)
        t = threading.Thread(target=probe)
        t.start()
        self.assertTrue(b.entered.wait(10))                   # the test call is running
        with self.assertRaises(ToolBlocked):
            g.fn(q="second")                                  # a second one is not let through meanwhile
        b.gate.set()
        t.join(10)
        self.assertEqual(results, ["answer:probe"])
        self.assertEqual(g.fn(q="third"), "answer:third")     # closed again
        self.assertFalse(g.fn.stats()["open"])
        self.assertNotIn("second", b.calls)

    def test_a_failed_test_call_opens_it_again_for_the_full_time(self):
        b = Backend()
        g, clock = make(b, fail_threshold=2, open_seconds=30)
        self.fail_n(g, 2, b)
        clock.advance(31)
        with self.assertRaises(ConnectionError):
            g.fn(q="probe")                                   # the test call fails
        n = len(b.calls)
        clock.advance(10)
        with self.assertRaises(ToolBlocked):
            g.fn(q="x")
        self.assertEqual(len(b.calls), n)
        clock.advance(25)                                     # 35 s after the failed test: time for the next one
        b.fail = False
        self.assertEqual(g.fn(q="y"), "answer:y")

    def test_a_blocked_result_reaches_the_model_with_the_recovery_hint(self):
        b = Backend()
        g, clock = make(b, fail_threshold=1)
        spec = dataclasses.replace(g, alternatives=("other",))
        reg = ToolRegistry()
        reg.register(spec)
        reg.register(ToolSpec("other", "Another lookup tool that reads elsewhere.", SCHEMA, lambda q: "x", kind="read"))
        b.fail = True
        first = reg.call(spec, {"q": "a"}, 1000)
        self.assertFalse(first.ok)
        blocked = reg.call(spec, {"q": "b"}, 1000)
        self.assertFalse(blocked.ok)
        self.assertIn("temporarily blocked", blocked.content)
        self.assertIn("other", blocked.content.split("[recovery")[-1])      # the registry's hint names the alternative

    def test_arguments_errors_are_not_counted_or_cached(self):
        calls = []

        def picky(q):
            calls.append(q)
            raise ValueError("bad argument")
        spec = ToolSpec("p", "d", SCHEMA, picky, kind="read")
        g = guard(spec, fail_threshold=1, clock=Clock())
        for _ in range(3):
            with self.assertRaises(ValueError):
                g.fn(q="x")
        self.assertEqual(len(calls), 3)                       # no breaker, no negative cache
        self.assertFalse(g.fn.stats()["open"])

    def test_a_test_call_that_ends_in_an_argument_error_does_not_leave_the_tool_stuck_in_testing(self):
        b = Backend()

        def picky(q):
            if q == "bad":
                raise ValueError("bad argument")
            return b(q)
        g = guard(ToolSpec("lookup", "d", SCHEMA, picky, kind="read"), fail_threshold=2, open_seconds=30, clock=(clock := Clock()))
        self.fail_n(g, 2, b)
        clock.advance(31)
        b.fail = False
        with self.assertRaises(ValueError):
            g.fn(q="bad")                                     # the test call was wasted on a caller's mistake
        self.assertEqual(g.fn(q="good"), "answer:good")       # the next call can be the test: not "being tested"

    def test_the_same_failing_call_is_not_repeated_at_once_but_is_after_the_negative_time(self):
        b = Backend()
        b.fail = True
        g, clock = make(b, fail_threshold=10, negative_ttl=20)
        with self.assertRaises(ConnectionError):
            g.fn(q="same")
        with self.assertRaises(ToolBlocked) as e:
            g.fn(q="same")
        self.assertIn("failed a moment ago", str(e.exception))
        self.assertEqual(len(b.calls), 1)
        clock.advance(21)
        with self.assertRaises(ConnectionError):
            g.fn(q="same")
        self.assertEqual(len(b.calls), 2)


class SingleFlight(unittest.TestCase):
    def test_identical_calls_that_overlap_become_one_call(self):
        b = Backend()
        b.gate = threading.Event()
        g, clock = make(b)
        out = []
        threads = [threading.Thread(target=lambda: out.append(g.fn(q="same"))) for _ in range(5)]
        threads[0].start()
        self.assertTrue(b.entered.wait(10))
        for t in threads[1:]:
            t.start()
        time.sleep(0.2)
        b.gate.set()
        for t in threads:
            t.join(10)
        self.assertEqual(out, ["answer:same"] * 5)
        self.assertEqual(b.calls, ["same"])                   # one call served all five
        self.assertGreaterEqual(g.fn.stats()["joined"], 1)

    def test_the_failure_of_the_shared_call_reaches_every_waiter(self):
        b = Backend()
        b.gate, b.fail = threading.Event(), True
        g, clock = make(b, fail_threshold=10)
        errs = []

        def call():
            try:
                g.fn(q="same")
            except Exception as e:
                errs.append(type(e).__name__)
        ts = [threading.Thread(target=call) for _ in range(3)]
        ts[0].start()
        self.assertTrue(b.entered.wait(10))
        for t in ts[1:]:
            t.start()
        time.sleep(0.2)
        b.gate.set()
        for t in ts:
            t.join(10)
        self.assertEqual(len(errs), 3)
        self.assertEqual(len(b.calls), 1)


class TimeBound(unittest.TestCase):
    def test_a_hung_call_counts_as_a_failure_and_opens_the_breaker(self):
        b = Backend()
        b.gate = threading.Event()                            # never opened: the system hangs
        spec = ToolSpec("lookup", "d", SCHEMA, b, kind="read")
        g = guard(spec, timeout=0.3, fail_threshold=2, open_seconds=60)
        for i in range(2):
            with self.assertRaises(TimeoutError):
                g.fn(q=f"h{i}")
        with self.assertRaises(ToolBlocked):
            g.fn(q="third")
        self.assertEqual(len(b.calls), 2)                     # the third never reached the system
        b.gate.set()                                          # let the abandoned workers end

    def test_a_stuck_identical_call_is_not_stacked_on(self):
        b = Backend()
        b.gate = threading.Event()
        spec = ToolSpec("lookup", "d", SCHEMA, b, kind="read")
        g = guard(spec, timeout=0.3, fail_threshold=10, negative_ttl=0)
        with self.assertRaises(TimeoutError):
            g.fn(q="same")
        with self.assertRaises(ToolBlocked):
            g.fn(q="same")                                    # the first one is still running
        self.assertEqual(len(b.calls), 1)
        b.gate.set()

    def test_the_registry_bound_sits_outside_ours_and_retries_are_off(self):
        spec = ToolSpec("lookup", "d", SCHEMA, Backend(), kind="read", retries=3, timeout=7)
        g = guard(spec)
        self.assertEqual(g.retries, 0)
        self.assertGreater(g.timeout, 7)


class WhichToolsMayBeGuarded(unittest.TestCase):
    def test_only_read_tools(self):
        for kind, readonly in (("write", False), ("send", False), ("exec", False), ("read", False)):
            with self.subTest(kind=kind, readonly=readonly):
                with self.assertRaises(ValueError):
                    guard(ToolSpec("w", "d", SCHEMA, lambda q: "x", kind=kind, readonly=readonly))
        guard(ToolSpec("r", "d", SCHEMA, lambda q: "x", kind="read"))          # fine

    def test_bad_numbers_are_refused(self):
        spec = ToolSpec("r", "d", SCHEMA, lambda q: "x", kind="read")
        for kw in ({"fail_threshold": 0}, {"ttl": -1}, {"open_seconds": -1}, {"negative_ttl": -1}):
            with self.assertRaises(ValueError):
                guard(spec, **kw)

    def test_the_original_tool_is_untouched(self):
        spec = ToolSpec("r", "d", SCHEMA, lambda q: "x", kind="read", retries=2)
        g = guard(spec)
        self.assertEqual((spec.retries, spec.timeout), (2, None))
        self.assertIsNot(g, spec)
        self.assertEqual((g.name, g.description, g.kind, g.readonly), ("r", "d", "read", True))


class Wiring(unittest.TestCase):
    """The opt-in connections: KB Finder's read tools and an MCP server's read tools."""

    def test_kbfinder_read_tools_are_guarded_only_when_asked_and_the_public_query_never(self):
        import os
        from unittest import mock
        from lacore.kbfinder import KbFinder, kbfinder_tools
        from test_kbfinder import Fake, TOKEN
        fake = Fake()
        env = mock.patch.dict(os.environ, {"LACORE_KBFINDER_TOKEN": TOKEN})
        env.start()
        self.addCleanup(env.stop)
        self.addCleanup(fake.close)
        kb = KbFinder(fake.base)
        plain = {t.name: t for t in kbfinder_tools(kb, web=True)}
        self.assertFalse(any(hasattr(t.fn, "stats") for t in plain.values()))          # default: nothing changes
        guarded = {t.name: t for t in kbfinder_tools(kb, web=True, guarded={"ttl": 100})}
        self.assertTrue(hasattr(guarded["kb_search"].fn, "stats"))
        self.assertTrue(hasattr(guarded["kb_read_page"].fn, "stats"))
        self.assertFalse(hasattr(guarded["kb_web_search"].fn, "stats"))                # a query that leaves the machine
        n = len(fake.calls)
        a = guarded["kb_search"].fn(query="kdump")
        b = guarded["kb_search"].fn(query="kdump")
        self.assertEqual(a, b)
        self.assertEqual(len(fake.calls), n + 1)                                       # one request served both

    def test_an_mcp_servers_read_tools_are_guarded_when_the_server_config_asks(self):
        import os
        from lacore.mcp import MCPManager, ServerConfig
        from test_mcp import TOKEN as MCP_TOKEN, McpStub
        srv = McpStub()
        os.environ["TEST_MCP_TOKEN"] = MCP_TOKEN
        self.addCleanup(srv.close)
        self.addCleanup(os.environ.pop, "TEST_MCP_TOKEN", None)
        for guard_opts, expect_guarded in ((None, False), ({"ttl": 100, "fail_threshold": 2}, True)):
            reg = ToolRegistry()
            cfg = ServerConfig("redhat", trust_annotations=True, url=srv.url, bearer_env="TEST_MCP_TOKEN", timeout=5,
                               guard=guard_opts)
            MCPManager(reg).add_server(cfg)
            spec = reg.get("mcp__redhat__get_cve_by_id")
            self.assertEqual(hasattr(spec.fn, "stats"), expect_guarded)
            if expect_guarded:
                reg.call(spec, {"cve": "CVE-1"}, 1000)
                before = len(srv.calls)
                again = reg.call(spec, {"cve": "CVE-1"}, 1000)
                self.assertTrue(again.ok)
                self.assertEqual(len(srv.calls), before)                               # answered from the cache

    def test_the_config_file_form_accepts_guard_options(self):
        from lacore.mcp import load_config
        cfgs = load_config({"servers": {"a": {"url": "http://x", "assume_readonly": True, "guard": {"ttl": 30}}}})
        self.assertEqual(cfgs[0].guard, {"ttl": 30})


if __name__ == "__main__":
    unittest.main()
