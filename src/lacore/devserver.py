"""A FAKE OpenAI-compatible server for trying the test console and the harness without real models.

It answers by simple rules (PONG, 서울, add_numbers tool calls, a red image, a needle in a long prompt,
hash embeddings, word-overlap rerank). It is NOT a model: a green run against it proves only that the
plumbing works. /v1/models carries "lacore_fake": true so reports are marked as fake.

    python -m lacore.devserver --port 8099
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .models import DEFAULT_CATALOG

_CALL = re.compile(r"Call the (\w+) tool")
_NEEDLE = re.compile(r"vault access code is ([A-Z0-9\-]+)")


def _text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(p.get("text", "") for p in content if isinstance(p, dict) and p.get("type") == "text")
    return ""


def _has_image(content) -> bool:
    return isinstance(content, list) and any(isinstance(p, dict) and p.get("type") == "image_url" for p in content)


def decide(req: dict) -> dict:
    """-> {"content": str} or {"tool": (name, args)}"""
    msgs = req.get("messages") or []
    tools = req.get("tools") or []
    system = " ".join(_text(m.get("content")) for m in msgs if m.get("role") == "system")
    last = msgs[-1] if msgs else {}
    lt = _text(last.get("content"))
    full = " ".join(_text(m.get("content")) for m in msgs)
    names = {(t.get("function") or {}).get("name") for t in tools if isinstance(t, dict)}
    tool_result = last.get("role") == "tool" or "<tool_result" in lt
    if tool_result:
        m = re.search(r"<tool_result[^>]*>\s*(-?\d[\d,]*)", lt) or re.search(r"-?\d[\d,]*", lt)
        return {"content": f"The result is {m.group(m.lastindex or 0)}." if m else "Done."}
    if "add_numbers" in system and not tools and "Use the add_numbers tool" in full:
        return {"text_call": ("add_numbers", {"a": 1234, "b": 4321})}
    m = _CALL.search(lt)
    if m and tools:
        return {"tool": (m.group(1), {"value": "hi"})}
    if "add_numbers" in names and "add" in lt.lower():
        nums = [int(x) for x in re.findall(r"\d+", lt)][:2]
        return {"tool": ("add_numbers", {"a": nums[0] if nums else 1234, "b": nums[1] if len(nums) > 1 else 4321})}
    if "write_note" in names and "note" in lt.lower():
        return {"tool": ("write_note", {"text": lt[:80]})}
    if _has_image(last.get("content")):
        return {"content": "Red."}
    if "vault access code" in lt:
        n = _NEEDLE.search(full)
        return {"content": n.group(1) if n else "unknown"}
    if "PONG" in lt:
        return {"content": "PONG"}
    if "대한민국의 수도" in lt:
        return {"content": "서울"}
    if "Count from 1 to 5" in lt:
        return {"content": "1 2 3 4 5"}
    if "2+2" in lt.replace(" ", ""):
        return {"content": "4"}
    return {"content": "OK. (fake dev server: " + lt[:60].replace("\n", " ") + ")"}


def _vec(text: str, dim: int = 64) -> list[float]:
    v = [0.0] * dim
    for ko, en in (("재부팅", "reboot"), ("서버", "server"), ("절차", "procedure"), ("방법", "how")):
        text = text.replace(ko, en)
    for tok in re.findall(r"\w+", text.lower()):
        for k in range(len(tok) - 1 if len(tok) > 1 else 1):
            g = tok[k:k + 2]
            v[int(hashlib.md5(g.encode()).hexdigest(), 16) % dim] += 1.0
    n = sum(x * x for x in v) ** .5 or 1.0
    return [x / n for x in v]


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _json(self, status: int, body) -> None:
        data = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path.rstrip("/").endswith("/models"):
            return self._json(200, {"object": "list", "lacore_fake": True,
                                    "data": [{"id": m, "object": "model"} for m in DEFAULT_CATALOG]})
        self._json(404, {"error": "not found"})

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        req = json.loads(self.rfile.read(n) or b"{}")
        path = self.path.rstrip("/")
        if path.endswith("/embeddings"):
            inputs = req.get("input") or []
            inputs = [inputs] if isinstance(inputs, str) else inputs
            return self._json(200, {"data": [{"index": i, "embedding": _vec(t)} for i, t in enumerate(inputs)]})
        if path.endswith("/rerank"):
            q = set(re.findall(r"\w+", req.get("query", "").lower()))
            docs = req.get("documents") or []
            rows = [{"index": i, "relevance_score": len(q & set(re.findall(r"\w+", d.lower()))) / (len(q) or 1)}
                    for i, d in enumerate(docs)]
            return self._json(200, {"results": rows})
        if not path.endswith("/chat/completions"):
            return self._json(404, {"error": "not found"})
        d = decide(req)
        if "text_call" in d:
            name, args = d["text_call"]
            msg = {"role": "assistant", "content": f'<tool_call>{json.dumps({"name": name, "arguments": args})}</tool_call>'}
            fin = "stop"
        elif "tool" in d:
            name, args = d["tool"]
            msg = {"role": "assistant", "content": None, "tool_calls": [
                {"id": "call_1", "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}]}
            fin = "tool_calls"
        else:
            msg, fin = {"role": "assistant", "content": d["content"]}, "stop"
        usage = {"prompt_tokens": sum(len(json.dumps(m)) for m in req.get("messages", [])) // 4,
                 "completion_tokens": 8}
        if req.get("stream"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            text = msg.get("content") or ""
            parts = [text[i:i + 4] for i in range(0, len(text), 4)] or [""]
            for p in parts:
                self.wfile.write(("data: " + json.dumps({"choices": [{"delta": {"content": p}}]}) + "\n\n").encode())
                self.wfile.flush()
                time.sleep(0.02)
            if msg.get("tool_calls"):
                tc = msg["tool_calls"][0]
                self.wfile.write(("data: " + json.dumps({"choices": [{"delta": {"tool_calls": [
                    {"index": 0, "id": tc["id"], "type": "function", "function": tc["function"]}]}}]}) + "\n\n").encode())
            self.wfile.write(("data: " + json.dumps({"choices": [{"delta": {}, "finish_reason": fin}],
                                                     "usage": usage}) + "\n\ndata: [DONE]\n\n").encode())
            return
        self._json(200, {"choices": [{"message": msg, "finish_reason": fin}], "usage": usage})


def serve(port: int = 8099, host: str = "127.0.0.1") -> ThreadingHTTPServer:
    srv = ThreadingHTTPServer((host, port), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m lacore.devserver", description=__doc__.splitlines()[0])
    ap.add_argument("--port", type=int, default=8099)
    a = ap.parse_args(argv)
    srv = serve(a.port)
    print(f"FAKE OpenAI-compatible dev server on http://127.0.0.1:{srv.server_port}/v1  (Ctrl+C to stop)")
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        srv.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
