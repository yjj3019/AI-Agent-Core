"""Telegram Bot API adapter for the gateway: long polling (no inbound port), plain-text replies.

The token is read from an environment variable and never written anywhere; it is cut out of every error text
(it appears in request URLs). Polling: getUpdates with a persisted offset and allowed_updates=["message"]; an
update whose handler raises is retried up to `max_attempts` times and then skipped, so one bad update cannot
stall the bot. HTTP 409 (another poller on the same token) and 401 (token rejected) stop polling with a status;
429 waits `retry_after`; other failures back off exponentially (capped). Replies go out without parse_mode, so
model text is never interpreted as Telegram markup.

Not provided: webhook mode, media, inline keyboards, message reactions. The API base must be https, except a
loopback address (tests, a local Bot API server).
"""
from __future__ import annotations

import ipaddress
import json
import logging
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Callable

from .cancel import CancelToken
from .gateway import Gateway, Inbound
from .memory import _atomic_write

log = logging.getLogger("lacore.telegram")


class TelegramError(RuntimeError):
    def __init__(self, kind: str, text: str, retry_after: float = 0.0):
        super().__init__(text)
        self.kind = kind                    # conflict | unauthorized | rate_limit | bad_request | transient
        self.retry_after = retry_after


def _loopback(host: str | None) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host or "").is_loopback
    except ValueError:
        return False


class TelegramBot:
    def __init__(self, state_dir, token_env: str = "LACORE_TELEGRAM_TOKEN", api_base: str = "https://api.telegram.org",
                 poll_timeout: int = 25, max_attempts: int = 3, base_backoff: float = 1.0, max_backoff: float = 60.0):
        token = os.environ.get(token_env, "").strip()
        if not re.fullmatch(r"\d{3,}:[A-Za-z0-9_-]{20,}", token):
            raise ValueError(f"set {token_env} to the bot token from BotFather")
        u = urllib.parse.urlsplit(api_base)
        if u.scheme != "https" and not (u.scheme == "http" and _loopback(u.hostname)):
            raise ValueError("api_base must be https (http only for a loopback address)")
        self._token = token
        self._base = api_base.rstrip("/")
        self.dir = Path(state_dir)
        self.poll_timeout, self.max_attempts = int(poll_timeout), int(max_attempts)
        self.base_backoff, self.max_backoff = float(base_backoff), float(max_backoff)
        self.bot_id = ""
        self.username = ""
        self.status = "idle"                # idle | polling | conflict | unauthorized | stopped
        self._failed: tuple[int, int] | None = None
        self._retry = False                 # the last round stopped at an update whose handler raised

    # ---- HTTP --------------------------------------------------------------------------------------------------
    def _scrub(self, text: str) -> str:
        return str(text).replace(self._token, "[TOKEN]")

    def call(self, method: str, params: dict | None = None, timeout: float = 30.0):
        url = f"{self._base}/bot{self._token}/{method}"
        data = json.dumps(params or {}).encode()
        req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                body = json.loads(r.read(4 << 20) or b"{}")
        except urllib.error.HTTPError as e:
            try:
                body = json.loads(e.read(1 << 16) or b"{}")
            except ValueError:
                body = {"error_code": e.code, "description": f"HTTP {e.code}"}
            body.setdefault("error_code", e.code)
        except (OSError, ValueError) as e:
            raise TelegramError("transient", self._scrub(f"{type(e).__name__}: {e}")) from None
        if body.get("ok"):
            return body.get("result")
        code = int(body.get("error_code") or 0)
        text = self._scrub(body.get("description") or f"HTTP {code}")
        kind = {409: "conflict", 401: "unauthorized", 429: "rate_limit", 400: "bad_request",
                403: "bad_request"}.get(code, "transient")
        retry = float((body.get("parameters") or {}).get("retry_after") or 0)
        raise TelegramError(kind, f"{method}: {text}", retry)

    def connect(self) -> None:
        me = self.call("getMe")
        self.bot_id, self.username = str(me["id"]), str(me.get("username") or "")

    # ---- outbound ----------------------------------------------------------------------------------------------
    def send(self, chat_id: str, text: str, thread_id: str = "", reply_to: str = "") -> None:
        params: dict = {"chat_id": chat_id, "text": text, "disable_web_page_preview": True}
        if thread_id:
            params["message_thread_id"] = int(thread_id)
        if reply_to:
            params["reply_parameters"] = {"message_id": int(reply_to), "allow_sending_without_reply": True}
        self.call("sendMessage", params)

    def typing(self, chat_id: str, thread_id: str = "") -> None:
        params: dict = {"chat_id": chat_id, "action": "typing"}
        if thread_id:
            params["message_thread_id"] = int(thread_id)
        self.call("sendChatAction", params, timeout=10.0)

    # ---- inbound -----------------------------------------------------------------------------------------------
    def to_inbound(self, update: dict) -> Inbound | None:
        msg = update.get("message")
        if not isinstance(msg, dict):
            return None
        chat, sender = msg.get("chat") or {}, msg.get("from") or {}
        ctype = chat.get("type")
        if ctype not in ("private", "group", "supergroup") or not sender:
            return None
        text = msg.get("text") or msg.get("caption") or ""
        reply = msg.get("reply_to_message") or {}
        # in a forum topic every message "replies" to the topic root; that is not a reply to anyone
        if msg.get("message_thread_id") is not None and reply.get("message_id") == msg.get("message_thread_id"):
            reply = {}
        replied_by = str((reply.get("from") or {}).get("id") or "")
        addressed = ctype == "private" or (replied_by != "" and replied_by == self.bot_id)
        if self.username:
            pat = re.compile(rf"(?<![\w@])@{re.escape(self.username)}(?!\w)", re.IGNORECASE)
            if pat.search(text):
                addressed = True
                text = re.sub(r"[ \t]{2,}", " ", pat.sub("", text)).strip()
        quoted = ""
        if reply and replied_by != self.bot_id:
            quoted = str(reply.get("text") or reply.get("caption") or "")[:2000]
        name = " ".join(x for x in (sender.get("first_name"), sender.get("last_name")) if x) or sender.get("username", "")
        return Inbound(platform="telegram", chat_id=str(chat.get("id")), user_id=str(sender.get("id")), text=text,
                       chat_type="dm" if ctype == "private" else "group", message_id=str(msg.get("message_id", "")),
                       user_name=str(name)[:64], thread_id=str(msg.get("message_thread_id") or ""),
                       from_bot=bool(sender.get("is_bot")), addressed=addressed, quoted=quoted)

    def _offset_path(self) -> Path:
        return self.dir / f"telegram_offset_{self.bot_id or 'unknown'}.json"

    def _offset(self) -> int:
        try:
            return int(json.loads(self._offset_path().read_text(encoding="utf-8"))["offset"])
        except (FileNotFoundError, ValueError, KeyError, TypeError):
            return 0

    def _set_offset(self, value: int) -> None:
        _atomic_write(self._offset_path(), json.dumps({"offset": int(value)}))

    def poll_once(self, handle: Callable[[Inbound], object]) -> int:
        """One getUpdates round. Returns the number of updates consumed. Raises TelegramError."""
        updates = self.call("getUpdates", {"offset": self._offset() or None, "timeout": self.poll_timeout,
                                           "allowed_updates": ["message"]}, timeout=self.poll_timeout + 15)
        done, self._retry = 0, False
        for up in updates or []:
            uid = int(up.get("update_id", 0))
            try:
                m = self.to_inbound(up)
                if m is not None:
                    handle(m)
            except Exception as e:
                n = self._failed[1] + 1 if self._failed and self._failed[0] == uid else 1
                self._failed = (uid, n)
                if n < self.max_attempts:
                    log.warning("telegram: handler failed (%s), will retry", type(e).__name__)
                    self._retry = True
                    return done
                log.warning("telegram: skipped an update after %d failed attempts", n)
            self._set_offset(uid + 1)
            done += 1
        return done

    def run(self, gateway: Gateway, stop: CancelToken | None = None, rounds: int | None = None) -> str:
        """Poll until `stop` is set, `rounds` rounds have passed, or a 409/401 halts polling. Returns the status."""
        stop = stop or CancelToken()
        if not self.bot_id:
            self.connect()
        self.status, attempt, n = "polling", 0, 0
        while not stop.is_set() and (rounds is None or n < rounds):
            n += 1
            try:
                self.poll_once(gateway.handle)
                attempt = 0
                if self._retry:
                    stop.wait(self.base_backoff)
            except TelegramError as e:
                if e.kind in ("conflict", "unauthorized"):
                    self.status = e.kind
                    log.error("telegram: polling stopped (%s)", e.kind)
                    return self.status
                if e.kind == "rate_limit":
                    stop.wait(max(0.1, e.retry_after or 1.0))
                    continue
                attempt += 1
                log.warning("telegram: poll failed (%s), retrying", e.kind)
                stop.wait(min(self.max_backoff, self.base_backoff * 2 ** min(attempt - 1, 5)))
        self.status = "stopped" if stop.is_set() else "idle"
        return self.status


