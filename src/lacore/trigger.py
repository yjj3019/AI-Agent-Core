"""Inbound events: a tiny local HTTP endpoint that starts a `triggerable` job.

POST /hook/<job_id> with `Authorization: Bearer <token>`. The server binds to 127.0.0.1 by default, compares the
token in constant time, accepts at most `max_body` bytes (a refused request is still read
and dropped, up to 1 MiB, so that the client receives the status), answers 202 immediately and runs the job on a worker
thread. The body is passed to the model as fenced, untrusted data (see Automation.trigger); which job runs is
decided by the URL and the job's own `triggerable` flag, never by the body. Per-job rate limiting is the job's
`min_gap`. Not provided: TLS (put it behind a local reverse proxy if it must leave the machine), per-IP limits,
payload signature schemes of specific services.
"""
from __future__ import annotations

import hmac
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .automation import Automation

_PATH = re.compile(r"^/hook/([a-z0-9][a-z0-9_-]{0,63})$")


def make_server(auto: Automation, token: str, host: str = "127.0.0.1", port: int = 0,
                max_body: int = 16 * 1024) -> ThreadingHTTPServer:
    if len(token) < 16:
        raise ValueError("use a token of at least 16 characters")
    tok = token.encode()

    class Handler(BaseHTTPRequestHandler):
        timeout = 15.0          # a client that stalls (slow headers, half a body) frees its thread after this

        def log_message(self, *a):
            pass

        def _reply(self, code: int, text: str = "") -> None:
            body = text.encode()
            self.send_response(code)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _refuse(self, code: int) -> None:
            """Read (and drop) a bounded amount first: closing on unread data resets the connection, and the client
            then sees an error instead of the status."""
            try:
                left = min(max(int(self.headers.get("Content-Length") or 0), 0), 1 << 20)
            except ValueError:
                left = 0
            while left > 0:
                chunk = self.rfile.read(min(left, 65536))
                if not chunk:
                    break
                left -= len(chunk)
            self.close_connection = True
            self._reply(code)

        def do_POST(self):
            m = _PATH.match(self.path.split("?", 1)[0])
            given = (self.headers.get("Authorization") or "").removeprefix("Bearer ").strip().encode()
            if not hmac.compare_digest(given, tok):         # check the token first: do not reveal which jobs exist
                return self._refuse(401)
            if not m:
                return self._refuse(404)
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                return self._reply(400)
            if n < 0 or n > max_body:
                return self._refuse(413)
            payload = self.rfile.read(n).decode("utf-8", "replace") if n else ""
            idem = (self.headers.get("Idempotency-Key") or "").strip()
            if not idem.isascii() or not idem.isprintable():
                idem = ""
            threading.Thread(target=auto.trigger, args=(m.group(1), payload, idem), daemon=True).start()
            self._reply(202, "accepted")

    return ThreadingHTTPServer((host, port), Handler)
