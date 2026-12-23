"""Local web test console for lacore.

Purpose: let a person point lacore at the REAL model server and MCP servers, run the acceptance checks,
chat with the adaptive agent (streaming, tool calls, approval prompts) and look at the audit log.

Security model (it can start local processes for stdio MCP servers and reaches your internal network):
  * binds to 127.0.0.1 only; the Host header must be loopback (blocks DNS rebinding);
  * every /api call needs a random per-launch token (sent as X-Lacore-Token; printed in the start URL
    fragment, so it is never sent to a server and never appears in logs);
  * API keys are read from an environment variable (or typed in on the page; a typed key is kept encrypted next to the settings file, see secretstore.py); they are never
    written to disk or returned by any endpoint. Other settings are saved in the user's profile.
"""
from __future__ import annotations

import argparse
import base64
import binascii
import json
import os
import secrets
import shlex
import socket
import sys
import threading
import time
import webbrowser
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from .. import __version__
from .. import settings as S
from ..accept import CHECKS, run_accept
from ..attachments import AttachmentError, AttachmentSet
from ..calib import evaluate as calib_evaluate
from ..calib import load as calib_load
from ..cancel import CancelToken
from ..context import ResultVault
from ..client import ChatClient, Router, held_until_done
from ..errors import LLMError
from ..budget import RunBudget, content_text
from ..delegate import Delegator
from ..goal import VerifiedAgent, conversation_of, promise_gate
from ..mcp import MCPManager, ServerConfig
from ..models import Catalog
from ..multimodal import user_content
from ..loop import RunResult
from ..routing import ModelSelector
from ..team import AgentTeam
from ..policy import PolicyGate
from ..secretstore import SecretStore
from ..sidefx import SideEffectLedger
from ..probe import probe_catalog
from ..redact import redact
from ..routing import AdaptiveAgent, AdaptiveResult, assess
from ..tools import ToolRegistry, ToolSpec
from ..webtools import CITE_SCREEN, final_text, seen_in_messages
from .config import ConfigMixin

MAX_BODY = 45 * 1024 * 1024          # base64 uploads are a third larger than the files
MAX_CONVERSATIONS = 50
_HTML = Path(__file__).with_name("index.html")
_LOOPBACK = {"127.0.0.1", "localhost", "[::1]"}


class Job:
    def __init__(self, kind: str):
        self.id = secrets.token_hex(6)
        self.kind, self.status, self.events, self.result = kind, "running", [], None
        self.cancel = CancelToken()
        self.adaptive: AdaptiveResult | None = None
        self.conv: str | None = None
        self.failover_mark = 0                         # model failures after this one belong to this run
        self.question: str | None = None               # set when the person asked for the answer to be checked
        self.registry: ToolRegistry | None = None      # the tools this run saw: a resume must use the same ones
        self.web_mark = 0                              # web calls of this conversation made before this question
        self.web_sources: dict | None = None           # what to show about the answer's web sources
        self.lock = threading.Lock()

    def emit(self, ev: dict) -> None:
        with self.lock:
            self.events.append(ev)

    def view(self, since: int) -> dict:
        with self.lock:
            return {"id": self.id, "kind": self.kind, "status": self.status, "events": self.events[since:],
                    "next": len(self.events), "result": self.result}


def _trace(messages: list[dict], start: int) -> list[dict]:
    out = []
    for m in messages[start:]:
        if m.get("role") == "assistant" and m.get("tool_calls"):
            for c in m["tool_calls"]:
                f = c.get("function") or {}
                out.append({"kind": "call", "name": f.get("name"), "args": str(f.get("arguments"))[:400]})
        elif m.get("role") == "tool":
            out.append({"kind": "result", "text": str(m.get("content"))[:400]})
    return out


def _when(t) -> str:
    try:
        return time.strftime("%m-%d %H:%M:%S", time.localtime(t))
    except (TypeError, ValueError, OverflowError, OSError):   # a hand-edited record must not hide the whole list
        return "?"