def gateway_for(bot: TelegramBot, agent, owners: list[str], state_dir, **kw) -> Gateway:
    """A Gateway wired to `bot`: replies via sendMessage, typing indicator per turn, pairing under `state_dir`."""
    from .gateway import PairingStore
    return Gateway(agent, bot.send, owners={"telegram": set(map(str, owners))},
                   pairing=kw.pop("pairing", None) or PairingStore(Path(state_dir) / "pairing"),
                   state_dir=state_dir, typing=bot.typing,
                   audit_path=kw.pop("audit_path", Path(state_dir) / "commands.jsonl"), **kw)


def _cli(argv=None) -> int:
    """lacore-bot pair list|approve CODE|revoke USER_ID [--dir DIR]: owner-side pairing management."""
    import argparse
    from .gateway import PairingStore
    ap = argparse.ArgumentParser(prog="lacore-bot")
    ap.add_argument("--dir", default=os.environ.get("LACORE_BOT_DIR", ".lacore-bot"))
    ap.add_argument("--platform", default="telegram")
    sub = ap.add_subparsers(dest="cmd", required=True)
    pair = sub.add_parser("pair").add_subparsers(dest="action", required=True)
    pair.add_parser("list")
    pair.add_parser("approve").add_argument("code")
    pair.add_parser("revoke").add_argument("user_id")
    a = ap.parse_args(argv)
    store = PairingStore(Path(a.dir) / "pairing")
    if a.action == "list":
        print(json.dumps(store.listing(a.platform), ensure_ascii=False, indent=2))
        return 0
    if a.action == "approve":
        got = store.approve(a.platform, a.code)
        print(f"approved user {got['user']} ({got['name']})" if got else "no match (wrong, expired, or locked out)")
        return 0 if got else 1
    ok = store.revoke(a.platform, a.user_id)
    print("revoked" if ok else "not found")
    return 0 if ok else 1


def main() -> None:
    raise SystemExit(_cli())
