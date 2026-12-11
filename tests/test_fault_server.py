"""Transport faults against a real loopback HTTP server (no model, no outside network): a stream that never ends, a stream
that is cut in the middle, and a 429 with Retry-After. Stubs cannot show that the client and Router cope with these."""
import http.server
import json
import sys
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from lacore.client import ChatClient, Router
from lacore.errors import LLMError, Reason

MSG = [{"role": "user", "content": "hi"}]


def serve(handler_fn):
    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            handler_fn(self)
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}/v1"


def sse(h, pieces, finish=True, delay=0.0):
    h.send_response(200)
    h.send_header("Content-Type", "text/event-stream")
    h.end_headers()
    for p in pieces:
        h.wfile.write(b"data: " + json.dumps({"choices": [{"delta": {"content": p}}]}).encode() + b"\n\n")
        h.wfile.flush()
        time.sleep(delay)
    if finish:
        h.wfile.write(b'data: {"choices": [{"delta": {}, "finish_reason": "stop"}]}\n\ndata: [DONE]\n\n')


class FaultServerTests(unittest.TestCase):
    def test_a_stream_cut_in_the_middle_is_a_network_error_not_a_short_answer(self):
        srv, url = serve(lambda h: sse(h, ["partial text "], finish=False))
        try:
            with self.assertRaises(LLMError) as cm:
                ChatClient(url, max_retries=0).chat("m", MSG, on_delta=lambda p: None)
            self.assertIs(cm.exception.reason, Reason.NETWORK)
        finally:
            srv.shutdown(); srv.server_close()

    def test_a_stream_that_never_stops_is_ended_by_stream_max_seconds(self):
        stop = threading.Event()

        def endless(h):
            h.send_response(200)
            h.send_header("Content-Type", "text/event-stream")
            h.end_headers()
            try:
                while not stop.is_set():
                    h.wfile.write(b'data: {"choices": [{"delta": {"content": "x"}}]}\n\n')
                    h.wfile.flush()
                    time.sleep(0.02)
            except OSError:
                pass
        srv, url = serve(endless)
        try:
            t0 = time.time()
            with self.assertRaises(LLMError) as cm:
                ChatClient(url, max_retries=0, stream_max_seconds=0.5, repetition_guard_chars=0).chat("m", MSG, on_delta=lambda p: None)
            self.assertIs(cm.exception.reason, Reason.TIMEOUT)
            self.assertLess(time.time() - t0, 5)
        finally:
            stop.set()
            srv.shutdown(); srv.server_close()

    def test_a_429_with_retry_after_puts_the_model_on_cooldown_for_that_long(self):
        hits = []

        def limited(h):
            hits.append(1)
            h.send_response(429)
            h.send_header("Retry-After", "30")
            h.send_header("Content-Type", "application/json")
            h.end_headers()
            h.wfile.write(b'{"error": {"message": "slow down"}}')
        srv, url = serve(limited)
        try:
            router = Router(ChatClient(url, max_retries=0), role_map={"general": ("m",)})
            with self.assertRaises(LLMError):
                router.chat("general", MSG)
            self.assertIn("m", router.cooling())
            self.assertTrue(25 <= router.cooling()["m"] <= 30)
        finally:
            srv.shutdown(); srv.server_close()

    def test_a_server_that_loops_is_cut_off_by_the_client_before_the_end(self):
        loop = "and again the same words. "
        sent = []

        def looping(h):
            h.send_response(200)
            h.send_header("Content-Type", "text/event-stream")
            h.end_headers()
            try:
                for _ in range(4000):
                    h.wfile.write(b"data: " + json.dumps({"choices": [{"delta": {"content": loop}}]}).encode() + b"\n\n")
                    sent.append(1)
                h.wfile.write(b'data: {"choices": [{"delta": {}, "finish_reason": "length"}]}\n\ndata: [DONE]\n\n')
            except OSError:
                pass
        srv, url = serve(looping)
        try:
            res = ChatClient(url, max_retries=0).chat("m", MSG, on_delta=lambda p: None)
            self.assertEqual(res.finish_reason, "repetition")
            self.assertLess(len(res.content), 4000 * len(loop))
        finally:
            srv.shutdown(); srv.server_close()


if __name__ == "__main__":
    unittest.main()
