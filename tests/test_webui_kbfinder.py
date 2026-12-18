"""The web console can switch KB Finder on, and its public web search on separately. Both are off by default; the
token is never written to the settings file; a public query is never sent without a person's approval."""
import json
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from lacore import settings as S
from lacore.policy import Decision
from lacore.webui.server import App
from test_kbfinder import TOKEN, Fake

READ = {"kb_search", "kb_semantic_search", "kb_read_page"}
WEB = {"kb_web_prepare", "kb_web_search"}


def kb_names(app) -> set:
    return {n for n in app.registry.names() if n.startswith("kb_")}


class Switches(unittest.TestCase):
    def setUp(self):
        self.fake = Fake()
        self.env = mock.patch.dict(os.environ, {"LACORE_KBFINDER_TOKEN": TOKEN})
        self.env.start()
        self.app = App()

    def tearDown(self):
        self.app.close()
        self.env.stop()
        self.fake.close()

    def save(self, **value):
        return self.app.settings_update({"section": "kbfinder", "value": {"url": self.fake.base, **value}})

    def test_off_by_default_and_nothing_registered(self):
        kb = S.validate({})["kbfinder"]
        self.assertEqual((kb["enabled"], kb["web_search"], kb["url"]), (False, False, ""))
        self.assertEqual(kb_names(self.app), set())

    def test_an_old_settings_file_without_the_section_still_loads_with_it_off(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
            p = Path(d) / "settings.json"
            p.write_text(json.dumps({"model": {"base_url": "http://127.0.0.1:1"}}), "utf-8")
            app = App(settings_path=p)
            try:
                self.assertEqual((app.settings["kbfinder"]["enabled"], app.settings["kbfinder"]["web_search"]), (False, False))
                self.assertEqual(kb_names(app), set())
            finally:
                app.close()

    def test_enabling_adds_only_the_read_tools(self):
        self.save(enabled=True)
        self.assertEqual(kb_names(self.app), READ)
        self.assertTrue(all(self.app.registry.get(n).readonly for n in READ))

    def test_the_address_alone_does_not_turn_it_on(self):
        self.save(enabled=False)
        self.assertEqual(kb_names(self.app), set())
        self.save(enabled=True, url="")
        self.assertEqual(kb_names(self.app), set())

    def test_web_search_is_a_second_switch(self):
        self.save(enabled=True, web_search=True)
        self.assertEqual(kb_names(self.app), READ | WEB)
        self.save(enabled=True, web_search=False)
        self.assertEqual(kb_names(self.app), READ)
        self.save(enabled=False, web_search=True)       # web search never works without KB Finder itself being on
        self.assertEqual(kb_names(self.app), set())
        self.assertEqual(self.app.settings["kbfinder"]["web_search"], False)    # and it is saved as off, not just hidden

    def test_the_public_search_must_be_approved_by_a_person(self):
        self.save(enabled=True, web_search=True)
        send = self.app.registry.get("kb_web_search")
        d, _ = self.app.gate.check(send, {"query": "q", "public_query": "RHEL 9 kdump"}, session="t")
        self.assertIs(d, Decision.PENDING)               # waits for the page's approval; nothing was sent
        self.assertNotIn("/api/v1/web/search", [c[0] for c in self.fake.calls])
        d, _ = self.app.gate.check(self.app.registry.get("kb_search"), {"query": "q"}, session="t")
        self.assertIs(d, Decision.ALLOW)

    def test_the_tools_reach_the_saved_address_with_the_token_from_the_environment(self):
        self.save(enabled=True)
        out = self.app.registry.get("kb_search").fn("kdump")
        self.assertIn("kdump", out)
        path, _, auth = self.fake.calls[-1]
        self.assertEqual((path, auth), ("/api/v1/content/search", f"Bearer {TOKEN}"))

    def test_the_token_variable_name_can_be_chosen_on_the_page(self):
        with mock.patch.dict(os.environ, {"LACORE_KBFINDER_TOKEN": "", "LACORE_KBFINDER_ALT_TOKEN": TOKEN}):
            self.save(enabled=True, api_key_env="LACORE_KBFINDER_ALT_TOKEN")
            self.assertIn("kdump", self.app.registry.get("kb_search").fn("kdump"))
            self.assertEqual(self.fake.calls[-1][2], f"Bearer {TOKEN}")

    def test_a_bad_save_is_refused_and_changes_nothing(self):
        self.save(enabled=True)
        before = (self.app.settings["kbfinder"], kb_names(self.app))
        for bad in ({"url": "http://kb.example.org"},                      # plain http to another machine
                    {"url": "https://user:pw@kb.example.org"},             # credentials in the address
                    {"url": "ftp://kb.example.org"},
                    {"api_key_env": TOKEN},                                # the token itself pasted where a NAME goes
                    {"api_key_env": "MY_KB_TOKEN"},                        # not a KB Finder variable
                    {"api_key_env": "lacore_kbfinder_token"},              # capital letters only
                    {"url": "https://kb.example.org", "ca_file": str(Path(tempfile.gettempdir()) / "no-such-ca-file.pem")},
                    {"web_search": "maybe"}):
            with self.subTest(bad=bad), self.assertRaises((ValueError, OSError)):
                self.app.settings_update({"section": "kbfinder", "value": {"enabled": True, "url": self.fake.base, **bad}})
            self.assertEqual((self.app.settings["kbfinder"], kb_names(self.app)), before)

    def test_https_and_loopback_http_are_accepted(self):
        self.assertEqual(S.validate({"kbfinder": {"url": "https://kb.example.org"}})["kbfinder"]["url"], "https://kb.example.org")
        for u in ("http://127.0.0.1:8000", "http://localhost:8000"):
            self.assertEqual(S.validate({"kbfinder": {"url": u}})["kbfinder"]["url"], u)
        for u in ("http://kb.example.org", "http://10.1.2.3:8000"):       # a hand-edited settings file is refused too
            with self.assertRaises(ValueError):
                S.validate({"kbfinder": {"url": u}})


class OtherServicesTokens(unittest.TestCase):
    def test_another_services_token_is_never_sent_to_the_address_typed_on_the_page(self):
        with mock.patch.dict(os.environ, {"LACORE_TELEGRAM_TOKEN": "tg-" + "9" * 30, "GITHUB_TOKEN": "gh-" + "9" * 30}):
            app = App()
            try:
                for name in ("LACORE_TELEGRAM_TOKEN", "GITHUB_TOKEN", "LACORE_KBFINDER", "LACORE_KBFINDERX"):
                    with self.subTest(name=name), self.assertRaises(ValueError):
                        app.settings_update({"section": "kbfinder", "value": {
                            "enabled": True, "url": "https://kb.example.org", "api_key_env": name}})
                    self.assertEqual((app.settings["kbfinder"]["enabled"], kb_names(app)), (False, set()))
            finally:
                app.close()

    def test_a_hand_edited_settings_file_is_refused_too(self):
        with self.assertRaises(ValueError):
            S.validate({"kbfinder": {"enabled": True, "url": "https://kb.example.org", "api_key_env": "LACORE_TELEGRAM_TOKEN"}})
        for ok in ("", "LACORE_KBFINDER_TOKEN", "LACORE_KBFINDER_PROD_2"):
            self.assertEqual(S.validate({"kbfinder": {"api_key_env": ok}})["kbfinder"]["api_key_env"], ok)


class StaleApproval(unittest.TestCase):
    """A run that asked to send a public query holds its tool while a person decides. Switching off meanwhile must win."""

    def setUp(self):
        self.fake = Fake()
        self.env = mock.patch.dict(os.environ, {"LACORE_KBFINDER_TOKEN": TOKEN})
        self.env.start()
        self.app = App()
        self.app.settings_update({"section": "kbfinder", "value": {"enabled": True, "url": self.fake.base, "web_search": True}})
        self.held = self.app.registry.get("kb_web_search")
        self.args = {"query": "q", "public_query": "RHEL 9 kdump"}

    def tearDown(self):
        self.app.close()
        self.env.stop()
        self.fake.close()

    def sent(self):
        return [c[0] for c in self.fake.calls if c[0].startswith("/api/v1/web/")]

    def approve_and_run(self):
        self.app.gate.grant("t", "kb_web_search")                       # the person pressed approve
        d, _ = self.app.gate.check(self.held, self.args, session="t")
        self.assertIs(d, Decision.ALLOW)
        return self.app.registry.call(self.held, self.args, 2000)

    def test_with_the_switch_still_on_an_approved_query_is_sent(self):
        self.assertTrue(self.approve_and_run().ok)
        self.assertEqual(self.sent(), ["/api/v1/web/search"])

    def test_switch_two_off_while_waiting_means_nothing_is_sent(self):
        self.app.settings_update({"section": "kbfinder", "value": {"enabled": True, "url": self.fake.base, "web_search": False}})
        r = self.approve_and_run()
        self.assertFalse(r.ok)
        self.assertEqual(self.sent(), [])
        self.assertIn("switched off", r.content)

    def test_switch_one_off_while_waiting_means_nothing_is_sent(self):
        self.app.settings_update({"section": "kbfinder", "value": {"enabled": False, "url": self.fake.base, "web_search": True}})
        r = self.approve_and_run()
        self.assertFalse(r.ok)
        self.assertEqual(self.sent(), [])

    def test_a_held_read_tool_stops_too_when_switch_one_goes_off(self):
        held = self.app.registry.get("kb_search")
        self.app.settings_update({"section": "kbfinder", "value": {"enabled": False, "url": self.fake.base}})
        self.assertFalse(self.app.registry.call(held, {"query": "kdump"}, 2000).ok)
        self.assertEqual([c for c in self.fake.calls if c[0] == "/api/v1/content/search"], [])


class ChangeLog(unittest.TestCase):
    def test_every_change_is_recorded_without_addresses_or_tokens(self):
        fake = Fake()
        try:
            with mock.patch.dict(os.environ, {"LACORE_KBFINDER_TOKEN": TOKEN}), \
                    tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
                p = Path(d) / "settings.json"
                app = App(settings_path=p)
                try:
                    app.settings_update({"section": "kbfinder", "value": {"enabled": True, "url": fake.base}})
                    app.settings_update({"section": "kbfinder", "value": {"enabled": True, "url": fake.base, "web_search": True}})
                    app.settings_update({"section": "kbfinder", "value": {"enabled": True, "url": fake.base, "web_search": True}})
                finally:
                    app.close()
                raw = (Path(d) / "settings.changes.jsonl").read_text("utf-8")
                rows = [json.loads(x) for x in raw.splitlines()]
                self.assertEqual(len(rows), 2)                                    # the unchanged third save adds nothing
                self.assertEqual(rows[0]["section"], "kbfinder")
                self.assertEqual(rows[0]["changed"]["enabled"], [False, True])
                self.assertEqual(rows[0]["changed"]["url"], "changed")
                self.assertEqual(rows[1]["changed"], {"web_search": [False, True]})
                self.assertNotIn(fake.base, raw)
                self.assertNotIn(TOKEN, raw)
                self.assertTrue(all(r["ts"] for r in rows))
        finally:
            fake.close()

    def test_a_change_that_cannot_be_recorded_is_refused(self):
        fake = Fake()
        try:
            with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
                p = Path(d) / "settings.json"
                (Path(d) / "settings.changes.jsonl").mkdir()                       # opening it for writing fails
                app = App(settings_path=p)
                try:
                    with self.assertRaises(ValueError):
                        app.settings_update({"section": "kbfinder", "value": {"enabled": True, "url": fake.base}})
                    self.assertEqual((app.settings["kbfinder"]["enabled"], kb_names(app), p.exists()), (False, set(), False))
                finally:
                    app.close()
        finally:
            fake.close()

    def test_a_memory_only_console_keeps_no_file(self):
        app = App()
        try:
            app.settings_update({"section": "kbfinder", "value": {"enabled": False}})
        finally:
            app.close()


class Saved(unittest.TestCase):
    def test_it_survives_a_restart_and_the_token_is_never_in_the_file(self):
        fake = Fake()
        try:
            with mock.patch.dict(os.environ, {"LACORE_KBFINDER_TOKEN": TOKEN}), \
                    tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
                p = Path(d) / "settings.json"
                a = App(settings_path=p)
                a.settings_update({"section": "kbfinder", "value": {"enabled": True, "url": fake.base, "web_search": True}})
                a.close()
                b = App(settings_path=p)
                try:
                    self.assertEqual(kb_names(b), READ | WEB)
                    self.assertEqual(b.settings_view()["settings"]["kbfinder"]["url"], fake.base)
                finally:
                    b.close()
                files = "".join(f.read_text("utf-8", "replace") for f in Path(d).iterdir() if f.is_file())
                self.assertNotIn(TOKEN, files)
                self.assertNotIn("token", json.loads(p.read_text("utf-8"))["kbfinder"])
        finally:
            fake.close()


class Page(unittest.TestCase):
    def test_every_field_on_the_page_is_a_real_setting(self):
        html = (Path(__file__).resolve().parents[1] / "src" / "lacore" / "webui" / "index.html").read_text("utf-8")
        row = re.search(r"kbfinder: \[(.*?)\],\n", html, re.S)
        self.assertIsNotNone(row)
        keys = re.findall(r'\["(\w+)", "', row.group(1))
        self.assertEqual(set(keys), set(S.DEFAULTS["kbfinder"]) - {"insecure"} - set())
        self.assertIn('id="s_kbfinder_go"', html)
        self.assertIn("web.disabled = !on;", html)                  # switch 2 is greyed out while switch 1 is off
        self.assertIn('$("f_kbfinder_enabled").onchange = syncKb', html)
        self.assertEqual(html.count('["embedding", "rerank", "vectordb", "kbfinder"]'), 2)   # drawn and saved


if __name__ == "__main__":
    unittest.main()
