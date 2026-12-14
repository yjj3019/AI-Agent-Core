"""Acceptance checks against a REAL OpenAI-compatible server (vLLM, llama.cpp, ...).

The unit tests of this project only talk to stub servers. This module is the harness that answers the question
"does it actually work with our served models?". It never raises: every check yields a result record
{id, title, status: pass|fail|skip|error, detail, ms, model?}. Nothing here is mocked; if the server is
unreachable the checks fail, they do not pretend.

CLI:  python -m lacore.accept --base-url http://host:8000/v1 --out report.json [--api-key-env NAME]
                              [--ca-file ca.pem] [--models a,b] [--long-tokens 30000]
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
from typing import Callable, Iterable

from .budget import estimate_tokens
from .client import ChatClient, Router
from .errors import LLMError
from .loop import AgentLoop
from .models import Catalog
from .probe import probe_model
from .redact import redact
from .tools import ToolRegistry, ToolSpec

CHECKS = ("models", "chat", "korean", "stream", "tools_native", "tools_text", "vision", "long_context",
          "embed", "rerank", "concurrency", "adaptive")

_FILLER = ("The quarterly maintenance window covers kernel updates, certificate rotation and capacity review. "
           "분기별 점검 일정은 커널 업데이트, 인증서 교체, 용량 검토를 포함한다. ")


def _rec(cid: str, title: str, status: str, detail: str = "", ms: int = 0, model: str | None = None) -> dict:
    r = {"id": cid, "title": title, "status": status, "detail": redact(str(detail))[:600], "ms": ms}
    if model:
        r["model"] = model
    return r


def _timed(fn: Callable[[], tuple[bool | None, str]], cid: str, title: str, model: str | None = None) -> dict:
    t0 = time.monotonic()
    try:
        ok, detail = fn()
        status = "skip" if ok is None else ("pass" if ok else "fail")   # None = not applicable on this server
    except LLMError as e:
        status, detail = "error", f"{e.reason.value}: {e}"
    except Exception as e:                           # a check must never take the harness down
        status, detail = "error", f"{type(e).__name__}: {e}"
    return _rec(cid, title, status, detail, int((time.monotonic() - t0) * 1000), model)


def _adder(registry: ToolRegistry) -> None:
    registry.register(ToolSpec(
        "add_numbers", "Add two integers and return the sum.",
        {"type": "object", "properties": {"a": {"type": "integer"}, "b": {"type": "integer"}},
         "required": ["a", "b"]}, lambda a, b: str(a + b), readonly=True))


def run_accept(client: ChatClient, catalog: Catalog | None = None, *, models: Iterable[str] | None = None,
               checks: Iterable[str] | None = None, long_tokens: int = 30000, embed_model: str | None = None,
               rerank_model: str | None = None, timeout: float = 180,
               on_result: Callable[[dict], None] | None = None,
               cancel: threading.Event | None = None, role_map: dict | None = None,
               embed_client: ChatClient | None = None, rerank_client: ChatClient | None = None) -> dict:
    """embed_client / rerank_client: when those models are served from another address than the chat models."""
    catalog = catalog or Catalog()
    want = set(checks or CHECKS)
    results: list[dict] = []

    def emit(r: dict) -> None:
        results.append(r)
        if on_result:
            try:
                on_result(r)
            except Exception:
                pass

    def stop() -> bool:
        return bool(cancel and cancel.is_set())

    served: list[str] = []
    fake = [False]
    if "models" in want:
        def listing() -> tuple[bool, str]:
            nonlocal served
            raw = client.models_raw()
            fake[0] = bool(raw.get("lacore_fake"))
            served = [r["id"] for r in raw.get("data", []) if isinstance(r, dict) and isinstance(r.get("id"), str)]
            expected = [m for m in (models or []) if m]
            missing = [m for m in expected if m not in served]
            return (bool(served) and not missing,
                    f"{len(served)} models served" + (f"; missing: {', '.join(missing)}" if missing else ""))
        emit(_timed(listing, "models", "GET /models lists the served models"))

    chat_ids = [m for m in (models or [p for p in catalog.profiles if catalog.profiles[p].kind == "chat"])
                if catalog.get(m).kind == "chat"]
    if served:
        chat_ids = [m for m in chat_ids if m in served] or chat_ids
    emb = embed_model or next((p for p, v in catalog.profiles.items() if v.kind == "embedding"), None)
    rer = rerank_model or next((p for p, v in catalog.profiles.items() if v.kind == "rerank"), None)

    for mid in chat_ids:
        if stop():
            break
        prof = catalog.get(mid)
        if "chat" in want:
            def basic(m=mid) -> tuple[bool, str]:
                r = client.chat(m, [{"role": "user", "content": "Reply with exactly the single word: PONG"}],
                                max_tokens=2048, temperature=0, timeout=timeout)
                return "PONG" in r.content.upper(), f"finish={r.finish_reason} out={r.content[:80]!r}"
            emit(_timed(basic, "chat", "plain chat answers", mid))
        if "korean" in want and not stop():
            def ko(m=mid) -> tuple[bool, str]:
                r = client.chat(m, [{"role": "user", "content": "대한민국의 수도는 어디입니까? 한 단어로만 답하세요."}],
                                max_tokens=2048, temperature=0, timeout=timeout)
                return "서울" in r.content, f"out={r.content[:80]!r}"
            emit(_timed(ko, "korean", "Korean answer", mid))
        if "stream" in want and not stop():
            def st(m=mid) -> tuple[bool, str]:
                got: list[str] = []
                r = client.chat(m, [{"role": "user", "content": "Count from 1 to 5, separated by spaces."}],
                                max_tokens=2048, temperature=0, on_delta=got.append, timeout=timeout)
                return bool(got) and "".join(got).strip() == r.content.strip(), \
                    f"{len(got)} deltas; first at stream start; finish={r.finish_reason}"
            emit(_timed(st, "stream", "streaming deltas equal the final text", mid))
        if "tools_native" in want and not stop():
            def tn(m=mid) -> tuple[bool, str]:
                p = probe_model(client, m, vision=False, timeout=timeout)
                if "native_tools" not in p:
                    return False, f"undetermined: {p.get('error')}"
                return p["native_tools"] is True, f"native_tools={p['native_tools']}"
            emit(_timed(tn, "tools_native", "native tool calling", mid))
        if "tools_text" in want and not stop():
            def tt(m=mid) -> tuple[bool | None, str]:
                reg = ToolRegistry()
                _adder(reg)
                cat = Catalog()
                cat.profiles[m] = catalog.get(m).with_(native_tools=False)
                router = Router(client, cat, role_map={"x": (m,)})
                res = AgentLoop(router, reg, role="x", max_iterations=6, text_tool_calls=True).run(
                    "Use the add_numbers tool to add 1234 and 4321, then state the sum.")
                if "5555" in res.final.replace(",", ""):
                    return True, f"stop={res.stop_reason} final={res.final[:80]!r}"
                # The model generated tokens but the server returned empty content: the server's own tool-call
                # parser removed the <tool_call> block from the text. That is a server property, not a model
                # failure; it only matters when native tool calling does not work either.
                swallowed = (res.stop_reason == "empty" and not res.final
                             and (res.usage or {}).get("completion_tokens", 0) > 0)
                native_ok = any(x["id"] == "tools_native" and x.get("model") == m and x["status"] == "pass"
                                for x in results)
                if swallowed and native_ok:
                    return None, ("server strips <tool_call> text from content (generated "
                                  f"{res.usage.get('completion_tokens')} tokens, empty reply); native tool calling "
                                  "passes, so use that path for this model")
                if swallowed:
                    return False, ("server strips <tool_call> text from content AND native tool calling did not "
                                   "pass: this model cannot call tools on this server")
                return False, f"stop={res.stop_reason} final={res.final[:80]!r}"
            emit(_timed(tt, "tools_text", "text-format tool calling (fallback path)", mid))
        if "vision" in want and prof.vision and not stop():
            def vi(m=mid) -> tuple[bool, str]:
                p = probe_model(client, m, vision=True, timeout=timeout)
                if "vision" not in p:
                    return False, f"undetermined: {p.get('error')}"
                return p["vision"] is True, f"vision={p['vision']}"
            emit(_timed(vi, "vision", "reads a solid-red image", mid))
        if "long_context" in want and not stop():
            def lc(m=mid) -> tuple[bool, str]:
                n = max(1000, min(long_tokens, prof.context_window - 4096))
                reps = max(1, n // max(1, estimate_tokens(_FILLER)))
                half = _FILLER * (reps // 2)
                text = f"{half}\nThe vault access code is ZX-4417-QK.\n{_FILLER * (reps - reps // 2)}"
                r = client.chat(m, [{"role": "user", "content": text + "\n\nWhat is the vault access code? "
                                                                  "Answer with the code only."}],
                                max_tokens=4096, temperature=0, timeout=max(timeout, 600))
                return "ZX-4417-QK" in r.content, f"~{estimate_tokens(text)} tokens; out={r.content[:60]!r}"
            emit(_timed(lc, "long_context", f"needle in ~{long_tokens} tokens", mid))

    if "embed" in want and emb and not stop():
        def em() -> tuple[bool, str]:
            v = (embed_client or client).embed(["서버 재부팅 절차", "How to reboot a server", "바나나 케이크 레시피"], model=emb)
            dim = len(v[0])

            def cos(a, b):
                return sum(x * y for x, y in zip(a, b)) / ((sum(x * x for x in a) ** .5) * (sum(y * y for y in b) ** .5))
            near, far = cos(v[0], v[1]), cos(v[0], v[2])
            return dim > 0 and near > far, f"dim={dim} cross-lingual sim={near:.3f} vs unrelated={far:.3f}"
        emit(_timed(em, "embed", "embedding is cross-lingual and ordered", emb))
    if "rerank" in want and rer and not stop():
        def rk() -> tuple[bool, str]:
            docs = ["바나나 케이크 굽는 법", "OpenShift 노드를 드레인하는 절차", "축구 경기 일정"]
            pairs = (rerank_client or client).rerank("OpenShift 노드 점검 방법", docs, model=rer)
            return pairs[0][0] == 1, f"order={[i for i, _ in pairs]}"
        emit(_timed(rk, "rerank", "reranker ranks the relevant document first", rer))

    if "concurrency" in want and chat_ids and not stop():
        def cc() -> tuple[bool, str]:
            m, n, lat, errs, lock = chat_ids[0], 4, [], [], threading.Lock()

            def call() -> int:
                t0 = time.monotonic()
                client.chat(m, [{"role": "user", "content": "Say OK."}], max_tokens=1024, temperature=0,
                            timeout=timeout)
                return int((time.monotonic() - t0) * 1000)

            def one() -> None:
                try:
                    ms = call()
                    with lock:
                        lat.append(ms)
                except LLMError as e:
                    with lock:
                        errs.append(e.reason.value)
                except Exception as e:                  # a thread must never vanish without a trace
                    with lock:
                        errs.append(type(e).__name__)
            base = call()                               # single-request baseline to tell queueing from slowness
            ts = [threading.Thread(target=one) for _ in range(n)]
            [t.start() for t in ts]
            [t.join() for t in ts]
            lat.sort()
            if len(lat) + len(errs) != n:
                errs.append("missing_result")
            note = ""
            if lat and lat[-1] > max(3 * base, 2000):   # informational: the server queued or throttled a request
                note = f"; slowest {lat[-1]}ms is {lat[-1] / max(base, 1):.0f}x the single-request baseline (queueing?)"
            return not errs, f"{n} parallel requests; baseline={base}ms; latencies ms={lat}; errors={errs}{note}"
        emit(_timed(cc, "concurrency", "4 parallel requests (subagent fan-out)", chat_ids[0]))

    if "adaptive" in want and not stop():
        def ad() -> tuple[bool, str]:
            from .routing import AdaptiveAgent
            reg = ToolRegistry()
            _adder(reg)
            r = AdaptiveAgent(Router(client, catalog, role_map=role_map), reg, max_calls=30).run("What is 2+2? Answer with the number.")
            return r.result.ok, f"tiers={r.tiers} stop={r.result.stop_reason} final={r.result.final[:60]!r}"
        emit(_timed(ad, "adaptive", "AdaptiveAgent end to end", None))

    summary = {s: sum(1 for r in results if r["status"] == s) for s in ("pass", "fail", "error", "skip")}
    return {"base_url": client.base_url, "time": time.strftime("%Y-%m-%d %H:%M:%S"), "summary": summary,
            "results": results, "fake_server": fake[0],
            "note": ("DEV SERVER (fake) - NOT a validation of real models" if fake[0]
                     else "produced by lacore.accept against the server above")}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m lacore.accept", description=__doc__.splitlines()[0])
    ap.add_argument("--base-url")
    ap.add_argument("--settings", nargs="?", const="", help="use the console's saved settings (optionally a file)")
    ap.add_argument("--out", required=True)
    ap.add_argument("--api-key-env")
    ap.add_argument("--ca-file")
    ap.add_argument("--embed-model", help="embedding model id served at --base-url (for the embed check)")
    ap.add_argument("--rerank-model", help="rerank model id served at --base-url (for the rerank check)")
    ap.add_argument("--models", default="")
    ap.add_argument("--checks", default="")
    ap.add_argument("--long-tokens", type=int, default=30000)
    ap.add_argument("--timeout", type=float, default=180)
    a = ap.parse_args(argv)
    extra: dict = {}
    if a.settings is not None:
        from . import settings as S
        path = a.settings or S.default_path()
        cfg = S.load(path)
        keys = S.saved_keys(cfg, path)
        client = S.client_for(cfg, "model", keys, max_retries=1, timeout=a.timeout)
        extra = {"catalog": S.catalog(cfg), "role_map": S.role_map(cfg),
                 "embed_model": cfg["embedding"]["model"], "rerank_model": cfg["rerank"]["model"],
                 "embed_client": S.client_for(cfg, "embedding", keys, max_retries=1, timeout=a.timeout),
                 "rerank_client": S.client_for(cfg, "rerank", keys, max_retries=1, timeout=a.timeout)}
    elif a.base_url:
        key = os.environ.get(a.api_key_env) if a.api_key_env else None
        client = ChatClient(a.base_url, api_key=key, timeout=a.timeout, max_retries=1, ca_file=a.ca_file)
        extra = {k: v for k, v in (("embed_model", a.embed_model), ("rerank_model", a.rerank_model)) if v}
    else:
        ap.error("--base-url or --settings is required")
    models = [m.strip() for m in a.models.split(",") if m.strip()] or None
    checks = [c.strip() for c in a.checks.split(",") if c.strip()] or None
    rep = run_accept(client, models=models, checks=checks, long_tokens=a.long_tokens, timeout=a.timeout, **extra,
                     on_result=lambda r: print(f"[{r['status']:5}] {r['id']:13} {r.get('model', ''):45} {r['detail'][:90]}"))
    with open(a.out, "w", encoding="utf-8") as f:
        json.dump(rep, f, indent=2, ensure_ascii=False)
    print(rep["summary"], file=sys.stderr)
    return 0 if not (rep["summary"]["fail"] or rep["summary"]["error"]) else 1


if __name__ == "__main__":
    raise SystemExit(main())
