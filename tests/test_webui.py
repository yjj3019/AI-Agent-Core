"""The test console end to end over real HTTP, against the FAKE dev server (plumbing only, not model quality)."""
import json
import os
import sys
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from lacore import devserver
from lacore.webui.server import App, serve

HERE = Path(__file__).parent


class Console(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fake = devserver.serve(0)
        cls.app = App()
        cls.srv = serve(cls.app, 0)
        cls.base = f"http://127.0.0.1:{cls.srv.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.app.close()
        cls.srv.shutdown()
        cls.srv.server_close()
        cls.fake.shutdown()
        cls.fake.server_close()

    def call(self, path, body=None, token=True, host=None):
        h = {"Content-Type": "application/json"}
        if token:
            h["X-Lacore-Token"] = self.app.token
        if host:
            h["Host"] = host
        req = urllib.request.Request(self.base + path, headers=h,
                                     data=None if body is None else json.dumps(body).encode(),
                                     method="GET" if body is None else "POST")
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.status, json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            try:
                return e.code, json.loads(e.read() or b"{}")
            finally:
                e.close()

    def test_a_non_ascii_token_header_is_a_401_not_a_crash(self):
        import http.client
        c = http.client.HTTPConnection("127.0.0.1", self.srv.server_port, timeout=10)
        c.putrequest("GET", "/api/state")
        c.putheader("X-Lacore-Token", "caf" + chr(0xe9))
        c.endheaders()
        self.assertEqual(c.getresponse().status, 401)
        c.close()

    def wait(self, job, until=("done", "error", "needs_approval"), limit=60):
        t0 = time.time()
        while time.time() - t0 < limit:
            _, j = self.call(f"/api/job?id={job}&since=0")
            if j["status"] in until:
                return j
            time.sleep(0.1)
        self.fail("job did not finish")

    def connect(self):
        s, r = self.call("/api/connect", {"base_url": f"http://127.0.0.1:{self.fake.server_port}/v1"})
        self.assertEqual(s, 200)
        return r

    def test_security_guards(self):
        self.assertEqual(self.call("/api/state", token=False)[0], 401)
        self.assertEqual(self.call("/api/connect", {"base_url": "http://x"}, token=False)[0], 401)
        self.assertEqual(self.call("/api/state", host="evil.example.com")[0], 403)
        s, _ = self.call("/api/connect", {"base_url": "file:///etc/passwd"})
        self.assertEqual(s, 400)
        with urllib.request.urlopen(self.base + "/", timeout=10) as r:        # the page itself carries no token
            html = r.read().decode()
        self.assertNotIn(self.app.token, html)

    def test_connect_marks_fake_server_and_never_returns_the_key(self):
        s, r = self.call("/api/connect", {"base_url": f"http://127.0.0.1:{self.fake.server_port}/v1",
                                          "api_key": "sk-topsecretvalue123456"})
        self.assertTrue(r["ok"] and r["fake"])
        self.assertNotIn("topsecret", json.dumps(self.call("/api/state")[1]) + json.dumps(self.call("/api/report")[1]))

    def test_accept_job_runs_and_is_flagged_fake(self):
        self.connect()
        _, j = self.call("/api/accept", {"models": ["Qwen/Qwen3.8-27B_low"],
                                         "checks": ["models", "chat", "korean", "stream", "tools_text", "embed"],
                                         "timeout": 30})
        res = self.wait(j["job"])["result"]
        self.assertTrue(res["fake_server"])
        self.assertEqual(res["summary"]["fail"] + res["summary"]["error"], 0, res["results"])
        self.assertIn("NOT a validation", res["note"])

    def test_chat_tool_call_and_approval_flow(self):
        self.connect()
        _, j = self.call("/api/chat", {"message": "1234 와 4321 을 add 해줘"})
        r = self.wait(j["job"])["result"]
        self.assertEqual(r["stop_reason"], "done", r)
        self.assertIn("5555", r["final"])
        self.assertTrue(any(t["kind"] == "call" and t["name"] == "add_numbers" for t in r["trace"]))
        # a write tool needs a human decision
        _, j = self.call("/api/chat", {"message": "note 남겨줘: 내일 점검", "conv": "c2", "verify": True})
        first = self.wait(j["job"])
        self.assertEqual(first["status"], "needs_approval")
        pend = first["result"]["pending"]
        self.assertEqual(pend[0]["tool"], "write_note")
        self.assertEqual(self.app.notes, [])
        _, j2 = self.call("/api/approve", {"job": j["job"], "decisions": {pend[0]["call_id"]: "once"}})
        done = self.wait(j2["job"])
        self.assertEqual(done["status"], "done", done)
        self.assertIsNotNone(done["result"]["verification"], done)          # asked before the pause, checked after it
        self.assertEqual(len(self.app.notes), 1)
        ev = self.call("/api/audit")[1]["events"]
        self.assertTrue(any(e["tool"] == "write_note" and e["decision"] == "allow" for e in ev))

    def test_denied_write_does_not_run(self):
        self.connect()
        before = len(self.app.notes)
        _, j = self.call("/api/chat", {"message": "note 남겨줘: 거부될 메모", "conv": "c3"})
        first = self.wait(j["job"])
        pend = first["result"]["pending"]
        _, j2 = self.call("/api/approve", {"job": j["job"], "decisions": {pend[0]["call_id"]: "deny"}})
        self.wait(j2["job"])
        self.assertEqual(len(self.app.notes), before)

    def test_difficulty_and_calibration_endpoints(self):
        s, r = self.call("/api/difficulty", {"text": "이 문장을 번역해줘"})
        self.assertEqual(r["tier"], "fast")
        s, r = self.call("/api/calibrate", {})
        self.assertEqual(r["all"]["n"], 64)
        self.assertGreaterEqual(r["test"]["within_one"], 0.85)

    def test_mcp_add_list_and_direct_call_only_for_read_tools(self):
        s, r = self.call("/api/mcp/add", {"name": "stub", "trust_annotations": True, "command": f'"{sys.executable}" -I "{HERE / "mcp_stub_stdio.py"}"'})
        self.assertEqual(s, 200, r)
        self.assertTrue(any(a.endswith("get_page") for a in r["added"]), r)
        tools = {t["name"]: t for t in self.call("/api/tools")[1]["tools"]}
        read = next(n for n in tools if n.endswith("get_page"))
        s, out = self.call("/api/mcp/call", {"tool": read, "args": {"id": "7"}})
        self.assertTrue(out["ok"] and "page 7" in out["content"])
        s, out = self.call("/api/mcp/call", {"tool": "write_note", "args": {"text": "x"}})
        self.assertEqual(s, 400)

    def test_probe_job_and_apply(self):
        self.connect()
        _, j = self.call("/api/probe", {"models": ["Qwen/Qwen3.8-27B_low"], "timeout": 30})
        res = self.wait(j["job"])["result"]
        self.assertTrue(res["models"]["Qwen/Qwen3.8-27B_low"]["native_tools"])
        self.assertEqual(self.call("/api/probe/apply", {})[1]["applied"], ["Qwen/Qwen3.8-27B_low"])


    def test_files_images_and_verification_through_the_console(self):
        import base64
        self.connect()
        b64 = lambda b: base64.b64encode(b).decode()
        _, j = self.call("/api/chat", {"message": "", "conv": "att", "verify": True, "files": [
            {"name": "memo.txt", "data": b64("점검 메모".encode())},
            {"name": "bad.bin", "data": b64(bytes(200))}]})
        r = self.wait(j["job"])["result"]
        self.assertTrue(any("bad.bin" in n for n in r["attachment_notes"]), r)
        self.assertIn(r["verification"]["status"], ("verified", "revised", "unverified", "rejected", "not_run"))
        self.assertIn("점검 메모", json.dumps(self.app.convs["att"], ensure_ascii=False))
        self.assertIsNotNone(self.app.registry_for("att").get("search_attachments"))
        self.assertIsNone(self.app.registry.get("search_attachments"))       # other conversations never see it
        _, j = self.call("/api/chat", {"message": "이어서", "conv": "att", "verify": True})
        done = self.wait(j["job"])
        self.assertFalse([e for e in done.get("events", []) if e.get("t") == "delta"])     # the draft is withheld
        self.call("/api/reset", {"conv": "att"})
        self.assertNotIn("att", self.app.attached)


class TlsOption(unittest.TestCase):
    def test_client_accepts_ca_file_and_rejects_nothing_for_http(self):
        from lacore import ChatClient
        c = ChatClient("http://127.0.0.1:1/v1", ca_file="ignored-for-http.pem")
        self.assertIs(c._opener, __import__("lacore.client", fromlist=["_OPENER"])._OPENER)
        with self.assertRaises(Exception):
            ChatClient("https://127.0.0.1:1/v1", ca_file="no-such-file.pem")      # a bad CA path fails loudly


if __name__ == "__main__":
    unittest.main()
