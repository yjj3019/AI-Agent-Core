"""Connection settings kept between runs: model server, role -> model map, embedding and rerank endpoints,
MCP servers and a vector database.

No secret is ever written: keys are referenced by the NAME of an environment variable (a typed key lives only in
the memory of the running console). The file lives in the user's profile, not in the project:
%LOCALAPPDATA%\\lacore\\settings.json (or ~/.config/lacore/settings.json, or $LACORE_SETTINGS).
"""
from __future__ import annotations

import copy
import json
import os
import re
from pathlib import Path
from urllib.parse import urlsplit

from .client import ChatClient, Router
from .kbfinder import _loopback
from .memory import _atomic_write
from .models import DEFAULT_ROLE_MAP, Catalog
from .redact import redact

DEFAULTS: dict = {
    "model": {"base_url": "", "api_key_env": "", "ca_file": "", "insecure": False, "timeout": 300.0},
    "roles": {},                      # role -> [model ids]; roles not listed keep the built-in chain
    "models": {},                     # model id -> {"context_window": int, "vision": bool, "native_tools": bool}
    "embedding": {"base_url": "", "api_key_env": "", "model": "BAAI/bge-m3", "ca_file": "", "insecure": False},
    "rerank": {"base_url": "", "api_key_env": "", "model": "BAAI/bge-reranker-v2-m3", "ca_file": "", "insecure": False,
               "enabled": True},
    "mcp": {},                        # name -> server entry (see MCP_KEYS)
    "vectordb": {"enabled": False, "url": "", "api_key_env": "", "ca_file": "", "insecure": False, "collection": "",
                 "text_field": "text", "source_field": "source", "vector_name": "", "limit": 6},
    # KB Finder (internal knowledge base). Off by default. web_search is a second switch, also off: it adds the two public
    # web search tools, and a person approves each public query before it leaves. The token is never stored here.
    "kbfinder": {"enabled": False, "url": "", "api_key_env": "LACORE_KBFINDER_TOKEN", "ca_file": "", "web_search": False,
                 "timeout": 70.0},
    # Public web tools (web_search through KB Finder's web search, and web_fetch). Everything is off by default. auto_allow lets
    # the console run them without asking a person each time; what leaves is masked first (see webtools.py). allow_domains and
    # internal_terms are one entry per line; the terms are never written to the change log or shown in an error.
    "web": {"enabled": False, "auto_allow": False, "fetch": False, "citation_gate": False, "allow_domains": "", "internal_terms": ""},
}
MCP_KEYS = {"url", "command", "env", "bearer_env", "ca_file", "read_tools", "assume_readonly", "allow_write", "verify_tls",
            "timeout", "deferred", "trust_annotations"}
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}")
_ENV_REF = re.compile(r"\$\{[A-Za-z_][A-Za-z0-9_]*\}")
_SECRET_NAME = re.compile(r"(?i)token|secret|passw|(?:^|_)(?:pass|pwd|pw)(?:_|$)|api_?key|(?:^|_)key$|credential|auth|cookie|private|signature|(?:^|_)salt(?:_|$)")


def default_path() -> Path:
    if p := os.environ.get("LACORE_SETTINGS"):
        return Path(p)
    base = os.environ.get("LOCALAPPDATA")
    return (Path(base) if base else Path.home() / ".config") / "lacore" / "settings.json"


def _env_name(value, field: str) -> str:
    value = str(value or "").strip()
    if value and not _ENV_NAME.fullmatch(value):
        # deliberately does not echo the value: someone may have pasted the key itself here
        raise ValueError(f"{field} 칸에는 키 값이 아니라 환경변수 '이름'(영문, 숫자, _)을 적으세요")
    return value


def _url(value, field: str) -> str:
    value = str(value or "").strip()
    if not value:
        return ""
    u = urlsplit(value)
    if u.scheme not in ("http", "https") or not u.netloc:
        raise ValueError(f"{field} 은(는) http:// 또는 https:// 로 시작해야 합니다")
    if u.username or u.password or u.query or u.fragment:
        raise ValueError(f"{field} 에 사용자 이름·비밀번호·쿼리를 넣지 마세요. 키는 환경변수로 지정하세요")
    return value


