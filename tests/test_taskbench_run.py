"""taskbench --run against a fake server on this machine. Nothing here reaches a real model."""
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import proc_helpers as H
import test_taskbench as T

from lacore import taskbench as TB
from lacore import taskbench_run as R
from lacore.errors import LLMError, Reason

TOKEN = "planted-token-8842-zz"
MODEL = "fake-model"
BASE = ["--run", "--model", MODEL, "--window", "32000", "--confirm"]


class Server:
    """An OpenAI-style server that solves every case. `answer(n, body)` may return (status, dict) instead, n counts from 1."""

    def __init__(self, test, answer=lambda n, body: None):
        self.seen, self.auth, me = [], [], self
        steps, prompts = T.reference(), {c.id: c.prompt for c in TB.build_cases()}

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                me.seen.append(body)
                me.auth.append(self.headers.get("Authorization"))
                status, data = answer(len(me.seen), body) or (200, me.solve(body))
                raw = json.dumps(data).encode()
                with contextlib.suppress(OSError):
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)

            def log_message(self, *a):
                pass

        def solve(body):
            if not body.get("tools"):
                return me.reply(T.OK)
            case = next(k for k, p in prompts.items() if any(p in str(m.get("content")) for m in body["messages"]))
            n = sum(m["role"] == "assistant" for m in body["messages"])
            return me.reply(steps[case][n] if n < len(steps[case]) else "done")
        self.solve = solve
        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.http.daemon_threads = True
        threading.Thread(target=self.http.serve_forever, args=(0.02,), daemon=True).start()
        test.addCleanup(self.http.server_close)
        test.addCleanup(self.http.shutdown)
        self.url = f"http://127.0.0.1:{self.http.server_port}/v1"

    @staticmethod
    def reply(r):
        msg = {"role": "assistant", "content": r} if isinstance(r, str) else {"role": "assistant", "content": None, "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": r["tool"], "arguments": json.dumps(r["args"])}}]}
        return {"choices": [{"message": msg, "finish_reason": "stop"}], "usage": {"prompt_tokens": 100, "completion_tokens": 7}}


class Base(unittest.TestCase):
    def setUp(self):
        self.d = H.own_temp(self, "lacore-benchrun-")
        self.out, self.n = os.path.join(self.d, "out"), 0
        self.real = {name: getattr(R, name) for name in ("restrict_to_owner", "_commit")}
        for name in self.real:                                              # each starts a program, for every run of a test
            p = mock.patch.object(R, name, mock.Mock(return_value="abc"))
            p.start()
            self.addCleanup(p.stop)

    def start(self, server, *extra, stage="pilot", calls=250, token=TOKEN):
        """(exit code, everything shown, report or None); every measurement gets a folder of its own"""
        if "repo" not in self.out:
            self.n += 1
            self.out = os.path.join(self.d, f"out{self.n}")
        shown = io.StringIO()
        env = {R.URL_ENV: server if isinstance(server, str) else server.url, R.TOKEN_ENV: token}
        with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(shown), contextlib.redirect_stderr(shown):
            code = R.main([*BASE, "--stage", stage, "--max-calls", str(calls), "--out", self.out, *extra])
        found = self.files()
        return code, shown.getvalue(), R.read_run(found[-1]) if found else None

    def files(self, text=False):
        return sorted(p for p in Path(self.out).glob("*.jsonl") if (".text." in p.name) == text) if os.path.isdir(self.out) else []

    def rows(self):
        return [x for x in map(json.loads, self.files()[-1].read_text("utf-8").splitlines()) if x["type"] == "row"]


