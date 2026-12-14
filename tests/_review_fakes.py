"""Shared fakes for the 2026-12-14 review fixes: a loopback chat server and a scripted client."""
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from lacore.client import ChatClient, ChatResult
from lacore.models import Catalog

ROLES = {r: ("a", "b") for r in ("fast", "general", "team", "reasoning", "escalation", "review")}


def reply(content="ok", calls=(), finish="stop"):
    return ChatResult(content=content, tool_calls=list(calls), finish_reason=finish, usage={}, model="m")


class Scripted:
    """script(model, messages, tools, **kw) -> ChatResult."""
    def __init__(self, script):
        self.script, self.catalog = script, Catalog()

    def chat(self, model, messages, tools=None, **kw):
        return self.script(model, messages, tools, **kw)


def server(handle):
    """handle(body, send) writes one reply; send(delta, finish=None). Streamed when asked to, else one JSON body (the
    deltas' text joined). Returns (client, server)."""
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def plain(self, body):
            text, done = [], []
            handle(body, lambda delta, finish=None: (text.append(delta.get("content") or ""), done.append(finish)))
            data = json.dumps({"choices": [{"message": {"role": "assistant", "content": "".join(text)},
                                            "finish_reason": next((f for f in reversed(done) if f), "stop")}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            self.close_connection = True
            if not body.get("stream"):
                return self.plain(body)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()

            def send(delta, finish=None):
                chunk = {"choices": [{"delta": delta, "finish_reason": finish}]}
                self.wfile.write(("data: " + json.dumps(chunk) + "\n\n").encode())
                self.wfile.flush()
            try:
                if handle(body, send) is not False:
                    self.wfile.write(b"data: [DONE]\n\n")
            except OSError:
                pass                                         # the client hung up: that is what some tests want
    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    client = ChatClient(f"http://127.0.0.1:{srv.server_address[1]}/v1", timeout=10)
    client.max_retries = 0
    return client, srv
