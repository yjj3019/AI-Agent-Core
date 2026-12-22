"""The approval contract: a tool that changes something (CONFIRM_KINDS) is asked about on every call - "for this session" is
never given to it, a grant kept from before is ignored, and a resumed run does not run what the audit trail could not record."""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from test_review3 import Base, ok, router_for

from lacore import AgentLoop, PolicyGate, ToolRegistry, ToolSpec
from lacore.policy import CONFIRM_KINDS, Decision

KINDS = ("exec", "write", "delete", "send", "pay", "publish", "share")


def spec_of(kind, ran=None, readonly=False):
    return ToolSpec("t", "d", {"type": "object", "properties": {"x": {"type": "string"}}},
                    lambda **a: (ran.append(a) if ran is not None else None) or "done", kind=kind, readonly=readonly)


class SessionIsNeverGivenToChangingTools(unittest.TestCase):
    def test_the_kinds_are_the_agreed_seven(self):
        self.assertEqual(set(KINDS), CONFIRM_KINDS)

    def test_each_such_kind_is_asked_again_with_other_arguments(self):
        for kind in KINDS:
            with self.subTest(kind=kind):
                asked = []
                gate = PolicyGate(approver=lambda s, a: asked.append(a) or "session")
                d1, why1 = gate.check(spec_of(kind), {"x": "a"}, "s")
                d2, _ = gate.check(spec_of(kind), {"x": "b"}, "s")
                self.assertEqual((d1, d2, len(asked)), (Decision.ALLOW, Decision.ALLOW, 2))
                self.assertIn("approved:once", why1)                 # the audit trail says what was really given

    def test_a_grant_kept_from_before_is_ignored_for_them(self):
        for approver, want in ((None, Decision.DENY), (lambda s, a: "pending", Decision.PENDING)):
            gate = PolicyGate(approver=approver)
            gate.grant("s", "t")
            self.assertEqual(gate.check(spec_of("exec"), {"x": "a"}, "s")[0], want)

    def test_a_tool_that_is_not_one_of_them_keeps_the_session_choice(self):
        asked = []
        gate = PolicyGate(approver=lambda s, a: asked.append(a) or "session")
        spec = spec_of("other")
        gate.check(spec, {"x": "a"}, "s")
        d, why = gate.check(spec, {"x": "b"}, "s")
        self.assertEqual((d, why, len(asked)), (Decision.ALLOW, "session-allowed", 1))


class ResumeKeepsTheSameContract(Base):
    def one_call(self, args='{"x": "a"}'):
        return {"choices": [{"message": {"content": "", "tool_calls": [
            {"id": "A", "type": "function", "function": {"name": "t", "arguments": args}}]}, "finish_reason": "tool_calls"}]}

    def loop(self, gate, ran):
        reg = ToolRegistry(allow_mutating=True)
        reg.register(spec_of("exec", ran))
        return AgentLoop(router_for(self.stub), reg, gate, state_key=b"k" * 16)

    def test_a_session_answer_on_resume_gives_no_session_grant(self):
        ran = []
        gate = PolicyGate(approver=lambda s, a: "pending")
        self.stub.script = [(200, self.one_call(), {}), ok("fin")]
        loop = self.loop(gate, ran)
        r1 = loop.run("go", session_id="u")
        loop.resume(r1, {"A": "session"})
        self.assertEqual(len(ran), 1)                                       # this one call was approved and ran
        self.assertEqual(gate.check(spec_of("exec"), {"x": "other"}, "u")[0], Decision.PENDING)   # the next one is asked again
        self.assertIn("approved:once (resumed)", [e.reason for e in gate.events])          # the trail says once, not session

    def test_a_resumed_call_does_not_run_when_the_audit_trail_cannot_be_written(self):
        ran = []
        with tempfile.TemporaryDirectory() as d:
            gate = PolicyGate(approver=lambda s, a: "pending")
            self.stub.script = [(200, self.one_call(), {}), ok("fin")]
            loop = self.loop(gate, ran)
            r1 = loop.run("go", session_id="u")
            gate.audit_path, gate.audit_required = d, True                  # a directory: opening it for append fails
            loop.resume(r1, {"A": "once"})
        self.assertEqual(ran, [])

    def test_a_call_allowed_before_the_batch_stopped_is_held_back_too_when_the_trail_cannot_be_written(self):
        ran = []
        two = {"choices": [{"message": {"content": "", "tool_calls": [
            {"id": "A", "type": "function", "function": {"name": "t", "arguments": '{"x": "first"}'}},
            {"id": "B", "type": "function", "function": {"name": "t", "arguments": '{"x": "second"}'}}]}, "finish_reason": "tool_calls"}]}
        with tempfile.TemporaryDirectory() as d:
            gate = PolicyGate(approver=lambda s, a: "once" if a.get("x") == "first" else "pending")
            self.stub.script = [(200, two, {}), ok("fin")]
            loop = self.loop(gate, ran)
            r1 = loop.run("go", session_id="u")
            self.assertEqual([p["call_id"] for p in r1.pending], ["B"])      # A was allowed by policy, B waits for a person
            gate.audit_path, gate.audit_required = d, True
            loop.resume(r1, {"B": "once"})
        self.assertEqual(ran, [])

    def test_the_same_resume_runs_when_the_trail_can_be_written(self):
        ran = []
        with tempfile.TemporaryDirectory() as d:
            gate = PolicyGate(approver=lambda s, a: "pending", audit_path=str(Path(d, "a.jsonl")), audit_required=True)
            self.stub.script = [(200, self.one_call(), {}), ok("fin")]
            loop = self.loop(gate, ran)
            r1 = loop.run("go", session_id="u")
            loop.resume(r1, {"A": "once"})
        self.assertEqual(len(ran), 1)


class ConsoleDoesNotOfferIt(unittest.TestCase):
    def test_the_approval_card_hides_the_session_choice_for_those_kinds(self):
        html = (Path(__file__).resolve().parents[1] / "src/lacore/webui/index.html").read_text("utf-8")
        for kind in KINDS:
            self.assertIn(f'"{kind}"', html.split("const CONFIRM = new Set(", 1)[1].split(")", 1)[0])
        self.assertIn("CONFIRM.has(p.kind) ? []", html)


if __name__ == "__main__":
    unittest.main()