def _bool(v, what: str) -> bool:
    if isinstance(v, bool):
        return v
    if isinstance(v, str) and v.strip().lower() in ("true", "false", "1", "0", "yes", "no", "on", "off"):
        return v.strip().lower() in ("true", "1", "yes", "on")
    if isinstance(v, int) and v in (0, 1):
        return bool(v)
    raise ValueError(f"{what} 은(는) true 또는 false 여야 합니다(받은 값: {v!r})")


_DOMAIN = re.compile(r"(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}")


def _domain_lines(text: str) -> str:
    from .netsafe import _INTERNAL_SUFFIX
    out: list[str] = []
    for n, raw in enumerate(re.split(r"[\n,;]+", str(text or "")), 1):
        d = raw.strip().lower().rstrip(".")
        if not d:
            continue
        if not _DOMAIN.fullmatch(d) or d.endswith(_INTERNAL_SUFFIX):
            raise ValueError(f"web.allow_domains 의 {n}번째 항목은 example.com 처럼 공개 도메인 이름이어야 합니다 "
                             "(주소 전체, 경로, 와일드카드, IP, 사내 이름은 안 됩니다)")
        if d not in out:
            out.append(d)
    if len(out) > 100:
        raise ValueError("web.allow_domains 는 100개까지입니다")
    return "\n".join(out)


def _term_lines(text: str) -> str:
    from .webtools import MAX_TERM_LEN, MAX_TERMS, MIN_TERM
    out: list[str] = []
    for n, raw in enumerate(str(text or "").split("\n"), 1):
        t = raw.strip()
        if not t:
            continue
        # never echo the term: it is what the operator wants kept private
        if len(t) < MIN_TERM or len(t) > MAX_TERM_LEN or re.search(r"[\x00-\x08\x0b-\x1f\x7f]", t):
            raise ValueError(f"web.internal_terms 의 {n}번째 줄은 {MIN_TERM}~{MAX_TERM_LEN}자여야 하고 제어 문자가 없어야 합니다 "
                             "(너무 짧은 용어는 모든 검색어를 지워 버립니다)")
        if t.lower() not in (x.lower() for x in out):
            out.append(t)
    if len(out) > MAX_TERMS:
        raise ValueError(f"web.internal_terms 는 {MAX_TERMS}개까지입니다")
    return "\n".join(out)


def _section(name: str, value) -> dict:
    if not isinstance(value, dict):
        raise ValueError(f"{name} 은(는) 객체(JSON 오브젝트)여야 합니다")
    out = copy.deepcopy(DEFAULTS[name])
    for k, v in value.items():
        if k not in out:
            raise ValueError(f"알 수 없는 설정 항목입니다: {name}.{k}")
        default = out[k]
        if k in ("base_url", "url"):
            out[k] = _url(v, f"{name}.{k}")
            if name in ("embedding", "rerank"):
                out[k] = re.sub(r"/(embeddings|rerank)/*$", "", out[k].rstrip("/"))   # the full endpoint is often pasted
        elif k == "api_key_env":
            out[k] = _env_name(v, f"{name}.{k}")
        elif isinstance(default, bool):
            out[k] = default if v is None or v == "" else _bool(v, f"{name}.{k}")
        elif isinstance(default, (int, float)):
            out[k] = type(default)(v)
        else:
            out[k] = str(v or "").strip()
    if "timeout" in out:
        out["timeout"] = min(3600.0, max(1.0, out["timeout"]))
    if "limit" in out:
        out["limit"] = min(20, max(1, out["limit"]))
    if name == "kbfinder" and out["api_key_env"] and not re.fullmatch(r"LACORE_KBFINDER_[A-Z0-9_]*", out["api_key_env"]):
        # The token is sent to the address typed on the page, so this page may only name a variable made for KB Finder:
        # anything else (another service's token, a pasted token) would be sent to that address or echoed in an error.
        raise ValueError("kbfinder.api_key_env 는 LACORE_KBFINDER_ 로 시작하는 변수 이름이어야 합니다 "
                         "(예: LACORE_KBFINDER_TOKEN). 그 밖의 변수는 KB Finder 로 보내지 않습니다")
    if name == "web":
        out["allow_domains"] = _domain_lines(out["allow_domains"])
        out["internal_terms"] = _term_lines(out["internal_terms"])
        if not out["enabled"]:
            out["auto_allow"] = out["fetch"] = out["citation_gate"] = False         # nothing stays on without the main switch
    if name == "kbfinder" and not out["enabled"]:
        out["web_search"] = False            # public web search never stays on without KB Finder itself
    if name == "kbfinder" and out["url"]:
        u = urlsplit(out["url"])
        if u.scheme != "https" and not (u.scheme == "http" and _loopback(u.hostname)):
            raise ValueError("kbfinder.url 은 https 이거나, 이 PC 로 향하는 http(localhost / 127.0.0.1)여야 합니다")
    return out


