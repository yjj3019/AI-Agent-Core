"""MCP stdio stub that dies in the middle of a call named "crash" (no answer) - for restart tests."""
import json
import sys

for line in sys.stdin:
    msg = json.loads(line)
    if "id" not in msg:
        continue
    m, rid = msg["method"], msg["id"]
    if m == "initialize":
        res = {"protocolVersion": "2025-06-18", "serverInfo": {"name": "crashy"}, "capabilities": {}}
    elif m == "tools/list":
        res = {"tools": [{"name": "ping", "description": "p", "annotations": {"readOnlyHint": True},
                          "inputSchema": {"type": "object", "properties": {"mode": {"type": "string"}}}},
                         {"name": "send", "description": "send a message", "annotations": {"readOnlyHint": False},
                          "inputSchema": {"type": "object", "properties": {"to": {"type": "string"}}}}]}
    elif m == "tools/call":
        if msg["params"]["arguments"].get("mode") == "crash" or (
                msg["params"]["name"] == "send" and msg["params"]["arguments"].get("to") == "crash"):
            sys.exit(3)
        big = msg["params"]["arguments"].get("mode") == "big"
        res = {"content": [{"type": "text", "text": "x" * 5000 if big else "pong"}]}
    else:
        continue
    print(json.dumps({"jsonrpc": "2.0", "id": rid, "result": res}), flush=True)
