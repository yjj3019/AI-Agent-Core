"""Reading the JSON object out of a model reply."""
from __future__ import annotations

import json
import re


def parse_verdict(text: str) -> dict | None:
    """The object that carries a "verdict" key. Other objects in the reply are skipped; when several carry verdicts that
    disagree (one of them may be an echo of the checked text) there is no verdict."""
    dec, found, end = json.JSONDecoder(), [], 0
    for m in re.finditer(r"\{", text or ""):
        if m.start() < end:                    # inside an object already read
            continue
        try:
            obj, end_at = dec.raw_decode(text, m.start())
        except (json.JSONDecodeError, RecursionError):
            continue
        end = end_at
        if isinstance(obj, dict) and "verdict" in obj:
            found.append(obj)
    return found[0] if found and len({str(o["verdict"]) for o in found}) == 1 else None


def parse_json_object(text: str) -> dict | None:
    """First JSON object in a model reply (code fences and prose around it are tolerated)."""
    dec = json.JSONDecoder()
    for m in re.finditer(r"\{", text or ""):
        try:
            obj, _ = dec.raw_decode(text, m.start())
        except (json.JSONDecodeError, RecursionError):      # a verdict nested thousands deep is just "no usable object"
            continue
        if isinstance(obj, dict):
            return obj
    return None
