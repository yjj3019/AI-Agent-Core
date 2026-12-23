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
from lacore.webui.server import App, Job
from test_kbfinder import TOKEN, Fake
from test_netsafe import Server
from test_goal_bench import PASS, REVISE, Script

PRIV_IP = ".".join(("10", "20", "30", "40"))
TERM = "Codename-Zed"


def web_names(app) -> set:
    return {n for n in app.registry.names() if n.startswith("web_")}


class Base(unittest.TestCase):
    def setUp(self):
        self.fake = Fake()
        self.pages = Server({"/page": (200, {"Content-Type": "text/plain"}, b"crashkernel=auto"),
                             "/gone": (404, {"Content-Type": "text/plain"}, b"no")})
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


class ConsoleGate(Base):
    """web.citation_gate: an answer that is checked (the "답변 검증" box) is also checked for web addresses nobody gave the model.
    The model is a script; the web tools and the page server are never reached."""

    INVENTED = "공식 문서: https://pub.example/made-up 를 보세요."
    CLEAN = "출처를 확인하지 못했습니다. crashkernel 값을 직접 확인하세요."

    def setUp(self):
        super().setUp()
        self.kb()

    def on(self, gate=True, **kw):
        self.web(enabled=True, citation_gate=gate, **kw)

    def checked(self, replies, question="kdump 상태 확인 방법은?", conv="g1", tools=None):
        """Run the first answer, then the console's own check of it. Returns (result, verification, router)."""
        from lacore import AgentLoop
        from lacore.budget import RunBudget
        router = Script(*replies)
        reg = tools or self.app.registry
        with mock.patch.object(App, "router", lambda _self: router):
            r = AgentLoop(router, reg, self.app.gate, role="general").run(question, session_id=conv)
            job = Job("chat")
            job.question, job.registry = question, reg
            res, ver = self.app._checked(job, r, ["general"], RunBudget(max_calls=100), conv)
        return res, ver, router

    def gate_log(self) -> list:
        p = self.path.with_name(f"{self.path.stem}.webgate.jsonl")
        return [json.loads(x) for x in p.read_text("utf-8").splitlines()] if p.exists() else []

    def test_the_unfinished_promise_check_stays_in_the_console_with_the_gate_off_and_on(self):
        """The citation gate is added to the console's gates, not put in their place."""
        for gate in (False, True):
            with self.subTest(citation_gate=gate):
                self.on(gate=gate)
                res, ver, _ = self.checked(["결과를 확인하겠습니다.", self.CLEAN, PASS])
                self.assertEqual((ver["status"], ver["revisions"]), ("revised", 1))
                self.assertEqual(res.final, self.CLEAN)

    def test_resuming_after_an_approval_is_checked_by_the_same_gate(self):
        """approve() hands the resumed run to _checked; a variant that skipped it would show the invented address unchecked."""
        from types import SimpleNamespace
        from lacore import AgentLoop
        from lacore.budget import RunBudget
        self.on()
        router = Script(self.INVENTED, self.INVENTED)
        with mock.patch.object(App, "router", lambda _self: router):
            r = AgentLoop(router, self.app.registry, self.app.gate, role="general").run("kdump 상태 확인 방법은?", session_id="g1")
            src = Job("chat")
            src.conv, src.question, src.registry = "g1", "kdump 상태 확인 방법은?", self.app.registry
            src.adaptive = SimpleNamespace(result=SimpleNamespace(stop_reason="needs_approval"), tiers=["general"], reasons=[], note="", limits=RunBudget(max_calls=100))
            job = Job("chat")
            with mock.patch.object(App, "_agent", return_value=mock.Mock(resume=mock.Mock(return_value=r))):
                self.app.approve(job, src, {})
        ver = job.result["verification"]
        self.assertEqual((ver["status"], ver["revisions"]), ("rejected", 1))
        self.assertEqual(self.gate_log()[0]["rejected_by"], "gate")

    def test_it_is_off_by_default_and_changes_nothing(self):
        self.assertFalse(S.validate({})["web"]["citation_gate"])
        self.on(gate=False)
        res, ver, router = self.checked([self.INVENTED, PASS])
        self.assertEqual((ver["status"], ver["revisions"], len(router.seen)), ("verified", 0, 2))
        self.assertEqual(res.final, self.INVENTED)
        self.assertEqual(self.gate_log(), [])

    def test_turning_the_main_switch_on_does_not_turn_this_on(self):
        self.assertFalse(S.validate({"web": {"enabled": True}})["web"]["citation_gate"])
        self.assertFalse(self.web(enabled=True)["settings"]["web"]["citation_gate"])

    def test_an_address_the_search_returned_in_this_conversation_passes(self):
        self.on(auto_allow=True)
        hit = {"status": "ok", "public_query": "q", "sources": [{"title": "t", "url": "https://pub.example/page", "excerpt": "e", "verified_excerpt": True}]}
        with mock.patch.object(self.app._web.kb, "web_search", return_value=hit):
            res, ver, _ = self.checked([{"tool": "web_search", "args": {"query": "kdump status page"}},
                                        "자세한 내용은 https://pub.example/page 입니다.", PASS], conv="s1")
        self.assertEqual((ver["status"], ver["revisions"]), ("verified", 0))          # the gate looks in THIS conversation's session

    def test_the_note_after_a_rejection_lists_only_what_nobody_gave_the_model(self):
        self.on()
        q = "https://pub.example/guide 이 문서가 맞나요?"
        answer = "https://pub.example/guide 와 https://pub.example/made-up 를 보세요."
        res, ver, _ = self.checked([answer, answer], question=q)
        self.assertEqual(ver["status"], "rejected")
        note = res.final.split("[검증 안 됨]", 1)[1]
        self.assertIn("made-up", note)
        self.assertNotIn("/guide", note)

    def test_it_cannot_stay_on_without_the_main_switch(self):
        w = self.web(enabled=False, citation_gate=True)["settings"]["web"]
        self.assertFalse(w["citation_gate"])
        self.on()
        self.app.settings["web"]["enabled"] = False                      # turned off between two requests: read at that moment
        self.assertIsNone(self.app.citation_check("g1", mock.Mock(messages=[])))

    def test_an_invented_address_gets_one_revision_and_a_clean_answer_is_then_checked_as_usual(self):
        self.on()
        res, ver, router = self.checked([self.INVENTED, self.CLEAN, PASS])
        self.assertEqual((ver["status"], ver["revisions"], res.final, len(router.seen)), ("revised", 1, self.CLEAN, 3))
        self.assertIn("pub.example/made-up", router.seen[1]["messages"][-1]["content"])      # the model is told which address
        (line,) = self.gate_log()
        self.assertEqual((line["status"], line["revisions"], line["gate_fired"], line["missing"], line["rejected_by"]),
                         ("revised", 1, True, 1, "none"))
        self.assertGreaterEqual(line["calls"], 1)                       # the model calls of the whole run, from the usage totals

    def test_a_repeated_invented_address_is_rejected_with_the_note_and_without_the_address_in_the_banner(self):
        from lacore.webtools import CITE_SCREEN, UNVERIFIED_MARK
        self.on()
        res, ver, router = self.checked([self.INVENTED, self.INVENTED])
        self.assertEqual((ver["status"], ver["revisions"], len(router.seen)), ("rejected", 1, 2))        # no verifier call after a gate failure
        self.assertTrue(res.final.startswith(self.INVENTED))
        self.assertIn(UNVERIFIED_MARK, res.final)
        self.assertIn("pub.example/made-up", res.final.split(UNVERIFIED_MARK, 1)[1])
        self.assertEqual(ver["issues"], [CITE_SCREEN])
        self.assertNotIn("pub.example", json.dumps(ver, ensure_ascii=False))
        self.assertEqual(res.messages[-1]["content"], self.INVENTED)          # the stored turn keeps the model's own words
        self.assertEqual(self.gate_log()[0]["rejected_by"], "gate")

    def test_an_address_the_person_typed_passes_with_no_revision(self):
        self.on()
        q = "https://pub.example/guide 이 문서가 맞나요?"
        res, ver, router = self.checked(["네, https://pub.example/guide 에 나온 대로입니다.", PASS], question=q)
        self.assertEqual((ver["status"], ver["revisions"], len(router.seen)), ("verified", 0, 2))
        self.assertNotIn("[검증 안 됨]", res.final)
        self.assertFalse(self.gate_log()[0]["gate_fired"])

    def test_an_address_a_tool_returned_passes_but_one_nobody_gave_is_still_blocked(self):
        from lacore import ToolRegistry, ToolSpec
        reg = ToolRegistry()
        reg.register(ToolSpec("kb_page", "reads a page", {"type": "object", "properties": {}},
                              lambda: "see https://kb.example/doc/1 for details", readonly=True, kind="read"))
        self.on()
        call = {"tool": "kb_page"}
        _, ver, _ = self.checked([call, "자세한 내용은 https://kb.example/doc/1 입니다.", PASS], tools=reg)
        self.assertEqual((ver["status"], ver["revisions"]), ("verified", 0))
        _, ver, _ = self.checked([call, "자세한 내용은 https://kb.example/doc/2 입니다.", self.CLEAN, PASS], tools=reg, conv="g2")
        self.assertEqual((ver["status"], ver["revisions"]), ("revised", 1))

    def test_the_person_naming_one_address_does_not_open_another(self):
        self.on()
        q = "https://pub.example/guide 이 문서가 맞나요?"
        _, ver, _ = self.checked(["이쪽이 맞습니다: https://pub.example/other", self.INVENTED], question=q)
        self.assertEqual((ver["status"], ver["issues"]), ("rejected", [__import__("lacore.webtools", fromlist=["x"]).CITE_SCREEN]))

    def test_a_rejection_by_the_checking_model_is_logged_as_verify(self):
        self.on()
        _, ver, _ = self.checked([self.CLEAN, REVISE, self.CLEAN, REVISE])
        self.assertEqual(ver["status"], "rejected")
        line = self.gate_log()[0]
        self.assertEqual((line["rejected_by"], line["gate_fired"], line["missing"]), ("verify", False, 0))

    def test_the_log_holds_numbers_and_fixed_words_only(self):
        self.on()
        self.checked([self.INVENTED, self.INVENTED], question="비밀질문-마커 kdump?", conv="대화-마커")
        raw = self.path.with_name(f"{self.path.stem}.webgate.jsonl").read_text("utf-8")
        for secret in ("pub.example", "made-up", "비밀질문", "대화-마커", "공식 문서", "http"):
            self.assertNotIn(secret, raw)
        (line,) = self.gate_log()
        self.assertEqual(set(line), {"ts", "status", "revisions", "gate_fired", "missing", "calls", "rejected_by"})
        self.assertTrue(all(isinstance(line[k], (bool, int)) for k in ("revisions", "gate_fired", "missing", "calls")))

    def test_a_log_that_cannot_be_written_does_not_stop_the_answer(self):
        self.on()
        self.path.with_name(f"{self.path.stem}.webgate.jsonl").mkdir()          # a directory where the file should be
        for conv in ("w1", "w2"):
            res, ver, _ = self.checked([self.INVENTED, self.CLEAN, PASS], conv=conv)
            self.assertEqual((ver["status"], res.final), ("revised", self.CLEAN))
        self.assertEqual(sum("인용 검사 기록" in n for n in self.app.notes), 1)      # noted once

    def test_a_memory_only_console_keeps_no_log_and_still_checks(self):
        app = App()
        try:
            app.settings["web"].update(enabled=True, citation_gate=True)
            app.refresh_web_tools()
            router = Script(self.INVENTED, self.CLEAN, PASS)
            from lacore import AgentLoop
            from lacore.budget import RunBudget
            with mock.patch.object(App, "router", lambda _self: router):
                r = AgentLoop(router, app.registry, app.gate, role="general").run("q?", session_id="m1")
                job = Job("chat")
                job.question, job.registry = "q?", app.registry
                _, ver = app._checked(job, r, ["general"], RunBudget(max_calls=100), "m1")
            self.assertEqual((ver["status"], ver["revisions"]), ("revised", 1))
        finally:
            app.close()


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
        for k in ("enabled", "auto_allow", "fetch", "citation_gate", "allow_domains", "internal_terms"):
            self.assertIn(f'["{k}",', html)
        self.assertIn('"web"]', html)


if __name__ == "__main__":
    unittest.main()
