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
        raise ValueError(f"{field} takes the NAME of an environment variable (letters, digits, _), not a key")
    return value


def _url(value, field: str) -> str:
    value = str(value or "").strip()
    if not value:
        return ""
    u = urlsplit(value)
    if u.scheme not in ("http", "https") or not u.netloc:
        raise ValueError(f"{field} must start with http:// or https://")
    if u.username or u.password or u.query or u.fragment:
        raise ValueError(f"{field} must not carry a user name, password or query: use a key environment variable")
    return value


def _bool(v, what: str) -> bool:
    if isinstance(v, bool):
        return v
    if isinstance(v, str) and v.strip().lower() in ("true", "false", "1", "0", "yes", "no", "on", "off"):
        return v.strip().lower() in ("true", "1", "yes", "on")
    if isinstance(v, int) and v in (0, 1):
        return bool(v)
    raise ValueError(f"{what} must be true or false, not {v!r}")


def _section(name: str, value) -> dict:
    if not isinstance(value, dict):
        raise ValueError(f"{name} must be an object")
    out = copy.deepcopy(DEFAULTS[name])
    for k, v in value.items():
        if k not in out:
            raise ValueError(f"unknown setting {name}.{k}")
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
        raise ValueError("kbfinder.api_key_env must be a variable named LACORE_KBFINDER_... "
                         "(e.g. LACORE_KBFINDER_TOKEN); other variables are not sent to KB Finder")
    if name == "kbfinder" and not out["enabled"]:
        out["web_search"] = False            # public web search never stays on without KB Finder itself
    if name == "kbfinder" and out["url"]:
        u = urlsplit(out["url"])
        if u.scheme != "https" and not (u.scheme == "http" and _loopback(u.hostname)):
            raise ValueError("kbfinder.url must be https, or http to this machine (localhost / 127.0.0.1)")
    return out


def validate(data: dict) -> dict:
    """A complete, clean copy. Raises ValueError for anything unknown or anything that looks like a secret."""
    if not isinstance(data, dict) or set(data) - set(DEFAULTS):
        raise ValueError(f"unknown settings sections: {sorted(set(data) - set(DEFAULTS)) if isinstance(data, dict) else data!r}")
    out = {n: _section(n, data.get(n, {})) for n in ("model", "embedding", "rerank", "vectordb", "kbfinder")}
    out["roles"] = {}
    for section in ("roles", "models", "mcp"):
        if not isinstance(data.get(section) or {}, dict):
            raise ValueError(f"{section} must be an object")
    for role, chain in (data.get("roles") or {}).items():
        if role not in DEFAULT_ROLE_MAP:
            raise ValueError(f"unknown role {role!r}")
        if chain is None:
            continue
        if not isinstance(chain, (list, tuple)):
            raise ValueError(f"roles.{role} must be a list of model ids")
        ids = [str(m).strip() for m in chain if str(m).strip()]
        if ids:
            out["roles"][role] = ids
    out["models"] = {}
    for mid, m in (data.get("models") or {}).items():
        if not isinstance(m, dict) or set(m) - {"context_window", "vision", "native_tools"}:
            raise ValueError(f"model entry {mid!r} takes context_window, vision, native_tools")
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
        raise ValueError(f"unknown MCP keys: {sorted(set(entry) - MCP_KEYS) if isinstance(entry, dict) else entry!r}")
    e = dict(entry)
    for flag in ("allow_write", "assume_readonly", "verify_tls", "deferred", "trust_annotations"):
        if flag in e:
            e[flag] = _bool(e[flag], f"mcp.{flag}")
    if "timeout" in e:
        try:
            e["timeout"] = min(3600.0, max(1.0, float(e["timeout"])))     # a call without a bound can hang a run forever
        except (TypeError, ValueError):
            raise ValueError("mcp.timeout must be a number of seconds") from None
    if "url" in e:
        e["url"] = _url(e["url"], "mcp.url")
    if "bearer_env" in e:
        e["bearer_env"] = _env_name(e["bearer_env"], "mcp.bearer_env")
    if "env" in e:
        if not isinstance(e["env"], dict):
            raise ValueError("mcp.env must be an object of NAME: value")
        for k, v in e["env"].items():
            if not _ENV_NAME.fullmatch(str(k)) or not isinstance(v, str):
                raise ValueError("mcp.env takes lines of NAME=value")
            literal = _ENV_REF.sub("", v)
            if (_SECRET_NAME.search(k) and literal.strip()) or redact(f"{k}={literal}") != f"{k}={literal}":
                raise ValueError(f"mcp.env {k}: do not store a secret here; write ${{NAME_OF_AN_ENVIRONMENT_VARIABLE}}")
    if "command" in e:
        if not isinstance(e["command"], list) or not all(isinstance(x, str) for x in e["command"]):
            raise ValueError("mcp.command must be a list of strings")
        line = " ".join(e["command"])
        if redact(line) != line:
            raise ValueError("the MCP command seems to contain a secret: pass it through an environment variable")
    return e


def load(path) -> dict:
    p = Path(path)
    if not p.exists():
        return validate({})
    try:
        return validate(json.loads(p.read_text("utf-8")))
    except (OSError, UnicodeError, ValueError, TypeError) as e:
        raise ValueError(f"settings file {p} cannot be used ({e}); fix or move it") from None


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
        raise ValueError("no model server address is set (Connect tab)")
    key = api_key(section, s, keys)
    kw.setdefault("timeout", data["model"]["timeout"])
    return ChatClient(s["base_url"], api_key=key, ca_file=s["ca_file"] or None, verify_tls=not s["insecure"], **kw)


def router_for(data: dict, keys: dict | None = None, **kw) -> Router:
    return Router(client_for(data, "model", keys, **kw), catalog(data), role_map=role_map(data))
