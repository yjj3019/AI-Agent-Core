"""What the console shows under an answer about its web sources. The whole chat path runs with a scripted model, a fake KB
Finder and a local page server: nothing leaves the machine."""
import time
import unittest
from pathlib import Path
from unittest import mock

from lacore.webtools import URL_NOT_ALLOWED, WebTools, _norm, seen_in_messages
from lacore.webui import config
from lacore.webui.server import App, Job
from test_goal_bench import PASS, Script
from test_webui_web import Base

SEOUL = "https://pub.example/wiki/%EC%84%9C%EC%9A%B8"
SEARCH = {"tool": "web_search", "args": {"query": "kdump status page"}}


class Sources(Base):
    def setUp(self):
        super().setUp()
        self.kb()
        self.web(enabled=True, fetch=True, auto_allow=True, allow_domains="pub.example")
        self.app._web._resolve = lambda host, port: "127.0.0.1"
        self.page = f"http://pub.example:{self.pages.port}/page"
        self.gone = f"http://pub.example:{self.pages.port}/gone"
        self.other = "https://pub.example/other"
        self.fetch = {"tool": "web_fetch", "args": {"url": self.page}}
        self.hits(self.page, self.other)

    def hits(self, *urls, **kw):
        found = {"status": "ok", "public_query": "PUBLIC-QUERY", "sources": [{"title": "t", "url": u, "excerpt": "e"} for u in urls]}
        p = mock.patch.object(self.app._web.kb, "web_search", **(kw or {"return_value": found}))
        p.start()
        self.addCleanup(p.stop)

    def gate_on(self):
        self.web(enabled=True, fetch=True, auto_allow=True, citation_gate=True, allow_domains="pub.example")
        self.hits(self.page, self.other)                        # saving the settings makes a new KB Finder client

    def ask(self, *replies, message="kdump 상태 확인 방법은?", conv="c1", **body):
        job = Job("chat")
        with mock.patch.object(App, "router", lambda _self, r=Script(*replies): r):
            self.app.chat(job, {"message": message, "conv": conv, "hint": "general", **body})
        return job

    def seen(self, *replies, **kw):
        return self.ask(*replies, **kw).result["web_sources"]

    def test_an_address_nobody_gave_comes_first_even_when_the_answer_is_not_checked(self):
        s = self.seen(SEARCH, f"{self.other} 와 https://made.example/up 를 보세요.")
        self.assertTrue(s["warn"])
        self.assertTrue(s["lines"][0].startswith(config.SOURCE_MISSING), s["lines"])
        self.assertIn("https://made.example/up", s["lines"][0])
        self.assertNotIn(self.other, s["lines"][0])
        self.assertIn(config.SOURCE_SNIPPET + self.other, s["lines"])

    def test_a_page_only_seen_in_the_results_is_said_to_be_unopened(self):
        s = self.seen(SEARCH, f"자세한 내용은 {self.page} 입니다.")
        self.assertTrue(s["warn"])
        self.assertEqual(s["lines"][0], config.SOURCE_SNIPPET + self.page)
        self.assertEqual({k: s["scope"][k] for k in ("searches", "results", "opened", "failed")},
                         {"searches": 1, "results": 2, "opened": 0, "failed": 0})

    def test_the_notice_is_there_when_the_check_passed(self):
        self.gate_on()
        job = self.ask(SEARCH, f"자세한 내용은 {self.page} 입니다.", PASS, verify=True)
        self.assertEqual(job.result["verification"]["status"], "verified")
        self.assertIn(config.SOURCE_SNIPPET + self.page, job.result["web_sources"]["lines"])

    def test_when_every_cited_page_was_opened_there_is_no_warning(self):
        s = self.seen(SEARCH, self.fetch, f"crashkernel 값입니다: {self.page}")
        self.assertFalse(s["warn"])
        self.assertEqual(s["lines"], [config.SOURCE_ALL_OPENED.format(n=1),
                                      config.SCOPE.format(searches=1, bad="", results=2, opened=1, failed=0)])

    def test_a_page_that_could_not_be_read_is_not_an_opened_one(self):
        s = self.seen({"tool": "web_fetch", "args": {"url": self.gone}}, f"{self.gone} 를 보세요.")
        self.assertTrue(s["warn"])
        self.assertEqual(s["lines"][0], config.SOURCE_FAILED + self.gone)
        self.assertEqual((s["scope"]["opened"], s["scope"]["failed"]), (0, 1))

    def test_a_failed_search_and_a_call_that_sent_nothing_are_counted_as_such(self):
        self.hits(side_effect=RuntimeError("down"))
        s = self.seen(SEARCH, {"tool": "web_fetch", "args": {"url": "https://elsewhere.example/x"}}, "찾지 못했습니다.")
        self.assertEqual((s["scope"]["searches"], s["scope"]["searches_failed"], s["scope"]["not_sent"]), (1, 1, 1))
        self.assertIn("검색 1회(실패 1회)", s["lines"][-1])
        self.assertIn("보내지 않은 요청 1건", s["lines"][-1])

    def test_an_address_from_the_person_is_named_as_such_without_a_warning(self):
        s = self.seen("https://typed.example/doc 문서를 확인하세요.", message="https://typed.example/doc를 요약해줘")
        self.assertFalse(s["warn"])
        self.assertEqual(s["lines"], [config.SOURCE_MENTIONED + "https://typed.example/doc", config.SCOPE_NONE])

    def test_only_this_answers_calls_are_counted(self):
        self.ask(SEARCH, self.fetch, f"{self.page}")
        s = self.seen(f"앞에서 본 {self.page} 입니다.")
        self.assertEqual(s["lines"], [config.SOURCE_ALL_OPENED.format(n=1), config.SCOPE_NONE])
        self.assertFalse(any(s["scope"].values()))

    def test_an_answer_interrupted_by_an_approval_is_counted_from_the_question(self):
        self.ask(SEARCH, "첫 질문의 답")                                          # an earlier question: not counted
        self.app.gate.approver = lambda spec, args: "once" if spec.name == "web_search" else "pending"
        src = self.ask(SEARCH, self.fetch)
        self.assertEqual(src.status, "needs_approval")
        self.assertIsNone(src.result["web_sources"])
        job = Job("chat")
        with mock.patch.object(App, "router", lambda _self, r=Script(f"{self.page} 를 읽었습니다."): r):
            self.app.approve(job, src, {p["call_id"]: "once" for p in src.result["pending"]})
        self.assertEqual({k: job.result["web_sources"]["scope"][k] for k in ("searches", "opened")}, {"searches": 1, "opened": 1})

    def test_a_rejected_answer_does_not_say_the_same_twice_and_counts_one_address_once(self):
        self.gate_on()
        invented = "https://made.example/" + "long-part/" * 15                    # the note cuts it at 120 characters
        job = self.ask(f"{invented} 를 보세요.", f"{invented} 를 보세요.", verify=True)
        self.assertEqual(job.result["verification"]["status"], "rejected")
        self.assertIn("[검증 안 됨]", job.result["final"])
        s = job.result["web_sources"]
        self.assertEqual(s["cited"]["missing"], 1)
        self.assertEqual(s["lines"], [config.SCOPE_NONE])
        self.assertFalse(s["warn"])

    def test_a_rejection_without_the_note_still_names_the_address(self):
        job = self.ask("https://made.example/up 를 보세요.", '{"verdict": "revise", "issues": ["x"]}',
                       "https://made.example/up 를 보세요.", '{"verdict": "revise", "issues": ["x"]}', verify=True)
        self.assertNotIn("[검증 안 됨]", job.result["final"])
        self.assertTrue(job.result["web_sources"]["lines"][0].startswith(config.SOURCE_MISSING))

    def test_addresses_are_masked_shortened_and_limited(self):
        value = "hunter2" + "hunter2"
        urls = [f"https://made.example/a?password={value}", "https://made.example/" + "x" * 300] + [f"https://made.example/{i}" for i in range(5)]
        s = self.seen(" ".join(urls))
        self.assertNotIn(value, "".join(s["lines"]))
        shown = s["lines"][0][len(config.SOURCE_MISSING):]
        self.assertTrue(shown.endswith(" 외 2건"), shown)
        self.assertEqual(len(shown.split(", ")), 5)
        self.assertTrue(all(len(u) <= 120 for u in shown.removesuffix(" 외 2건").split(", ")))

    def test_the_query_is_not_shown_and_nothing_is_put_into_the_conversation(self):
        job = self.ask(SEARCH, f"{self.page}")
        text = str(job.result["web_sources"])
        self.assertNotIn("kdump", text)
        self.assertNotIn("PUBLIC-QUERY", text)
        self.assertEqual(job.result["final"], self.page)
        self.assertNotIn(config.SOURCE_SNIPPET, str(self.app.convs["c1"]))

    def test_nothing_is_shown_without_a_reason(self):
        self.assertIsNone(self.seen("그냥 답입니다."))                              # tools on, not used, no address
        self.web(enabled=False)
        self.assertIsNone(self.seen("https://made.example/up"))                    # tools off

    def test_a_team_answer_does_not_call_an_address_made_up(self):
        from lacore.team import TeamResult
        with mock.patch("lacore.webui.server.AgentTeam.run", return_value=TeamResult("https://made.example/up", "team")):
            s = self.seen(team=True)
        self.assertTrue(s["lines"][0].startswith(config.SOURCE_MISSING_TEAM), s["lines"])

    def test_the_page_draws_the_block_as_text(self):
        html = Path(config.__file__).with_name("index.html").read_text("utf-8")
        self.assertIn('r.web_sources.lines.join("\\n")', html)


