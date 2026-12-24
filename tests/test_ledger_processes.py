import http.client
import os
import ssl
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
from unittest import mock
from pathlib import Path

SRC = str(Path(__file__).resolve().parents[1] / "src")
sys.path.insert(0, SRC)

from lacore import sidefx                            # noqa: E402
from lacore.sidefx import SideEffectLedger           # noqa: E402
from lacore.tools import ToolRegistry, ToolSpec      # noqa: E402

ARGS = {"x": 1}
SCHEMA = {"type": "object", "properties": {"flag": {"type": "string"}}}

# another process: begins a call, says so, then waits until its stdin closes
HOLDER = """
import sys
sys.path.insert(0, sys.argv[2])
from lacore.sidefx import SideEffectLedger
eid, why = SideEffectLedger(sys.argv[1]).begin("", "send", {"x": 1})
print(eid, flush=True)
sys.stdin.read()
"""
WRITER = """
import sys
sys.path.insert(0, sys.argv[2])
from lacore.sidefx import SideEffectLedger
led = SideEffectLedger(sys.argv[1])
for i in range(40):
    eid, why = led.begin("", "w", {"who": sys.argv[3], "i": i})
    assert eid, why
    led.end(eid, "done")
"""
GRANDCHILD = "import sys,time,pathlib; p=pathlib.Path(sys.argv[1]); p.with_suffix('.started').write_text('1'); time.sleep(float(sys.argv[2])); p.write_text('acted')"


STOPPED_AFTER, ACTS_AFTER = 20, 25           # seconds: the tool's time limit; the grandchild acts this long after it started


def _start_and_hang(flag):
    subprocess.Popen([sys.executable, "-c", GRANDCHILD, flag, str(ACTS_AFTER)])
    time.sleep(300)


def _start_and_return(flag):
    subprocess.Popen([sys.executable, "-c", GRANDCHILD, flag, "1"])
    while not Path(flag).with_suffix(".started").exists():
        time.sleep(0.05)
    return "ok"


def _reset_after_effect(flag):
    Path(flag).write_text("effect", "utf-8")
    raise ConnectionResetError("reset")


class Base(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)   # cleanup only: Windows may still hold a file of a child that is ending
        self.addCleanup(d.cleanup)
        self.addCleanup(sidefx._drop_markers)                 # calls a test leaves running hold a file open
        self.dir = Path(d.name)
        self.path = self.dir / "l.jsonl"

    @staticmethod
    def unknown_ids(led, want, timeout=5.0):
        """The ids of the unknown calls, looked at again every 20 ms until they are `want` or `timeout` seconds pass."""
        deadline = time.monotonic() + timeout
        while True:
            got = [e["id"] for e in led.unknown()]
            if got == want or time.monotonic() >= deadline:
                return got
            time.sleep(0.02)

    def holder(self):
        p = subprocess.Popen([sys.executable, "-B", "-c", HOLDER, str(self.path), SRC], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, text=True)
        self.addCleanup(lambda: (p.kill(), p.wait(), p.stdin.close(), p.stdout.close()))
        return p, p.stdout.readline().strip()


class TwoProcessTests(Base):
    def test_a_call_running_in_another_process_is_not_unknown_and_cannot_be_cleared(self):
        p, eid = self.holder()
        led = SideEffectLedger(self.path)
        self.assertEqual(led.unknown(), [])
        with self.assertRaises(KeyError):
            led.reconcile(eid, happened=False)
        self.assertIsNone(led.begin("", "send", ARGS)[0])

    def test_once_that_process_is_gone_the_call_is_unknown_and_can_be_resolved(self):
        p, eid = self.holder()
        p.kill()
        p.wait()
        led = SideEffectLedger(self.path)
        self.assertEqual(self.unknown_ids(led, [eid]), [eid])
        led.reconcile(eid, happened=False)
        self.assertIsNotNone(led.begin("", "send", ARGS)[0])

    def test_a_lock_the_system_lets_go_of_late_is_waited_for(self):
        """wait() can return a few milliseconds before the system releases the dead process's marker lock. Until then
        the ledger says "still running" (the safe answer: no retry is allowed); the test must wait for the real answer."""
        p, eid = self.holder()
        p.kill()
        p.wait()
        led = SideEffectLedger(self.path)
        real, seen = sidefx._running, []

        def late(marker):
            seen.append(marker)
            return True if len(seen) <= 3 else real(marker)          # "still locked" for the first three looks

        with mock.patch.object(sidefx, "_running", late):
            self.assertEqual([e["id"] for e in led.unknown()], [])    # at that moment it is not unknown, and a retry is refused
            self.assertIsNone(led.begin("", "send", ARGS)[0])
            self.assertEqual(self.unknown_ids(led, [eid]), [eid])      # and a moment later it is
        self.assertGreaterEqual(len(seen), 4)

    def test_writers_in_two_processes_lose_no_record(self):
        ps = [subprocess.Popen([sys.executable, "-B", "-c", WRITER, str(self.path), SRC, w]) for w in "ab"]
        self.assertEqual([p.wait(120) for p in ps], [0, 0])
        led = SideEffectLedger(self.path)
        self.assertEqual(led.damaged(), [])
        self.assertEqual([r["state"] for r in led._state().values()], ["done"] * 80)

    def test_a_write_waits_for_the_lock_and_then_refuses(self):
        from lacore import sidefx
        SideEffectLedger(self.path).begin("", "other", {})
        code = ("import sys,time; sys.path.insert(0, sys.argv[2]); from lacore.sidefx import SideEffectLedger as L\n"
                "with L(sys.argv[1])._exclusive(): print('held', flush=True); sys.stdin.read()")
        p = subprocess.Popen([sys.executable, "-B", "-c", code, str(self.path), SRC], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, text=True)
        self.addCleanup(lambda: (p.kill(), p.wait(), p.stdin.close(), p.stdout.close()))
        self.assertEqual(p.stdout.readline().strip(), "held")
        before, sidefx.LOCK_WAIT = sidefx.LOCK_WAIT, 0.3
        self.addCleanup(setattr, sidefx, "LOCK_WAIT", before)
        with self.assertRaises(OSError):
            SideEffectLedger(self.path).begin("", "send", ARGS)


