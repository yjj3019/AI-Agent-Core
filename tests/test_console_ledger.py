import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from lacore import sidefx                                # noqa: E402
from lacore.sidefx import SideEffectLedger                    # noqa: E402
from lacore.tools import RegistryError, ToolRegistry, ToolSpec  # noqa: E402
from lacore.webui.server import App                           # noqa: E402

EMPTY = {"type": "object", "properties": {}}


class RegisterMismatchTests(unittest.TestCase):
    def test_a_state_changing_kind_declared_read_only_is_refused(self):
        for kind in ("write", "delete", "send", "pay", "publish", "share"):
            with self.assertRaises(RegistryError):
                ToolRegistry(allow_mutating=True).register(ToolSpec("x", "d", EMPTY, lambda: 0, kind=kind))

    def test_read_only_exec_and_read_are_still_fine(self):
        for kind in ("read", "exec"):
            ToolRegistry().register(ToolSpec("x", "d", EMPTY, lambda: 0, kind=kind))


class ConsoleLedgerTests(unittest.TestCase):
    def app(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.addCleanup(sidefx._drop_markers)                 # calls a test leaves running hold a file open
        app = App(settings_path=Path(d.name, "settings.json"))
        self.addCleanup(app.close)
        return app, Path(d.name)

    def test_writes_are_recorded_beside_the_settings_file(self):
        app, d = self.app()
        self.assertEqual(app.registry.ledger.path, d / "settings.ledger.jsonl")
        self.assertEqual(app.gate.audit_path, str(d / "settings.audit.jsonl"))

    def test_a_person_can_see_and_resolve_unknown_entries_and_damage(self):
        app, d = self.app()
        eid, _ = app.ledger.begin("", "send", {"a": 1})
        app.ledger.end(eid, "unknown")
        self.assertEqual([e["id"] for e in app.ledger_view()["unknown"]], [eid])
        with self.assertRaises(ValueError):
            app.ledger_resolve({"id": eid, "happened": "no"})          # only a real true / false
        app.ledger_resolve({"id": eid, "happened": False})
        self.assertEqual(app.ledger_view()["unknown"], [])
        with open(d / "settings.ledger.jsonl", "a", encoding="utf-8") as f:
            f.write("garbage\n")
        self.assertEqual(len(app.ledger_view()["damaged"]), 1)
        with self.assertRaises(ValueError):
            app.ledger_resolve({"accept_damage": True})              # which lines the person saw is required
        app.ledger_resolve({"accept_damage": True, "lines": app.ledger_view()["damaged"]})
        self.assertEqual(app.ledger_view()["damaged"], [])

    def test_an_unreadable_timestamp_does_not_break_the_view(self):
        app, d = self.app()
        for n, t in enumerate(('"abc"', "1e20")):
            with open(d / "settings.ledger.jsonl", "a", encoding="utf-8") as f:
                f.write('{"id": "i%d", "key": "k%d", "tool": "send", "state": "unknown", "t": %s}\n' % (n, n, t))
        self.assertEqual([e["ts"] for e in app.ledger_view()["unknown"]], ["?", "?"])

    def test_memory_only_console_has_no_ledger_and_says_so(self):
        app = App()
        self.addCleanup(app.close)
        self.assertIsNone(app.ledger)
        self.assertEqual(app.ledger_view(), {"path": None, "unknown": [], "damaged": []})


if __name__ == "__main__":
    unittest.main()
