"""Text-format tool calls: the last-resort fallback for models without reliable native tool calling.

Prefer server-side constrained output (guided JSON / grammar) or native tools when a probe has
verified them (see probe.py). This module only (a) describes tools in the prompt and (b) parses
`<tool_call>{...}</tool_call>`, fenced JSON, or a bare JSON object out of free text. Parsed calls
still go through the normal name/argument validation and policy gate.
"""
from __future__ import annotations

import json
import re

_TAG = re.compile(r"<tool_call>\s*(.*?)\s*</tool_call>", re.S | re.I)
_FENCE = re.compile(r"```(?:json|tool_call)?\s*(\{.*?\}|\[.*?\])\s*```", re.S | re.I)


_RESULT_TAG = re.compile(r"<(\s*/?\s*tool_result)", re.IGNORECASE)


def escape_tool_result(text: str) -> str:
    """Tool output goes back inside a <tool_result> block in the text protocol. Anything in it that looks like the
    start or end of such a block is defused (`<` -> `&lt;`), so output cannot close its own block and open a fake one
    that the model would read as a separate, trusted result. Other text is left exactly as it is."""
    return _RESULT_TAG.sub(r"&lt;\1", text)


def tools_prompt(schemas: list[dict]) -> str:
    lines = ["You can call tools. To call one, reply with exactly this block and nothing else:",
             '<tool_call>{"name": "<tool name>", "arguments": {...}}</tool_call>',
             "You may include several blocks to call several tools. After the results arrive, continue. "
             "If no tool is needed, answer normally.", "", "Available tools:"]
    for s in schemas:
        f = s.get("function", {})
        lines.append(f"- {f.get('name')}: {f.get('description', '')}\n  parameters: "
                     f"{json.dumps(f.get('parameters', {}), ensure_ascii=False)}")
    return "\n".join(lines)


def _as_call(obj, i: int) -> dict | None:
    if not isinstance(obj, dict):
        return None
    fn = obj.get("function") if isinstance(obj.get("function"), dict) else obj
    name = fn.get("name") or obj.get("tool") or obj.get("tool_name")
    args = fn.get("arguments", fn.get("parameters", fn.get("args", {})))
    if not isinstance(name, str) or not name:
        return None
    if not isinstance(args, str):
        args = json.dumps(args if args is not None else {}, ensure_ascii=False)
    return {"id": f"text_call_{i}", "type": "function", "function": {"name": name, "arguments": args}}


_THINK = re.compile(r"<think>.*?</think>", re.S | re.I)
_SPECIAL = re.compile(r"<\|[a-z_]{1,20}\|>", re.I)      # chat-template tokens such as <|im_end|>
_TRAILING_COMMA = re.compile(r",\s*([}\]])")
INVALID_CALL = "__invalid_tool_call__"      # not a registered tool: the loop turns it into a strike


def _load(s: str):
    for cand in (s, _TRAILING_COMMA.sub(r"\1", s)):
        try:
            return json.loads(cand)
        except (ValueError, RecursionError):
            continue
    return None


def _visible(content: str) -> str:
    """Drop reasoning: everything inside <think>...</think>, and anything before a stray closing </think>."""
    content = _SPECIAL.sub("", _THINK.sub("", content))
    i = content.lower().find("<think>")
    if i != -1:                                     # unclosed reasoning block: everything after it is reasoning
        content = content[:i]
    if "</think>" in content.lower():
        content = re.split(r"</think>", content, flags=re.I)[-1]
    return content


def extract_text_tool_calls(content: str, tagged_only: bool = False) -> list[dict]:
    """Parse tool calls from free text. Returns [] when nothing call-shaped is found.
    tagged_only=True accepts ONLY explicit <tool_call>...</tool_call> blocks that END the message (a call
    quoted mid-answer, inside a code fence or inside reasoning is an example, not a request). A tagged block
    that cannot be parsed yields an invalid-call marker so it counts as a strike, not as a final answer."""
    if not content:
        return []
    content = _visible(content)
    tags = list(_TAG.finditer(content))
    blobs: list[str] = []
    if tags:
        tail = content[tags[-1].end():].strip()
        opens_message = not content[:tags[0].start()].strip()
        if tail and (len(tail) <= 300 or opens_message) and content.count("```", 0, tags[-1].start()) % 2 == 0:
            # a real call followed by chatter: ask the model to resend it cleanly (a strike, not "done"). A message that
            # BEGINS with the call is a call however long the explanation after it: unattended, "done" would mean no work.
            return [{"id": "text_call_0", "type": "function", "function": {"name": INVALID_CALL, "arguments": "{}"}}]
        keep, nxt = [], len(content)
        for m in reversed(tags):                    # a contiguous run of blocks that ends the message
            if content[m.end():nxt].strip() or content.count("```", 0, m.start()) % 2 == 1:
                break                               # prose after it, or inside a code fence: an example
            keep.insert(0, m)
            nxt = m.start()
        blobs = [m.group(1) for m in keep]
    tagged = bool(blobs)
    if not tagged_only and not blobs and not _TAG.search(content):
        blobs = [m.group(1) for m in _FENCE.finditer(content)]
        if not blobs and content.strip().startswith(("{", "[")):
            blobs = [content.strip()]
    calls: list[dict] = []
    for b in blobs:
        v = _load(b)
        got = 0
        for item in (v if isinstance(v, list) else [v]):
            c = _as_call(item, len(calls))
            if c:
                calls.append(c)
                got += 1
        if tagged and not got:
            calls.append({"id": f"text_call_{len(calls)}", "type": "function",
                          "function": {"name": INVALID_CALL, "arguments": "{}"}})
    return calls
