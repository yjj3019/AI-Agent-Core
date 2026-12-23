"""The console's settings: what the person types on the web page, kept between runs (never the keys), and the
vector database, saved MCP servers and benchmark that depend on it."""
from __future__ import annotations

import dataclasses
import json
import os
import threading
import time
from collections import deque
from pathlib import Path

from .. import settings as S
from ..bench import RUNNERS, compare, llm_judge, load_cases, make_runner, run_bench
from ..client import Router
from ..errors import LLMError
from ..kbfinder import KbFinder, KbFinderError, kbfinder_tools
from ..mcp import ServerConfig
from ..redact import redact
from ..vectordb import QdrantSearch, VectorDBError, vector_tool
from ..webtools import WEB_TOOLS, WebTools, seen_in_messages, web_citation_gate

VECTOR_TOOL = "search_vector_db"
# Shown to the person under an answer; the model never reads these.
SOURCE_MISSING = "출처를 알 수 없는 주소: 이 대화의 검색·열람 기록에도, 받은 글에도 없습니다. 지어낸 주소일 수 있습니다: "
SOURCE_MISSING_TEAM = ("출처를 확인하지 못한 주소: 지어낸 것일 수도 있고, 팀의 하위 작업이 다른 도구에서 받은 것일 수도 있습니다"
                       "(하위 작업의 도구 결과는 여기서 볼 수 없음): ")
SOURCE_SNIPPET = "검색 결과에서만 본 주소(페이지를 열지 않음): "
SOURCE_FAILED = "열려고 했지만 읽지 못한 주소: "
SOURCE_MENTIONED = "사용자나 다른 도구가 준 주소(페이지를 열지 않음): "
SOURCE_ALL_OPENED = "인용한 주소 {n}개는 모두 이 대화에서 연 페이지입니다. 내용이 답변과 맞는지는 확인하지 않았습니다."
SCOPE = "이번 답변의 웹 확인 범위: 검색 {searches}회{bad}, 결과 {results}건, 연 페이지 {opened}개, 열지 못한 페이지 {failed}개"
SCOPE_NONE = "이번 답변에서는 웹 검색도 페이지 열기도 하지 않았습니다."


def _shown(urls: list) -> str:
    """At most five addresses, secrets masked, 120 characters each."""
    return ", ".join(redact(u)[:120] for u in urls[:5]) + (f" 외 {len(urls) - 5}건" if len(urls) > 5 else "")


SECTIONS = ("roles", "models", "embedding", "rerank", "vectordb", "kbfinder", "web")
KB_TOOLS = ("kb_search", "kb_semantic_search", "kb_read_page", "kb_web_prepare", "kb_web_search")
KB_WEB_TOOLS = ("kb_web_prepare", "kb_web_search")
# What the MODEL reads when a KB Finder tool is called after its switch was turned off (a tool result, like the other
# tool results: English). Pinned in tests/golden/prompt_surface.json through EXPLICIT in tests/test_prompt_surface.py.
KB_SWITCHED_OFF = "{name} is switched off on the settings page; nothing was sent"
KB_PROBE_COOLDOWN = 3.0                      # seconds between two connection tests; a second click inside it sends nothing
KB_PROBE_QUERY = "test"                      # fixed: the connection test never sends anything typed or model-written


def cases_path() -> Path:
    for p in (Path.cwd() / "evals" / "synthetic_ko_v2.jsonl",
              Path(__file__).resolve().parents[3] / "evals" / "synthetic_ko_v2.jsonl"):
        if p.exists():
            return p
    return Path("evals/synthetic_ko_v2.jsonl")


class _LazyStore:
    """Reads the settings at call time, so a change on the page applies to the next search."""

    def __init__(self, app):
        self.app = app

    def search(self, vector, limit):
        return self.app.vector_store().search(vector, limit)


