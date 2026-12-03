"""Tiny MCP server over stdio used by tests. Reads one JSON-RPC message per line."""
import json
import os
import sys

TOOLS = [{"name": "get_page", "description": "Read a page", "annotations": {"readOnlyHint": True},
          "inputSchema": {"type": "object", "properties": {"space": {"type": "string"}, "id": {"type": "string"}},
                          "required": ["id"]}},
         {"name": "delete_page", "description": "Delete a page", "annotations": {"destructiveHint": True},
          "inputSchema": {"type": "object", "properties": {"id": {"type": "string"}}}}]

for line in sys.stdin:
    msg = json.loads(line)
    if "id" not in msg:
        continue
    m, rid = msg["method"], msg["id"]
    if m == "initialize":
        res = {"protocolVersion": "2025-06-18", "serverInfo": {"name": "stub-stdio"}, "capabilities": {}}
    elif m == "tools/list":
        res = {"tools": TOOLS}
    elif m == "tools/call":
        a = msg["params"]["arguments"]
        # prove the scrubbed environment: a secret from the parent must not be visible
        res = {"content": [{"type": "text", "text": f"page {a.get('id')} cfg={os.environ.get('STUB_CFG')} "
                                                    f"leak={os.environ.get('PARENT_SECRET')}"}]}
    else:
        print(json.dumps({"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "nope"}}), flush=True)
        continue
    print(json.dumps({"jsonrpc": "2.0", "id": rid, "result": res}), flush=True)
