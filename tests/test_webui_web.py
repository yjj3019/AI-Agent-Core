"""The web console's public web tools: off by default; web_search needs KB Finder and its web switch; web_fetch has its own
switch; automatic approval is a separate switch that is read at the moment of the call; every switch is checked again when a held call
runs; what was masked is written to the change log as kinds and counts only; the terms never appear in a log, a refusal or the page's
saved view of an error."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from lacore import netsafe, settings as S
from lacore.kbfinder import KbFinder
from lacore.policy import Decision
from lacore.webui import config
from lacore.webui.server import App
from test_kbfinder import TOKEN, Fake
from test_netsafe import Server

PRIV_IP = ".".join(("10", "20", "30", "40"))
TERM = "Codename-Zed"


def web_names(app) -> set:
    return {n for n in app.registry.names() if n.startswith("web_")}


class Base(unittest.TestCase):
    def setUp(self):
        self.fake = Fake()
        self.pages = Server({"/page": (200, {"Content-Type": "text/plain"}, b"crashkernel=auto")})
        self.ports = mock.patch.object(netsafe, "PORTS", netsafe.PORTS + (self.pages.port,))
        self.ports.start()
        self.env = mock.patch.dict(os.environ, {"LACORE_KBFINDER_TOKEN": TOKEN})
        self.env.start()
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.path = Path(self.tmp.name) / "settings.json"
        self.app = App(settings_path=self.path)

    def tearDown(self):
        self.app.close()
        self.env.stop()
        self.ports.stop()
        self.pages.close()
        self.fake.close()
        self.tmp.cleanup()

    def kb(self, **v):
        self.app.settings_update({"section": "kbfinder", "value": {"enabled": True, "url": self.fake.base, "web_search": True, **v}})

    def web(self, **v):
        return self.app.settings_update({"section": "web", "value": v})

    def log(self) -> str:
        p = self.path.with_name(f"{self.path.stem}.changes.jsonl")
        return p.read_text("utf-8") if p.exists() else ""

    def calls(self):
        return [c for c in self.fake.calls if c[0].startswith("/api/v1/web/")]


class Switches(Base):
    def test_everything_is_off_by_default(self):
        w = S.validate({})["web"]
        self.assertEqual((w["enabled"], w["auto_allow"], w["fetch"], w["allow_domains"], w["internal_terms"]), (False, False, False, "", ""))
        self.assertEqual(web_names(self.app), set())

    def test_an_old_settings_file_without_the_section_still_loads(self):
        self.path.write_text(json.dumps({"model": {"base_url": "http://127.0.0.1:1"}}), "utf-8")
        app = App(settings_path=self.path)
        try:
            self.assertFalse(app.settings["web"]["enabled"])
            self.assertEqual(web_names(app), set())
        finally:
            app.close()

    def test_the_main_switch_alone_adds_no_search_without_kb_finder(self):
        self.web(enabled=True)
        self.assertEqual(web_names(self.app), set())
        self.web(enabled=True, fetch=True)
        self.assertEqual(web_names(self.app), {"web_fetch"})

    def test_search_needs_kb_finder_and_its_web_switch(self):
        self.kb(web_search=False)
        self.web(enabled=True)
        self.assertEqual(web_names(self.app), set())
        self.kb(web_search=True)
        self.assertEqual(web_names(self.app), {"web_search"})

    def test_search_goes_when_kb_finder_is_switched_off_again(self):
        self.kb()
        self.web(enabled=True, fetch=True)
        self.assertEqual(web_names(self.app), {"web_search", "web_fetch"})
        self.app.settings_update({"section": "kbfinder", "value": {"enabled": False}})
        self.assertEqual(web_names(self.app), {"web_fetch"})

    def test_the_other_switches_cannot_stay_on_without_the_main_one(self):
        w = self.web(enabled=False, auto_allow=True, fetch=True)["settings"]["web"]
        self.assertEqual((w["enabled"], w["auto_allow"], w["fetch"]), (False, False, False))

    def test_the_existing_manual_kb_web_tools_are_untouched(self):
        self.kb()
        self.web(enabled=True, auto_allow=True)
        self.assertTrue({"kb_web_prepare", "kb_web_search"} <= set(self.app.registry.names()))


class Approval(Base):
    def setUp(self):
        super().setUp()
        self.kb()

    def check(self, name):
        spec = self.app.registry.get(name)
        return self.app.gate.check(spec, {"query": "q", "url": "u", "public_query": "p"}, session="s")

    def test_without_auto_allow_a_person_is_asked(self):
        self.web(enabled=True, fetch=True)
        self.assertIs(self.check("web_search")[0], Decision.PENDING)
        self.assertIs(self.check("web_fetch")[0], Decision.PENDING)

    def test_with_auto_allow_the_web_tools_run_and_the_gate_records_why(self):
        self.web(enabled=True, fetch=True, auto_allow=True)
        d, why = self.check("web_search")
        self.assertIs(d, Decision.ALLOW)
        self.assertIn("approved:once", why)
        self.assertIs(self.check("web_fetch")[0], Decision.ALLOW)

    def test_auto_allow_never_covers_the_manual_kb_web_search(self):
        self.web(enabled=True, auto_allow=True)
        self.assertIs(self.check("kb_web_search")[0], Decision.PENDING)

    def test_the_approval_is_never_remembered_for_the_session(self):
        self.web(enabled=True, auto_allow=True)
        self.check("web_search")
        self.web(enabled=True, auto_allow=False)
        self.assertIs(self.check("web_search")[0], Decision.PENDING)

    def test_a_call_is_judged_by_the_switch_at_the_moment_it_is_made(self):
        self.web(enabled=True, auto_allow=True)
        self.assertIs(self.check("web_search")[0], Decision.ALLOW)
        self.web(enabled=False)
        self.assertEqual(self.app.web_approver(self.app.registry.get("kb_search"), {}), "pending")


class HeldCalls(Base):
    """A run holds the tool it had when it started; a switch turned off meanwhile must still stop it."""

    def setUp(self):
        super().setUp()
        self.kb()
        self.web(enabled=True, fetch=True, auto_allow=True, allow_domains="pub.example")
        self.held = {n: self.app.registry.get(n) for n in ("web_search", "web_fetch")}
        self.app._web._resolve = lambda host, port: "127.0.0.1" if host == "pub.example" else None     # the page server stands in for a public host
        self.page = {"url": f"http://pub.example:{self.pages.port}/page"}

    def run_search(self):
        return self.app.registry.call(self.held["web_search"], {"query": "kdump status page"}, 2000)

    def test_with_the_switches_on_a_search_is_sent(self):
        self.assertTrue(self.run_search().ok)
        self.assertEqual(len(self.calls()), 2)

    def test_main_switch_off_while_waiting_sends_nothing(self):
        self.web(enabled=False)
        r = self.run_search()
        self.assertFalse(r.ok)
        self.assertEqual(self.calls(), [])
        self.assertIn(config.KB_SWITCHED_OFF.format(name="web_search"), r.content)

    def test_kb_finder_web_switch_off_while_waiting_sends_nothing(self):
        self.app.settings_update({"section": "kbfinder", "value": {"enabled": True, "url": self.fake.base, "web_search": False}})
        # a call already under way still holds the KB Finder client it started with; the switch must stop it anyway
        self.app._web.kb = KbFinder(self.fake.base)
        r = self.run_search()
        self.assertFalse(r.ok)
        self.assertIn(config.KB_SWITCHED_OFF.format(name="web_search"), r.content)
        self.assertEqual(self.calls(), [])

    def test_with_the_switches_on_a_fetch_reads_the_page(self):
        r = self.app.registry.call(self.held["web_fetch"], self.page, 2000)
        self.assertTrue(r.ok, r.content)
        self.assertIn("crashkernel=auto", r.content)

    def test_the_fetch_switch_off_while_waiting_reads_nothing(self):
        self.web(enabled=True, fetch=False, allow_domains="pub.example")
        r = self.app.registry.call(self.held["web_fetch"], self.page, 2000)
        self.assertFalse(r.ok)
        self.assertEqual(self.pages.requests, [])
        self.assertIn(config.KB_SWITCHED_OFF.format(name="web_fetch"), r.content)


class ChangeLog(Base):
    def setUp(self):
        super().setUp()
        self.kb()
        self.web(enabled=True, auto_allow=True, internal_terms=TERM)

    def test_saving_terms_logs_that_they_changed_not_what_they_are(self):
        self.assertNotIn(TERM, self.log())
        self.assertIn('"internal_terms": "changed"', self.log())

    def test_a_masked_search_logs_kinds_and_counts_only(self):
        r = self.app.registry.call(self.app.registry.get("web_search"), {"query": f"kdump error at {PRIV_IP} for {TERM}"}, 2000)
        self.assertTrue(r.ok)
        last = json.loads(self.log().strip().splitlines()[-1])
        self.assertEqual((last["section"], last["action"], last["tool"], last["counts"]), ("web", "mask", "web_search", {"term": 1, "ip": 1}))
        for secret in (PRIV_IP, TERM):
            self.assertNotIn(secret, self.log())

    def test_if_the_log_cannot_be_written_nothing_is_sent(self):
        with mock.patch.object(self.app, "append_change_log", side_effect=ValueError("마스킹 기록을 쓸 수 없어 아무것도 보내지 않았습니다")):
            r = self.app.registry.call(self.app.registry.get("web_search"), {"query": f"kdump error at {PRIV_IP}"}, 2000)
        self.assertFalse(r.ok)
        self.assertEqual(self.calls(), [])

    def test_a_clean_search_writes_no_mask_line(self):
        before = self.log().count('"action": "mask"')
        self.app.registry.call(self.app.registry.get("web_search"), {"query": "kdump status page"}, 2000)
        self.assertEqual(self.log().count('"action": "mask"'), before)

    def test_the_terms_in_the_settings_file_apply_to_the_next_query_without_a_restart(self):
        self.web(enabled=True, auto_allow=True, internal_terms="zebra-project")
        self.app.registry.call(self.app.registry.get("web_search"), {"query": "zebra-project kdump status"}, 2000)
        self.assertEqual(self.calls()[0][1], {"query": "kdump status"})


class Validation(unittest.TestCase):
    def test_the_domain_list_is_cleaned_and_a_bad_line_is_refused_without_echoing_it(self):
        w = S.validate({"web": {"allow_domains": "Docs.Example.com\n\nexample.org;kernel.org"}})["web"]
        self.assertEqual(w["allow_domains"], "docs.example.com\nexample.org\nkernel.org")
        for bad in ("https://example.com/a", "*.example.com", "example.com/x", "intranet", "wiki.corp", ".".join(("10", "0", "0", "1")), "a" * 70 + ".com"):
            with self.assertRaises(ValueError) as cm:
                S.validate({"web": {"allow_domains": bad}})
            self.assertNotIn(bad, str(cm.exception))

    def test_the_term_list_refuses_short_or_long_or_too_many_and_never_echoes_a_term(self):
        for bad, n, offender in (("ab", 1, "ab"), ("x" * 81, 1, "x" * 81), ("fine-term\nxy", 2, "xy"), ("ok-term\nbad\x01term", 2, "bad")):
            with self.assertRaises(ValueError) as cm:
                S.validate({"web": {"internal_terms": bad}})
            self.assertIn(f"{n}번째 줄", str(cm.exception))
            self.assertNotIn(offender, str(cm.exception))                 # the term is what the operator wants private
            self.assertNotIn("fine-term", str(cm.exception))
        with self.assertRaises(ValueError):
            S.validate({"web": {"internal_terms": "\n".join(f"term-{i:04d}" for i in range(201))}})

    def test_terms_are_trimmed_and_duplicates_dropped(self):
        w = S.validate({"web": {"internal_terms": "  Alpha-One \nalpha-one\nBeta-Two"}})["web"]
        self.assertEqual(w["internal_terms"], "Alpha-One\nBeta-Two")

    def test_an_unknown_web_setting_is_refused(self):
        with self.assertRaises(ValueError):
            S.validate({"web": {"searxng_url": "http://x"}})


class Page(unittest.TestCase):
    def test_the_settings_page_has_the_section_with_its_fields(self):
        html = (Path(config.__file__).with_name("index.html")).read_text("utf-8")
        self.assertIn('id="s_web"', html)
        self.assertIn('id="s_web_go"', html)
        for k in ("enabled", "auto_allow", "fetch", "allow_domains", "internal_terms"):
            self.assertIn(f'["{k}",', html)
        self.assertIn('"web"]', html)


if __name__ == "__main__":
    unittest.main()