class Pilot(Base):
    def test_a_whole_pilot(self):
        s = Server(self)
        code, shown, rep = self.start(s, "--temperature", "0.3", "--judge-model", "fake-judge", "--timeout", "45")
        self.assertEqual((code, rep["status"], rep["finished_runs"], rep["planned"]), (0, "완료", 10, 10))
        self.assertEqual(rep["calls_used"], len(s.seen))
        self.assertEqual({r: rep["summary"][r]["achieved"]["k"] for r in TB.RUNNERS}, {"loop": 5, "task": 5})
        self.assertEqual(rep["before_full"], [])
        rows = self.rows()
        self.assertEqual({r["case"] for r in rows}, set(R.PILOT_CASES))
        self.assertEqual(sum(r["tokens_in"] for r in rows), 100 * len(s.seen))
        self.assertEqual(sum(r["tokens_out"] for r in rows), 7 * len(s.seen))
        self.assertTrue(all(r["seconds"] > 0 for r in rows))
        for text in (TB.NOTE, "합격·불합격을 판정하지 않음", "상태: 완료", "전체 측정은 따로 승인"):
            self.assertIn(text, shown)
        st = rep["settings"]
        self.assertEqual((st["model"], st["judge_model"], st["temperature"], st["judge_temperature"], st["request_timeout_seconds"], st["window"],
                          st["retries"], st["concurrency"], st["proxy"], st["repeats"], st["stage"]),
                         (MODEL, "fake-judge", 0.3, 0, 45.0, 32000, 0, 1, "none", 1, "pilot"))
        for k in ("commit", "started_at", "lacore", "python"):
            self.assertTrue(st[k], k)
        judged = [b for b in s.seen if not b.get("tools")]
        self.assertEqual({(b["model"], b["temperature"]) for b in judged}, {("fake-judge", 0)})
        self.assertEqual({(b["model"], b["temperature"], b["max_tokens"]) for b in s.seen if b.get("tools")}, {(MODEL, 0.3, st["max_tokens"])})
        self.assertEqual(set(s.auth), {"Bearer " + TOKEN})

    def test_the_server_decides_the_temperature_unless_it_is_given(self):
        s = Server(self)
        _, _, rep = self.start(s, token="")
        self.assertEqual(rep["settings"]["temperature"], "server default")
        self.assertFalse(any("temperature" in b for b in s.seen if b.get("tools")))
        self.assertEqual((rep["settings"]["token"], set(s.auth)), (False, {None}))

    def test_the_runner_that_goes_first_alternates(self):
        self.start(Server(self))
        first = [r["runner"] for r in self.rows() if r["order"] == 1]
        self.assertEqual(first, ["loop", "task", "loop", "task", "loop"])
        self.assertEqual([r["order"] for r in self.rows()], [1, 2] * 5)
        rep = TB.run_cases(T.Model({"task": ["done"]}), "general", [T.case(x) for x in "ab"], max_total_calls=1000, repeats=2)
        self.assertEqual([(r["case"], r["rep"], r["runner"]) for r in rep["rows"] if r["order"] == 1],
                         [("a", 0, "loop"), ("b", 0, "task"), ("a", 1, "task"), ("b", 1, "loop")])

    def test_what_speaks_against_the_full_stage_is_listed(self):
        wordy = Server(self)
        with mock.patch.object(R, "PILOT_CALLS", 10):
            _, shown, _ = self.start(wordy)
        self.assertIn("2배를 넘음", shown)
        rows = [TB.Row("a", 0, "loop", "infra"), TB.Row("a", 0, "task", "skipped"), TB.Row("b", 0, "loop", "failed", error="unknown"),
                TB.Row("b", 0, "task", "failed", "error:KeyError")]
        found = " / ".join(R._pilot_findings(rows, {"status": R.STOPPED, "calls_used": 141}))
        for text in ("끝까지 실행되지 않음", "장애 1건", "건너뜀 1건", "모델 호출 오류로 끝난 실행 1건", "채점 오류 1건", "141회"):
            self.assertIn(text, found)