class App(ConfigMixin):
    def __init__(self, base_url: str = "", api_key_env: str = "", ca_file: str = "", settings_path=None):
        """settings_path: where the page's settings are kept; None keeps them in memory only."""
        self.token = secrets.token_urlsafe(24)
        self.settings_path = Path(settings_path) if settings_path else None
        self.settings = S.load(self.settings_path) if self.settings_path else S.validate({})
        for k, v in (("base_url", base_url), ("api_key_env", api_key_env), ("ca_file", ca_file)):
            if v:
                self.settings["model"][k] = v
        self.settings = S.validate(self.settings)
        self.keys: dict[str, str] = {}               # keys by endpoint, in memory; saved ones are loaded from the encrypted store
        self.secrets = SecretStore(self.settings_path.with_name("secrets.json")) if self.settings_path else None
        self.saved_keys: set[str] = set()            # sections whose key came from (or went to) the encrypted store
        self.load_saved_keys()
        self.server_models: list[str] = []
        self.fake_server = False
        self.bench_report: dict | None = None
        self.client: ChatClient | None = None
        self._router: Router | None = None
        self.catalog = S.catalog(self.settings)
        p = self.settings_path                       # one ledger per settings file, so two set-ups do not share it
        beside = (lambda name: p.with_name(f"{p.stem}.{name}")) if p else None
        self.ledger = SideEffectLedger(beside("ledger.jsonl")) if beside else None   # memory only: nothing to remember
        self.registry = ToolRegistry(allow_mutating=True, ledger=self.ledger)
        self.notes: list[str] = []
        self._demo_tools()
        self.vault = ResultVault()               # tool output too long for the conversation stays readable
        self.registry.register(self.vault.tool())
        self.gate = PolicyGate(approver=self.web_approver,
                               audit_path=str(beside("audit.jsonl")) if beside else None)
        self.mcp = MCPManager(self.registry)
        self.state_key = secrets.token_bytes(32)
        self.jobs: dict[str, Job] = {}
        self.convs: dict[str, list[dict]] = {}
        self.attached: dict[str, AttachmentSet] = {}
        self.accept_report: dict | None = None
        self.probe_report: dict | None = None
        self.lock = threading.RLock()
        self.failovers: deque[dict] = deque(maxlen=50)
        self.failover_seq = 0
        self.refresh_vector_tool()
        self.refresh_kb_tools()
        self.refresh_web_tools()

    @property
    def cfg(self) -> dict:
        return self.settings["model"]

    def close(self) -> None:
        self.mcp.close()
        with self.lock:
            stores, self.attached = list(self.attached.values()), {}
        for s in stores:
            s.close()

    # -- demo tools: lets you exercise tool calls and the approval flow without any MCP server ---------
    def _demo_tools(self) -> None:
        r = self.registry
        r.register(ToolSpec("add_numbers", "Add two integers.", {"type": "object", "properties": {
            "a": {"type": "integer"}, "b": {"type": "integer"}}, "required": ["a", "b"]},
            lambda a, b: str(a + b), readonly=True))
        r.register(ToolSpec("get_time", "Current local time.", {"type": "object", "properties": {}},
                            lambda: time.strftime("%Y-%m-%d %H:%M:%S"), readonly=True))
        r.register(ToolSpec("write_note", "Save a note in memory (needs human approval).", {
            "type": "object", "properties": {"text": {"type": "string", "maxLength": 500}}, "required": ["text"]},
            lambda text: (self.notes.append(text) or f"saved note #{len(self.notes)}"), readonly=False, kind="write"))

    # -- connection ------------------------------------------------------------------------------------
    def connect(self, body: dict) -> dict:
        url = str(body.get("base_url") or "").strip()
        if not url.lower().startswith(("http://", "https://")):
            raise ValueError("base_url 은 http:// 또는 https:// 로 시작해야 합니다")
        typed = body.get("api_key")
        with self.lock:
            old = self.settings
            clean = S.validate({**old, "model": {
                "base_url": url, "api_key_env": str(body.get("api_key_env") or "").strip(),
                "ca_file": str(body.get("ca_file") or ""), "insecure": bool(body.get("insecure")),
                "timeout": float(body.get("timeout") or 300)}})
            if isinstance(typed, str) and typed.strip():
                self.keys["model"] = typed.strip()
                self.saved_keys.discard("model")
                self.remember_key("model", clean, bool(body.get("save_key", True)))
            elif clean["model"]["base_url"] != old["model"]["base_url"] or clean["model"]["api_key_env"]:
                self.keys.pop("model", None)         # never carry a typed key to another address
                self.saved_keys.discard("model")
            self.settings = clean
            self.persist()
            if "model" not in self.keys:
                self.load_saved_keys()               # a key saved for exactly this address is used again
        self.client, self.server_models, self.fake_server = None, [], False
        self.client = S.client_for(self.settings, "model", self.keys, max_retries=1)
        source = ("saved" if "model" in self.saved_keys else "typed") if self.keys.get("model") else "env" if self.cfg["api_key_env"] else "none"
        info: dict = {"ok": True, "key_source": source}
        try:
            raw = self.client.models_raw(timeout=20)
            ids = [r["id"] for r in raw.get("data", []) if isinstance(r, dict) and isinstance(r.get("id"), str)]
            self.server_models, self.fake_server = ids, bool(raw.get("lacore_fake"))
            unknown = [m for m in ids if not self.catalog.get(m).known]
            learned = self.catalog.learn_windows(raw) if not raw.get("lacore_fake") else {}
            info.update(models=ids, fake=bool(raw.get("lacore_fake")), unknown=[m for m in unknown if m not in learned], learned_windows=learned,
                        missing=[m for m, p in self.catalog.profiles.items() if m not in ids])
        except LLMError as e:
            note = " 키를 보내지 않았습니다: '키 직접 입력' 칸에 키를 넣으세요." if source == "none" and e.reason.value == "auth" else ""
            info.update(ok=False, error=f"{e.reason.value}: {redact(str(e))[:300]}{note}", models=[])
        return info

    def need_client(self) -> ChatClient:
        if self.client is None:
            raise ValueError("먼저 모델 서버에 연결하세요(연결 탭)")
        return self.client

    # -- jobs --------------------------------------------------------------------------------------------
    def start(self, kind: str, target, *args) -> Job:
        job = Job(kind)
        with self.lock:
            job.failover_mark = self.failover_seq
            for old in [k for k, j in self.jobs.items() if j.status != "running"][:-30]:
                del self.jobs[old]                    # keep the last 30 finished jobs
            self.jobs[job.id] = job

        def runner() -> None:
            try:
                target(job, *args)
                with job.lock:
                    if job.status == "running":
                        job.status = "done"
            except Exception as e:                    # surface any failure to the UI, never kill the server
                job.result = {"error": f"{type(e).__name__}: {redact(str(e))[:400]}"}
                with job.lock:
                    job.status = "error"
        threading.Thread(target=runner, daemon=True).start()
        return job

    def _agent(self, registry: ToolRegistry | None = None) -> AdaptiveAgent:
        return AdaptiveAgent(self.router(), registry or self.registry, self.gate,
                             state_key=self.state_key, max_calls=120, vision_fallback_role="fast", vault=self.vault)

    # -- attachments -------------------------------------------------------------------------------------
    def attach(self, conv: str, files: list) -> list[str]:
        """[{name, data: base64}] -> notes for the person. A refused file is reported, the others are kept."""
        notes: list[str] = []
        with self.lock:
            store = self.attached.get(conv)
            if store is None:
                while len(self.attached) >= MAX_CONVERSATIONS:
                    self.attached.pop(next(iter(self.attached))).close()
                store = self.attached[conv] = AttachmentSet()
        for f in files[:10]:
            name = str(f.get("name") or "file") if isinstance(f, dict) else "file"
            try:
                raw = str(f["data"])
                data = base64.b64decode(raw.split(",", 1)[1] if raw.startswith("data:") else raw, validate=True)
                notes += store.add(name, data)
            except (AttachmentError, ValueError, KeyError, TypeError, binascii.Error) as e:
                notes.append(f"{name}: 첨부하지 못함 - {redact(str(e))[:200]}")
        return notes

    def registry_for(self, conv: str) -> ToolRegistry:
        store = self.attached.get(conv)
        if store is None or not store.documents:
            return self.registry
        reg = ToolRegistry(allow_mutating=True, ledger=self.ledger)
        for n in self.registry.names():
            reg.register(self.registry.get(n))
        for spec in store.tools(self.router()):
            if reg.get(spec.name) is None:
                reg.register(spec)
        return reg

    def forget_conversation(self, conv: str) -> None:
        self.convs.pop(conv, None)
        self.vault.drop(conv)

    def _finish_run(self, job: Job, adaptive: AdaptiveResult | None, r, conv: str, start: int) -> None:
        if adaptive is not None:
            job.adaptive = adaptive
        elif job.adaptive is not None:               # resumed run: keep the tiers of the original attempt
            job.adaptive = AdaptiveResult(r, job.adaptive.tiers, job.adaptive.reasons, r.usage, job.adaptive.limits,
                                          note=job.adaptive.note)
        ad = job.adaptive
        self.convs.pop(conv, None)
        self.convs[conv] = r.messages
        while len(self.convs) > MAX_CONVERSATIONS:      # least recently used goes first
            self.forget_conversation(next(iter(self.convs)))
        job.result = {"final": r.final, "stop_reason": r.stop_reason, "iterations": r.iterations,
                      "usage": r.usage, "mutated": r.mutated, "tiers": ad.tiers if ad else [],
                      "reasons": ad.reasons if ad else [], "pending": r.pending,
                      "error_reason": r.error_reason.value if r.error_reason else None,
                      "trace": _trace(r.messages, start), "conv": conv,
                      "failovers": self.failovers_since(job.failover_mark), "web_sources": job.web_sources}
        with job.lock:
            job.status = "needs_approval" if r.stop_reason == "needs_approval" else "done"

    def chat(self, job: Job, body: dict) -> None:
        text = str(body.get("message") or "").strip()
        files = body.get("files") if isinstance(body.get("files"), list) else []
        if not text and not files:
            raise ValueError("메시지가 비어 있습니다")
        text = text or "첨부한 파일을 분석해 주세요."
        conv = str(body.get("conv") or secrets.token_hex(4))
        team = bool(body.get("team"))
        if team and (body.get("verify") or body.get("images")):
            raise ValueError("팀으로 실행할 때는 답변 검증과 그림 첨부를 쓸 수 없습니다. 하나를 끄고 다시 보내세요.")
        notes = self.attach(conv, files) if files else []
        if team and conv in self.attached and self.attached[conv].has_new_images():       # before content() takes them
            raise ValueError("팀으로 실행할 때는 그림을 볼 수 없습니다. '팀으로 실행'을 끄고 다시 보내세요(올린 그림은 남아 있습니다).")
        images = [i for i in (body.get("images") or []) if isinstance(i, str)][:4]
        task = self.attached[conv].content(text) if conv in self.attached else text
        if images:
            extra = user_content("", images)
            task = (task if isinstance(task, list) else [{"type": "text", "text": task}]) + extra
        history = self.convs.get(conv)
        hint = body.get("hint") if body.get("hint") in ("fast", "general", "team", "reasoning", "escalation") else None
        job.conv = conv
        start = len(history or [])
        job.registry = self.registry_for(conv)
        job.question = text if body.get("verify") else None
        job.web_mark = self.web_mark(conv)
        if team:
            self._team(job, text, task, str(body.get("system") or ""), conv)
            job.result["attachment_notes"] = notes
            return
        agent = self._agent(job.registry)
        res = agent.run(task, system=str(body.get("system") or "") or None, history=history, session_id=conv,
                        hint=hint, cancel=job.cancel, on_delta=self._stream(job))
        r, verification = self._checked(job, res.result, res.tiers, res.limits, conv)
        res.result = r
        self._finish_run(job, res, r, conv, start)
        job.result.update(attachment_notes=notes, verification=verification)

    @staticmethod
    def _stream(job: Job):
        """A draft that is still to be checked is not shown: the person sees only the checked answer. Text arrives per
        completed request, which keeps the backup model usable when a stream is cut (also on a resumed run)."""
        return None if job.question is not None else held_until_done(lambda t: job.emit({"t": "delta", "text": t}))

    def _team(self, job: Job, text: str, task, system: str, conv: str) -> None:
        """Opt-in: the question is split among read-only workers, one request at a time (about 4x the requests)."""
        history = list(self.convs.get(conv) or [])
        earlier = conversation_of(history + [{"role": "user", "content": text}], text)
        attached = content_text(task) if task != text else ""
        context = "\n\n".join(p for p in ((f"Earlier turns:\n{earlier}" if earlier else ""), attached) if p)
        question = f"{text}\n\n(Instructions from the person: {system})" if system else text
        router = self.router()
        team = AgentTeam(Delegator(router, job.registry, self.gate, max_concurrent=1), router,
                         selector=ModelSelector(min_tier="team"))       # asked for a team: never the solo shortcut
        stop, mode, plan, workers, team_notes = "cancelled", "", [], [], []
        final, usage = "", {"prompt_tokens": 0, "completion_tokens": 0, "calls": 0}
        if not job.cancel.is_set():
            names = {"plan": "작업 나누는 중", "synthesis": "결과 종합 중", "review": "종합 검토 중"}

            def on_stage(name: str, done: int = 0, total: int = 0) -> None:
                job.emit({"t": "stage", "text": "팀: " + names.get(name, f"하위 작업 {done}/{total}")})
            out = team.run(question, context, session=conv, cancel=job.cancel, limits=RunBudget(max_calls=60),
                           on_stage=on_stage)
            final, mode, plan, team_notes = out.final, out.mode, out.plan, out.notes
            usage.update(out.usage)
            workers = [f.stop_reason for f in out.findings]
            stop = "cancelled" if job.cancel.is_set() else "degraded" if mode == "degraded" or not final.strip() else "done"
        messages = history + [{"role": "user", "content": task}, {"role": "assistant", "content": final or "(no answer)"}]
        r = RunResult(final, messages, len(plan), stop, usage)
        job.web_sources = self.source_report(job, conv, final, seen_in_messages(messages), team=True)
        self._finish_run(job, None, r, conv, len(history))
        job.result.update(verification=None, team={"mode": mode, "plan": plan, "workers": workers, "notes": team_notes})

    def _checked(self, job: Job, r, tiers: list, limits, conv: str):
        if r.stop_reason == "needs_approval":
            return r, None                                # no answer yet: the resumed run reports on all of it
        mentioned = seen_in_messages(r.messages)          # before a revision request can repeat an address
        if job.question is None or not r.ok:
            job.web_sources = self.source_report(job, conv, r.final, mentioned)
            return r, None
        cc = self.citation_check(conv, r)                 # None unless web.enabled and web.citation_gate (default off)
        checker = VerifiedAgent(self.router(), job.registry, self.gate, gates=(promise_gate,) + ((cc[0],) if cc else ()),
                                role=tiers[-1], state_key=self.state_key, vision_fallback_role="fast", vault=self.vault,
                                conversation=True)    # without the earlier turns, correct follow-up answers were rejected
        job.emit({"t": "stage", "text": "답변 검증 중"})
        v = checker.check(job.question, r, session_id=conv, cancel=job.cancel, limits=limits)
        v.result.usage = v.usage
        issues = list(v.issues)
        own = v.result.final                              # what the model wrote: the note below would be read as more addresses
        if cc:
            _, tally, web, mentioned = cc
            v.result.final = final_text(v, web, conv, mentioned)       # shown text only: the stored turns (r.messages) keep the model's own words
            issues = [CITE_SCREEN if str(i).startswith("[web-citation]") else i for i in issues]    # the addresses are in the note, not here
            self.webgate_record(v, tally)
        job.web_sources = self.source_report(job, conv, own, mentioned, noted=v.result.final != own)
        return v.result, {"status": v.status, "issues": issues, "revisions": v.revisions, "why": v.why}

    def approve(self, job: Job, src: Job, decisions: dict) -> None:
        if src.adaptive is None or src.adaptive.result.stop_reason != "needs_approval":
            raise ValueError("그 작업은 승인을 기다리고 있지 않습니다")
        conv = src.conv or "default"
        start = len(self.convs.get(conv, []))
        job.registry, job.question, job.web_mark = src.registry, src.question, src.web_mark
        agent = self._agent(src.registry)
        r = agent.resume(src.adaptive, decisions, conv, cancel=job.cancel, on_delta=self._stream(job))
        r, verification = self._checked(job, r, src.adaptive.tiers, src.adaptive.limits, conv)
        job.conv, job.adaptive = conv, src.adaptive
        self._finish_run(job, None, r, conv, start)
        job.result.update(verification=verification)

    def do_accept(self, job: Job, body: dict) -> None:
        client = self.need_client()
        models = [m for m in (body.get("models") or []) if isinstance(m, str)] or None
        checks = [c for c in (body.get("checks") or []) if c in CHECKS] or None
        rep = run_accept(client, self.catalog, models=models, checks=checks, role_map=S.role_map(self.settings),
                         embed_model=self.settings["embedding"]["model"], rerank_model=self.settings["rerank"]["model"],
                         embed_client=S.client_for(self.settings, "embedding", self.keys, max_retries=1),
                         rerank_client=S.client_for(self.settings, "rerank", self.keys, max_retries=1),
                         long_tokens=int(body.get("long_tokens") or 30000), timeout=float(body.get("timeout") or 180),
                         on_result=lambda r: job.emit({"t": "result", "r": r}), cancel=job.cancel)
        self.accept_report = rep
        job.result = rep

    def do_probe(self, job: Job, body: dict) -> None:
        client = self.need_client()
        ids = [m for m in (body.get("models") or []) if isinstance(m, str)]
        res = probe_catalog(client, ids, vision=True, timeout=float(body.get("timeout") or 90))
        self.probe_report = res
        job.result = res

    def apply_probe(self) -> list[str]:
        applied = []
        for mid, caps in ((self.probe_report or {}).get("models") or {}).items():
            p = self.catalog.get(mid)
            self.catalog.profiles[mid] = p.with_(
                native_tools=caps["native_tools"] if isinstance(caps.get("native_tools"), bool) else p.native_tools,
                vision=caps["vision"] if isinstance(caps.get("vision"), bool) else p.vision)
            applied.append(mid)
        return applied

    # -- MCP ---------------------------------------------------------------------------------------------
    def mcp_add(self, b: dict) -> dict:
        name = str(b.get("name") or "").strip()
        if not name:
            raise ValueError("이름이 필요합니다")
        d: dict = {"timeout": float(b.get("timeout") or 30), "assume_readonly": bool(b.get("assume_readonly")), "trust_annotations": bool(b.get("trust_annotations")),
                   "allow_write": bool(b.get("allow_write")), "verify_tls": not b.get("insecure")}
        if b.get("url"):
            d["url"] = str(b["url"])
            if b.get("bearer_env"):
                d["bearer_env"] = str(b["bearer_env"])
            if b.get("ca_file"):
                d["ca_file"] = str(b["ca_file"])
        elif b.get("command"):
            if not str(b["command"]).strip():
                raise ValueError("명령이 비어 있습니다")
            parts = shlex.split(str(b["command"]), posix=(os.name != "nt"))
            d["command"] = [x[1:-1] if len(x) > 1 and x[0] == x[-1] and x[0] in "\"'" else x for x in parts]
        else:
            raise ValueError("주소(HTTP MCP) 또는 명령(stdio MCP) 중 하나를 입력하세요")
        if str(b.get("env") or "").strip():
            pairs = [line.split("=", 1) for line in str(b["env"]).splitlines() if line.strip()]
            if any(len(p) != 2 for p in pairs) or not d.get("command"):
                raise ValueError("환경 줄은 NAME=값 형태이며 명령(stdio) 서버에만 쓸 수 있습니다")
            d["env"] = {k.strip(): v.strip() for k, v in pairs}
        if b.get("read_tools"):
            d["read_tools"] = [t.strip() for t in str(b["read_tools"]).split(",") if t.strip()]
        entry = S.mcp_entry({**d, "deferred": bool(b.get("deferred"))})     # refuses secrets before anything runs
        with self.lock:
            self.settings["mcp"][name] = entry
            self.persist()
        return self.mcp_connect(name, str(b.get("token") or ""))

    def tools(self) -> list[dict]:
        return [{"name": s.name, "kind": s.kind, "readonly": s.readonly, "description": s.description[:200],
                 "parameters": s.parameters}
                for s in (self.registry.get(n) for n in self.registry.names()) if s is not None] + \
               [{"name": s.name, "kind": s.kind, "readonly": True, "description": s.description[:200],
                 "parameters": s.parameters, "deferred": True} for s in self.mcp.catalog.values()]

    def mcp_call(self, b: dict) -> dict:
        name = str(b.get("tool") or "")
        spec = self.registry.get(name) or self.mcp.catalog.get(name)
        if spec is None:
            raise ValueError("알 수 없는 도구입니다")
        if not spec.readonly:
            raise ValueError("이 직접 시험 호출은 읽기 전용 도구만 실행합니다. 쓰기 도구는 채팅 탭에서 쓰세요")
        args = b.get("args") if isinstance(b.get("args"), dict) else {}
        res = self.registry.call(spec, args, 4000)
        return {"ok": res.ok, "content": res.content}

    def ledger_view(self) -> dict:
        """Writes whose outcome is not known, and ledger lines that cannot be read. Both block writes until resolved."""
        if self.ledger is None:
            return {"path": None, "unknown": [], "damaged": []}
        return {"path": str(self.ledger.path), "damaged": self.ledger.damaged(),
                "unknown": [{"id": e["id"], "tool": e.get("tool"), "args": str(e.get("args", ""))[:200],
                             "ts": _when(e.get("t"))}
                            for e in self.ledger.unknown()]}

    def ledger_resolve(self, body: dict) -> dict:
        if self.ledger is None:
            raise ValueError("이 콘솔은 원장을 파일로 두지 않습니다(메모리 전용)")
        if body.get("accept_damage") is True:
            lines = body.get("lines")
            if not isinstance(lines, list):
                raise ValueError("화면에 표시된 줄 번호를 보내세요")
            self.ledger.accept_damage("accepted in the console", lines)
        elif isinstance(body.get("happened"), bool):
            self.ledger.reconcile(str(body.get("id") or ""), body["happened"], "resolved in the console")
        else:
            raise ValueError("id 와 함께 happened=true/false 를 보내거나 accept_damage=true 를 보내세요")
        return self.ledger_view()

    def audit(self) -> list[dict]:
        return [{"ts": time.strftime("%H:%M:%S", time.localtime(e.ts)), "session": e.session, "tool": e.tool,
                 "kind": e.kind, "decision": e.decision, "reason": e.reason, "args": e.args[:200]}
                for e in list(self.gate.events)[-300:]]

    def report(self) -> dict:
        calib = None
        try:
            calib = {k: {"n": v["n"], "exact": v["exact"], "within_one": v["within_one"]}
                     for k, v in calib_evaluate(calib_load(str(_calib_path()))).items()}
        except (OSError, ValueError):
            pass
        cfg = {k: v for k, v in self.cfg.items()}
        return {"lacore_version": __version__, "time": time.strftime("%Y-%m-%d %H:%M:%S"), "connection": cfg,
                "probe": self.probe_report, "acceptance": self.accept_report, "difficulty_calibration": calib,
                "mcp": self.mcp.report[-50:],
                "benchmark": None if not self.bench_report else {
                    "summaries": {r["label"]: r["summary"] for r in self.bench_report["reports"]},
                    "comparisons": self.bench_report["comparisons"], "fake_server": self.bench_report["fake_server"]},
                "note": "api keys are never included; a report whose acceptance.fake_server is true is NOT a validation"}


