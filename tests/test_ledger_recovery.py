import errno
import http.client
import io
import os
import ssl
import subprocess
import urllib.error
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from lacore.mcp import HttpTransport, MCPError, _result
from lacore.sidefx import SideEffectLedger
from lacore.tools import ToolRegistry, ToolSpec, _may_have_happened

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

    @unittest.skipUnless(os.name == "nt", "per-directory case sensitivity is a Windows setting")
    def test_a_ledger_in_a_case_sensitive_directory_works(self):
        d = self.path.parent / "Case"
        d.mkdir()
        done = subprocess.run(["fsutil", "file", "setCaseSensitiveInfo", str(d), "enable"], capture_output=True)
        if done.returncode:
            self.skipTest("cannot make a case-sensitive directory here")
        sub = d / "Sub"
        sub.mkdir()
        led = SideEffectLedger(sub / "ledger.jsonl")
        eid, why = led.begin("", "send", {})
        self.assertIsNotNone(eid, why)
        led.end(eid, "done")

    def test_an_answer_that_arrived_broken_leaves_the_mcp_call_unknown(self):
        sse = {"Content-Type": "text/event-stream"}
        cases = {"no response in the stream": (sse, b""),
                 "not an object": ({}, b"[1]"),
                 "another id": ({}, b'{"id": 99, "result": {}}')}
        for what, (headers, body) in cases.items():
            with self.subTest(what):
                t = HttpTransport("http://127.0.0.1:1/mcp")
                reply = io.BytesIO(body)
                reply.headers = headers
                with mock.patch.object(t._opener, "open", return_value=reply), self.assertRaises(MCPError) as got:
                    t.request(1, "tools/call", {})
                self.assertTrue(_may_have_happened(got.exception))
        for e in (http.client.LineTooLong("header line"), http.client.UnknownProtocol("HTTP/9")):
            with self.subTest(type(e).__name__):
                t = HttpTransport("http://127.0.0.1:1/mcp")
                with mock.patch.object(t._opener, "open", side_effect=e), self.assertRaises(MCPError) as got:
                    t.request(1, "tools/call", {})
                self.assertTrue(_may_have_happened(got.exception))
                self.assertTrue(_may_have_happened(e))
        self.assertFalse(_may_have_happened(http.client.InvalidURL("bad")))     # refused before anything was sent

    def test_a_network_that_went_down_a_tls_session_closed_by_the_peer_and_a_stream_that_ended_are_unknown(self):
        for e in (OSError(errno.ENETDOWN, "network is down"), ssl.SSLZeroReturnError(), EOFError()):
            with self.subTest(error=repr(e)):
                self.assertTrue(_may_have_happened(e))
                self.assertTrue(_may_have_happened(urllib.error.URLError(e)))        # also when a client wraps it

    def test_other_ssl_and_os_errors_stay_failures(self):
        for e in (ssl.SSLError("handshake failure"), ssl.SSLCertVerificationError("certificate verify failed"),
                  OSError(errno.ENETUNREACH, "network is unreachable"), OSError(errno.ENOENT, "no such file"),
                  urllib.error.URLError(ssl.SSLError("handshake failure"))):
            with self.subTest(error=repr(e)):
                self.assertFalse(_may_have_happened(e))

    def test_an_odd_error_member_does_not_make_a_call_that_ran_retryable(self):
        self.assertEqual(_result({"result": {"ok": 1}, "error": None}), {"ok": 1})
        with self.assertRaises(MCPError) as got:
            _result({"error": "boom"})
        self.assertTrue(_may_have_happened(got.exception))


if __name__ == "__main__":
    unittest.main()


class GatewayStatusIsUnknown(unittest.TestCase):
    """502, 503 and 504 come from an intermediary: the request may have reached the real server (decision 2026-12-17)."""

    def test_kbfinder_marks_the_gateway_statuses_unknown_and_only_those(self):
        from lacore.kbfinder import KbFinderError
        for code in (502, 503, 504):
            self.assertTrue(KbFinderError(code, "x").outcome_unknown, code)
        for code in (0, 400, 401, 404, 409, 429, 500):
            self.assertFalse(KbFinderError(code, "x").outcome_unknown, code)

    def test_mcp_http_status_over_a_real_connection(self):
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from lacore.mcp import HttpTransport, MCPError
        status = [503]

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length", 0)))
                self.send_response(status[0])
                self.send_header("Content-Length", "0")
                self.end_headers()
        srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            tr = HttpTransport(f"http://127.0.0.1:{srv.server_address[1]}/mcp", timeout=5)
            for code, unknown in ((502, True), (503, True), (504, True), (500, False), (404, False), (401, False)):
                status[0] = code
                with self.assertRaises(MCPError) as cm:
                    tr._open({"jsonrpc": "2.0", "id": 1, "method": "tools/call"})
                self.assertEqual((code, cm.exception.outcome_unknown), (code, unknown))
        finally:
            srv.shutdown()
            srv.server_close()
