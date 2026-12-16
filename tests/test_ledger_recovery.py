import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from lacore.sidefx import SideEffectLedger
from lacore.tools import ToolRegistry, ToolSpec

SCHEMA = {"type": "object", "properties": {}}


class _DiesBeforeItStarts:
    """Kills the child while it is still unpickling what it was given: the tool is never called."""

    def __reduce__(self):
        return (os._exit, (3,))

    def __call__(self):
        return "never"


class LedgerLowFindings(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.path = Path(d.name) / "ledger.jsonl"

    def test_an_isolated_call_that_never_started_is_failed_not_unknown(self):
        led = SideEffectLedger(self.path)
        reg = ToolRegistry(allow_mutating=True, ledger=led)
        spec = ToolSpec("send", "d", SCHEMA, _DiesBeforeItStarts(), readonly=False, kind="send", isolate=True, timeout=60)
        reg.register(spec)
        self.assertFalse(reg.call(spec, {}, 1000).ok)
        self.assertEqual(led.unknown(), [])

    def _lost_outcome(self, outcome):
        first = SideEffectLedger(self.path)
        eid, _ = first.begin("", "send", {})
        with mock.patch.object(first, "_append", side_effect=OSError("disk full")), self.assertRaises(OSError):
            first.end(eid, outcome)
        other = SideEffectLedger(self.path)              # another process: its own id and nothing lost in memory
        other._proc, other._lost = "0" * 8, {}
        return first, other, eid

    def test_a_lost_unknown_outcome_blocks_until_a_person_decides_anywhere(self):
        for happened in (False, True):
            with self.subTest(happened=happened):
                self.path.unlink(missing_ok=True)
                first, other, eid = self._lost_outcome("unknown")
                self.assertEqual([e["id"] for e in first.unknown()], [eid])
                self.assertIsNone(first.begin("", "send", {})[0])
                other.reconcile(eid, happened)
                self.assertEqual(first.unknown(), [])
                again = first.begin("", "send", {})[0]
                self.assertIsNotNone(again)
                first.end(again, "done")


if __name__ == "__main__":
    unittest.main()
