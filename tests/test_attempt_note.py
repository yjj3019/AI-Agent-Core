"""The "an earlier attempt failed" note belongs to the requests of the escalated attempt only: it used to be saved in the
conversation (and repeated on every later question), and a later escalation could not deliver its own."""
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from lacore.client import ChatResult
from lacore.models import Catalog
from lacore.routing import AdaptiveAgent
from lacore.tools import ToolRegistry, ToolSpec

NOTE = "Scheduler note"


class Script:
    def __init__(self, *answers):
        self.answers, self.seen, self.catalog = list(answers), [], Catalog()

    def chain(self, role):
        return ("m",)

    def chat(self, role, messages, tools=None, **kw):
        self.seen.append(json.dumps(messages))
        text, fin, calls = (*self.answers.pop(0), None)[:3]
        return ChatResult(text, calls or [], fin, {"prompt_tokens": 5, "completion_tokens": 5}, "m")


def empty_twice_then(*rest):
    return (("", "stop"), ("", "stop"), *rest)


class AttemptNoteTests(unittest.TestCase):
    def test_the_note_is_sent_but_not_saved(self):
        r = Script(*empty_twice_then(("done", "stop")))
        a = AdaptiveAgent(r, max_calls=None).run("q", system="HOST", hint="general")
        self.assertIn(NOTE, r.seen[-1])
        self.assertNotIn(NOTE, json.dumps(a.result.messages))
        self.assertEqual(a.result.messages[0], {"role": "system", "content": "HOST"})

    def test_a_later_turn_gets_its_own_note_although_history_has_a_system_message(self):
        r = Script(("turn one", "stop"), *empty_twice_then(("turn two", "stop")))
        agent = AdaptiveAgent(r, max_calls=None)
        a1 = agent.run("q1", system="HOST", hint="general")
        agent.run("q2", system="HOST", history=a1.result.messages, hint="general")
        self.assertNotIn(NOTE, r.seen[1])
        self.assertIn(NOTE, r.seen[-1])
        self.assertEqual(r.seen[-1].count('"system"'), 1)

    def test_it_stays_for_every_request_of_that_attempt(self):
        reg = ToolRegistry()
        reg.register(ToolSpec("look", "Look.", {"type": "object", "properties": {}}, lambda: "v", kind="read"))
        call = [{"id": "c1", "type": "function", "function": {"name": "look", "arguments": "{}"}}]
        r = Script(*empty_twice_then(("", "stop", call), ("done", "stop")))
        a = AdaptiveAgent(r, reg, max_calls=None).run("q", hint="general")
        self.assertIn(NOTE, r.seen[-2])
        self.assertIn(NOTE, r.seen[-1])
        self.assertNotIn(NOTE, json.dumps(a.result.messages))


if __name__ == "__main__":
    unittest.main()