def validate(data: dict) -> dict:
    """A complete, clean copy. Raises ValueError for anything unknown or anything that looks like a secret."""
    if not isinstance(data, dict) or set(data) - set(DEFAULTS):
        raise ValueError(f"알 수 없는 설정 구역입니다: {sorted(set(data) - set(DEFAULTS)) if isinstance(data, dict) else data!r}. "
                         "그 구역을 설정 파일에서 지우거나, --settings 로 다른 설정 파일을 지정하세요")
    out = {n: _section(n, data.get(n, {})) for n in ("model", "embedding", "rerank", "vectordb", "kbfinder", "web")}
    out["roles"] = {}
    for section in ("roles", "models", "mcp"):
        if not isinstance(data.get(section) or {}, dict):
            raise ValueError(f"{section} 은(는) 객체(JSON 오브젝트)여야 합니다")
    for role, chain in (data.get("roles") or {}).items():
        if role not in DEFAULT_ROLE_MAP:
            raise ValueError(f"알 수 없는 역할입니다: {role!r}")
        if chain is None:
            continue
        if not isinstance(chain, (list, tuple)):
            raise ValueError(f"roles.{role} 은(는) 모델 ID 목록이어야 합니다")
        ids = [str(m).strip() for m in chain if str(m).strip()]
        if ids:
            out["roles"][role] = ids
    out["models"] = {}
    for mid, m in (data.get("models") or {}).items():
        if not isinstance(m, dict) or set(m) - {"context_window", "vision", "native_tools"}:
            raise ValueError(f"모델 항목 {mid!r} 에는 context_window, vision, native_tools 만 쓸 수 있습니다")
        entry = {k: _bool(m[k], f"models.{mid}.{k}") for k in ("vision", "native_tools") if k in m}
        if m.get("context_window"):
            entry["context_window"] = max(2048, int(m["context_window"]))
        if entry:
            out["models"][str(mid)] = entry
    out["mcp"] = {}
    for name, entry in (data.get("mcp") or {}).items():
        out["mcp"][str(name)] = mcp_entry(entry)
    return out


def mcp_entry(entry: dict) -> dict:
    if not isinstance(entry, dict) or set(entry) - MCP_KEYS:
        raise ValueError(f"알 수 없는 MCP 항목입니다: {sorted(set(entry) - MCP_KEYS) if isinstance(entry, dict) else entry!r}")
    e = dict(entry)
    for flag in ("allow_write", "assume_readonly", "verify_tls", "deferred", "trust_annotations"):
        if flag in e:
            e[flag] = _bool(e[flag], f"mcp.{flag}")
    if "timeout" in e:
        try:
            e["timeout"] = min(3600.0, max(1.0, float(e["timeout"])))     # a call without a bound can hang a run forever
        except (TypeError, ValueError):
            raise ValueError("mcp.timeout 은 초 단위 숫자여야 합니다") from None
    if "url" in e:
        e["url"] = _url(e["url"], "mcp.url")
    if "bearer_env" in e:
        e["bearer_env"] = _env_name(e["bearer_env"], "mcp.bearer_env")
    if "env" in e:
        if not isinstance(e["env"], dict):
            raise ValueError("mcp.env 는 NAME: 값 형태의 객체여야 합니다")
        for k, v in e["env"].items():
            if not _ENV_NAME.fullmatch(str(k)) or not isinstance(v, str):
                raise ValueError("mcp.env 는 NAME=값 형태의 줄이어야 합니다")
            literal = _ENV_REF.sub("", v)
            if (_SECRET_NAME.search(k) and literal.strip()) or redact(f"{k}={literal}") != f"{k}={literal}":
                raise ValueError(f"mcp.env {k}: 비밀 값을 여기에 저장하지 마세요. ${{환경변수_이름}} 형태로 적으세요")
    if "command" in e:
        if not isinstance(e["command"], list) or not all(isinstance(x, str) for x in e["command"]):
            raise ValueError("mcp.command 는 문자열 목록이어야 합니다")
        line = " ".join(e["command"])
        if redact(line) != line:
            raise ValueError("MCP 명령에 비밀 값이 들어 있는 것 같습니다. 환경변수로 전달하세요")
    return e


