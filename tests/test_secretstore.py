"""API keys typed on the settings page are saved encrypted, bound to their address, and never shown back."""
import json
import socket
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from lacore.secretstore import SecretStore
from lacore.webui.server import App

KEY = "sk-TEST-0123456789-abcdef"
URL = "https://api.example.internal/v1"


def schemes():
    yield "key-file", {"use_dpapi": False}
    yield "passphrase", {"use_dpapi": False, "master": "a long passphrase"}
    if sys.platform == "win32":
        yield "dpapi", {}


class StoreTests(unittest.TestCase):
    def test_every_scheme_round_trips_and_leaves_no_plain_text_on_disk(self):
        for name, kw in schemes():
            with self.subTest(scheme=name), tempfile.TemporaryDirectory() as d:
                s = SecretStore(Path(d, "secrets.json"), **kw)
                self.assertEqual(s.put("model", URL, KEY), name)
                self.assertEqual(s.get("model", URL), KEY)
                for f in Path(d).iterdir():
                    self.assertNotIn(KEY.encode(), f.read_bytes())            # not in the secrets file, nor in a key file
                    self.assertNotIn(b"0123456789", f.read_bytes())

    def test_a_key_is_only_handed_out_for_the_address_it_was_saved_for(self):
        for name, kw in schemes():
            with self.subTest(scheme=name), tempfile.TemporaryDirectory() as d:
                s = SecretStore(Path(d, "secrets.json"), **kw)
                s.put("model", URL, KEY)
                self.assertEqual(s.get("model", URL.upper().replace("API", "api") + "/"), KEY)    # same address, other spelling
                self.assertIsNone(s.get("model", "https://elsewhere.example/v1"))
                self.assertIsNone(s.get("rerank", URL))

    def test_a_damaged_or_tampered_file_means_no_key_not_an_error(self):
        with tempfile.TemporaryDirectory() as d:
            s = SecretStore(Path(d, "secrets.json"), use_dpapi=False)
            s.put("model", URL, KEY)
            rec = json.loads(s.path.read_text())
            blob = bytearray(__import__("base64").b64decode(rec["model"]["blob"]))
            blob[20] ^= 1
            rec["model"]["blob"] = __import__("base64").b64encode(bytes(blob)).decode()
            s.path.write_text(json.dumps(rec))
            self.assertIsNone(s.get("model", URL))                                  # the MAC refuses it
            s.path.write_text("{not json")
            self.assertIsNone(s.get("model", URL))
            self.assertEqual(s.sections(), [])

    def test_the_wrong_passphrase_or_a_lost_key_file_gives_nothing(self):
        with tempfile.TemporaryDirectory() as d:
            SecretStore(Path(d, "a.json"), use_dpapi=False, master="right").put("model", URL, KEY)
            self.assertIsNone(SecretStore(Path(d, "a.json"), use_dpapi=False, master="wrong").get("model", URL))
            self.assertIsNone(SecretStore(Path(d, "a.json"), use_dpapi=False).get("model", URL))      # no passphrase now
            SecretStore(Path(d, "b.json"), use_dpapi=False).put("model", URL, KEY)
            Path(d, "b.key").unlink()
            self.assertIsNone(SecretStore(Path(d, "b.json"), use_dpapi=False).get("model", URL))

    def test_delete_and_empty_key(self):
        with tempfile.TemporaryDirectory() as d:
            s = SecretStore(Path(d, "secrets.json"), use_dpapi=False)
            with self.assertRaises(ValueError):
                s.put("model", URL, "   ")
            s.put("model", URL, KEY)
            self.assertTrue(s.delete("model"))
            self.assertFalse(s.delete("model"))
            self.assertIsNone(s.get("model", URL))


def dead_url() -> str:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    return f"http://127.0.0.1:{port}/v1"