def _calib_path() -> Path:
    for p in (Path.cwd() / "calib" / "difficulty_ko_en.jsonl",
              Path(__file__).resolve().parents[3] / "calib" / "difficulty_ko_en.jsonl"):
        if p.exists():
            return p
    return Path("calib/difficulty_ko_en.jsonl")


def make_handler(app: App):
    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def _send(self, status: int, body, ctype: str = "application/json") -> None:
            data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False, default=str).encode()
            self.send_response(status)
            self.send_header("Content-Type", ctype + ("; charset=utf-8" if ctype != "application/json" else ""))
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'self' 'unsafe-inline'; img-src 'self' data:; "
                                                        "connect-src 'self'; frame-ancestors 'none'")
            self.end_headers()
            self.wfile.write(data)

        def _guard(self) -> bool:
            host = (self.headers.get("Host") or "").rsplit(":", 1)[0] if not (self.headers.get("Host") or "").endswith("]") \
                else (self.headers.get("Host") or "")
            if host not in _LOOPBACK:
                self._send(403, {"error": "bad host"})
                return False
            return True

        def _authed(self) -> bool:
            try:
                good = secrets.compare_digest(self.headers.get("X-Lacore-Token", "").encode("utf-8", "replace"),
                                              app.token.encode("utf-8", "replace"))
            except Exception:
                good = False
            if not good:
                self._send(401, {"error": "missing or wrong token (open the URL printed at startup)"})
                return False
            return True

        def do_GET(self):
            if not self._guard():
                return
            u = urlparse(self.path)
            if u.path == "/favicon.ico":
                self.send_response(204)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if u.path in ("/", "/index.html"):
                return self._send(200, _HTML.read_bytes(), "text/html")
            if not self._authed():
                return
            q = parse_qs(u.query)
            try:
                if u.path == "/api/state":
                    return self._send(200, {"version": __version__, "cfg": dict(app.cfg),
                                            "connected": app.client is not None, "checks": list(CHECKS),
                                            "roles": {r: list(c) for r, c in Router(ChatClient("http://x"),
                                                                                  app.catalog).role_map.items()},
                                            "profiles": {m: {"window": p.context_window, "reasoning": p.reasoning,
                                                             "vision": p.vision, "native_tools": p.native_tools,
                                                             "kind": p.kind} for m, p in app.catalog.profiles.items()}})
                if u.path == "/api/settings":
                    return self._send(200, app.settings_view())
                if u.path == "/api/failovers":
                    return self._send(200, {"failovers": app.failovers_since()})
                if u.path == "/api/job":
                    j = app.jobs.get((q.get("id") or [""])[0])
                    if j is None:
                        return self._send(404, {"error": "unknown job"})
                    return self._send(200, j.view(int((q.get("since") or ["0"])[0])))
                if u.path == "/api/tools":
                    return self._send(200, {"tools": app.tools(), "report": app.mcp.report[-40:]})
                if u.path == "/api/audit":
                    return self._send(200, {"events": app.audit()})
                if u.path == "/api/ledger":
                    return self._send(200, app.ledger_view())
                if u.path == "/api/report":
                    return self._send(200, app.report())
            except Exception as e:
                return self._send(500, {"error": f"{type(e).__name__}: {redact(str(e))[:300]}"})
            self._send(404, {"error": "찾을 수 없습니다"})

        def do_POST(self):
            if not self._guard() or not self._authed():
                return
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                return self._send(400, {"error": "bad Content-Length"})
            if n < 0:
                return self._send(400, {"error": "bad Content-Length"})
            if n > MAX_BODY:
                return self._send(413, {"error": "body too large"})
            try:
                b = json.loads(self.rfile.read(n) or b"{}")
                if not isinstance(b, dict):
                    raise ValueError("요청 본문은 JSON 객체여야 합니다")
                p = urlparse(self.path).path
                if p == "/api/connect":
                    return self._send(200, app.connect(b))
                if p == "/api/chat":
                    app.need_client()
                    return self._send(200, {"job": app.start("chat", app.chat, b).id})
                if p == "/api/approve":
                    src = app.jobs.get(str(b.get("job") or ""))
                    if src is None:
                        raise ValueError("알 수 없는 작업입니다")
                    dec = b.get("decisions") if isinstance(b.get("decisions"), dict) else {}
                    dec = {str(k): str(v) for k, v in dec.items() if v in ("once", "session", "deny")}
                    return self._send(200, {"job": app.start("chat", app.approve, src, dec).id})
                if p == "/api/cancel":
                    j = app.jobs.get(str(b.get("job") or ""))
                    if j:
                        j.cancel.set()
                    return self._send(200, {"ok": bool(j)})
                if p == "/api/accept":
                    app.need_client()
                    return self._send(200, {"job": app.start("accept", app.do_accept, b).id})
                if p == "/api/probe":
                    app.need_client()
                    return self._send(200, {"job": app.start("probe", app.do_probe, b).id})
                if p == "/api/probe/apply":
                    return self._send(200, {"applied": app.apply_probe()})
                if p == "/api/difficulty":
                    d = assess(str(b.get("text") or ""))
                    chain = Router(ChatClient("http://x"), app.catalog).chain(d.tier)
                    return self._send(200, {"score": round(d.score, 3), "tier": d.tier, "reasons": list(d.reasons),
                                            "models": list(chain)})
                if p == "/api/calibrate":
                    rows = calib_load(str(_calib_path()))
                    return self._send(200, calib_evaluate(rows))
                if p == "/api/mcp/add":
                    return self._send(200, app.mcp_add(b))
                if p == "/api/mcp/connect":
                    return self._send(200, app.mcp_connect(str(b.get("name") or ""), str(b.get("token") or "")))
                if p == "/api/mcp/remove":
                    return self._send(200, app.mcp_remove(str(b.get("name") or "")))
                if p == "/api/forget_key":
                    return self._send(200, app.forget_key(str(b.get("section") or "")))
                if p == "/api/settings":
                    return self._send(200, app.settings_update(b))
                if p == "/api/kbfinder/test":
                    return self._send(200, app.kb_probe())
                if p == "/api/vectordb/test":
                    return self._send(200, app.vector_test())
                if p == "/api/bench":
                    app.need_client()
                    return self._send(200, {"job": app.start("bench", app.do_bench, b).id})
                if p == "/api/ledger":
                    return self._send(200, app.ledger_resolve(b))
                if p == "/api/mcp/call":
                    return self._send(200, app.mcp_call(b))
                if p == "/api/reset":
                    app.forget_conversation(str(b.get("conv") or ""))
                    with app.lock:
                        old = app.attached.pop(str(b.get("conv") or ""), None)
                    if old:
                        old.close()
                    return self._send(200, {"ok": True})
            except (ValueError, KeyError, TypeError) as e:
                return self._send(400, {"error": redact(str(e))[:400]})
            except Exception as e:
                return self._send(500, {"error": f"{type(e).__name__}: {redact(str(e))[:300]}"})
            self._send(404, {"error": "찾을 수 없습니다"})
    return H


