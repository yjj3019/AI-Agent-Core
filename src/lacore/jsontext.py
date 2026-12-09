"""Reading the JSON object out of a model reply."""
from __future__ import annotations

import json
import re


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