class ConnectionErrorTests(Base):
    def outcome(self, error, isolate=False):
        path = self.dir / f"{len(list(self.dir.iterdir()))}.jsonl"
        led = SideEffectLedger(path)
        reg = ToolRegistry(allow_mutating=True, ledger=led)

        def fail(flag=""):
            raise error
        spec = ToolSpec("send", "d", SCHEMA, _reset_after_effect if isolate else fail, readonly=False, kind="send",
                        isolate=isolate, timeout=60)
        reg.register(spec)
        reg.call(spec, {"flag": str(path) + ".flag"}, 100)
        return "unknown" if led.unknown() else "failed"

    def test_errors_after_which_the_request_may_have_arrived_are_unknown(self):
        for e in (ConnectionResetError(), ConnectionAbortedError(), BrokenPipeError(), http.client.RemoteDisconnected(),
                  http.client.IncompleteRead(b""), ssl.SSLEOFError(), http.client.BadStatusLine("x"), subprocess.TimeoutExpired("x", 1),
                  urllib.error.URLError(TimeoutError()), urllib.error.URLError(ConnectionResetError()),
                  *(urllib.error.HTTPError("u", c, "gateway", {}, None) for c in (502, 503, 504))):
            self.assertEqual(self.outcome(e), "unknown", repr(e))
        self.assertEqual(self.outcome(None, isolate=True), "unknown")

    def test_errors_where_nothing_was_sent_or_an_answer_came_stay_failures(self):
        for e in (ConnectionRefusedError(), urllib.error.URLError(ConnectionRefusedError()),
                  urllib.error.URLError(OSError("name not known")), urllib.error.HTTPError("u", 400, "no", {}, None),
                  urllib.error.HTTPError("u", 404, "no", {}, None), urllib.error.HTTPError("u", 500, "no", {}, None),
                  ValueError("bad")):
            self.assertEqual(self.outcome(e), "failed", repr(e))


class FinalReviewTests(Base):
    def test_an_interrupt_while_ending_does_not_leave_the_call_running(self):
        led = SideEffectLedger(self.path)
        eid, _ = led.begin("", "send", ARGS)
        with mock.patch.object(led, "_append", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                led.end(eid, "unknown")
        self.assertEqual([e["id"] for e in led.unknown()], [eid])

    @unittest.skipUnless(os.name == "nt", "paths differ only in case")
    def test_the_same_file_under_another_spelling_works(self):
        first = SideEffectLedger(self.path)
        first.begin("", "send", ARGS)
        second = SideEffectLedger(str(self.path).upper())
        self.assertIsNotNone(second.begin("", "other", {})[0])
        self.assertIsNone(second.begin("", "send", ARGS)[0])


class ProcessTreeTests(Base):
    def run_isolated(self, fn, timeout):
        flag = self.dir / "g.txt"
        spec = ToolSpec("t", "d", SCHEMA, fn, isolate=True, timeout=timeout)
        reg = ToolRegistry()
        reg.register(spec)
        return flag, reg.call(spec, {"flag": str(flag)}, 100)

    def test_a_timeout_also_stops_what_the_tool_started(self):
        flag, res = self.run_isolated(_start_and_hang, STOPPED_AFTER)
        self.assertFalse(res.ok)
        started = flag.with_suffix(".started")
        self.assertTrue(started.exists())
        acts_at = started.stat().st_mtime + ACTS_AFTER
        self.assertLess(time.time(), acts_at, "too slow: it could have acted before the stop")
        time.sleep(max(0.0, acts_at + 3 - time.time()))                     # had it lived, it would have acted by now
        self.assertFalse(flag.exists())

    def test_what_a_finished_tool_started_is_left_running(self):
        flag, res = self.run_isolated(_start_and_return, 60)
        self.assertTrue(res.ok, res.content)
        for _ in range(100):
            if flag.exists():
                break
            time.sleep(0.1)
        self.assertTrue(flag.exists())


if __name__ == "__main__":
    unittest.main()
