"""Access/refresh tokens for the Android app (``/api/v1``).

The panel has no PyJWT dependency, so HS256 JWTs are signed and verified with
the standard library. Tokens are ordinary JWT (RFC 7519): any client can parse
them with its usual JWT library (Kotlin: ``io.jsonwebtoken``/``Auth0``).
"""

import base64
import hashlib
import hmac
import json
import secrets
import time
from datetime import timedelta
from typing import Optional, Tuple

from core.config import settings

# Access tokens are short-lived: the app refreshes them silently.
ACCESS_TOKEN_TTL = timedelta(hours=12)
# Refresh tokens are rotated on every use and can be revoked server-side.
REFRESH_TOKEN_TTL = timedelta(days=90)

_ALGORITHM = "HS256"


def get_signing_secret() -> str:
    """Stable secret shared by the web panel and the API."""
    if settings.WEB_SECRET:
        return settings.WEB_SECRET
    return hashlib.sha256(settings.BOT_TOKEN.encode()).hexdigest()[:32]


def _b64encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64decode(value: str) -> bytes:
    padding = "=" * (-len(value) % 4)
    return base64.urlsafe_b64decode(value + padding)


def _sign(signing_input: bytes) -> str:
    digest = hmac.new(
        get_signing_secret().encode("utf-8"), signing_input, hashlib.sha256
    ).digest()
    return _b64encode(digest)


def create_access_token(user_id: int, hwid: str) -> Tuple[str, int]:
    """Return ``(token, expires_in_seconds)`` for the given user and device."""
    now = int(time.time())
    expires_in = int(ACCESS_TOKEN_TTL.total_seconds())
    header = {"alg": _ALGORITHM, "typ": "JWT"}
    payload = {
        "sub": str(user_id),
        "hwid": hwid,
        "typ": "access",
        "iat": now,
        "exp": now + expires_in,
        "jti": secrets.token_hex(8),
        "iss": "vpn-bot",
    }
    signing_input = (
        f"{_b64encode(json.dumps(header, separators=(',', ':')).encode())}."
        f"{_b64encode(json.dumps(payload, separators=(',', ':')).encode())}"
    ).encode("ascii")
    token = f"{signing_input.decode('ascii')}.{_sign(signing_input)}"
    return token, expires_in


def decode_access_token(token: str) -> Optional[dict]:
    """Validate a JWT and return its payload, or ``None`` when invalid."""
    if not token or token.count(".") != 2:
        return None
    header_b64, payload_b64, signature_b64 = token.split(".")
    signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
    expected = _sign(signing_input)
    if not hmac.compare_digest(expected, signature_b64):
        return None

    try:
        header = json.loads(_b64decode(header_b64))
        payload = json.loads(_b64decode(payload_b64))
    except (ValueError, json.JSONDecodeError):
        return None

    if header.get("alg") != _ALGORITHM or payload.get("typ") != "access":
        return None
    try:
        if int(payload.get("exp") or 0) <= int(time.time()):
            return None
    except (TypeError, ValueError):
        return None
    return payload


def new_refresh_token() -> str:
    """Raw refresh token handed to the app (stored only as a SHA-256 hash)."""
    return secrets.token_urlsafe(48)


def hash_refresh_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()
