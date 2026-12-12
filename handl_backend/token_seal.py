"""HSEC-07: encrypt OAuth tokens/secrets at rest (stdlib-only encrypt-then-MAC)."""

import base64
import hashlib
import hmac
import os
import secrets
from typing import Optional

_PREFIX = "seal1:"


def _key() -> bytes:
    raw = os.environ.get("HANDL_TOKEN_KEY") or os.environ.get("HANDL_SESSION_SECRET") or ""
    if not raw:
        raise RuntimeError("HANDL_TOKEN_KEY or HANDL_SESSION_SECRET is required to seal tokens")
    return hashlib.sha256(b"handl-token-seal-v1:" + raw.encode("utf-8")).digest()


def _keystream(key: bytes, nonce: bytes, n: int) -> bytes:
    out = bytearray()
    counter = 0
    while len(out) < n:
        block = hmac.new(key, nonce + counter.to_bytes(8, "big"), hashlib.sha256).digest()
        out.extend(block)
        counter += 1
    return bytes(out[:n])


def seal(plaintext: str) -> str:
    if not plaintext:
        return ""
    if plaintext.startswith(_PREFIX):
        return plaintext
    key = _key()
    nonce = secrets.token_bytes(16)
    data = plaintext.encode("utf-8")
    ct = bytes(a ^ b for a, b in zip(data, _keystream(key, nonce, len(data))))
    tag = hmac.new(key, b"seal1" + nonce + ct, hashlib.sha256).digest()
    return _PREFIX + base64.urlsafe_b64encode(nonce + tag + ct).decode("ascii").rstrip("=")


def unseal(stored: Optional[str]) -> str:
    if not stored:
        return ""
    if not stored.startswith(_PREFIX):
        return stored
    raw = base64.urlsafe_b64decode(stored[len(_PREFIX):] + "=" * (-len(stored[len(_PREFIX):]) % 4))
    if len(raw) < 48:
        raise ValueError("sealed payload too short")
    nonce, tag, ct = raw[:16], raw[16:48], raw[48:]
    key = _key()
    expect = hmac.new(key, b"seal1" + nonce + ct, hashlib.sha256).digest()
    if not hmac.compare_digest(tag, expect):
        raise ValueError("sealed payload failed integrity check")
    data = bytes(a ^ b for a, b in zip(ct, _keystream(key, nonce, len(ct))))
    return data.decode("utf-8")
