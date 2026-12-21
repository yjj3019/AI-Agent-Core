"""Importing lacore.webui.__main__ must not start the console; running it as a program must."""
import importlib
import runpy
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))


class MainGuard(unittest.TestCase):
    def test_importing_the_module_does_not_start_a_server(self):
        sys.modules.pop("lacore.webui.__main__", None)
        with mock.patch("lacore.webui.server.main", return_value=0) as main:
            importlib.import_module("lacore.webui.__main__")
        self.assertEqual(main.call_count, 0)

    def test_running_it_as_a_program_does_start_it(self):
        sys.modules.pop("lacore.webui.__main__", None)
        with mock.patch("lacore.webui.server.main", return_value=0) as main, self.assertRaises(SystemExit) as cm:
            runpy.run_module("lacore.webui", run_name="__main__")
        self.assertEqual((main.call_count, cm.exception.code), (1, 0))


if __name__ == "__main__":
    unittest.main()
