"""lacore: a local-LLM agent core (stdlib only, Python >= 3.11)."""
from .budget import ContextBudget, RunBudget, estimate_tokens, truncate_to_tokens
from .cancel import CancelToken
from .attachments import AttachmentError, AttachmentSet
from .context import PlanBoard, ResultVault, llm_summarizer
from .client import ChatClient, ChatResult, Router
from .delegate import AdaptiveLimiter, Delegator, LimitedRouter, SubResult, SubTask
from .errors import LLMError, Reason
from .goal import Contract, GateResult, GoalLoop, VerifiedAgent, command_gate, independent_verify
from .knowledge import KnowledgeBase, citation_gate
from .learn import LearningContext, LearningRun, Notes, Reviewer, SkillStore
from .semantic import SemanticRanker
from .loop import AgentLoop, ResumeRefused, RunResult
from .mcp import MCPClient, MCPError, MCPManager, ServerConfig, connect_all, load_config
from .memory import MemoryStore, SessionStore, SkillLibrary, memory_tools, skill_tool
from .models import Catalog, ModelProfile
from .policy import Decision, ExecEnv, PolicyGate
from .pii import mask as mask_pii
from .resume import CheckpointStore, repair_history
from .proactive import HEARTBEAT_PROMPT, silent
from .proactive import Scheduler, Suggestions, Watcher
from .assist import ask_tool, smart_approver
from .automation import Automation, JobSpec, ToolUnavailable
from .notify import CallableSink, FileSink, Notifier, WebhookSink
from .gateway import Gateway, Inbound, LoopAgent, LoopGuard, PairingStore, Reply
from .telegram import TelegramBot
from .taskbot import TaskAgent, TaskStore
from .kbfinder import KbFinder, KbFinderError, kbfinder_tools
from .commands import CommandPolicy, CommandRule, command_tools
from .jobs import JobManager, job_tools
from .toolguard import ToolBlocked, guard as guard_tool
from .sidefx import SideEffectLedger
from .trigger import make_server as trigger_server
from .vectordb import QdrantSearch, VectorDBError, vector_tool
from .multimodal import ImageError, caption_images, image_part, user_content
from .redact import redact
from .routing import AdaptiveAgent, AdaptiveResult, Difficulty, ModelSelector, assess, llm_classifier
from .team import AgentTeam, TeamResult
from .textcall import extract_text_tool_calls
from .tools import ToolRegistry, ToolSpec

__all__ = [
    "ResumeRefused", "ToolUnavailable", "ExecEnv", "mask_pii", "CheckpointStore", "repair_history", "HEARTBEAT_PROMPT", "silent",
    "QdrantSearch", "VectorDBError", "vector_tool", "AttachmentError", "AttachmentSet", "Contract", "GateResult", "GoalLoop", "KnowledgeBase", "LearningContext", "LearningRun", "SemanticRanker", "Notes", "PlanBoard",
    "ResultVault", "Reviewer", "Scheduler", "SkillStore", "Suggestions", "VerifiedAgent", "Watcher", "ask_tool",
    "citation_gate", "command_gate", "independent_verify", "llm_summarizer", "smart_approver",
    "AdaptiveAgent", "AdaptiveLimiter", "AdaptiveResult", "AgentLoop", "AgentTeam", "CancelToken",
    "Automation", "CallableSink", "FileSink", "JobSpec", "Notifier", "SideEffectLedger", "WebhookSink", "trigger_server",
    "Gateway", "Inbound", "LoopAgent", "LoopGuard", "PairingStore", "Reply", "TelegramBot", "TaskAgent", "TaskStore", "KbFinder", "KbFinderError", "kbfinder_tools", "CommandPolicy", "CommandRule", "command_tools", "JobManager", "job_tools", "ToolBlocked", "guard_tool",
    "Catalog", "MemoryStore", "SessionStore", "SkillLibrary", "memory_tools", "skill_tool", "ChatClient", "ImageError", "caption_images", "image_part", "user_content", "ChatResult", "ContextBudget", "Decision", "Delegator", "Difficulty",
    "LLMError", "LimitedRouter", "MCPClient", "MCPError", "MCPManager", "ModelProfile", "ModelSelector",
    "PolicyGate", "Reason", "Router", "RunBudget", "RunResult", "ServerConfig", "SubResult", "SubTask",
    "TeamResult", "ToolRegistry", "ToolSpec", "assess", "connect_all", "estimate_tokens",
    "extract_text_tool_calls", "llm_classifier", "load_config", "redact", "truncate_to_tokens",
]
__version__ = "0.2.0"