def load(path) -> dict:
    p = Path(path)
    if not p.exists():
        return validate({})
    try:
        return validate(json.loads(p.read_text("utf-8")))
    except (OSError, UnicodeError, ValueError, TypeError) as e:
        raise ValueError(f"설정 파일 {p} 을(를) 사용할 수 없습니다({e}). 고치거나 다른 곳으로 옮기세요") from None


def save(path, data: dict) -> dict:
    clean = validate(data)
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write(p, json.dumps(clean, ensure_ascii=False, indent=2))
    return clean


def role_map(data: dict) -> dict[str, tuple[str, ...]]:
    return {**DEFAULT_ROLE_MAP, **{r: tuple(c) for r, c in data.get("roles", {}).items()}}


def catalog(data: dict, base: Catalog | None = None) -> Catalog:
    cat = base or Catalog()
    for mid, m in data.get("models", {}).items():
        cat.profiles[mid] = cat.get(mid).with_(**m)
    return cat


def api_key(section: str, entry: dict, keys: dict | None = None) -> str | None:
    """A key typed this run wins over the environment. A named variable that is not there is an error: going on
    without a key would only come back from the server as an unexplained 401."""
    if typed := (keys or {}).get(section):
        return typed
    if not entry["api_key_env"]:
        return None
    if value := os.environ.get(entry["api_key_env"]):
        return value
    # the name is not echoed: someone may have pasted the key itself into that field
    raise ValueError(f"{section}: '환경변수 이름' 칸에 적은 환경변수가 이 프로그램에 없습니다. 그 칸은 키 값이 아니라 "
                     "환경변수의 이름을 넣는 곳입니다. 칸을 비우고 '키 직접 입력'을 쓰거나, 환경변수를 만든 뒤 다시 시작하세요")


def key_address(data: dict, section: str) -> str:
    """The address a key of this section is for (embedding/rerank without their own address use the model server)."""
    s = data[section]
    return str(s.get("url") if section == "vectordb" else s.get("base_url") or data["model"]["base_url"])


def saved_keys(data: dict, settings_path) -> dict[str, str]:
    """The keys the console saved beside this settings file (secretstore.py), for command-line tools. Only for a section
    whose address is the one the key was saved for; a named environment variable that exists wins. Creates nothing."""
    from .secretstore import SecretStore
    path = Path(settings_path).with_name("secrets.json")
    if not path.exists():
        return {}
    store, out = SecretStore(path), {}
    for section in ("model", "embedding", "rerank", "vectordb"):
        env = data[section].get("api_key_env")
        if env and os.environ.get(env):
            continue
        if value := store.get(section, key_address(data, section)):
            out[section] = value
    return out


def client_for(data: dict, section: str = "model", keys: dict | None = None, **kw) -> ChatClient:
    """The client of one endpoint. embedding/rerank without their own base_url use the model server and its key;
    with their own base_url they only ever get their own key."""
    keys = keys or {}
    s = data[section]
    if section != "model" and not s["base_url"]:
        section, s = "model", data["model"]
    if not s["base_url"]:
        raise ValueError("모델 서버 주소가 설정돼 있지 않습니다(연결 탭)")
    key = api_key(section, s, keys)
    kw.setdefault("timeout", data["model"]["timeout"])
    return ChatClient(s["base_url"], api_key=key, ca_file=s["ca_file"] or None, verify_tls=not s["insecure"], **kw)


def router_for(data: dict, keys: dict | None = None, **kw) -> Router:
    return Router(client_for(data, "model", keys, **kw), catalog(data), role_map=role_map(data))
