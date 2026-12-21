"""Reaching a public web server without reaching an internal one.

Shared by the webhook sink (`notify.py`) and the web tools (`webtools.py`). What it does:

  * `public_ip` resolves a host name ONCE and returns an address only when every answer is a public one; the caller
    then connects to exactly that address (`PinnedHTTP` / `PinnedHTTPS`), so a second DNS answer (rebinding) cannot
    send the request to an internal host. IPv4 addresses written inside an IPv6 one are judged as IPv4.
  * `url_problem` refuses addresses that different parsers read differently (user info, backslashes, numeric hosts
    such as 2130706433 or 0x7f.1, control characters), which is how a filter and a client end up disagreeing.
  * `fetch` is a plain GET that follows a few redirects and re-checks, re-resolves and re-pins EVERY hop, never sends
    cookies or credentials, reads at most `max_bytes` and gives up at a wall-clock deadline.

Honest limits: a connection goes straight to the resolved address, so a system proxy is not used; on a network that
only allows a proxy this fails with a plain connection error (live behaviour there is not covered by the tests).
There is deliberately no switch here to allow a private address: tests inject a resolver through the private
`_resolve` argument, which nothing in the settings or in tool arguments can reach.
"""
from __future__ import annotations

import http.client
import ipaddress
import re
import socket
import ssl
import time
import urllib.parse
from dataclasses import dataclass

_V6_EMBEDDED = tuple(ipaddress.ip_network(n) for n in ("64:ff9b::/96", "64:ff9b:1::/48", "2002::/16", "2001::/32"))


def _blocked(ip) -> bool:
    if ip.version == 6:
        if ip.ipv4_mapped is not None:
            return _blocked(ip.ipv4_mapped)
        if any(ip in n for n in _V6_EMBEDDED):          # NAT64, 6to4, Teredo carry an IPv4 address this check cannot judge
            return True
    return (not ip.is_global or ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast
            or ip.is_reserved or ip.is_unspecified)


def _public(host: str, port: int) -> bool:
    return _public_ip(host, port) is not None


def _public_ip(host: str, port: int) -> str | None:
    """Resolve ONCE and return an address only when every answer is public; the caller then connects to exactly that
    address, so a second DNS answer (rebinding) can never redirect the request to an internal host."""
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        return None
    ips = [i[4][0].split("%")[0] for i in infos]
    if not ips:
        return None
    for ip_text in ips:
        try:
            if _blocked(ipaddress.ip_address(ip_text)):
                return None
        except ValueError:
            return None
    return ips[0]


public_ip = _public_ip


class PinnedHTTP(http.client.HTTPConnection):
    """Connects to a fixed address while the Host header keeps the real name."""

    def __init__(self, host, port=None, timeout=10.0, pinned_ip: str = ""):
        super().__init__(host, port, timeout=timeout)
        self._pinned = pinned_ip

    def connect(self):
        self.sock = socket.create_connection((self._pinned or self.host, self.port), self.timeout)


class PinnedHTTPS(http.client.HTTPSConnection):
    """Same, with TLS verified against the real host name (not the address)."""

    def __init__(self, host, port=None, timeout=10.0, pinned_ip: str = ""):
        super().__init__(host, port, timeout=timeout, context=ssl.create_default_context())
        self._pinned = pinned_ip

    def connect(self):
        raw = socket.create_connection((self._pinned or self.host, self.port), self.timeout)
        self.sock = self._context.wrap_socket(raw, server_hostname=self.host)


_NUMERIC_HOST = re.compile(r"^(?:0x[0-9a-f]+|[0-9]+)(?:\.(?:0x[0-9a-f]+|[0-9]+))*$", re.I)
_DOTTED_QUAD = re.compile(r"^(?:(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\.){3}(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)$")
_INTERNAL_SUFFIX = (".local", ".localhost", ".internal", ".intranet", ".lan", ".corp", ".home", ".localdomain")
_BAD_CHARS = re.compile(r"[\x00-\x20\x7f\\<>\"'`^{}|]")
MAX_URL = 2000
PORTS = (80, 443, 8080, 8443)


