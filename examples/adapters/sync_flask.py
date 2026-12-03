"""Template: synchronous host. Not imported by lacore; copy into the host and adapt."""
import os

from lacore import AdaptiveAgent, ChatClient, PolicyGate, Router, ToolRegistry

client = ChatClient(os.environ["LLM_BASE_URL"], api_key=os.environ.get("LLM_API_KEY"),
                    ca_file=os.environ.get("LLM_CA_FILE"))
registry = ToolRegistry()                      # read-only by default; register host tools here
gate = PolicyGate(approver=lambda spec, args: "pending", audit_path=os.environ.get("LACORE_AUDIT"))
agent = AdaptiveAgent(Router(client), registry, gate, state_key=os.environ["LACORE_STATE_KEY"].encode())
PENDING = {}                                   # run_id -> AdaptiveResult (use a real store in production)


def answer(user_id: str, question: str, on_delta=None):
    res = agent.run(question, session_id=f"user:{user_id}", on_delta=on_delta)
    if res.result.stop_reason == "needs_approval":
        PENDING[res.result.resume_state["token"]] = res
        return {"approval": res.result.pending, "run": res.result.resume_state["token"]}
    return {"text": res.result.final, "tiers": res.tiers}


def decide(user_id: str, run: str, decisions: dict):
    res = PENDING.pop(run)
    r = agent.resume(res, decisions, session_id=f"user:{user_id}")
    return {"text": r.final, "stop": r.stop_reason}