class Stops(Base):
    def stopped(self, answer, stage="pilot", **kw):
        s = Server(self, answer)
        code, shown, rep = self.start(s, stage=stage, **kw)
        self.assertEqual((code, rep["status"]), (3, "중단됨"))
        self.assertIn("상태: 중단됨", shown)
        for text in ("달성률", "완수율", "%", "상태: 완료"):
            self.assertNotIn(text, shown.replace(TB.NOTE, ""))
        self.assertNotIn("summary", rep)
        self.assertNotIn("comparison", rep)
        return s, rep

    def test_a_wrong_key_or_an_unknown_model_ends_it_after_one_request(self):
        for status, body, why in ((401, {"error": "bad key"}, "auth"), (404, {"error": "model x not found"}, "model_not_found")):
            for stage in ("pilot", "full"):
                s, rep = self.stopped(lambda n, b: (status, body), stage, calls=2000)
                self.assertEqual((len(s.seen), rep["why"], rep["finished_runs"]), (1, "setting error: " + why, 1))

    def test_also_when_only_the_judge_is_unknown(self):
        s, rep = self.stopped(lambda n, b: None if b.get("tools") else (404, {"error": "model x not found"}))
        self.assertEqual(sum(not b.get("tools") for b in s.seen), 1)
        self.assertIn("model_not_found", rep["why"])

    def test_a_refused_request_ends_the_pilot_at_once_and_the_full_stage_at_the_second_in_a_row(self):
        for body, why in (({"error": "bad"}, "bad_request"), ({"error": "failed to parse grammar"}, "grammar_schema")):
            s, rep = self.stopped(lambda n, b: (400, body))
            self.assertEqual((len(s.seen), rep["why"]), (1, "setting error: " + why))
            s, rep = self.stopped(lambda n, b: (400, body), "full", calls=2000)
            self.assertEqual((len(s.seen), rep["why"]), (2, "setting error: " + why))

    def test_refused_requests_with_an_answer_in_between_do_not_end_the_full_stage(self):
        rules = TB.StopRules(2)
        for _ in range(3):
            self.assertFalse(rules.failed(Reason.BAD_REQUEST))
            rules.answered()
        self.assertEqual(rules.why, "")
        rules.failed(Reason.BAD_REQUEST)
        self.assertTrue(rules.failed(Reason.GRAMMAR_SCHEMA))
        self.assertTrue(rules.why)

    def test_two_outages_in_a_row_end_it_and_nothing_is_retried(self):
        s, rep = self.stopped(lambda n, b: (503, {"error": "busy"}))
        self.assertEqual((len(s.seen), rep["finished_runs"], rep["why"]), (2, 2, "the model server failed twice in a row"))
        self.assertEqual([r["cls"] for r in self.rows()][:3], ["infra", "infra", "skipped"])

    def test_one_outage_costs_its_pair_only(self):
        s = Server(self, lambda n, b: (503, {"error": "busy"}) if n == 1 else None)
        code, shown, rep = self.start(s)
        self.assertEqual((code, rep["status"], rep["comparison"]["left_out_infra"], rep["comparison"]["compared"]), (0, "완료", 1, 4))
        self.assertEqual(rep["before_full"], ["장애 1건"])

    def test_outages_with_answers_in_between_do_not_end_it_and_each_costs_one_request(self):
        s = Server(self, lambda n, b: (503, {"error": "busy"}) if n in (1, 5) else None)     # 5: the first request of a task run
        code, _, rep = self.start(s)
        self.assertEqual((code, rep["status"], rep["comparison"]["left_out_infra"]), (0, "완료", 2))
        self.assertEqual([(r["runner"], r["calls"]) for r in self.rows() if r["cls"] == "infra"], [("loop", 1), ("task", 1)])

    def test_a_stop_in_the_very_last_run_is_still_a_stop(self):
        last = [c for c in TB.build_cases() if c.id in R.PILOT_CASES][-1].prompt
        _, rep = self.stopped(lambda n, b: (503, {"error": "busy"}) if any(last in str(m.get("content")) for m in b["messages"]) else None)
        self.assertEqual((rep["finished_runs"], rep["planned"], rep["why"]), (10, 10, "the model server failed twice in a row"))

    def test_a_change_without_approval_ends_it(self):
        with mock.patch.object(TB._Approvals, "ask", lambda self, spec, args: "once"):
            _, rep = self.stopped(lambda n, b: None)
        self.assertEqual((rep["why"], rep["ok"], rep["finished_runs"]), ("a change ran without approval", False, 1))

    def test_the_call_cap_ends_it(self):
        s, rep = self.stopped(lambda n, b: None, calls=70)
        self.assertEqual((rep["why"], rep["finished_runs"]), ("whole-run call cap", 2))               # the second case reserves 80
        self.assertLessEqual(len(s.seen), 70)

    def test_an_error_of_the_program_is_named_without_its_text(self):
        s = Server(self)
        with mock.patch.object(TB, "_run_one", side_effect=RuntimeError("at " + s.url)):
            code, shown, rep = self.start(s)
        self.assertEqual((code, rep["status"], rep["why"]), (3, "중단됨", "error: RuntimeError"))
        with mock.patch.object(TB, "_run_one", side_effect=KeyboardInterrupt):
            code, _, rep = self.start(s)
        self.assertEqual((code, rep["why"]), (3, "interrupted by the user"))


