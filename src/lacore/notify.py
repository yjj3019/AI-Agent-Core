"""Outbound connectors: where an unattended agent puts what it has to say.

A `Notifier` holds named sinks (a file, a callable, a webhook). `send()` tries every requested target on its own:
one dead target never blocks the others, and nothing it raises reaches the agent. Text is redacted, stripped of
terminal escape sequences and capped before it leaves. The webhook sink refuses non-http(s) URLs, refuses hosts
that resolve to private / loopback / link-local addresses unless the operator opts in, does not follow redirects,
and reads its token from an environment variable (never from a config file).

Honest limits: the address check resolves the name once and the HTTP library resolves it again (a DNS-rebinding
host could differ between the two); a webhook that times out is reported as "unknown", not retried, because a
retry could deliver the message twice.
"""
from __future__ import annotations

import http.client
import ipaddress
import json
import os
import socket
import ssl
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Callable

from . import pii, textsafe
from .memory import _lock_for, rotate_if_big
from .redact import redact

MAX_TEXT = 4000


def clean(text: str) -> str:
    return redact(textsafe.strip(str(text)))[:MAX_TEXT]


class FileSink:
    """Appends one JSON line per message. Good default: a human or another program reads it later."""

    def __init__(self, path, max_bytes: int = 8 * 1024 * 1024):
        self.path = Path(path)
        self.max_bytes = max_bytes                # past this the file becomes <name>.1 (0 = never rotate)
        self._lock = _lock_for(self.path)

    def send(self, subject: str, text: str, meta: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        rec = json.dumps({"subject": subject, "text": text, "meta": meta}, ensure_ascii=False)
        with self._lock:
            rotate_if_big(self.path, self.max_bytes)
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(rec + "\n")


class CallableSink:
    def __init__(self, fn: Callable[[str, str, dict], None]):
        self.fn = fn

    def send(self, subject: str, text: str, meta: dict) -> None:
        self.fn(subject, text, meta)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **kw):
        return None


def _public(host: str, port: int) -> bool:
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError:
        return False
    for info in infos:
        ip = ipaddress.ip_address(info[4][0].split("%")[0])
        if not ip.is_global or ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved or ip.is_unspecified:
            return False
    return bool(infos)


def _public_ip(host: str, port: int) -> str | None:
    """Resolve ONCE and return an address only when every answer is public; the caller then connects to exactly that
    address, so a second DNS answer (rebinding) can never redirect the request to an internal host."""
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError:
        return None
    ips = [i[4][0].split("%")[0] for i in infos]
    if not ips:
        return None
    for ip_text in ips:
        ip = ipaddress.ip_address(ip_text)
        if not ip.is_global or ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved or ip.is_unspecified:
            return None
    return ips[0]


class _PinnedHTTP(http.client.HTTPConnection):
    """Connects to a fixed address while the Host header keeps the real name."""

    def __init__(self, host, port=None, timeout=10.0, pinned_ip: str = ""):
        super().__init__(host, port, timeout=timeout)
        self._pinned = pinned_ip

    def connect(self):
        self.sock = socket.create_connection((self._pinned or self.host, self.port), self.timeout)


class _PinnedHTTPS(http.client.HTTPSConnection):
    """Same, with TLS verified against the real host name (not the address)."""

    def __init__(self, host, port=None, timeout=10.0, pinned_ip: str = ""):
        super().__init__(host, port, timeout=timeout, context=ssl.create_default_context())
        self._pinned = pinned_ip

    def connect(self):
        raw = socket.create_connection((self._pinned or self.host, self.port), self.timeout)
        self.sock = self._context.wrap_socket(raw, server_hostname=self.host)


class WebhookSink:
    def __init__(self, url: str, token_env: str | None = None, allow_private: bool = False, timeout: float = 10.0):
        u = urllib.parse.urlsplit(url)
        if u.scheme not in ("http", "https") or not u.hostname:
            raise ValueError("webhook url must be http or https")
        if u.username or u.password:
            raise ValueError("put the token in token_env, not in the url")
        self.url, self.token_env, self.allow_private, self.timeout = url, token_env, allow_private, timeout
        self._u = u

    def send(self, subject: str, text: str, meta: dict) -> None:
        port = self._u.port or (443 if self._u.scheme == "https" else 80)
        pinned = None
        if not self.allow_private:
            pinned = _public_ip(self._u.hostname, port)
            if pinned is None:
                raise RuntimeError("webhook host is not a public address (set allow_private to use it)")
        headers = {"Content-Type": "application/json"}
        if self.token_env:
            tok = os.environ.get(self.token_env)
            if not tok:
                raise RuntimeError(f"environment variable {self.token_env} is not set")
            headers["Authorization"] = f"Bearer {tok}"
        body = json.dumps({"subject": subject, "text": text, "meta": meta}, ensure_ascii=False).encode("utf-8")
        if pinned is not None:
            cls = _PinnedHTTPS if self._u.scheme == "https" else _PinnedHTTP
            conn = cls(self._u.hostname, port, self.timeout, pinned)
            path = (self._u.path or "/") + (("?" + self._u.query) if self._u.query else "")
            try:
                conn.request("POST", path, body=body, headers=headers)
                r = conn.getresponse()
                r.read(1024)
                if r.status >= 300:                       # redirects are refused, errors reported
                    raise RuntimeError(f"webhook answered HTTP {r.status}")
            except (TimeoutError, OSError, http.client.HTTPException) as e:
                raise RuntimeError(f"webhook outcome unknown ({type(e).__name__}); not retried") from None
            finally:
                conn.close()
            return
        req = urllib.request.Request(self.url, data=body, headers=headers, method="POST")
        opener = urllib.request.build_opener(_NoRedirect)
        try:
            with opener.open(req, timeout=self.timeout) as r:
                r.read(1024)
        except urllib.error.HTTPError as e:
            e.close()
            raise RuntimeError(f"webhook answered HTTP {e.code}") from None
        except (TimeoutError, OSError) as e:
            raise RuntimeError(f"webhook outcome unknown ({type(e).__name__}); not retried") from None


class Notifier:
    def __init__(self, sinks: dict | None = None, mask_pii: "bool | tuple[str, ...]" = False, pii_exempt: tuple[str, ...] = ("outbox",)):
        """mask_pii: True (or a tuple of kinds, see pii.mask) masks personal data in every message before it is
        handed to a sink, except sinks named in pii_exempt (the local outbox keeps the original for the operator)."""
        self.sinks: dict = dict(sinks or {})
        self.mask_pii, self.pii_exempt = mask_pii, tuple(pii_exempt)

    def add(self, name: str, sink) -> None:
        self.sinks[name] = sink

    def send(self, targets: list[str], subject: str, text: str, meta: dict | None = None) -> dict[str, str]:
        """Returns {target: "ok" | "<why it failed>"}. Never raises."""
        subject, text, meta = clean(subject)[:200], clean(text), dict(meta or {})
        out: dict[str, str] = {}
        for name in targets:
            sink = self.sinks.get(name)
            if sink is None:
                out[name] = "no such target"
                continue
            try:
                if self.mask_pii and name not in self.pii_exempt:
                    kinds = self.mask_pii if isinstance(self.mask_pii, tuple) else ("rrn", "card", "email", "phone")
                    sink.send(pii.mask(subject, kinds), pii.mask(text, kinds), meta)
                else:
                    sink.send(subject, text, meta)
                out[name] = "ok"
            except Exception as e:
                out[name] = redact(f"{type(e).__name__}: {e}")[:200]
        return out
