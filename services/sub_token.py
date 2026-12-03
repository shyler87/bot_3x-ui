"""Signed tokens for public subscription links.

The panel subscription feed is addressed by ``subId`` which equals the client
e-mail. E-mails are guessable, so links handed to clients go through the bot:
``/sub/<token>`` where the token is a signed payload with the e-mail. The token
is stable (no expiry) because subscription links live as long as the plan.

The signature reuses the API signing secret: no new dependency is required.
"""

import base64
import hashlib
import hmac
import json
from typing import Optional

from services.app_auth import get_signing_secret

_TOKEN_VERSION = 1


def _b64encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64decode(value: str) -> bytes:
    padding = "=" * (-len(value) % 4)
    return base64.urlsafe_b64decode(value + padding)


def _sign(payload: str) -> str:
    digest = hmac.new(
        get_signing_secret().encode("utf-8"),
        payload.encode("ascii"),
        hashlib.sha256,
    ).digest()
    return _b64encode(digest)


def make_sub_token(email: str) -> str:
    """Return an unguessable token that identifies the client e-mail."""
    payload = _b64encode(
        json.dumps(
            {"e": email, "v": _TOKEN_VERSION}, separators=(",", ":")
        ).encode("utf-8")
    )
    return f"{payload}.{_sign(payload)}"


def parse_sub_token(token: str) -> Optional[str]:
    """Validate a token and return the e-mail, or ``None`` when invalid."""
    if not token or token.count(".") != 1:
        return None
    payload, signature = token.split(".", 1)
    if not payload or not signature:
        return None
    if not hmac.compare_digest(_sign(payload), signature):
        return None
    try:
        data = json.loads(_b64decode(payload))
    except (ValueError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict) or data.get("v") != _TOKEN_VERSION:
        return None
    email = str(data.get("e") or "").strip()
    return email or None