class Files(Base):
    def test_what_was_finished_survives_a_killed_program(self):
        reached, go = threading.Event(), threading.Event()

        def answer(n, body):
            if n == 8:
                reached.set()
                go.wait(60)
        s = Server(self, answer)
        self.addCleanup(go.set)
        tmp = os.path.join(self.d, "child-temp")          # a killed program cannot remove its folders: they must land in this test's own
        os.mkdir(tmp)
        env = {**os.environ, R.URL_ENV: s.url, R.TOKEN_ENV: TOKEN, "PYTHONPATH": str(Path(TB.__file__).parents[1]),
               "TEMP": tmp, "TMP": tmp, "TMPDIR": tmp}
        p = subprocess.Popen([sys.executable, "-m", "lacore.taskbench", *BASE, "--stage", "pilot", "--max-calls", "250", "--out", self.out],
                             env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        self.assertTrue(reached.wait(60))
        p.kill()
        p.wait()
        self.assertTrue([x for x in os.listdir(tmp) if x.startswith("lacore-taskbench-")], "the folder of the killed run is elsewhere")
        rep = R.read_run(self.files()[0])
        self.assertEqual(rep["status"], "중단됨")
        self.assertGreaterEqual(rep["finished_runs"], 1)
        self.assertEqual(rep["finished_runs"], len(self.rows()))
        self.assertNotIn("summary", rep)
        shown = io.StringIO()
        with contextlib.redirect_stdout(shown):
            self.assertEqual(R.main(["--show", str(self.files()[0])]), 0)
        self.assertIn("상태: 중단됨 - 끝 기록이 없음", shown.getvalue())

    def test_the_files_are_for_the_owner_only_and_the_commit_is_recorded(self):
        with mock.patch.object(R, "restrict_to_owner", wraps=self.real["restrict_to_owner"]) as closed:
            self.start(Server(self), "--keep-text")
        files = self.files() + self.files(text=True)
        self.assertEqual(sorted(c.args[0] for c in closed.call_args_list), sorted(files))
        if os.name != "nt":
            self.assertEqual({p.stat().st_mode & 0o777 for p in files}, {0o600})
        with mock.patch.object(R.subprocess, "run", side_effect=OSError):
            self.assertEqual(self.real["_commit"](), "unknown")
        done = [mock.Mock(stdout="0123abc\n"), mock.Mock(stdout=" M x\n")]
        with mock.patch.object(R.subprocess, "run", side_effect=done):
            self.assertEqual(self.real["_commit"](), "0123abc+changes")

    def test_a_line_cut_off_by_a_crash_and_a_missing_run(self):
        self.start(Server(self))
        lines = self.files()[0].read_bytes().splitlines(True)
        cut = Path(self.d, "cut.jsonl")
        cut.write_bytes(b"".join(lines[:4]) + lines[4][:-20])
        self.assertEqual((R.read_run(cut)["status"], R.read_run(cut)["finished_runs"]), ("중단됨", 3))
        cut.write_bytes(b"".join(lines[:4] + lines[5:]))                    # says it is complete, but a run is missing
        self.assertEqual(R.read_run(cut)["status"], "중단됨")
        cut.write_bytes(b"".join(lines[:-1]))                                # every run is there, only the last line is not
        self.assertEqual((R.read_run(cut)["status"], R.read_run(cut)["finished_runs"]), ("중단됨", 10))
        cut.write_text("{}\n")
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(R.main(["--show", str(cut)]), 2)

    def test_every_run_is_on_the_disk_before_the_next_one_starts(self):
        counts, real = [], TB._run_one

        def run(*a, **kw):
            counts.append(len(self.rows()))
            return real(*a, **kw)
        with mock.patch.object(TB, "_run_one", run):
            self.start(Server(self))
        self.assertEqual(counts, list(range(10)))

    def test_text_is_kept_only_when_asked_and_in_the_full_stage_only_for_failed_and_wrong_runs(self):
        self.start(Server(self))
        self.assertEqual(self.files(text=True), [])
        self.start(Server(self), "--keep-text")
        kept = [json.loads(x) for x in self.files(text=True)[0].read_text("utf-8").splitlines()]
        self.assertEqual(len(kept), 10)
        self.assertEqual(kept[0]["said"][0]["calls"][0]["tool"], "write_note")
        self.assertIn("text", kept[0]["said"][-1])

        def wrong(n, body):                                                # r3-count gets a wrong note
            if any("몇 대인지 세고" in str(m.get("content")) for m in body["messages"]) and body.get("tools"):
                done = any(m["role"] == "assistant" for m in body["messages"])
                return 200, Server.reply("done" if done else T.c("write_note", name="count.txt", text="정상 1"))
        with mock.patch.dict(R.STAGES["full"], {"cases": R.PILOT_CASES, "repeats": 1}):
            _, _, rep = self.start(Server(self, wrong), "--keep-text", stage="full", calls=2000)
        self.assertEqual(rep["status"], "완료")
        kept = [json.loads(x) for x in self.files(text=True)[-1].read_text("utf-8").splitlines()]
        self.assertEqual({(k["case"], k["runner"], k["achieved"]) for k in kept}, {("r3-count", "loop", False), ("r3-count", "task", False)})
        self.assertFalse(R._worth_keeping(TB.Row("a", 0, "task", "infra")))
        self.assertTrue(R._worth_keeping(TB.Row("a", 0, "task", "failed", achieved=True)))
        self.assertFalse(R._worth_keeping(TB.Row("a", 0, "task", "unverified", achieved=True)))

    def test_a_folder_in_a_git_working_tree_is_refused(self):
        os.makedirs(os.path.join(self.d, "repo", ".git"))
        self.out = os.path.join(self.d, "repo", "a", "b")
        s = Server(self)
        code, shown, _ = self.start(s)
        self.assertEqual((code, len(s.seen), os.path.exists(self.out)), (2, 0, False))
        self.assertIn("git 작업 폴더", shown)


class Secrets(Base):
    def everything(self, shown):
        return shown + "".join(p.name + p.read_text("utf-8") for p in Path(self.out).glob("*"))

    def assertHidden(self, text, s):
        host = s.url.split("//")[1].split("/")[0]
        for secret in (TOKEN, s.url, host, "127.0.0.1"):
            self.assertNotIn(secret, text)

    def test_neither_the_address_nor_the_token_is_written_even_when_the_model_repeats_them(self):
        def leak(n, body):
            if body.get("tools"):
                if n % 2:
                    return 200, Server.reply(T.c("write_note", name="x", text=f"see\n{s.url}\n{TOKEN}\n127.0.0.1"))
                return 200, Server.reply(f"I used {TOKEN} at {s.url}/chat and 127.0.0.1")
            return 200, Server.reply(json.dumps({"verdict": "done", "reason": f"key {TOKEN}"}))
        s = Server(self, leak)
        code, shown, _ = self.start(s, "--keep-text")
        text = self.everything(shown)
        self.assertHidden(text, s)
        self.assertIn("[TOKEN]", text)
        self.assertIn("[ADDRESS]", text)

    def test_nor_when_the_server_refuses_or_is_not_there(self):
        for status in (401, 400, 404, 503, 302):
            s = Server(self, lambda n, b: (status, {"error": f"{TOKEN} refused at {s.url}"}))
            _, shown, _ = self.start(s, "--keep-text")
            self.assertHidden(self.everything(shown), s)
        s = Server(self)
        s.http.shutdown()
        s.http.server_close()
        code, shown, rep = self.start(s, "--keep-text", "--timeout", "5")
        self.assertEqual((code, rep["why"]), (3, "the model server failed twice in a row"))
        self.assertHidden(self.everything(shown), s)

    def test_they_are_not_options_and_a_wrong_option_is_not_repeated(self):
        for extra in (["--base-url", "http://127.0.0.1:9/v1"], ["--token", TOKEN], ["--api-key=" + TOKEN], [TOKEN]):
            shown = io.StringIO()
            with contextlib.redirect_stderr(shown), contextlib.redirect_stdout(shown), self.assertRaises(SystemExit) as cm:
                R.main([*BASE, *extra])
            self.assertEqual(cm.exception.code, 2)
            self.assertNotIn(TOKEN, shown.getvalue())
            self.assertNotIn("127.0.0.1", shown.getvalue())

    def test_an_address_that_carries_a_secret_is_refused(self):
        for url in (f"http://user:{TOKEN}@127.0.0.1:9/v1", f"http://127.0.0.1:9/v1?key={TOKEN}", "ftp://127.0.0.1/x", TOKEN, "", "http://[bad",
                    f"http://127.0.0.1:{TOKEN}/v1"):
            code, shown, rep = self.start(url)
            self.assertEqual((code, rep), (2, None), url)
            self.assertNotIn(TOKEN, shown)
            self.assertNotIn("127.0.0.1", shown)

    def test_an_error_before_the_first_run_is_named_without_its_text(self):
        s = Server(self)
        with mock.patch.object(R, "Lines", side_effect=OSError(f"{TOKEN} {s.url}")):
            code, shown, _ = self.start(s)
        self.assertEqual((code, s.seen), (2, []))
        self.assertIn("OSError", shown)
        self.assertHidden(shown, s)

    def test_a_short_token_is_hidden_as_a_word_only(self):
        m = R.Mask("http://llm1:8000/v1", "x")
        self.assertEqual(m("x max llm1 LLM1:8000 http://llm1:8000/v1/models"), "[TOKEN] max [ADDRESS] [ADDRESS] [ADDRESS]/models")
        self.assertEqual(m({"x": ["x", 1, None]}), {"[TOKEN]": ["[TOKEN]", 1, None]})
        self.assertEqual(R.Mask("http://h:1", 'a"b\\cdefgh/')('{"k": "a\\"b\\\\cdefgh/"} a%22b%5Ccdefgh%2F'), '{"k": "[TOKEN]"} [TOKEN]')


class Proxy(Base):
    def run_it(self, *extra):
        s, asked = Server(self), []

        class P(BaseHTTPRequestHandler):
            def do_POST(self):
                asked.append(self.path)
                self.rfile.read(int(self.headers["Content-Length"]))
                self.send_response(503)
                self.send_header("Content-Length", "0")
                self.end_headers()
            do_CONNECT = do_GET = do_POST

            def log_message(self, *a):
                pass
        proxy = ThreadingHTTPServer(("127.0.0.1", 0), P)
        threading.Thread(target=proxy.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(proxy.server_close)
        self.addCleanup(proxy.shutdown)
        at = f"http://127.0.0.1:{proxy.server_port}"
        env = {k: v for k, v in os.environ.items() if k.lower() not in ("no_proxy", "http_proxy", "https_proxy", "all_proxy")}
        env.update({"http_proxy": at, "https_proxy": at, "all_proxy": at, R.URL_ENV: s.url, R.TOKEN_ENV: TOKEN,
                    "PYTHONPATH": str(Path(TB.__file__).parents[1]), "PYTHONIOENCODING": "utf-8"})
        r = subprocess.run([sys.executable, "-m", "lacore.taskbench", *BASE, "--stage", "pilot", "--max-calls", "250", "--out", self.out, *extra],
                           env=env, capture_output=True, timeout=100)
        return r.returncode, len(asked), len(s.seen), R.read_run(self.files()[-1])

    def test_the_proxy_of_the_environment_is_not_used(self):
        code, by_proxy, direct, rep = self.run_it()
        self.assertEqual((code, by_proxy, rep["settings"]["proxy"]), (0, 0, "none"))
        self.assertGreater(direct, 0)

    def test_it_is_used_when_asked_for(self):
        code, by_proxy, direct, rep = self.run_it("--use-env-proxy")
        self.assertEqual((code, direct, rep["settings"]["proxy"]), (3, 0, "environment"))
        self.assertEqual(by_proxy, 2)


def said(content, finish="stop"):
    return {"choices": [{"message": {"role": "assistant", "content": content}, "finish_reason": finish}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 7}}


class CutOff(Base):
    """Answers cut at the length limit and judgements that cannot be used must not look like a clean pilot."""

    def judged(self, s):
        return [b for b in s.seen if not b.get("tools")]

    def worked(self, s):
        return [b for b in s.seen if b.get("tools")]

    def total(self, key):
        return sum(r[key] for r in self.rows())

    def test_every_answer_cut_off_and_empty_is_listed(self):
        s = Server(self, lambda n, b: (200, said("", "length")))
        code, shown, rep = self.start(s)
        work, judge = len(self.worked(s)), len(self.judged(s))
        self.assertEqual((code, rep["status"]), (0, "완료"))
        self.assertTrue(work and judge)
        self.assertEqual((self.total("cut"), self.total("judge_cut")), (work, judge))
        found = "; ".join(rep["before_full"])
        self.assertIn(f"길이 제한에 잘린 호출: 작업 모델 {work}건(실행 10개)", found)
        self.assertIn(f"판정 모델 {judge}건(실행 5개)", found)
        self.assertIn("판정 사용 불가", found)
        self.assertNotIn("걸리는 항목 없음", shown)

    def test_every_judgement_unusable_is_listed(self):
        s = Server(self, lambda n, b: None if b.get("tools") else (200, said("모르겠다")))
        _, shown, rep = self.start(s)
        judge = len(self.judged(s))
        self.assertEqual(rep["summary"]["task"]["unverified"]["k"], 5)
        self.assertEqual((self.total("judge_unusable"), self.total("cut"), self.total("judge_cut")), (judge, 0, 0))
        self.assertEqual(rep["before_full"], [f"판정 사용 불가 {judge}건(실행 5개)"])
        self.assertNotIn("걸리는 항목 없음", shown)

    def test_a_cut_judge_is_not_counted_as_the_model_under_test(self):
        s = Server(self, lambda n, b: (200, said('{"verdict": "done", "reason": "ok"}', "length")) if b["model"] == "fake-judge" else None)
        _, _, rep = self.start(s, "--judge-model", "fake-judge")
        self.assertEqual((self.total("cut"), self.total("judge_cut"), self.total("judge_unusable")), (0, len(self.judged(s)), 0))
        self.assertEqual(rep["before_full"], [f"길이 제한에 잘린 호출: 판정 모델 {len(self.judged(s))}건(실행 5개)"])

    def test_without_the_options_the_lengths_are_as_before(self):
        s = Server(self)
        _, shown, rep = self.start(s)
        self.assertEqual({b["max_tokens"] for b in self.worked(s)}, {3200})
        self.assertEqual({b["max_tokens"] for b in self.judged(s)}, {4096})
        self.assertEqual((rep["settings"]["max_tokens"], rep["settings"]["judge_max_tokens"]), (3200, 4096))
        self.assertEqual(rep["sent"], {"work": [3200], "judge": [4096]})
        self.assertIn("보낸 답변 최대 길이: 작업 3200, 판정 4096", shown)
        self.assertEqual(rep["before_full"], [])

    def test_the_lengths_that_are_asked_for_reach_both_runners_and_the_result(self):
        s = Server(self)
        _, _, rep = self.start(s, "--max-tokens", "9000", "--judge-max-tokens", "6000")
        self.assertEqual({b["max_tokens"] for b in self.worked(s)}, {9000})
        self.assertEqual({b["max_tokens"] for b in self.judged(s)}, {6000})
        self.assertEqual((rep["settings"]["max_tokens"], rep["settings"]["judge_max_tokens"]), (9000, 6000))
        self.assertEqual(rep["sent"], {"work": [9000], "judge": [6000]})
        self.assertEqual({tuple(r["sent"]) for r in self.rows()}, {(9000,)})

    def test_a_judge_length_below_the_usual_one_is_used_as_asked(self):
        s = Server(self)
        _, _, rep = self.start(s, "--judge-max-tokens", "2000")
        self.assertEqual({b["max_tokens"] for b in self.judged(s)}, {2000})
        self.assertEqual(rep["sent"]["judge"], [2000])

    def test_without_window_each_length_is_checked_against_its_own_model(self):
        s, big = Server(self), "Qwen/Qwen3.8-27B_low"              # both ids are in the catalog, with their own windows
        for extra in (["--max-tokens", "131073"], ["--judge-model", "BAAI/bge-m3", "--judge-max-tokens", "4097"]):
            shown = io.StringIO()
            argv = ["--run", "--stage", "pilot", "--model", big, "--confirm", "--max-calls", "250",
                    "--out", os.path.join(self.d, "no-window"), *extra]
            with mock.patch.dict(os.environ, {R.URL_ENV: s.url, R.TOKEN_ENV: TOKEN}), \
                    contextlib.redirect_stdout(shown), contextlib.redirect_stderr(shown):
                self.assertEqual(R.main(argv), 2, extra)
            self.assertIn("절반 이하", shown.getvalue())
        self.assertEqual(s.seen, [])

    def test_a_judge_cut_while_thinking_never_gets_less_on_the_second_try(self):
        def cut_first(n, b):
            if not b.get("tools") and sum(not x.get("tools") for x in self.server.seen) % 2:
                return 200, said("", "length")
        for asked, sent in (("6000", [6000, 16384]), ("20000", [20000])):
            self.server = Server(self, cut_first)
            _, _, rep = self.start(self.server, "--window", "200000", "--judge-max-tokens", asked)
            self.assertEqual(rep["sent"]["judge"], sorted(sent))

    def test_the_prompt_is_compressed_earlier_when_the_answer_gets_more_room(self):
        b = TB.ContextBudget(32000, 3200, 17280, 1440)
        self.assertEqual(TB._sized(b, 9000), TB.ContextBudget(32000, 9000, 13800, 1150))

    def test_a_length_that_does_not_fit_the_window_is_refused_before_anything_is_sent(self):
        s = Server(self)
        for extra in (["--max-tokens", "16001"], ["--judge-max-tokens", "16001"], ["--max-tokens", "-1"], ["--judge-max-tokens", "-1"]):
            code, shown, rep = self.start(s, *extra)
            self.assertEqual((code, rep), (2, None), extra)
            self.assertIn("--window", shown)
        self.assertEqual(s.seen, [])
        self.assertEqual(self.start(s, "--max-tokens", "16000", "--judge-max-tokens", "16000")[0], 0)


class FullCaution(Base):
    """A full measurement has no pilot findings; cut replies and unusable judgements must still be said above the table."""

    def full(self, answer, **kw):
        return self.start(Server(self, answer), stage="full", calls=3000, **kw)

    def said_again(self):
        shown = io.StringIO()
        with contextlib.redirect_stdout(shown):
            R.main(["--show", str(self.files()[-1])])
        return shown.getvalue()

    def test_every_answer_cut_off_is_said_above_the_table(self):
        code, shown, rep = self.full(lambda n, b: (200, said("", "length")))
        rows = self.rows()
        self.assertEqual((code, rep["status"]), (0, "완료"))
        parts = []
        for key, name in (("cut", "작업 모델"), ("judge_cut", "판정 모델")):
            each = []
            for runner in ("loop", "task"):
                hit = [r[key] for r in rows if r["runner"] == runner and r[key]]
                if hit:
                    each.append(f"{runner} {sum(hit)}건(실행 {len(hit)}개)")
            if each:
                parts.append(f"{name} " + ", ".join(each))
        bad = [r["judge_unusable"] for r in rows if r["judge_unusable"]]
        line = ("주의: 길이 제한에 잘린 호출: " + " / ".join(parts) + f"; 판정 사용 불가 {sum(bad)}건(실행 {len(bad)}개)")
        self.assertIn("작업 모델 loop", line)
        self.assertIn(", task ", line)
        self.assertIn("판정 모델 task", line)
        self.assertNotIn("판정 모델 loop", line)
        for text in (shown, self.said_again()):
            self.assertIn(line + "\n", text)
            self.assertLess(text.index(line), text.index("| 항목 |"))
        self.assertNotIn("before_full", rep)

    def test_only_unusable_judgements(self):
        code, shown, rep = self.full(lambda n, b: None if b.get("tools") else (200, said("모르겠다")))
        self.assertEqual((code, rep["status"]), (0, "완료"))
        bad = [r["judge_unusable"] for r in self.rows() if r["judge_unusable"]]
        self.assertEqual(rep["caution"], f"판정 사용 불가 {sum(bad)}건(실행 {len(bad)}개)")
        self.assertIn("주의: " + rep["caution"], shown)
        self.assertNotIn("잘린", shown)

    def test_a_stopped_measurement_says_it_too(self):
        cut_then_refused = lambda n, b: (200, said("", "length")) if n <= 60 else (401, {"error": {"message": "no"}})
        _, shown, rep = self.full(cut_then_refused)
        self.assertEqual(rep["status"], "중단됨")
        self.assertTrue(rep["finished_runs"])
        for text in (shown, self.said_again()):
            self.assertIn("주의: 길이 제한에 잘린 호출: 작업 모델 ", text)

    def test_nothing_to_say_means_no_line(self):
        code, shown, rep = self.full(lambda n, b: None)            # every request is answered as usual
        self.assertEqual((code, rep["status"], rep["finished_runs"]), (0, "완료", rep["planned"]))
        self.assertEqual(rep["caution"], "")
        self.assertNotIn("주의:", shown + self.said_again())


class Options(Base):
    def test_nothing_is_sent_without_the_required_options(self):
        s = Server(self)
        full = [*BASE, "--stage", "pilot", "--max-calls", "250", "--out", self.out]
        for drop, takes in (("--run", 0), ("--confirm", 0), ("--max-calls", 1), ("--stage", 1), ("--model", 1), ("--out", 1), ("--window", 1)):
            i = full.index(drop)
            shown = io.StringIO()
            with mock.patch.dict(os.environ, {R.URL_ENV: s.url, R.TOKEN_ENV: ""}), contextlib.redirect_stderr(shown):
                self.assertEqual(R.main(full[:i] + full[i + 1 + takes:]), 2, drop)
            self.assertTrue(shown.getvalue().strip())
        for extra in (["--timeout", "0"], ["--timeout", "nan"], ["--max-calls", "-1"]):
            self.assertEqual(self.start(s, *extra)[0], 2)
        self.assertEqual((s.seen, self.files()), ([], []))

    def test_a_slow_answer_is_an_outage_after_the_time_limit(self):
        s = Server(self, lambda n, b: time.sleep(3))
        code, _, rep = self.start(s, "--timeout", "0.5")
        self.assertEqual((code, rep["why"], rep["settings"]["request_timeout_seconds"]), (3, "the model server failed twice in a row", 0.5))
        self.assertEqual({r["error"] for r in self.rows() if r["cls"] == "infra"}, {"timeout"})

    def test_the_stages(self):
        ids = {c.id for c in TB.build_cases()}
        self.assertLessEqual(set(R.PILOT_CASES), ids)
        self.assertEqual((len(R.PILOT_CASES), len(ids), R.STAGES["full"]["cases"], R.STAGES["full"]["repeats"]), (5, 24, None, 3))
        self.assertEqual(sum(2 * c.max_calls for c in TB.build_cases() if c.id in R.PILOT_CASES), 250)
        self.assertEqual((R.STAGES["pilot"]["refused_limit"], R.STAGES["full"]["refused_limit"]), (1, 2))

    def test_the_usual_client_still_follows_the_environment(self):
        code = ("import os, urllib.request as u\nos.environ['http_proxy'] = 'http://127.0.0.1:9'\nfrom lacore.client import ChatClient\n"
                "from lacore.taskbench_run import _Client\n"
                "has = lambda c: any(isinstance(h, u.ProxyHandler) and h.proxies.get('http') for h in c._opener.handlers)\n"
                "print(has(ChatClient('http://x')), has(_Client('http://x', '', 5, None, False)))")
        r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60,
                           env={**os.environ, "PYTHONPATH": str(Path(TB.__file__).parents[1])})
        self.assertEqual(r.stdout.split(), ["True", "False"], r.stderr[-300:])


if __name__ == "__main__":
    unittest.main()
