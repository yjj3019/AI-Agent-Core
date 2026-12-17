"""A reply with no text and a call to a tool that does not exist must end the run, not crash it."""
import unittest

from _review_fakes import ROLES, Scripted, reply
from lacore import AgentLoop, PolicyGate, ToolRegistry
from lacore.client import Router


class EmptyContent(unittest.TestCase):
    def test_a_call_to_a_tool_that_does_not_exist_with_no_text_does_not_crash(self):
        ghost = {"id": "c1", "type": "function", "function": {"name": "no_such_tool", "arguments": "{}"}}
        seen = []

        def model(name, messages, tools, **_):
            seen.append(1)
            return reply(None, [ghost], "tool_calls") if len(seen) < 3 else reply("finished without it")
        loop = AgentLoop(Router(Scripted(model), role_map=ROLES, cooldown_base=0.0), ToolRegistry(), PolicyGate())
        res = loop.run("do something", session_id="s")                      # used to raise AttributeError: 'NoneType'...
        self.assertIsInstance(res.final, str)
        self.assertNotEqual(res.stop_reason, "")


if __name__ == "__main__":
    unittest.main()
