"""API keys typed on the settings page, kept on disk ENCRYPTED, never as plain text.

How the key is protected, strongest first:
  * Windows: DPAPI (CryptProtectData). Only the same Windows user account on the same machine can decrypt it; no key file
    exists. This is the real protection.
  * Anywhere else, or when DPAPI is unavailable: authenticated encryption built from the standard library (HMAC-SHA256 in
    counter mode, encrypt-then-MAC). Its key comes from the environment variable LACORE_MASTER_KEY when that is set (a
    passphrase, stretched with PBKDF2) - that is real protection, because the key is not on the disk. Otherwise the key is a
    random file next to the secrets file (mode 600). That is only a barrier against somebody who gets the secrets file
    alone (a backup, a chat paste); anybody who can read both files can decrypt. The scheme in use is reported, so the page
    can say which one protects the key.

A saved key is bound to the address it was typed for: asking for it under another address returns nothing, so a key is
never sent to a server it was not meant for. Every failure (damaged file, wrong user, wrong address) means "no key", never an
exception and never a partial value. Stdlib only. Decryption is by design not reachable from anything that returns data to a
page: the page can only ask whether a key is saved, or delete it.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets as _rand
import sys
from pathlib import Path

__all__ = ["SecretStore", "binding_of"]

_ENTROPY = b"lacore-secretstore-v1"


def binding_of(address: str) -> str:
    """What a saved key is tied to: the address it was typed for (scheme, host and path, case-insensitive host)."""
    return hashlib.sha256((address or "").strip().rstrip("/").lower().encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------------------------- DPAPI (Windows)
def _dpapi(data: bytes, entropy: bytes, protect: bool) -> bytes:
    import ctypes
    from ctypes import wintypes

    class BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    def blob(b: bytes):
        buf = ctypes.create_string_buffer(b, len(b))
        return BLOB(len(b), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))), buf

    crypt32, kernel32 = ctypes.windll.crypt32, ctypes.windll.kernel32
    src, keep1 = blob(data)
    ent, keep2 = blob(entropy)
    out = BLOB()
    fn = crypt32.CryptProtectData if protect else crypt32.CryptUnprotectData
    # (data, description, entropy, reserved, prompt, flags, out); flag 0x01 = CRYPTPROTECT_UI_FORBIDDEN
    if not fn(ctypes.byref(src), None, ctypes.byref(ent), None, None, 0x01, ctypes.byref(out)):
        raise OSError("DPAPI refused")
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        kernel32.LocalFree(out.pbData)
        del keep1, keep2


# ---------------------------------------------------------------------------------------------- portable scheme
def _stream(key: bytes, nonce: bytes, n: int) -> bytes:
    out, counter = bytearray(), 0
    while len(out) < n:
        out += hmac.new(key, nonce + counter.to_bytes(8, "big"), hashlib.sha256).digest()
        counter += 1
    return bytes(out[:n])


def _seal(key: bytes, plain: bytes, aad: bytes) -> bytes:
    nonce = _rand.token_bytes(16)
    enc_key, mac_key = hashlib.sha256(b"enc" + key).digest(), hashlib.sha256(b"mac" + key).digest()
    ct = bytes(a ^ b for a, b in zip(plain, _stream(enc_key, nonce, len(plain))))
    tag = hmac.new(mac_key, aad + nonce + ct, hashlib.sha256).digest()
    return nonce + ct + tag


def _open(key: bytes, blob: bytes, aad: bytes) -> bytes:
    if len(blob) < 48:
        raise ValueError("short")
    nonce, ct, tag = blob[:16], blob[16:-32], blob[-32:]
    enc_key, mac_key = hashlib.sha256(b"enc" + key).digest(), hashlib.sha256(b"mac" + key).digest()
    if not hmac.compare_digest(tag, hmac.new(mac_key, aad + nonce + ct, hashlib.sha256).digest()):
        raise ValueError("bad tag")
    return bytes(a ^ b for a, b in zip(ct, _stream(enc_key, nonce, len(ct))))


class SecretStore:
    def __init__(self, path, master: str | None = None, use_dpapi: bool | None = None):
        """path: the secrets file. master: a passphrase (default: the LACORE_MASTER_KEY environment variable).
        use_dpapi: None = use it on Windows."""
        self.path = Path(path)
        self.key_path = self.path.with_name(self.path.stem + ".key")
        self._master = master if master is not None else os.environ.get("LACORE_MASTER_KEY") or None
        self._dpapi = (sys.platform == "win32") if use_dpapi is None else bool(use_dpapi)
        if self._dpapi:
            try:
                _dpapi(b"x", _ENTROPY, True)                    # does it work here at all?
            except Exception:
                self._dpapi = False

    @property
    def scheme(self) -> str:
        return "dpapi" if self._dpapi else ("passphrase" if self._master else "key-file")

    # -- file -----------------------------------------------------------------------------------------------
    def _read(self) -> dict:
        try:
            data = json.loads(self.path.read_text("utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _write(self, data: dict) -> None:
        from .memory import _atomic_write, restrict_to_owner
        self.path.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write(self.path, json.dumps(data, indent=1))
        restrict_to_owner(self.path)

    def _key(self, salt: bytes, create: bool) -> bytes | None:
        if self._master:
            return hashlib.pbkdf2_hmac("sha256", self._master.encode("utf-8"), salt, 200_000)
        try:
            return base64.b64decode(self.key_path.read_text("ascii"))
        except (OSError, ValueError):
            if not create:
                return None
        key = _rand.token_bytes(32)
        from .memory import _atomic_write, restrict_to_owner
        self.key_path.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write(self.key_path, base64.b64encode(key).decode("ascii"))
        restrict_to_owner(self.key_path)
        return key

    # -- the three operations ---------------------------------------------------------------------------------
    def put(self, section: str, address: str, value: str) -> str:
        """Save `value` for `section`, tied to `address`. Returns the scheme that protected it."""
        if not isinstance(value, str) or not value.strip():
            raise ValueError("an empty key is not saved")
        bind, plain = binding_of(address), value.strip().encode("utf-8")
        aad = f"{section}|{bind}".encode()
        if self._dpapi:
            rec = {"scheme": "dpapi", "bind": bind, "blob": base64.b64encode(_dpapi(plain, _ENTROPY + aad, True)).decode("ascii")}
        else:
            salt = _rand.token_bytes(16)
            rec = {"scheme": self.scheme, "bind": bind, "salt": base64.b64encode(salt).decode("ascii"),
                   "blob": base64.b64encode(_seal(self._key(salt, True), plain, aad)).decode("ascii")}
        data = self._read()
        data[section] = rec
        self._write(data)
        return rec["scheme"]

    def get(self, section: str, address: str) -> str | None:
        rec = self._read().get(section)
        try:
            if not isinstance(rec, dict) or rec.get("bind") != binding_of(address):
                return None                                     # saved for another address: not handed out
            aad = f"{section}|{rec['bind']}".encode()
            blob = base64.b64decode(rec["blob"])
            if rec.get("scheme") == "dpapi":
                if not self._dpapi:
                    return None
                return _dpapi(blob, _ENTROPY + aad, False).decode("utf-8")
            salt = base64.b64decode(rec.get("salt", ""))
            if (rec.get("scheme") == "passphrase") != bool(self._master):
                return None                                     # protected the other way than we can open it
            key = self._key(salt, False)
            return _open(key, blob, aad).decode("utf-8") if key else None
        except Exception:
            return None

    def has(self, section: str) -> bool:
        return isinstance(self._read().get(section), dict)

    def delete(self, section: str) -> bool:
        data = self._read()
        if section not in data:
            return False
        del data[section]
        self._write(data)
        return True

    def sections(self) -> list[str]:
        return sorted(k for k, v in self._read().items() if isinstance(v, dict))