def url_problem(url: str) -> str | None:
    """None when the address is plain enough to judge; otherwise a short reason (never the address itself)."""
    if not isinstance(url, str) or not url or len(url) > MAX_URL:
        return "the address is empty or too long"
    if _BAD_CHARS.search(url):
        return "the address contains characters that parsers read differently (spaces, control characters, backslash)"
    try:
        u = urllib.parse.urlsplit(url)
        port = u.port
    except ValueError:
        return "the address cannot be parsed"
    if u.scheme not in ("http", "https"):
        return "only http and https addresses are allowed"
    if u.username is not None or u.password is not None or "@" in u.netloc:
        return "the address carries user information"
    host = (u.hostname or "").rstrip(".").lower()
    if not host:
        return "the address has no host"
    if port is not None and port not in PORTS:
        return "that port is not allowed"
    if _NUMERIC_HOST.match(host) and not _DOTTED_QUAD.match(host):
        return "a numeric host written in an unusual form"
    if host == "localhost" or host.endswith(_INTERNAL_SUFFIX) or "." not in host and not _DOTTED_QUAD.match(host) and ":" not in host:
        return "an internal host name"
    try:
        host.encode("idna")
    except UnicodeError:
        return "the host name cannot be encoded"
    return None


class FetchError(RuntimeError):
    pass


@dataclass
class Page:
    url: str                  # the address that finally answered
    status: int
    content_type: str
    body: bytes
    truncated: bool
    hops: int
    charset: str = ""


def fetch(url: str, *, max_bytes: int = 1 << 20, timeout: float = 15.0, max_hops: int = 3, _resolve=None) -> Page:
    """GET `url`. Raises FetchError with a short reason that never contains the address or any response text."""
    resolve = _resolve or _public_ip
    deadline = time.monotonic() + timeout
    for hop in range(max_hops + 1):
        why = url_problem(url)
        if why:
            raise FetchError(why)
        u = urllib.parse.urlsplit(url)
        port = u.port or (443 if u.scheme == "https" else 80)
        pinned = resolve(u.hostname, port)
        if pinned is None:
            raise FetchError("the host does not resolve to a public address")
        left = deadline - time.monotonic()
        if left <= 0:
            raise FetchError("timed out")
        conn = (PinnedHTTPS if u.scheme == "https" else PinnedHTTP)(u.hostname, port, min(left, timeout), pinned)
        try:
            path = (u.path or "/") + (("?" + u.query) if u.query else "")
            conn.request("GET", path, headers={"User-Agent": "lacore-web/1", "Accept": "text/html,text/plain,application/json;q=0.9,*/*;q=0.1",
                                               "Accept-Encoding": "identity"})
            r = conn.getresponse()
            if 300 <= r.status < 400 and r.getheader("Location"):
                nxt = urllib.parse.urljoin(url, r.getheader("Location").strip())
                if u.scheme == "https" and urllib.parse.urlsplit(nxt).scheme == "http":
                    raise FetchError("redirected from https to http")
                url = nxt
                continue
            body, truncated = b"", False
            while True:
                if time.monotonic() > deadline:
                    raise FetchError("timed out")
                chunk = r.read(min(65536, max_bytes + 1 - len(body)))
                if not chunk:
                    break
                body += chunk
                if len(body) > max_bytes:
                    body, truncated = body[:max_bytes], True
                    break
            ctype = r.getheader("Content-Type") or ""
            m = re.search(r"charset\s*=\s*[\"']?([A-Za-z0-9_.:-]{1,40})", ctype, re.I)
            charset = m.group(1) if m else ""
            try:
                "".encode(charset or "utf-8")
            except LookupError:
                charset = ""
            return Page(url, r.status, ctype.split(";")[0].strip().lower(), body, truncated, hop, charset)
        except FetchError:
            raise
        except (TimeoutError, socket.timeout):
            raise FetchError("timed out") from None
        except (OSError, http.client.HTTPException, ssl.SSLError) as e:
            raise FetchError(f"connection failed ({type(e).__name__})") from None
        finally:
            conn.close()
    raise FetchError("too many redirects")
