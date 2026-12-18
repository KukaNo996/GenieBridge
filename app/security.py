"""凭据保护：AES-256-GCM 落库加密、管理会话签名、日志脱敏。"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import time

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

_AAD = b"tmall-llm-gateway/provider-key/v1"
_COOKIE_NAME = "admin_session"

_SECRET_PATTERNS = [
    re.compile(r"(?i)(authorization\s*[:=]\s*)(bearer\s+)?[A-Za-z0-9._\-+/=]{8,}"),
    re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._\-+/=]{8,}"),
    re.compile(r"\bsk-[A-Za-z0-9_\-]{8,}"),
    re.compile(r"(?i)(api[_-]?key\s*[:=]\s*)[\"']?[A-Za-z0-9._\-+/=]{8,}[\"']?"),
]


def _key_bytes(key_b64: str) -> bytes:
    return base64.b64decode(key_b64)


def encrypt_secret(plaintext: str, key_b64: str) -> str:
    """AES-256-GCM 加密，返回 urlsafe-base64(nonce || ciphertext)。"""
    nonce = os.urandom(12)
    ct = AESGCM(_key_bytes(key_b64)).encrypt(nonce, plaintext.encode("utf-8"), _AAD)
    return base64.urlsafe_b64encode(nonce + ct).decode("ascii")


def decrypt_secret(token: str, key_b64: str) -> str:
    raw = base64.urlsafe_b64decode(token.encode("ascii"))
    if len(raw) < 13:
        raise ValueError("密文格式非法")
    nonce, ct = raw[:12], raw[12:]
    return AESGCM(_key_bytes(key_b64)).decrypt(nonce, ct, _AAD).decode("utf-8")


def secret_last4(plaintext: str) -> str:
    tail = plaintext[-4:] if len(plaintext) >= 8 else ""
    return tail


def mask_secret(last4: str) -> str:
    return f"••••••••{last4}" if last4 else "••••••••"


def redact(text: str, secrets: tuple[str, ...] | list[str] = (), limit: int = 240) -> str:
    """从日志/错误信息中抹掉密钥、Bearer Token 等敏感片段。"""
    out = str(text or "")
    for secret in secrets:
        if secret and len(secret) >= 4:
            out = out.replace(secret, "***")
    for pattern in _SECRET_PATTERNS:
        out = pattern.sub(
            lambda m: (m.group(1) if m.lastindex and m.group(1) else "") + "***", out
        )
    out = re.sub(r"\s+", " ", out).strip()
    if len(out) > limit:
        out = out[: limit - 1] + "…"
    return out


def cookie_name() -> str:
    return _COOKIE_NAME


def create_session_token(username: str, secret: str, ttl_seconds: int) -> str:
    payload = {
        "u": username,
        "exp": int(time.time()) + ttl_seconds,
        "n": os.urandom(6).hex(),
    }
    body = (
        base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
        .rstrip(b"=")
        .decode("ascii")
    )
    sig = hmac.new(secret.encode("utf-8"), body.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{body}.{sig}"


def verify_session_token(token: str | None, secret: str) -> dict | None:
    if not token or "." not in token:
        return None
    body, _, sig = token.rpartition(".")
    expected = hmac.new(secret.encode("utf-8"), body.encode("ascii"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        return None
    try:
        padded = body + "=" * (-len(body) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")))
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(payload, dict):
        return None
    if int(payload.get("exp") or 0) < int(time.time()):
        return None
    return payload
