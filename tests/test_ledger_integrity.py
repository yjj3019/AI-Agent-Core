"""The ledger's promise: a write that may already have happened is not run again (lacore.sidefx)."""
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from lacore import sidefx
from lacore.sidefx import SideEffectLedger                    # noqa: E402
from lacore.tools import ToolRegistry, ToolSpec               # noqa: E402

ARGS = {"to": "a", "body": "x"}


def registry(led, fn):
    reg = ToolRegistry(allow_mutating=True, ledger=led)
    spec = ToolSpec("send", "d", {"type": "object", "properties": {"to": {"type": "string"}, "body": {"type": "string"}}},
                    fn, readonly=False, kind="send")
    reg.register(spec)
    return reg, spec


def restarted(path):
    led = SideEffectLedger(path)
    sidefx._drop_marker(led._marker(led._proc))            # the old process is gone
    led._proc, led._lost = "after-restart", {}              # as a new process would see the file
    return led


class Base(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.addCleanup(sidefx._drop_markers)                 # calls a test leaves running hold a file open
        self.path = Path(d.name, "l.jsonl")


class InFlightTests(Base):
    def test_identical_call_is_refused_while_the_first_still_runs(self):
        ran, release = [], threading.Event()

        def send(to, body):
            ran.append(1)
            release.wait(5)
            return "ok"
        reg, spec = registry(SideEffectLedger(self.path), send)
        t = threading.Thread(target=reg.call, args=(spec, ARGS, 100))
        t.start()
        while not ran:
            time.sleep(0.01)
        second = reg.call(spec, ARGS, 100) if len(ran) < 2 else None
        release.set()
        t.join()
        self.assertFalse(second.ok)
        self.assertEqual(len(ran), 1)

    def test_interrupted_tool_is_unknown_not_stuck_in_flight(self):
        def send(to, body):
            raise KeyboardInterrupt
        led = SideEffectLedger(self.path)
        reg, spec = registry(led, send)
        with self.assertRaises(KeyboardInterrupt):
            reg.call(spec, ARGS, 100)
        (entry,) = led.unknown()
        led.reconcile(entry["id"], happened=False)
        self.assertIsNotNone(led.begin("", "send", ARGS)[0])


class EndWriteFailureTests(Base):
    def test_unknown_outcome_that_cannot_be_written_still_blocks_and_can_be_reconciled(self):
        class Flaky(SideEffectLedger):
            def _append(self, rec):
                if "t_end" in rec:
                    raise OSError("disk full")
                super()._append(rec)
        ran = []

        def send(to, body):
            ran.append(1)
            raise TimeoutError("lost")
        led = Flaky(self.path)
        reg, spec = registry(led, send)
        reg.call(spec, ARGS, 100)
        self.assertFalse(reg.call(spec, ARGS, 100).ok)
        self.assertEqual(len(ran), 1)
        (entry,) = led.unknown()
        led.reconcile(entry["id"], happened=False)
        self.assertEqual(led.unknown(), [])
        self.assertIsNotNone(led.begin("", "send", ARGS)[0])

    def test_fsync_failure_refuses_the_write_and_does_not_block_it_for_ever(self):
        led = SideEffectLedger(self.path)
        with mock.patch("lacore.sidefx.os.fsync", side_effect=OSError("no")):
            with self.assertRaises(OSError):
                led.begin("", "send", ARGS)
        self.assertIsNotNone(led.begin("", "send", ARGS)[0])


class DamageTests(Base):
    def damaged_file(self):
        led = SideEffectLedger(self.path)
        eid, _ = led.begin("", "send", ARGS)
        led.end(eid, "unknown")
        lines = self.path.read_text("utf-8").split("\n")
        lines[0] = lines[0][:20]
        self.path.write_text("\n".join(lines), "utf-8")
        return SideEffectLedger(self.path)

    def test_a_damaged_line_blocks_writes_until_a_person_accepts_it(self):
        led = self.damaged_file()
        eid, why = led.begin("", "send", ARGS)
        self.assertIsNone(eid)
        self.assertIn(str(self.path), why)
        self.assertEqual(led.damaged(), [1])
        self.assertEqual(led.begin("", "other", {})[0], None)
        led.unknown()                                          # reading must not raise
        led.accept_damage("checked by hand")
        self.assertEqual(led.damaged(), [])
        self.assertIsNotNone(led.begin("", "other", {})[0])
        self.assertEqual(SideEffectLedger(self.path).damaged(), [])

    def test_a_torn_last_line_is_harmless_and_does_not_eat_the_next_record(self):
        self.path.write_text('{"id": "old", "sta', "utf-8")
        eid, _ = SideEffectLedger(self.path).begin("", "send", ARGS)     # never reports back: the process dies
        self.assertIsNotNone(eid)
        later = restarted(self.path)
        self.assertEqual(later.damaged(), [])
        self.assertEqual([e["id"] for e in later.unknown()], [eid])
        self.assertIsNone(later.begin("", "send", ARGS)[0])

    def test_unicode_line_separators_in_arguments_do_not_break_a_record(self):
        for ch in (" ", " ", "\x85"):
            path = self.path.with_name(f"{ord(ch)}.jsonl")
            eid, _ = SideEffectLedger(path).begin("", "send", {"body": f"a{ch}b"})
            later = restarted(path)
            self.assertEqual([e["id"] for e in later.unknown()], [eid], repr(ch))
            self.assertEqual(later.damaged(), [])


def _die_after_writing(flag):
    Path(flag).write_text("effect", "utf-8")
    os._exit(1)


def _timeout_after_writing(flag):
    Path(flag).write_text("effect", "utf-8")
    raise TimeoutError("lost")


class ReviewFindingTests(Base):
    """Found by an independent reviewer of the first fix."""

    def test_isolated_tool_that_dies_or_times_out_is_unknown(self):
        for fn in (_die_after_writing, _timeout_after_writing):
            path = self.path.with_name(fn.__name__ + ".jsonl")
            led = SideEffectLedger(path)
            reg = ToolRegistry(allow_mutating=True, ledger=led)
            spec = ToolSpec("send", "d", {"type": "object", "properties": {"flag": {"type": "string"}}}, fn,
                            readonly=False, kind="send", isolate=True, timeout=60)
            reg.register(spec)
            reg.call(spec, {"flag": str(path) + ".flag"}, 100)
            self.assertEqual(len(led.unknown()), 1, fn.__name__)

    def test_a_second_instance_in_this_process_cannot_clear_a_running_call(self):
        first = SideEffectLedger(self.path)
        eid, _ = first.begin("", "send", ARGS)
        second = SideEffectLedger(self.path)
        self.assertEqual(second.unknown(), [])
        with self.assertRaises(KeyError):
            second.reconcile(eid, happened=False)
        self.assertIsNone(second.begin("", "send", ARGS)[0])

    def test_a_subset_registry_keeps_the_ledger(self):
        from lacore import evalkit
        led = SideEffectLedger(self.path)
        reg, _ = registry(led, lambda to, body: "ok")
        self.assertIs(evalkit._subset(reg, ["send"]).ledger, led)

    def test_a_second_crash_while_recovering_a_torn_tail_does_not_lock_the_ledger(self):
        frag = b'{"id": "old", "sta'
        self.path.write_bytes(frag)
        SideEffectLedger(self.path).begin("", "send", ARGS)
        after = self.path.read_bytes()
        for cut in range(len(after) + 1):                      # the recovering append itself stops half way
            self.path.write_bytes(after[:cut])
            led = SideEffectLedger(self.path)
            eid, why = led.begin("", "other", {})
            self.assertIsNotNone(eid, f"cut {cut}: {why}")
            self.assertEqual(SideEffectLedger(self.path).damaged(), [], cut)

    def test_accepting_one_damaged_line_does_not_accept_a_later_identical_one(self):
        self.path.write_text("garbage\n", "utf-8")
        led = SideEffectLedger(self.path)
        led.accept_damage("seen")
        with open(self.path, "a", encoding="utf-8") as f:
            f.write("garbage\n")
        self.assertEqual(len(SideEffectLedger(self.path).damaged()), 1)

    def test_stored_arguments_stay_printable(self):
        led = SideEffectLedger(self.path)
        eid, _ = led.begin("", "send", {"body": "\udcff"})
        led.end(eid, "unknown")
        led.unknown()[0]["args"].encode("utf-8")              # an alert written from it must not fail to encode


def _returns_a_lock(flag):
    Path(flag).write_text("effect", "utf-8")
    return threading.Lock()                                  # cannot be sent back to the parent


def _refuse_to_load():
    raise ValueError("no")


class _Unloadable:
    def __reduce__(self):
        return (_refuse_to_load, ())


def _returns_unloadable(flag):
    Path(flag).write_text("effect", "utf-8")
    return _Unloadable()


class SecondReviewTests(Base):
    def test_an_isolated_result_that_cannot_come_back_is_unknown(self):
        for fn in (_returns_a_lock, _returns_unloadable):
            path = self.path.with_name(fn.__name__ + ".jsonl")
            led = SideEffectLedger(path)
            reg = ToolRegistry(allow_mutating=True, ledger=led)
            spec = ToolSpec("send", "d", {"type": "object", "properties": {"flag": {"type": "string"}}}, fn,
                            readonly=False, kind="send", isolate=True, timeout=60)
            reg.register(spec)
            reg.call(spec, {"flag": str(path) + ".flag"}, 100)
            self.assertEqual(len(led.unknown()), 1, fn.__name__)

    def test_an_interrupt_while_recording_does_not_leave_the_call_running(self):
        led = SideEffectLedger(self.path)
        with mock.patch("lacore.sidefx.os.fsync", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                led.begin("", "send", ARGS)
        self.assertIsNotNone(led.begin("", "send", ARGS)[0])     # the tool never ran

    def test_a_second_object_knows_an_outcome_that_could_not_be_written(self):
        first = SideEffectLedger(self.path)
        eid, _ = first.begin("", "send", ARGS)
        with mock.patch.object(first, "_append", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                first.end(eid, "unknown")
        self.assertEqual([e["id"] for e in SideEffectLedger(self.path).unknown()], [eid])

    def test_accepting_damage_covers_only_the_lines_that_were_shown(self):
        self.path.write_text("bad one\n", "utf-8")
        led = SideEffectLedger(self.path)
        shown = led.damaged()
        with open(self.path, "a", encoding="utf-8") as f:
            f.write("bad two\n")
        led.accept_damage("seen", shown)
        self.assertEqual(led.damaged(), [2])


class RepeatStillAllowedTests(Base):
    def test_a_finished_failed_or_cleared_call_can_be_made_again(self):
        led = SideEffectLedger(self.path)
        for outcome in ("done", "failed"):
            eid, why = led.begin("", "send", ARGS)
            self.assertIsNotNone(eid, why)
            led.end(eid, outcome)
        eid, _ = led.begin("", "send", ARGS)
        led.end(eid, "unknown")
        led.reconcile(eid, happened=False)
        self.assertIsNotNone(SideEffectLedger(self.path).begin("", "send", ARGS)[0])


if __name__ == "__main__":
    unittest.main()