DEFAULT_PORT = 8765


class _Server(ThreadingHTTPServer):
    allow_reuse_address = False          # on Windows SO_REUSEADDR lets another process share the port: refuse that
    daemon_threads = True

    def server_bind(self) -> None:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):          # and keep a later program from binding over this one
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def serve(app: App, port: int = 8765) -> ThreadingHTTPServer:
    srv = _Server(("127.0.0.1", port), make_handler(app))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def serve_free(app: App, port: int | None = None, first: int = DEFAULT_PORT, tries: int = 20) -> ThreadingHTTPServer:
    """An explicit port is used or refused. Without one: the first free port from `first`, else any free port.
    The program that already holds a port is never touched."""
    if port is not None:
        return serve(app, port)
    for candidate in range(first, first + tries):
        try:
            return serve(app, candidate)
        except OSError:
            continue
    return serve(app, 0)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m lacore.webui", description="lacore local test console")
    ap.add_argument("--port", type=int, help=f"default {DEFAULT_PORT}, or the next free one if that is taken")
    ap.add_argument("--base-url", default="", help="prefill the Connect form, e.g. http://host:8000/v1")
    ap.add_argument("--api-key-env", default="", help="NAME of the env var that holds the API key")
    ap.add_argument("--ca-file", default="")
    ap.add_argument("--settings", default="", help="settings file (default: in your user profile)")
    ap.add_argument("--no-settings", action="store_true", help="keep settings in memory only")
    ap.add_argument("--open", action="store_true", help="open the browser")
    a = ap.parse_args(argv)
    path = None if a.no_settings else (a.settings or S.default_path())
    app = App(a.base_url, a.api_key_env, a.ca_file, settings_path=path)
    try:
        srv = serve_free(app, a.port)
    except OSError as e:
        print(f"cannot listen on port {a.port or DEFAULT_PORT} ({e}). Another program may be using it: "
              "choose a different one with --port", file=sys.stderr)
        app.close()
        return 1
    if a.port is None and srv.server_port != DEFAULT_PORT:
        print(f"port {DEFAULT_PORT} is in use by another program; using {srv.server_port}")
    url = f"http://127.0.0.1:{srv.server_port}/#{app.token}"
    print(f"settings: {path or 'memory only'}")
    print(f"lacore test console: {url}\n(the part after # is a one-time access token; Ctrl+C to stop)")
    if a.open:
        webbrowser.open(url)
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        srv.shutdown()
        app.close()
    return 0