class ConfigMixin:
    _probe_gate = threading.Lock()
    _probe_busy = False
    _probe_last = -1e9
    """Needs: settings, settings_path, keys, catalog, registry, mcp, lock, bench_report."""

    # -- API keys kept encrypted on disk (secretstore.py) ---------------------------------------------------
    @staticmethod
    def key_address(settings: dict, section: str) -> str:
        return S.key_address(settings, section)

    def load_saved_keys(self) -> None:
        """Use the saved key of every section whose address is exactly the one the key was saved for."""
        if self.secrets is None:
            return
        for section in ("model", "embedding", "rerank", "vectordb"):
            if section in self.keys:
                continue
            env = self.settings[section].get("api_key_env")
            if env and os.environ.get(env):
                continue                             # a named environment variable that exists wins over a saved key
            value = self.secrets.get(section, self.key_address(self.settings, section))
            if value:
                self.keys[section] = value
                self.saved_keys.add(section)

    def remember_key(self, section: str, settings: dict, save: bool) -> None:
        """A key was typed on the page: keep it encrypted when asked to (and when there is a settings file to sit beside)."""
        if self.secrets is None or section not in self.keys:
            return
        if not save:
            self.secrets.delete(section)             # "do not save" must not leave an older saved key to come back at the next start
            return
        try:
            self.secrets.put(section, self.key_address(settings, section), self.keys[section])
            self.saved_keys.add(section)
        except (OSError, ValueError):
            self.saved_keys.discard(section)         # not saving only means it must be typed again next time

    def forget_key(self, section: str) -> dict:
        """Delete a key from memory and from the encrypted file."""
        if section not in ("model", "embedding", "rerank", "vectordb"):
            raise ValueError("알 수 없는 구역입니다")
        with self.lock:
            self.keys.pop(section, None)
            self.saved_keys.discard(section)
            if self.secrets is not None:
                self.secrets.delete(section)
            if section == "model":
                self.client = None
        return self.settings_view()

    def persist(self) -> None:
        if self.settings_path:
            self.settings = S.save(self.settings_path, self.settings)
        else:
            self.settings = S.validate(self.settings)

    def router(self) -> Router:
        """One router for the console, so that a cooldown outlives the run that caused it. A new one only when the
        server connection, the model catalog or the role chains change."""
        client, roles = self.need_client(), S.role_map(self.settings)
        with self.lock:
            kept = self._router
            if kept is None or kept.client is not client or kept.catalog is not self.catalog or kept.role_map != roles:
                kept = self._router = self.new_router()
            return kept

    def new_router(self) -> Router:
        """A router of its own, for work whose usage totals must not mix with other runs (the benchmark)."""
        return Router(self.need_client(), self.catalog, role_map=S.role_map(self.settings),
                      on_failover=self.note_failover)

    def note_failover(self, entry: dict) -> None:
        """A router lives for one run, so the console keeps its own list of the last model failures."""
        with self.lock:
            self.failover_seq += 1
            self.failovers.append({**entry, "seq": self.failover_seq})

    def failovers_since(self, seq: int = 0) -> list[dict]:
        with self.lock:
            return [e for e in self.failovers if e["seq"] > seq]

    # -- embeddings, rerank, vector database --------------------------------------------------------------
    def embed(self, texts: list[str]) -> list[list[float]]:
        client = S.client_for(self.settings, "embedding", self.keys, max_retries=1)
        return client.embed(texts, model=self.settings["embedding"]["model"])

    def rerank(self, query: str, docs: list[str]):
        client = S.client_for(self.settings, "rerank", self.keys, max_retries=1)
        return client.rerank(query, docs, model=self.settings["rerank"]["model"])

    def vector_store(self) -> QdrantSearch:
        s = self.settings["vectordb"]
        if not s["url"]:
            raise ValueError("벡터 DB 주소가 설정돼 있지 않습니다")
        key = S.api_key("vectordb", s, self.keys)
        return QdrantSearch(s["url"], s["collection"], key, s["text_field"] or "text", s["source_field"] or "source",
                            s["vector_name"], s["ca_file"] or None, not s["insecure"], timeout=30)

    def refresh_vector_tool(self) -> None:
        self.registry._tools.pop(VECTOR_TOOL, None)
        s = self.settings["vectordb"]
        if s["enabled"] and s["url"] and s["collection"]:
            rerank = self.rerank if self.settings["rerank"]["enabled"] else None
            self.registry.register(vector_tool(_LazyStore(self), self.embed, rerank, limit=s["limit"]))

    def kb_tools(self, settings: dict) -> list:
        """The KB Finder tools these settings ask for: none when off; the web search pair only when its own switch is on.
        Raises ValueError/OSError for an address or CA file that cannot be used (so a save is refused before it changes).
        Every tool checks the CURRENT switches again when it runs: a job that waited for an approval holds the tool it
        had, so switching off while it waits must still stop the call."""
        s = settings["kbfinder"]
        if not (s["enabled"] and s["url"]):
            return []
        kb = KbFinder(s["url"], token_env=s["api_key_env"] or "LACORE_KBFINDER_TOKEN", timeout=s["timeout"],
                      ca_file=s["ca_file"] or None)

        def live(spec):
            def run(*a, **kw):
                cur = self.settings["kbfinder"]
                if not cur["enabled"] or (spec.name in KB_WEB_TOOLS and not cur["web_search"]):
                    raise RuntimeError(KB_SWITCHED_OFF.format(name=spec.name))
                return spec.fn(*a, **kw)
            return dataclasses.replace(spec, fn=run)
        return [live(t) for t in kbfinder_tools(kb, web=s["web_search"])]

    def refresh_kb_tools(self) -> None:
        for name in KB_TOOLS:
            self.registry.unregister(name)
        try:
            for spec in self.kb_tools(self.settings):
                self.registry.register(spec)
        except (ValueError, OSError) as e:           # settings are validated before saving; a file edited by hand may still be wrong
            self.notes.append(f"KB Finder 도구를 쓰지 못함: {redact(str(e))[:200]}")

    def web_tools(self, settings: dict) -> list:
        """The public web tools these settings ask for: none unless `web.enabled`; web_search also needs KB Finder and its
        web switch (the search goes through it); web_fetch needs `web.fetch`. Every tool checks the CURRENT switches again
        when it runs, like the KB Finder tools, so a job that waited keeps no permission the page has since taken away."""
        w, k = settings["web"], settings["kbfinder"]
        if not w["enabled"]:
            return []
        kb = None
        if k["enabled"] and k["url"] and k["web_search"]:
            kb = KbFinder(k["url"], token_env=k["api_key_env"] or "LACORE_KBFINDER_TOKEN", timeout=k["timeout"],
                          ca_file=k["ca_file"] or None)
        if getattr(self, "_web", None) is None:          # one object, so what a session has seen survives a settings save
            self._web = WebTools(terms=lambda: tuple(self.settings["web"]["internal_terms"].split("\n")),
                                 allow_domains=lambda: tuple(self.settings["web"]["allow_domains"].split("\n")),
                                 on_mask=self.web_mask_log)
        self._web.kb = kb

        def live(spec):
            def run(*a, **kw):
                cur, kcur = self.settings["web"], self.settings["kbfinder"]
                off = (not cur["enabled"] or (spec.name == "web_fetch" and not cur["fetch"])
                       or (spec.name == "web_search" and not (kcur["enabled"] and kcur["web_search"])))
                if off:
                    raise RuntimeError(KB_SWITCHED_OFF.format(name=spec.name))
                return spec.fn(*a, **kw)
            return dataclasses.replace(spec, fn=run)
        return [live(t) for t in self._web.tools(search=kb is not None, fetch=bool(w["fetch"]))]

    def refresh_web_tools(self) -> None:
        for name in WEB_TOOLS:
            self.registry.unregister(name)
        try:
            for spec in self.web_tools(self.settings):
                self.registry.register(spec)
        except (ValueError, OSError) as e:
            self.notes.append(f"웹 도구를 쓰지 못함: {redact(str(e))[:200]}")

    def web_mask_log(self, tool: str, counts: dict) -> None:
        """What was masked before a web call (kinds and counts only, never the text). If it cannot be recorded the call is
        refused: a query that leaves the machine must leave a trace of what was held back. Memory-only runs keep none."""
        if self.settings_path:
            self.append_change_log({"ts": time.strftime("%Y-%m-%d %H:%M:%S"), "section": "web", "action": "mask",
                                    "tool": tool, "counts": counts}, "마스킹 기록을 쓸 수 없어 아무것도 보내지 않았습니다")

    def web_approver(self, spec, args) -> str:
        """The gate's answer for a call that needs approval: the web tools are answered "once" (audited, never "session") only
        while the page has both `enabled` and `auto_allow` on, read at the moment of the call; everything else waits for a person."""
        w = self.settings["web"]
        return "once" if spec.name in WEB_TOOLS and w["enabled"] and w["auto_allow"] else "pending"

    def citation_check(self, conv: str, r):
        """For a checked answer: None unless `web.enabled` and `web.citation_gate` are both on (read now) and the web tools exist.
        Otherwise (gate, tally, web, mentioned). `mentioned` is taken from the run as it stands BEFORE any revision, so the addresses
        a revision request repeats cannot make themselves pass. `tally` fills in when the gate fails (counts only)."""
        w, web = self.settings["web"], getattr(self, "_web", None)
        if not (w["enabled"] and w["citation_gate"]) or web is None:
            return None
        mentioned = seen_in_messages(r.messages)
        inner = web_citation_gate(web, conv, mentioned)
        tally = {"fired": False, "missing": 0}

        def gate(answer, result):
            g = inner(answer, result)
            if not g.ok and not tally["fired"]:
                tally["fired"], tally["missing"] = True, len(web.cited(answer, conv, mentioned)["missing"])
            return g
        gate.__name__ = "web_citation_gate"
        return gate, tally, web, mentioned

    def web_mark(self, conv: str) -> int:
        web = getattr(self, "_web", None)
        return web.mark(conv) if web is not None else 0

    def source_report(self, job, conv: str, answer: str, mentioned, noted: bool = False, team: bool = False):
        """What to show under an answer about its web sources: {"warn", "lines", "scope", "cited"}, or None when the web tools
        are off, or when this answer neither used them nor names a web address. No model is asked and nothing is stored.
        `answer` is the model's own text, before final_text adds its note (whose shortened addresses would be counted as well).
        `mentioned` is taken before any revision (see citation_check). noted=True: that note already lists the missing ones."""
        web = getattr(self, "_web", None)
        reg = job.registry or self.registry
        if web is None or not self.settings["web"]["enabled"] or not any(reg.get(n) for n in WEB_TOOLS):
            return None
        scope, cited = web.scope(conv, job.web_mark), web.cited(answer, conv, mentioned)
        total = sum(len(v) for v in cited.values())
        if not total and not any(scope.values()):
            return None
        lines = []
        if cited["missing"] and not noted:
            lines.append((SOURCE_MISSING_TEAM if team else SOURCE_MISSING) + _shown(cited["missing"]))
        for kind, text in (("search_only", SOURCE_SNIPPET), ("failed", SOURCE_FAILED), ("mentioned", SOURCE_MENTIONED)):
            if cited[kind]:
                lines.append(text + _shown(cited[kind]))
        if total and total == len(cited["fetched"]):
            lines.append(SOURCE_ALL_OPENED.format(n=total))
        if not any(scope.values()):
            lines.append(SCOPE_NONE)
        else:
            lines.append(SCOPE.format(**scope, bad=f"(실패 {scope['searches_failed']}회)" if scope["searches_failed"] else "")
                         + (f", 보내지 않은 요청 {scope['not_sent']}건" if scope["not_sent"] else ""))
        return {"warn": bool((cited["missing"] and not noted) or cited["search_only"] or cited["failed"]), "lines": lines,
                "scope": scope, "cited": {k: len(v) for k, v in cited.items()}}

    def webgate_record(self, v, tally: dict) -> None:
        """One line per checked answer, beside the settings file, for the revision rate: when, the final status, how many
        revisions, whether the address gate ever failed, how many addresses were unconfirmed at the first failure, model calls,
        and who rejected (gate | verify | none). Numbers, booleans and fixed words only: never an address, an answer, a query or a
        conversation id. Statistics, not an outbound record, so a write failure is noted once and the answer is still shown."""
        if not self.settings_path:
            return
        status = v.status if v.status in ("verified", "revised", "unverified", "rejected", "not_run") else "other"
        by = "none" if status != "rejected" else "gate" if any(str(i).startswith(("[web-citation]", "[unfinished]")) for i in v.issues) else "verify"
        line = {"ts": time.strftime("%Y-%m-%d %H:%M:%S"), "status": status, "revisions": int(v.revisions),
                "gate_fired": bool(tally["fired"]), "missing": int(tally["missing"]),
                "calls": int((v.usage or {}).get("calls", 0)), "rejected_by": by}
        try:
            with open(self.settings_path.with_name(f"{self.settings_path.stem}.webgate.jsonl"), "a", encoding="utf-8") as f:
                f.write(json.dumps(line) + "\n")
        except OSError:
            note = "인용 검사 기록을 쓰지 못함 (답변은 그대로 표시됨)"
            if note not in self.notes:
                self.notes.append(note)

    def vector_test(self) -> dict:
        try:
            store = self.vector_store()
            if not store.collection:
                return {"ok": False, "collections": store.collections(), "problems": ["choose a collection"]}
            return store.check(self.embed)
        except (VectorDBError, LLMError, ValueError, OSError) as e:
            return {"ok": False, "problems": [redact(str(e))[:400]]}

    # -- settings page ------------------------------------------------------------------------------------
    def log_settings_change(self, section: str, old: dict, new: dict, typed_key: bool) -> None:
        """One line per saved change, beside the settings file: when, which section, which fields. Booleans and numbers are
        written as old -> new; text (addresses, names) only as "changed"; a key never. If the line cannot be written the
        change is refused: a switch that sends data out must not be flipped without a record. Memory-only runs keep none."""
        if not self.settings_path:
            return
        before, after = old.get(section), new.get(section)
        if isinstance(after, dict):
            changed = {k: ([before.get(k), v] if isinstance(v, (bool, int, float)) else "changed")
                       for k, v in after.items() if before is None or before.get(k) != v}
        else:
            changed = "changed" if before != after else {}
        if not changed and not typed_key:
            return
        line = {"ts": time.strftime("%Y-%m-%d %H:%M:%S"), "section": section, "changed": changed}
        if typed_key:
            line["key_typed"] = True
        self.append_change_log(line, "설정 변경 기록을 쓸 수 없어 저장하지 않았습니다")

    def append_change_log(self, line: dict, refusal: str) -> None:
        """Add one JSON line to the change log beside the settings file; refuse (ValueError) when it cannot be written."""
        path = self.settings_path.with_name(f"{self.settings_path.stem}.changes.jsonl")
        try:
            with open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps(line, ensure_ascii=False) + "\n")
        except OSError:
            raise ValueError(refusal) from None

    def kb_probe(self) -> dict:
        """Connection test for KB Finder: ONE fixed read-only search sent with the SAVED settings (never the form's
        values, so the token cannot be sent to an address that was typed but not saved), never the public web search.
        Reports only the outcome class and the time taken; neither the answer nor the service's error text is shown.
        Both the attempt and the outcome go to the change log; if the attempt cannot be recorded nothing is sent."""
        with self.lock:
            s = dict(self.settings["kbfinder"])
        if not (s["enabled"] and s["url"]):
            return {"ok": False, "result": "off", "message": "KB Finder 가 꺼져 있거나 저장된 주소가 없습니다. 먼저 설정을 저장하세요."}
        env = s["api_key_env"] or "LACORE_KBFINDER_TOKEN"
        with self._probe_gate:                                   # one test at a time, and a short wait between tests
            now = time.monotonic()
            if self._probe_busy or now - self._probe_last < KB_PROBE_COOLDOWN:
                return {"ok": False, "result": "busy", "message": "방금 시험했거나 시험 중입니다. 잠시 뒤에 다시 누르세요. 아무것도 보내지 않았습니다."}
            self._probe_busy = True
        try:
            return self._kb_probe_once(s, env)
        finally:
            with self._probe_gate:
                self._probe_busy, self._probe_last = False, time.monotonic()

    def _kb_probe_once(self, s: dict, env: str) -> dict:
        if self.settings_path:
            self.append_change_log({"ts": time.strftime("%Y-%m-%d %H:%M:%S"), "section": "kbfinder", "action": "probe"},
                                   "설정 변경 기록을 쓸 수 없어 아무것도 보내지 않았습니다")
        t0 = time.monotonic()
        if not os.environ.get(env, "").strip():
            result, message = "no_token", f"이 PC에 환경변수 {env} 가 설정돼 있지 않습니다. 아무것도 보내지 않았습니다."
        else:
            try:
                KbFinder(s["url"], token_env=env, timeout=s["timeout"], ca_file=s["ca_file"] or None).search(
                    KB_PROBE_QUERY, page_size=1)
                result, message = "ok", "KB Finder 가 응답했습니다."
            except KbFinderError as e:
                result = "rejected" if e.status in (401, 403) else "unreachable" if e.status == 0 else "error"
                message = {"rejected": "서비스가 토큰을 거부했습니다(만료·폐기·권한 없음).",
                           "unreachable": "서비스에 연결하지 못했습니다(주소·네트워크·인증서 확인).",
                           "error": "서비스가 오류로 응답했습니다."}[result]
            except (ValueError, OSError):
                result, message = "unreachable", "저장된 주소나 CA 파일을 사용할 수 없습니다."
        ms = round((time.monotonic() - t0) * 1000)
        if self.settings_path:
            try:
                self.append_change_log({"ts": time.strftime("%Y-%m-%d %H:%M:%S"), "section": "kbfinder",
                                        "action": "probe_result", "result": result, "ms": ms}, "")
            except ValueError:
                pass
        return {"ok": result == "ok", "result": result, "message": message, "ms": ms}

    def settings_view(self) -> dict:
        return {"settings": self.settings, "path": str(self.settings_path or ""),
                "typed_keys": sorted(k for k, v in self.keys.items() if v),
                "saved_keys": sorted(self.saved_keys), "key_storage": self.secrets.scheme if self.secrets else "",
                "roles": {r: list(c) for r, c in S.role_map(self.settings).items()},
                "server_models": list(self.server_models),
                "mcp_connected": sorted(self.mcp.clients),
                "runners": list(RUNNERS)}

    def settings_update(self, body: dict) -> dict:
        section, value = body.get("section"), body.get("value")
        if section not in SECTIONS or not isinstance(value, dict):
            raise ValueError(f"section 은 {', '.join(SECTIONS)} 중 하나이고 value 는 객체여야 합니다")
        with self.lock:
            old = self.settings
            clean = S.validate({**old, section: value})          # refuses before anything changes
            if section in ("embedding", "rerank", "vectordb"):
                field = "url" if section == "vectordb" else "base_url"
                typed = body.get("key")
                if isinstance(typed, str) and typed:
                    self.keys[section] = typed
                    self.saved_keys.discard(section)
                    self.remember_key(section, clean, bool(body.get("save_key", True)))
                elif clean[section][field] != old[section][field] or clean[section]["api_key_env"]:
                    self.keys.pop(section, None)                 # never carry a key to another address
                    self.saved_keys.discard(section)
            if section == "kbfinder":
                self.kb_tools(clean)                             # an unusable address or CA file refuses the save
            self.log_settings_change(section, old, clean, bool(isinstance(body.get("key"), str) and body.get("key")))
            self.settings = clean
            self.persist()
            self.load_saved_keys()
            if section == "models":
                self.catalog = S.catalog(self.settings)
            self.refresh_vector_tool()
            self.refresh_kb_tools()
            self.refresh_web_tools()
        return self.settings_view()

    # -- saved MCP servers --------------------------------------------------------------------------------
    def mcp_connect(self, name: str, token: str = "") -> dict:
        entry = self.settings["mcp"].get(name)
        if entry is None:
            raise ValueError("그 이름으로 저장된 서버가 없습니다")
        d = dict(entry)
        deferred = bool(d.pop("deferred", False))
        if token:
            d["headers"] = {"Authorization": f"Bearer {token}"}      # memory only: not part of the saved entry
            d.pop("bearer_env", None)
        added = self.mcp.add_server(ServerConfig.from_dict(name, d), deferred=deferred)
        return {"added": added, "report": self.mcp.report[-30:]}

    def mcp_remove(self, name: str) -> dict:
        self.mcp.remove(name)
        with self.lock:
            self.settings["mcp"].pop(name, None)
            self.persist()
        return {"ok": True}

    # -- benchmark ----------------------------------------------------------------------------------------
    def do_bench(self, job, body: dict) -> None:
        router = self.new_router()
        runners = [r for r in body.get("runners") or [] if r in RUNNERS] or ["baseline"]
        path = str(body.get("cases") or "").strip() or str(cases_path())
        cases = load_cases([path])
        limit = int(body.get("limit") or 0)
        cases = cases[:limit] if limit > 0 else cases
        judge = llm_judge(router, "reasoning") if body.get("judge") else None
        reports, comparisons = [], []
        for name in runners:
            if job.cancel.is_set():
                break
            report = run_bench(cases, make_runner(name, router), label=name, judge=judge,
                               repeats=min(5, max(1, int(body.get("repeats") or 1))), save_answers=True,
                               cancelled=job.cancel.is_set,
                               on_record=lambda r, n=name: job.emit({"t": "record", "runner": n, "id": r["id"],
                                                                    "pass": r.get("pass"), "seconds": r.get("seconds"),
                                                                    "error": r.get("error")}))
            reports.append(report)
        if not job.cancel.is_set():
            comparisons = [compare(reports[0], r) for r in reports[1:]]
        self.bench_report = {"reports": reports, "comparisons": comparisons, "cancelled": job.cancel.is_set(),
                             "fake_server": self.fake_server}
        job.result = self.bench_report
