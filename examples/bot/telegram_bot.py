"""Template: lacore as a Telegram work bot (long polling, no inbound port). Not imported by lacore; copy and adapt.

Every message is a task: the bot works on it (GoalLoop: judge + your gates) until it is verified done, needs the
user, or runs out of rounds, and then reports with the proof it has. Waits, model-server outages and restarts are
resumed by the ticker. Set LACORE_BOT_MODE=chat for plain one-run-per-message answers (LoopAgent) instead.

Environment:
  LLM_BASE_URL, LLM_API_KEY (optional), LLM_CA_FILE (optional)   model server (OpenAI-compatible)
  LACORE_TELEGRAM_TOKEN                                         token from BotFather (never put it in a file)
  LACORE_BOT_OWNERS                                             comma-separated Telegram user ids of the owners
  LACORE_BOT_DIR                                                state directory (tasks, sessions, pairing, offsets)
  LACORE_STATE_KEY                                              >= 16 bytes; lets /approve work across restarts
  LACORE_TELEGRAM_API                                           optional: a local Bot API server
  LACORE_KBFINDER_URL, LACORE_KBFINDER_TOKEN                    optional: KB Finder service API and its token
  LACORE_KBFINDER_WEB=1                                         optional: also public web search (asks before sending)
  LACORE_MCP_CONFIG, AIBOX_API_TOKEN                            optional: MCP servers such as AIBox

A new user writes to the bot, receives a code, and an owner approves it:
  lacore-bot --dir "$LACORE_BOT_DIR" pair approve <CODE>
Tool calls that are not read-only stop and ask in the chat; only an owner can /approve or /deny them.
"""
import logging
import os
from pathlib import Path

from lacore import (AgentLoop, CancelToken, ChatClient, GoalLoop, KbFinder, LoopAgent, PolicyGate, Router,
                    SessionStore, TaskAgent, TelegramBot, ToolRegistry, kbfinder_tools)
from lacore.mcp import connect_all, load_config
from lacore.telegram import gateway_for

logging.basicConfig(level=logging.INFO)            # lacore logs hashed ids and lengths, never message text
state = Path(os.environ.get("LACORE_BOT_DIR", ".lacore-bot"))
key = os.environ["LACORE_STATE_KEY"].encode()
client = ChatClient(os.environ["LLM_BASE_URL"], api_key=os.environ.get("LLM_API_KEY"),
                    ca_file=os.environ.get("LLM_CA_FILE"))
# Optional background commands (off by default): list the exact programs and argument shapes you allow, e.g.
#   policy = CommandPolicy([CommandRule("/usr/bin/systemctl", (r"status", r"[a-z0-9_.@-]+"))])
#   jobs = JobManager("state", policy); TaskAgent(..., jobs=jobs)   # changing rules also need ToolRegistry(allow_mutating=True)
registry = ToolRegistry(allow_mutating=bool(os.environ.get("LACORE_KBFINDER_WEB")))   # read-only unless web search (kind "send") is on
if os.environ.get("LACORE_KBFINDER_URL"):          # internal knowledge base (KB Finder service API, read-only)
    for tool in kbfinder_tools(KbFinder(os.environ["LACORE_KBFINDER_URL"]), web=bool(os.environ.get("LACORE_KBFINDER_WEB"))):
        registry.register(tool)
if os.environ.get("LACORE_MCP_CONFIG"):            # e.g. AIBox's MCP endpoint (see config/mcp.example.json)
    connect_all(load_config(os.environ["LACORE_MCP_CONFIG"]), registry)
gate = PolicyGate(approver=lambda spec, args: "pending", audit_path=str(state / "audit.jsonl"))
system = "You are an operations assistant. Answer in the user's language."

if os.environ.get("LACORE_BOT_MODE") == "chat":
    agent = LoopAgent(AgentLoop(Router(client), registry, gate, state_key=key), SessionStore(state / "sessions"),
                      system=system)
else:
    # gates=[command_gate([...])] adds checks the judge cannot overrule (tests, health checks)
    agent = TaskAgent(GoalLoop(Router(client), registry, gate, max_turns=8, state_key=key), state, system=system)

bot = TelegramBot(state, api_base=os.environ.get("LACORE_TELEGRAM_API", "https://api.telegram.org"))
owners = [u.strip() for u in os.environ["LACORE_BOT_OWNERS"].split(",") if u.strip()]
gateway = gateway_for(bot, agent, owners, state)   # DMs only; pass allow_groups=True to answer @mentions in groups
stop = CancelToken()
gateway.run_ticker(stop)                           # waits, retries and restart recovery
print("stopped:", bot.run(gateway, stop))