class Recognised(unittest.TestCase):
    """A known address is known in the ways an answer writes it; an unknown one is not let in by them."""

    def setUp(self):
        self.web = WebTools()
        self.web._receipt(self.web._state(), "https://pub.example/page", "fetched")

    def kinds(self, text, mentioned=frozenset()):
        return {k: v for k, v in self.web.cited(text, "default", mentioned).items() if v}

    def test_what_a_sentence_sticks_to_the_end_does_not_make_it_unknown(self):
        for text in ("https://pub.example/page를 보세요", "https://pub.example/page에서", "https://pub.example/page에서는", "https://pub.example/page로",
                     "https://pub.example/page입니다", "**https://pub.example/page**", "[https://pub.example/page](https://pub.example/page)"):
            self.assertEqual(self.kinds(text), {"fetched": ["https://pub.example/page"]}, text)

    def test_an_unknown_address_stays_unknown(self):
        for text in ("https://pub.example/pages를", "https://pub.example/page/more를", "https://pub.example/한글문서",
                     "https://pub.example/page가이드", "https://pub.example/page도로", "https://pub.example/page를위한",
                     "https://pub.example/page(공식)"):
            self.assertEqual(list(self.kinds(text)), ["missing"], text)

    def test_an_address_behind_a_known_link_text_is_looked_at_by_itself(self):
        self.assertEqual(self.kinds("[https://pub.example/page](https://evil.example/x)"),
                         {"fetched": ["https://pub.example/page"], "missing": ["https://evil.example/x"]})

    def opened(self, url):
        self.web = WebTools()
        self.web._receipt(self.web._state(), url, "fetched")

    def test_a_particle_after_a_closing_mark_does_not_make_it_unknown(self):
        for text in ("[제목](https://pub.example/page)를", "**https://pub.example/page**를", "(https://pub.example/page)에서",
                     "**[제목](https://pub.example/page)**에서는", "[https://pub.example/page](https://pub.example/page)로",
                     "(pub.example/page)를", "[제목](https://pub.example/page/)를"):
            self.assertEqual(list(self.kinds(text)), ["fetched"], text)
            self.assertEqual(len(self.kinds(text)["fetched"]), 1, text)
        self.assertEqual(self.kinds("[제목](https://pub.example/page)를"), {"fetched": ["https://pub.example/page"]})

    def test_a_closing_mark_does_not_let_anything_else_through(self):
        for text in ("[제목](https://pub.example/page)가이드", "**https://pub.example/page**를위한", "[제목](https://pub.example/other)를",
                     "[제목](https://pub.example/page가이드)를", "https://pub.example/page/를", "https://pub.example/page-를"):
            self.assertEqual(list(self.kinds(text)), ["missing"], text)
        self.assertEqual(self.kinds("[https://pub.example/page](https://evil.example/x)를"),
                         {"fetched": ["https://pub.example/page"], "missing": ["https://evil.example/x)를"]})

    def test_a_bracket_that_belongs_to_the_address_stays(self):
        page = "https://pub.example/wiki/Seoul_(disambiguation)"
        self.opened(page)
        for text in (page, page + ".", page + "를", f"({page})", f"[제목]({page})", f"[제목]({page})를", f"**{page}**에서", f"[{page}]({page})"):
            self.assertEqual(self.kinds(text), {"fetched": [page]}, text)
        for text in ("https://pub.example/wiki/Seoul", "https://pub.example/wiki/Seoul_(disambiguation", "https://pub.example/wiki/Seoul_(city)"):
            self.assertEqual(self.kinds(text), {"missing": [text]}, text)
        self.assertEqual(self.kinds(page, seen_in_messages([{"role": "user", "content": f"[제목]({page})를 봐줘"}])), {"fetched": [page]})
        self.web = WebTools()
        self.assertEqual(self.kinds(page, seen_in_messages([{"role": "user", "content": f"[제목]({page})를 봐줘"}])), {"mentioned": [page]})

    def test_an_address_that_falls_apart_without_its_bracket_is_left_alone(self):
        self.assertEqual([k for k in self.kinds("https://[2001:db8::1]를 https://pub.example/page를") if k != "missing"], ["fetched"])

    def test_a_long_row_of_brackets_takes_no_time(self):
        t = time.monotonic()
        self.kinds("https://pub.example/page" + ")" * 200000)
        self.assertLess(time.monotonic() - t, 5)

    def test_a_longer_name_is_another_page(self):
        self.opened("https://pub.example/v2")
        self.assertEqual(list(self.kinds("https://pub.example/v2가이드")), ["missing"])
        for known in ("https://pub.example/wiki/서울", SEOUL):
            self.opened(known)
            self.assertEqual(list(self.kinds("https://pub.example/wiki/서울특별시")), ["missing"], known)
            for tail in ("을", "의", "과", "도", "에서는", "입니다"):
                self.assertEqual(list(self.kinds(known + tail)), ["fetched"], known + tail)
        self.opened("https://pub.example/wiki/한글로")                    # the shortest particle that leads to a known page
        self.web._receipt(self.web._state(), "https://pub.example/wiki/한글", "fetched")
        self.assertEqual(self.kinds("https://pub.example/wiki/한글로는"), {"fetched": ["https://pub.example/wiki/한글로"]})

    def test_a_korean_path_is_the_same_page_written_out_or_percent_encoded(self):
        plain = "https://pub.example/wiki/서울"
        for known, cited in ((SEOUL, plain), (plain, SEOUL), (SEOUL, SEOUL.replace("%EC", "%ec")), (SEOUL, plain + "을"),
                             (plain, SEOUL + "에서는")):
            self.opened(known)
            self.assertEqual(list(self.kinds(cited)), ["fetched"], (known, cited))
        self.opened("https://pub.example/a%2F서울")
        self.assertEqual(list(self.kinds("https://pub.example/a/서울")), ["missing"])
        self.opened("https://pub.example/wiki/%BC%AD%BF%EF")            # another encoding: not known to be the same name
        self.assertEqual(list(self.kinds(plain)), ["missing"])

    def test_what_may_be_opened_is_still_decided_by_the_exact_address(self):
        self.web._state().seen[_norm(SEOUL)] = None
        with mock.patch("lacore.webtools.netsafe.fetch", side_effect=AssertionError("must not be asked")):
            for url in ("https://pub.example/wiki/서울", SEOUL + "을"):
                with self.assertRaises(RuntimeError) as e:
                    self.web.web_fetch(url)
                self.assertIn(URL_NOT_ALLOWED, str(e.exception))

    def test_a_typed_address_is_remembered_without_its_particle_only(self):
        seen = seen_in_messages([{"role": "user", "content": "https://pub.example/a를 보고 https://pub.example/v2가이드 도"}])
        self.assertEqual(self.kinds("https://pub.example/a", seen), {"mentioned": ["https://pub.example/a"]})
        self.assertEqual(list(self.kinds("https://pub.example/v2", seen)), ["missing"])


if __name__ == "__main__":
    unittest.main()