class ConsoleTests(unittest.TestCase):
    def _app(self, d, **kw):
        return App(settings_path=Path(d, "settings.json"), **kw)

    def test_a_key_typed_on_the_page_is_saved_encrypted_and_used_after_a_restart(self):
        with tempfile.TemporaryDirectory() as d:
            url = dead_url()
            app = self._app(d)
            info = app.connect({"base_url": url, "api_key": KEY})
            self.assertEqual(info["key_source"], "saved")                           # typed now, and kept encrypted
            self.assertIn("model", app.saved_keys)
            for f in Path(d).iterdir():
                self.assertNotIn(KEY.encode(), f.read_bytes())                      # not in settings.json, secrets.json or a key file
            again = self._app(d)                                                    # the program is started again
            self.assertEqual(again.keys.get("model"), KEY)
            self.assertIn("model", again.saved_keys)
            self.assertEqual(again.connect({"base_url": url})["key_source"], "saved")   # the field left empty: the saved key is used

    def test_the_key_is_never_part_of_what_the_page_is_sent(self):
        with tempfile.TemporaryDirectory() as d:
            app = self._app(d)
            app.connect({"base_url": dead_url(), "api_key": KEY})
            view = json.dumps(app.settings_view(), default=str)
            self.assertNotIn(KEY, view)
            self.assertIn("model", json.loads(view)["saved_keys"])
            self.assertTrue(json.loads(view)["key_storage"])

    def test_a_saved_key_is_not_sent_to_another_address(self):
        with tempfile.TemporaryDirectory() as d:
            app = self._app(d)
            app.connect({"base_url": dead_url(), "api_key": KEY})
            other = dead_url()
            info = app.connect({"base_url": other})                                 # same program run, new address, no key typed
            self.assertEqual(info["key_source"], "none")
            self.assertNotIn("model", app.keys)

    def test_save_key_off_keeps_it_in_memory_only(self):
        with tempfile.TemporaryDirectory() as d:
            app = self._app(d)
            app.connect({"base_url": dead_url(), "api_key": KEY, "save_key": False})
            self.assertEqual(app.keys["model"], KEY)
            self.assertFalse(Path(d, "secrets.json").exists())
            self.assertNotIn("model", self._app(d).keys)

    def test_forget_removes_it_from_memory_and_from_disk(self):
        with tempfile.TemporaryDirectory() as d:
            app = self._app(d)
            app.connect({"base_url": dead_url(), "api_key": KEY})
            view = app.forget_key("model")
            self.assertEqual(view["saved_keys"], [])
            self.assertNotIn("model", app.keys)
            self.assertNotIn("model", self._app(d).keys)
            with self.assertRaises(ValueError):
                app.forget_key("nonsense")

    def test_a_named_environment_variable_that_exists_wins_over_a_saved_key(self):
        import os
        with tempfile.TemporaryDirectory() as d:
            url = dead_url()
            app = self._app(d)
            app.connect({"base_url": url, "api_key": KEY})
            os.environ["LACORE_TEST_KEY_VAR"] = "env-value"
            try:
                info = self._app(d).connect({"base_url": url, "api_key_env": "LACORE_TEST_KEY_VAR"})
                self.assertEqual(info["key_source"], "env")
                again = self._app(d)
                again.connect({"base_url": url, "api_key_env": "LACORE_TEST_KEY_VAR"})
                self.assertNotIn("model", again.keys)                                # the saved key is not loaded over it
            finally:
                del os.environ["LACORE_TEST_KEY_VAR"]
            self.assertTrue(self._app(d).secrets.has("model"))                       # and it is still saved for later

    def test_typing_a_key_with_saving_off_removes_an_older_saved_key(self):
        with tempfile.TemporaryDirectory() as d:
            url = dead_url()
            self._app(d).connect({"base_url": url, "api_key": KEY})
            app = self._app(d)
            app.connect({"base_url": url, "api_key": "another-key-value", "save_key": False})
            self.assertEqual(app.keys["model"], "another-key-value")
            self.assertNotIn("model", self._app(d).keys)                             # the old key does not come back at the next start

    def test_without_a_settings_file_nothing_is_ever_written(self):
        app = App(settings_path=None)
        app.connect({"base_url": dead_url(), "api_key": KEY})
        self.assertIsNone(app.secrets)
        self.assertEqual(app.keys["model"], KEY)


if __name__ == "__main__":
    unittest.main()
