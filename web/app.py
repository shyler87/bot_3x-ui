"""FastAPI web interface for the VPN bot."""

import base64
import hmac
import hashlib
import json
import math
import secrets
import time
import urllib.parse
from datetime import datetime, timezone, timedelta
from typing import Optional, List

from fastapi import FastAPI, Request, Form, Depends, HTTPException, UploadFile, File
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware
from sqlalchemy import update, select, delete
from sqlalchemy.ext.asyncio import AsyncSession

from core.config import settings
from core.logger import log
from database.database import async_session_maker
from database.models import User, Payment, AccessRequest, AppLinkSession
from database.repositories import (
    UserRepository,
    PaymentRepository,
    AccessRequestRepository,
    ActiveInboundRepository,
    TrialUsageRepository,
    EventRepository,
    ReminderRepository,
    PaymentGroupRepository,
)
from services.xui_client import XUIClient, XUIClientError
from services.subscription_service import SubscriptionService, parse_plans, get_plan
from services.payment_service import PaymentService
from services.group_sync_service import GroupSyncService
from utils.formatters import (
    format_traffic_gb,
    format_date,
    format_datetime,
    format_status,
    format_expiry,
    to_vl,
    now_vl,
)
from web.api_v1 import router as api_v1_router
from web.sub_proxy import router as sub_proxy_router

app = FastAPI(title="VPN Bot Web Panel")
app.include_router(api_v1_router)
app.include_router(sub_proxy_router)


# --------------------------------------------------------------- Android app
# One-time Telegram hand-off used by the Android client. The app never sends a
# Telegram ID: it creates a pending session, opens the bot with
# ``/start app_<token>`` and then polls the session for its subscription URL.

_APP_LINK_TTL = timedelta(minutes=10)
_APP_LINK_RATE: dict = {}
_APP_LINK_RATE_LIMIT = 10
_APP_LINK_RATE_WINDOW = 60


def _app_link_client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def _app_link_allowed(ip: str) -> bool:
    now = datetime.utcnow().timestamp()
    hits = [
        ts for ts in _APP_LINK_RATE.get(ip, [])
        if now - ts < _APP_LINK_RATE_WINDOW
    ]
    if len(hits) >= _APP_LINK_RATE_LIMIT:
        _APP_LINK_RATE[ip] = hits
        return False
    hits.append(now)
    _APP_LINK_RATE[ip] = hits
    return True


@app.post("/api/app-link/sessions")
async def create_app_link_session(request: Request):
    """Create a one-time Telegram hand-off for the Android app."""
    if not _app_link_allowed(_app_link_client_ip(request)):
        raise HTTPException(status_code=429, detail="too many requests")

    username = settings.BOT_USERNAME.strip().lstrip("@")
    if not username:
        raise HTTPException(
            status_code=503, detail="bot username is not configured"
        )

    token = secrets.token_urlsafe(24)
    expires_at = datetime.utcnow() + _APP_LINK_TTL
    async with async_session_maker() as session:
        # Opportunistic cleanup of stale hand-offs.
        await session.execute(
            delete(AppLinkSession).where(
                AppLinkSession.expires_at < datetime.utcnow() - timedelta(hours=1)
            )
        )
        session.add(AppLinkSession(token=token, expires_at=expires_at))
        await session.commit()

    response = JSONResponse(
        {
            "token": token,
            "telegram_url": f"https://t.me/{username}?start=app_{token}",
            "expires_in": int(_APP_LINK_TTL.total_seconds()),
        }
    )
    response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/api/app-link/sessions/{token}")
async def read_app_link_session(token: str):
    """Return the hand-off result once, without exposing the Telegram ID."""
    async with async_session_maker() as session:
        result = await session.execute(
            select(AppLinkSession).where(AppLinkSession.token == token)
        )
        handoff = result.scalar_one_or_none()
        if not handoff or handoff.expires_at <= datetime.utcnow():
            raise HTTPException(status_code=404, detail="request expired")

        payload = {"status": handoff.status}
        if handoff.status == "ready" and handoff.subscription_url:
            payload["subscription_url"] = handoff.subscription_url
            handoff.status = "consumed"
            await session.commit()

    response = JSONResponse(payload)
    response.headers["Cache-Control"] = "no-store"
    return response


def get_web_secret() -> str:
    """Return a stable secret for token signing."""
    if settings.WEB_SECRET:
        return settings.WEB_SECRET
    # Derive a stable secret from the bot token so it survives restarts
    return hashlib.sha256(settings.BOT_TOKEN.encode()).hexdigest()[:32]


# Session middleware (admin auth cookies).
# The cookie follows the public URL scheme: Secure is enabled for HTTPS panel
# deployments, while plain HTTP remains usable for local development only.
app.add_middleware(
    SessionMiddleware,
    secret_key=get_web_secret(),
    max_age=int(settings.ADMIN_WEB_SESSION_TTL_SECONDS),
    same_site="lax",
    https_only=settings.WEB_PUBLIC_URL.strip().lower().startswith("https://"),
)

# Static files and templates
app.mount("/static", StaticFiles(directory="web/static"), name="static")
templates = Jinja2Templates(directory="web/templates")


def _format_timestamp(value) -> str:
    """Format a unix timestamp (seconds or milliseconds) in Vladivostok time."""
    try:
        ts = float(value)
    except (TypeError, ValueError):
        return "—"
    if ts > 1e11:  # milliseconds
        ts = ts / 1000
    try:
        dt = datetime.utcfromtimestamp(ts)
        return format_datetime(dt)
    except (OverflowError, OSError, ValueError):
        return "—"


def _format_bytes(value) -> str:
    """Format a byte count as a human readable string."""
    try:
        size = float(value)
    except (TypeError, ValueError):
        return "—"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.2f} {unit}"
        size /= 1024
    return f"{size:.2f} TB"


def _format_price(value) -> str:
    """Render a price without a trailing '.0'."""
    try:
        price = float(value)
    except (TypeError, ValueError):
        return str(value)
    if price.is_integer():
        return str(int(price))
    return f"{price:.2f}".rstrip("0").rstrip(".")


def _urlpath(value) -> str:
    """Percent-encode a complete URL placed inside another URI's path."""
    return urllib.parse.quote(str(value or ""), safe="")


templates.env.filters["datetimeformat"] = _format_timestamp
templates.env.filters["bytesformat"] = _format_bytes
templates.env.filters["priceformat"] = _format_price
templates.env.filters["urlpath"] = _urlpath


def _vldt(value) -> str:
    """Format datetime in Vladivostok time (UTC+10)."""
    if not value:
        return "—"
    try:
        return format_datetime(value)
    except Exception:
        try:
            return str(value)
        except Exception:
            return "—"


def _vld(value) -> str:
    """Format date in Vladivostok time (UTC+10)."""
    if not value:
        return "—"
    try:
        return format_date(value)
    except Exception:
        try:
            return str(value)
        except Exception:
            return "—"


templates.env.filters["vldt"] = _vldt
templates.env.filters["vld"] = _vld


# Short-lived 3x-ui connectivity state shared by the admin pages.
_XUI_HEALTH = {"ok": False, "error": "", "checked_at": None}
_XUI_HEALTH_TTL = 30


async def check_xui_health(force: bool = False) -> dict:
    """Check that the 3x-ui panel answers; cache the result for 30 seconds."""
    now = datetime.utcnow()
    checked_at = _XUI_HEALTH.get("checked_at")
    if (
        not force
        and checked_at
        and (now - checked_at).total_seconds() < _XUI_HEALTH_TTL
    ):
        return dict(_XUI_HEALTH)

    error = ""
    try:
        async with XUIClient() as xui:
            await xui.get_inbound_list()
    except Exception as e:
        error = str(e)[:200]
        log.error(f"3x-ui health check failed: {e}")

    _XUI_HEALTH.update({"ok": not error, "error": error, "checked_at": now})
    return dict(_XUI_HEALTH)


def _telegram_link(value: str) -> str:
    """Turn '@username' or a URL into an https://t.me link."""
    value = (value or "").strip()
    if not value:
        return ""
    if value.startswith("http://") or value.startswith("https://"):
        return value
    return "https://t.me/" + value.lstrip("@")


def _bot_link() -> str:
    username = (getattr(settings, "BOT_USERNAME", "") or "").strip().lstrip("@")
    return f"https://t.me/{username}" if username else ""


def _build_subscription_view(user, sub_info, traffic_used, now):
    """Derive the view-model used by the user subscription page."""
    expires_at = user.subscription_expires_at
    if sub_info and sub_info.get("expire"):
        try:
            expires_at = datetime.utcfromtimestamp(int(sub_info["expire"]))
        except (TypeError, ValueError, OverflowError, OSError):
            pass

    days_left = 0
    if expires_at:
        delta = expires_at - now
        if delta.total_seconds() > 0:
            days_left = max(1, math.ceil(delta.total_seconds() / 86400))
        else:
            days_left = 0

    started_at = user.last_payment_at or user.trial_used_at
    days_total = 30
    if started_at and expires_at and expires_at > started_at:
        days_total = max(1, (expires_at - started_at).days)
    days_total = max(days_total, days_left, 1)
    days_pct = min(100, int(round(days_left * 100 / days_total)))

    is_active = bool(user.is_active and (not expires_at or expires_at > now))

    used_label = traffic_used or "0"
    total_label = "∞"
    traffic_pct = 0
    if sub_info:
        used_label = sub_info.get("used") or used_label
        total_label = sub_info.get("total") or "∞"
        try:
            total_bytes = float(sub_info.get("totalByte") or 0)
            used_bytes = float(sub_info.get("usedByte") or sub_info.get("uploadByte") or 0)
            if total_bytes > 0:
                traffic_pct = min(100, round(used_bytes * 100 / total_bytes, 1))
        except (TypeError, ValueError):
            traffic_pct = 0

    return {
        "is_active": is_active,
        "days_left": days_left,
        "days_pct": days_pct,
        "ring_len": round(213.6 * days_pct / 100, 1),
        "expires_label": format_date(expires_at) if expires_at else "—",
        "used_label": used_label,
        "total_label": total_label,
        "traffic_pct": traffic_pct,
        "unlimited": not total_label or total_label == "∞",
    }


# Admin panel links are one-time. Consumed tokens live in memory; the short
# TTL bounds the window in which an old link could be reused after a restart.
_ADMIN_TOKEN_PREFIX = "adm"
_ADMIN_TOKEN_USED: dict = {}  # jti -> expiry timestamp


def generate_user_token(tg_id: int) -> str:
    """Generate a short-lived signed token for the user web panel."""
    issued_at = int(time.time())
    secret = get_web_secret().encode()
    message = f"{tg_id}:{issued_at}".encode()
    signature = hmac.new(secret, message, hashlib.sha256).hexdigest()[:16]
    return f"{tg_id}:{issued_at}:{signature}"


def user_panel_url(tg_id: int) -> str:
    """Build a personal Mini App (web panel) URL with a signed token."""
    base = settings.WEB_PUBLIC_URL.rstrip("/")
    return f"{base}/user/dashboard?token={generate_user_token(tg_id)}"


def verify_init_data(init_data: str) -> Optional[int]:
    """Verify Telegram Mini App initData and return the user's Telegram ID.

    Signature check follows Telegram's scheme: HMAC-SHA256 with the
    "WebAppData" key derived from the bot token.
    """
    if not init_data:
        return None
    try:
        pairs = urllib.parse.parse_qsl(init_data, keep_blank_values=True)
        data = {k: v for k, v in pairs if k != "hash"}
        received_hash = dict(pairs).get("hash")
        if not received_hash:
            return None

        check_string = "\n".join(f"{k}={data[k]}" for k in sorted(data))
        secret_key = hmac.new(
            b"WebAppData", settings.BOT_TOKEN.encode(), hashlib.sha256
        ).digest()
        expected = hmac.new(
            secret_key, check_string.encode(), hashlib.sha256
        ).hexdigest()
        if not hmac.compare_digest(expected, received_hash):
            log.warning("initData hash mismatch")
            return None

        # Reject replayed initData even if its signature is still valid.
        auth_date_raw = data.get("auth_date")
        if not auth_date_raw:
            return None
        try:
            auth_date = int(auth_date_raw)
        except (TypeError, ValueError):
            return None
        now = int(time.time())
        max_age = max(60, int(settings.INIT_DATA_MAX_AGE_SECONDS))
        if auth_date > now + 60 or now - auth_date > max_age:
            log.warning("initData auth_date is outside the allowed window")
            return None

        user_json = data.get("user")
        if not user_json:
            return None
        user = json.loads(user_json)
        return int(user["id"])
    except Exception as e:
        log.error(f"initData verification failed: {e}")
        return None


async def get_user_from_request(
    request: Request,
    session: AsyncSession,
    token: str = "",
    init_data: str = "",
) -> User:
    """Resolve the user from Mini App initData or a signed token."""
    # 1) Telegram Mini App initData (preferred)
    raw_init = init_data or request.headers.get("x-telegram-init-data", "")
    tg_id = verify_init_data(raw_init) if raw_init else None

    # 2) Signed token from the URL
    if tg_id is None and token:
        tg_id = verify_user_token(token)

    if tg_id is None:
        raise HTTPException(status_code=403, detail="Access denied")

    user_repo = UserRepository(session)
    user = await user_repo.get_by_tg_id(tg_id)
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    return user


def verify_user_token(token: str) -> Optional[int]:
    """Verify a user token and return the Telegram ID, or None."""
    try:
        tg_id_str, issued_at_str, signature = token.split(":", 2)
        tg_id = int(tg_id_str)
        issued_at = int(issued_at_str)
    except (ValueError, AttributeError):
        return None
    now = int(time.time())
    ttl = max(60, int(settings.WEB_TOKEN_TTL_SECONDS))
    if issued_at > now + 60 or now - issued_at > ttl:
        return None
    secret = get_web_secret().encode()
    message = f"{tg_id}:{issued_at}".encode()
    expected_signature = hmac.new(
        secret, message, hashlib.sha256
    ).hexdigest()[:16]
    if hmac.compare_digest(signature, expected_signature):
        return tg_id
    return None


def generate_admin_token(tg_id: int) -> str:
    """Generate a short-lived, one-time signed token for the admin panel."""
    issued_at = int(time.time())
    jti = secrets.token_hex(8)
    secret = get_web_secret().encode()
    message = f"{_ADMIN_TOKEN_PREFIX}:{tg_id}:{issued_at}:{jti}".encode()
    signature = hmac.new(secret, message, hashlib.sha256).hexdigest()[:24]
    return f"{_ADMIN_TOKEN_PREFIX}:{tg_id}:{issued_at}:{jti}:{signature}"


def verify_admin_token(token: str) -> Optional[int]:
    """Verify a one-time admin token and consume it on success."""
    try:
        prefix, tg_id_str, issued_at_str, jti, signature = token.split(":", 4)
        if prefix != _ADMIN_TOKEN_PREFIX:
            return None
        tg_id = int(tg_id_str)
        issued_at = int(issued_at_str)
    except (ValueError, AttributeError):
        return None

    now = int(time.time())
    ttl = max(30, int(settings.ADMIN_WEB_TOKEN_TTL_SECONDS))
    if issued_at > now + 60 or now - issued_at > ttl:
        return None
    if tg_id != settings.ADMIN_TG_ID:
        return None

    # Opportunistic cleanup of consumed tokens that are no longer valid.
    for used_jti, expiry in list(_ADMIN_TOKEN_USED.items()):
        if expiry < now:
            _ADMIN_TOKEN_USED.pop(used_jti, None)
    if jti in _ADMIN_TOKEN_USED:
        return None

    secret = get_web_secret().encode()
    message = f"{prefix}:{tg_id}:{issued_at}:{jti}".encode()
    expected = hmac.new(secret, message, hashlib.sha256).hexdigest()[:24]
    if not hmac.compare_digest(signature, expected):
        return None

    _ADMIN_TOKEN_USED[jti] = issued_at + ttl
    return tg_id


async def get_session() -> AsyncSession:
    """FastAPI dependency: provide a database session."""
    async with async_session_maker() as session:
        yield session


def require_admin(request: Request) -> None:
    """Ensure the admin is authenticated."""
    if not request.session.get("is_admin"):
        raise HTTPException(status_code=303, detail="Not authorized", headers={"Location": "/admin"})


def redirect_with_message(path: str, error: str = "", ok: str = "") -> RedirectResponse:
    """Redirect back with a flash message shown in the page header.

    Keeps the query string of the target URL intact (e.g. ?token=...).
    """
    parts = urllib.parse.urlsplit(path)
    params = dict(urllib.parse.parse_qsl(parts.query))
    if error:
        params["err"] = error
    if ok:
        params["ok"] = ok
    query = urllib.parse.urlencode(params)
    url = urllib.parse.urlunsplit(
        (parts.scheme, parts.netloc, parts.path, query, parts.fragment)
    )
    return RedirectResponse(url=url, status_code=303)


def admin_action_back(request: Request) -> str:
    """Whitelisted return path for approve/reject actions from the panel."""
    target = request.query_params.get("back", "")
    return target if target in {"/admin/dashboard", "/admin/users"} else "/admin/users"


def admin_panel_url() -> str:
    """Return a short-lived, one-time signed admin Mini App URL."""
    return f"{settings.WEB_PUBLIC_URL.rstrip('/')}/admin?token={generate_admin_token(settings.ADMIN_TG_ID)}"


def notification_keyboard(tg_id: int, reply_markup: Optional[dict] = None) -> dict:
    """Ensure every Bot API notification includes an appropriate panel button."""
    rows = [list(row) for row in (reply_markup or {}).get("inline_keyboard", [])]
    panel_url = admin_panel_url() if tg_id == settings.ADMIN_TG_ID else user_panel_url(tg_id)
    if panel_url:
        rows.append([{"text": "🖥 Открыть панель", "web_app": {"url": panel_url}}])
    return {"inline_keyboard": rows}


def access_request_keyboard(user_id: int, request_id: int) -> dict:
    """Approve/reject buttons for a new access request in the admin bot."""
    return {
        "inline_keyboard": [
            [{"text": "✅ Одобрить", "callback_data": f"approve_select:{user_id}:{request_id}"}],
            [{"text": "❌ Не подтверждать", "callback_data": f"reject:{user_id}:{request_id}"}],
        ]
    }


async def notify_user(tg_id: int, text: str, reply_markup: Optional[dict] = None) -> bool:
    """Send a Telegram message to the user directly through the Bot API."""
    import httpx

    if not tg_id or int(tg_id) <= 0:
        return False

    url = f"https://api.telegram.org/bot{settings.BOT_TOKEN}/sendMessage"
    payload = {"chat_id": tg_id, "text": text, "parse_mode": "HTML"}
    payload["reply_markup"] = notification_keyboard(tg_id, reply_markup)
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            response = await client.post(url, json=payload)
        if response.status_code != 200:
            log.error(f"Failed to notify user {tg_id}: {response.text[:200]}")
            return False
        log.info(f"Notified user {tg_id} about the update")
        return True
    except Exception as e:
        log.error(f"Failed to notify user {tg_id}: {e}")
        return False


async def send_broadcast_message(
    client, tg_id: int, text: str, with_panel_button: bool = True
) -> bool:
    """Send one admin broadcast message directly to a Telegram user.

    Plain text is used on purpose: Telegram detects links automatically and
    admin-authored text cannot break the message with malformed HTML tags.
    """
    url = f"https://api.telegram.org/bot{settings.BOT_TOKEN}/sendMessage"
    payload = {"chat_id": tg_id, "text": text}
    if with_panel_button:
        payload["reply_markup"] = notification_keyboard(tg_id)
    try:
        response = await client.post(url, json=payload)
        if response.status_code != 200:
            log.warning(f"Broadcast to tg_id={tg_id} failed: {response.text[:200]}")
            return False
        return True
    except Exception as e:
        log.warning(f"Broadcast to tg_id={tg_id} failed: {e}")
        return False


async def notify_admin_payment_proof(
    tg_id: int,
    caption: str,
    filename: str,
    content_type: str,
    data: bytes,
    reply_markup: Optional[dict] = None,
) -> Optional[int]:
    """Forward a payment proof and return its Telegram message id.

    Only the message id is returned; the file itself is never stored by the bot.
    """
    import httpx

    content_type = (content_type or "").lower()
    is_photo = content_type.startswith("image/") and not content_type.endswith("heic")
    method = "sendPhoto" if is_photo else "sendDocument"
    field = "photo" if is_photo else "document"
    url = f"https://api.telegram.org/bot{settings.BOT_TOKEN}/{method}"
    form = {
        "chat_id": str(tg_id),
        "caption": caption,
        "parse_mode": "HTML",
        "reply_markup": json.dumps(notification_keyboard(tg_id, reply_markup)),
    }
    files = {field: (filename or "proof", data, content_type or "application/octet-stream")}
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.post(url, data=form, files=files)
        if response.status_code != 200:
            log.error(f"Failed to send payment proof to {tg_id}: {response.text[:200]}")
            return None
        message_id = (response.json().get("result") or {}).get("message_id")
        log.info(f"Sent payment proof to admin {tg_id} (message {message_id})")
        return int(message_id) if message_id else None
    except Exception as e:
        log.error(f"Failed to send payment proof to {tg_id}: {e}")
        return None


# --------------------------------------------------------------- .env I/O

ENV_PATH = ".env".strip()  # resolved relative to the bot working directory


def _env_path() -> str:
    """Absolute path of the .env file used by the bot."""
    import os
    return os.path.join(os.getcwd(), ".env")


def read_env_values(keys) -> dict:
    """Read the given keys from the .env file."""
    import os

    values = {}
    path = _env_path()
    if not os.path.exists(path):
        return values
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or "=" not in stripped:
                continue
            key, _, value = stripped.partition("=")
            if key.strip() in keys:
                values[key.strip()] = value.strip()
    return values


def _format_env_value(value) -> str:
    """Format a value for the .env file, quoting when needed."""
    text = str(value)
    needs_quotes = (
        "\n" in text
        or "\r" in text
        or "#" in text
        or '"' in text
        or "\\" in text
        or text != text.strip()
    )
    if needs_quotes:
        escaped = (
            text.replace("\\", "\\\\")
            .replace('"', '\\"')
            .replace("\r", "")
            .replace("\n", "\\n")
        )
        return f'"{escaped}"'
    return text


def _starts_multiline(stripped: str) -> bool:
    """True if the line opens a quoted multi-line value that isn't closed."""
    if "=" not in stripped:
        return False
    value = stripped.partition("=")[2].strip()
    if not value.startswith('"'):
        return False
    return not value.endswith('"') or len(value) == 1


def _looks_like_variable(stripped: str) -> bool:
    """True if the line is a new KEY=VALUE statement (not a continuation)."""
    import re

    return bool(re.match(r"^[A-Za-z_][A-Za-z0-9_]*\s*=", stripped))


def write_env_values(values: dict) -> bool:
    """Update keys in the .env file, keeping the rest untouched."""
    import os
    import shutil
    import time

    path = _env_path()
    if not os.path.exists(path):
        log.error(".env not found, cannot update settings")
        return False

    try:
        # Backup before writing
        shutil.copy2(path, f"{path}.bak")

        with open(path, "r", encoding="utf-8") as f:
            lines = f.readlines()

        remaining = dict(values)
        output = []
        index = 0
        lines_count = len(lines)
        while index < lines_count:
            line = lines[index]
            stripped = line.strip()
            if stripped and not stripped.startswith("#") and "=" in stripped:
                key = stripped.partition("=")[0].strip()
                if key in remaining:
                    new_value = _format_env_value(remaining.pop(key))
                    output.append(f"{key}={new_value}\n")
                    index += 1
                    # Skip the continuation lines of a replaced multi-line value
                    if _starts_multiline(stripped):
                        while index < lines_count:
                            candidate = lines[index].strip()
                            index += 1
                            if candidate.endswith('"'):
                                break
                            if _looks_like_variable(candidate):
                                index -= 1
                                break
                    continue
            output.append(line)
            index += 1

        # Append keys that were not present yet
        for key, value in remaining.items():
            output.append(f"{key}={_format_env_value(value)}\n")

        tmp_path = f"{path}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            f.writelines(output)
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, path)
        log.info(f"Updated .env keys: {list(values)}")
        return True
    except Exception as e:
        log.error(f"Failed to update .env: {e}")
        return False


# ---------------------------------------------------------------- pages

@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    """Redirect to admin login."""
    return RedirectResponse(url="/admin")


@app.post("/api/register")
async def api_register(
    request: Request,
    full_name: str = Form(""),
    init_data: str = Form(""),
):
    """Register a new user from the Mini App (creates an access request)."""
    import uuid as uuid_lib

    raw_init = init_data or request.headers.get("x-telegram-init-data", "")
    tg_id = verify_init_data(raw_init) if raw_init else None
    # The initial Mini App page has already validated Telegram initData.
    # Internal navigation to /user doesn't receive it a second time, so a
    # short, signed browser session completes new-user registration.
    if tg_id is None:
        try:
            tg_id = int(request.session.get("miniapp_tg_id", 0)) or None
        except (TypeError, ValueError):
            tg_id = None
    if tg_id is None:
        return JSONResponse(
            {"error": "Открывайте панель из Telegram"}, status_code=403
        )

    name = full_name.strip()[:64]
    if len(name) < 2:
        return JSONResponse(
            {"error": "Введите имя (минимум 2 символа)"}, status_code=400
        )

    from services.xui_client import sanitize_email

    async with async_session_maker() as session:
        user_repo = UserRepository(session)
        request_repo = AccessRequestRepository(session)
        event_repo = EventRepository(session)

        user = await user_repo.get_by_tg_id(tg_id)
        if user:
            if user.is_approved:
                return JSONResponse(
                    {"error": "Доступ уже выдан", "token": generate_user_token(tg_id)},
                    status_code=200,
                )
            # Request already exists — just update the name
            await session.execute(
                update(User)
                .where(User.id == user.id)
                .values(full_name=name, updated_at=datetime.utcnow())
            )
            await session.commit()
            request.session["miniapp_registered"] = tg_id
            return JSONResponse(
                {"ok": True, "message": "Заявка уже отправлена, ожидайте одобрения"},
                status_code=200,
            )

        username_part = f"user{tg_id}"
        email = sanitize_email(f"{name}_{username_part}", fallback=f"user{tg_id}")
        user = await user_repo.create(
            tg_id=tg_id,
            username=None,
            full_name=name,
            uuid=str(uuid_lib.uuid4()),
            email=email,
        )
        access_request = await request_repo.create(user.id)
        await event_repo.create(
            title="📝 Новая заявка на доступ",
            type="request",
            text=f"{name} (tg_id={tg_id})",
            tg_id=tg_id,
            user_id=user.id,
        )
        # Keep the verified Mini App identity for the waiting page: it polls
        # approval status and opens the user panel as soon as admin confirms.
        request.session["miniapp_registered"] = tg_id
        log.info(f"Mini App registration created: user_id={user.id}, tg_id={tg_id}")

    # Notify the admin in Telegram with the same approve/reject buttons the
    # bot uses, plus the panel button appended by notification_keyboard().
    await notify_user(
        settings.ADMIN_TG_ID,
        (
            "🔔 <b>Новая заявка на доступ (с веб-панели)</b>\n\n"
            f"👤 Имя: {name}\n"
            f"🆔 Telegram ID: {tg_id}\n"
            f"📱 Username: @{user.username or 'нет'}\n"
        ),
        access_request_keyboard(user.id, access_request.id),
    )

    return JSONResponse(
        {"ok": True, "message": "Заявка отправлена! Ожидайте одобрения администратора."},
        status_code=200,
    )


@app.get("/api/events")
async def api_events(request: Request, tg_id: str = "", limit: int = 3):
    """Return notification events as JSON (used for live updates)."""
    limit = max(1, min(limit, 50))

    async with async_session_maker() as session:
        event_repo = EventRepository(session)

        if tg_id:
            try:
                uid = int(tg_id)
            except ValueError:
                return JSONResponse({"events": [], "unread": 0, "history": 0})
            events = await event_repo.get_for_user(uid, limit=limit)
            unread = await event_repo.unread_count(tg_id=uid)
            history = await event_repo.history_count(tg_id=uid)
        else:
            if not request.session.get("is_admin"):
                return JSONResponse({"error": "unauthorized"}, status_code=403)
            events = await event_repo.get_all(limit=limit)
            unread = await event_repo.unread_count()
            history = await event_repo.history_count()

        from utils.formatters import format_datetime as _fmt_dt
        return JSONResponse(
            {
                "events": [
                    {
                        "id": e.id,
                        "type": e.type,
                        "title": e.title,
                        "text": e.text or "",
                        "is_read": e.is_read,
                        "created_at": _fmt_dt(e.created_at),
                    }
                    for e in events
                ],
                "unread": unread,
                "history": history,
            }
        )


@app.post("/api/events/read")
async def api_events_read(
    request: Request,
    tg_id: str = Form(""),
    redirect_to: str = Form(""),
):
    """Mark events as read."""
    async with async_session_maker() as session:
        event_repo = EventRepository(session)
        if tg_id:
            try:
                uid = int(tg_id)
            except ValueError:
                uid = None
            count = await event_repo.mark_all_read(tg_id=uid)
        else:
            if not request.session.get("is_admin"):
                return JSONResponse({"error": "unauthorized"}, status_code=403)
            count = await event_repo.mark_all_read()

    # Plain form submit (no JS) — go back to the page instead of showing JSON
    if redirect_to:
        return RedirectResponse(url=redirect_to, status_code=303)

    return JSONResponse({"ok": True, "marked": count})


# Brute-force protection for the admin password form. Counters are kept in
# memory: this app runs in a single process alongside the bot.
_ADMIN_LOGIN_ATTEMPTS: dict = {}
_ADMIN_LOGIN_BLOCKS: dict = {}


def _admin_client_ip(request: Request) -> str:
    # nginx overwrites X-Real-IP with the real peer address; X-Forwarded-For
    # is client-controllable and must not be trusted for rate limiting.
    real_ip = request.headers.get("x-real-ip", "")
    if real_ip:
        return real_ip.strip()
    return request.client.host if request.client else "unknown"


def _admin_login_blocked_for(ip: str) -> int:
    """Return remaining block seconds for this IP, or 0 when allowed."""
    now = time.monotonic()
    until = _ADMIN_LOGIN_BLOCKS.get(ip)
    if until is None:
        return 0
    if now >= until:
        _ADMIN_LOGIN_BLOCKS.pop(ip, None)
        _ADMIN_LOGIN_ATTEMPTS.pop(ip, None)
        return 0
    return max(1, int(until - now) + 1)


def _admin_login_failure(ip: str) -> int:
    """Record a failed attempt; return block duration if the limit is hit."""
    max_attempts = int(settings.ADMIN_LOGIN_MAX_ATTEMPTS)
    if max_attempts <= 0:
        return 0
    now = time.monotonic()
    window = max(1, int(settings.ADMIN_LOGIN_WINDOW_SECONDS))
    attempts = [
        ts for ts in _ADMIN_LOGIN_ATTEMPTS.get(ip, []) if now - ts < window
    ]
    attempts.append(now)
    if len(attempts) >= max_attempts:
        block = max(1, int(settings.ADMIN_LOGIN_BLOCK_SECONDS))
        _ADMIN_LOGIN_BLOCKS[ip] = now + block
        _ADMIN_LOGIN_ATTEMPTS[ip] = []
        return block
    _ADMIN_LOGIN_ATTEMPTS[ip] = attempts
    return 0


def _admin_login_reset(ip: str) -> None:
    """Clear login counters after a successful authentication."""
    _ADMIN_LOGIN_ATTEMPTS.pop(ip, None)
    _ADMIN_LOGIN_BLOCKS.pop(ip, None)


@app.get("/admin", response_class=HTMLResponse)
async def admin_login_page(request: Request, token: str = ""):
    """Show admin login form (or auto-login with a one-time admin token)."""
    if token and verify_admin_token(token) == settings.ADMIN_TG_ID:
        request.session.clear()
        request.session["is_admin"] = True
        response = RedirectResponse(url="/admin/dashboard", status_code=303)
        response.headers["Cache-Control"] = "no-store"
        return response
    if request.session.get("is_admin"):
        response = RedirectResponse(url="/admin/dashboard")
        response.headers["Cache-Control"] = "no-store"
        return response
    response = templates.TemplateResponse("admin_login.html", {"request": request})
    response.headers["Cache-Control"] = "no-store"
    return response


@app.post("/admin/login")
async def admin_login(request: Request, password: str = Form(...)):
    """Authenticate admin with per-IP rate limiting."""
    ip = _admin_client_ip(request)
    blocked_for = _admin_login_blocked_for(ip)
    if blocked_for:
        log.warning(f"admin login rate limited for ip={ip} for={blocked_for}s")
        response = templates.TemplateResponse(
            "admin_login.html",
            {
                "request": request,
                "error": f"Слишком много попыток. Повторите через {blocked_for} с.",
            },
            status_code=429,
        )
        response.headers["Retry-After"] = str(blocked_for)
        response.headers["Cache-Control"] = "no-store"
        return response

    if hmac.compare_digest(str(password), str(settings.ADMIN_WEB_PASSWORD)):
        _admin_login_reset(ip)
        request.session.clear()
        request.session["is_admin"] = True
        response = RedirectResponse(url="/admin/dashboard", status_code=303)
        response.headers["Cache-Control"] = "no-store"
        return response

    block_for = _admin_login_failure(ip)
    if block_for:
        log.warning(f"admin login blocked for ip={ip} for={block_for}s")
    error = "Неверный пароль"
    status_code = 401
    if block_for:
        error = f"Слишком много попыток. Повторите через {block_for} с."
        status_code = 429
    response = templates.TemplateResponse(
        "admin_login.html",
        {"request": request, "error": error},
        status_code=status_code,
    )
    if block_for:
        response.headers["Retry-After"] = str(block_for)
    response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/admin/logout")
async def admin_logout(request: Request):
    """Logout admin."""
    request.session.clear()
    response = RedirectResponse(url="/admin")
    response.headers["Cache-Control"] = "no-store"
    return response


def _format_uptime(seconds) -> str:
    """Render panel uptime as a compact human readable string."""
    try:
        total = max(0, int(float(seconds)))
    except (TypeError, ValueError):
        return "—"
    days, remainder = divmod(total, 86400)
    hours, remainder = divmod(remainder, 3600)
    minutes = remainder // 60
    if days:
        return f"{days}д {hours}ч"
    if hours:
        return f"{hours}ч {minutes}м"
    return f"{minutes}м"


async def _load_server_overview(session: AsyncSession):
    """Load 3x-ui status, nodes and per-inbound availability for the dashboard.

    Returns ``(servers, status, nodes, error)``. Each 3x-ui call is fetched
    independently so one failure does not hide the other data.
    """
    servers = []
    error = ""

    try:
        async with XUIClient() as xui:
            all_inbounds = await xui.get_inbound_list()
        enabled = await ActiveInboundRepository(session).get_enabled()
        provisioning_ids = {ib.inbound_id for ib in enabled}

        for ib in all_inbounds:
            raw_settings = ib.get("settings")
            clients = raw_settings.get("clients") if isinstance(raw_settings, dict) else []
            servers.append(
                {
                    "id": ib.get("id"),
                    "remark": ib.get("remark") or "Без названия",
                    "protocol": str(ib.get("protocol") or "unknown").upper(),
                    "port": ib.get("port") or 0,
                    "node_id": ib.get("nodeId"),
                    "xui_enabled": bool(ib.get("enable")),
                    "provisioning_enabled": ib.get("id") in provisioning_ids,
                    "clients": len(clients) if isinstance(clients, list) else 0,
                    "up": _format_bytes(ib.get("up") or 0),
                    "down": _format_bytes(ib.get("down") or 0),
                }
            )
    except Exception as e:
        log.error(f"Error loading inbounds for server overview: {e}")
        error = "Не удалось получить список серверов из 3x-ui."

    status = None
    try:
        async with XUIClient() as xui:
            raw = await xui.get_server_status()
        if raw:
            xray = raw.get("xray") if isinstance(raw.get("xray"), dict) else {}
            mem = raw.get("mem") if isinstance(raw.get("mem"), dict) else {}
            disk = raw.get("disk") if isinstance(raw.get("disk"), dict) else {}
            public_ip = (
                raw.get("publicIP") if isinstance(raw.get("publicIP"), dict) else {}
            )
            mem_total = float(mem.get("total") or 0)
            disk_total = float(disk.get("total") or 0)

            def pct(current, total):
                return min(100, round(float(current or 0) * 100 / total)) if total else 0

            status = {
                "xray_state": str(xray.get("state") or "unknown").lower(),
                "xray_error": xray.get("errorMsg") or "",
                "panel_version": raw.get("panelVersion") or "",
                "xray_version": xray.get("version") or "",
                "uptime": _format_uptime(raw.get("uptime")),
                "cpu": round(float(raw.get("cpu") or 0)),
                "mem_pct": pct(mem.get("current"), mem_total),
                "mem_used": _format_bytes(mem.get("current") or 0),
                "mem_total": _format_bytes(mem_total),
                "disk_pct": pct(disk.get("current"), disk_total),
                "disk_used": _format_bytes(disk.get("current") or 0),
                "disk_total": _format_bytes(disk_total),
                "public_ip": public_ip.get("ipv4") or "—",
            }
    except Exception as e:
        log.error(f"Error loading server status from 3x-ui: {e}")
        if not error:
            error = "Не удалось получить статус сервера из 3x-ui."

    nodes = []
    node_map = {}
    try:
        async with XUIClient() as xui:
            raw_nodes = await xui.get_node_list()
        for node in raw_nodes:
            node_id = node.get("id")
            online = str(node.get("status") or "").lower() == "online"
            item = {
                "id": node_id,
                "name": node.get("name") or node.get("remark") or f"Узел {node_id}",
                "address": (
                    f"{node.get('scheme') or 'https'}://{node.get('address') or ''}"
                    f":{node.get('port') or ''}"
                ),
                "enabled": bool(node.get("enable")),
                "online": online,
                "latency_ms": int(node.get("latencyMs") or 0),
                "xray_state": str(node.get("xrayState") or "").lower(),
                "last_heartbeat": _format_timestamp(node.get("lastHeartbeat")),
                "inbound_count": int(node.get("inboundCount") or 0),
                "client_count": int(node.get("clientCount") or 0),
            }
            nodes.append(item)
            node_map[node_id] = item
    except Exception as e:
        log.error(f"Error loading nodes from 3x-ui: {e}")
        if not error:
            error = "Не удалось получить список узлов из 3x-ui."

    # Attach the node's real availability from the 3x-ui 'Nodes' section to
    # every inbound. Inbounds without a node run on the local panel server.
    local_online = bool(status and status["xray_state"] == "running")
    for server in servers:
        node = node_map.get(server.get("node_id"))
        if node:
            server["node"] = node
        else:
            server["node"] = {
                "id": None,
                "name": "Локальный узел",
                "address": "",
                "enabled": True,
                "online": local_online,
                "latency_ms": 0,
                "xray_state": status["xray_state"] if status else "",
                "last_heartbeat": "",
                "inbound_count": 0,
                "client_count": 0,
                "is_local": True,
            }

    return servers, status, nodes, error


@app.get("/admin/dashboard", response_class=HTMLResponse)
async def admin_dashboard(request: Request, session: AsyncSession = Depends(get_session)):
    """Admin dashboard with stats."""
    require_admin(request)
    user_repo = UserRepository(session)
    payment_repo = PaymentRepository(session)

    users = await user_repo.get_all()
    pending_payments = await payment_repo.get_pending()
    pending_requests = [u for u in users if not u.is_approved]

    stats = {
        "total_users": len(users),
        "active_users": len([u for u in users if u.is_active]),
        "approved_users": len([u for u in users if u.is_approved]),
        "pending_payments": len(pending_payments),
        "pending_requests": len(pending_requests),
        "trial_used": len([u for u in users if u.trial_used]),
    }

    # Small preview of the newest pending requests for the dashboard card.
    recent_payments = []
    for payment in pending_payments[:3]:
        payer = await user_repo.get_by_id(payment.user_id)
        recent_payments.append(
            {
                "id": payment.id,
                "name": payer.full_name if payer else "—",
                "tg_id": payer.tg_id if payer else "",
                "plan": payment.plan_title,
                "amount": payment.amount,
                "created_at": payment.created_at,
                "proof_message_id": payment.proof_message_id,
            }
        )

    # Confirmed payments grouped by Vladivostok day for the weekly chart.
    # Only real payment records are used — no synthetic trend data.
    confirmed = await payment_repo.get_by_status("confirmed", limit=200)
    week_days = [now_vl().date() - timedelta(days=i) for i in range(6, -1, -1)]
    counts = {day: 0 for day in week_days}
    for payment in confirmed:
        moment = payment.processed_at or payment.created_at
        if not moment:
            continue
        day = to_vl(moment).date()
        if day in counts:
            counts[day] += 1
    peak = max(counts.values()) or 1
    weekday_labels = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]
    weekly_payments = [
        {
            "label": weekday_labels[day.weekday()],
            "count": counts[day],
            "height": max(4, round(counts[day] * 100 / peak)),
        }
        for day in week_days
    ]

    event_repo = EventRepository(session)
    events = await event_repo.get_all(limit=EventRepository.FEED_LIMIT)
    history_count = await event_repo.history_count()
    unread = await event_repo.unread_count()
    servers, server_status, nodes, servers_error = await _load_server_overview(session)

    return templates.TemplateResponse(
        "admin_dashboard.html",
        {
            "request": request,
            "stats": stats,
            "events": events,
            "history_count": history_count,
            "unread": unread,
            "servers": servers,
            "server_status": server_status,
            "nodes": nodes,
            "xui_panel_url": settings.XUI_BASE_URL.rstrip("/") + "/panel/nodes",
            "servers_error": servers_error,
            "pending_requests": pending_requests,
            "pending_payments": pending_payments,
            "recent_payments": recent_payments,
            "weekly_payments": weekly_payments,
            "admin_tg_id": settings.ADMIN_TG_ID,
        },
    )


def _reminder_kind_label(kind: str) -> str:
    """Human-readable label for a reminder_sends entry."""
    labels = {
        "expiry_10d": "⏰ За 10 дней",
        "expiry_3d": "⏰ За 3 дня",
        "expiry_1d": "⏰ За 1 день",
        "broadcast_remaining_days_20261120": "📣 Рассылка «Ваша подписка»",
    }
    if kind in labels:
        return labels[kind]
    if kind.startswith("broadcast_"):
        return "📣 Рассылка"
    return f"🔔 {kind}"


@app.get("/admin/history", response_class=HTMLResponse)
async def admin_history(
    request: Request,
    tab: str = "events",
    session: AsyncSession = Depends(get_session),
):
    """Notification events and real Telegram send log for the admin panel."""
    require_admin(request)
    tab = (tab or "").strip().lower()
    if tab not in {"events", "auto"}:
        tab = "events"

    event_repo = EventRepository(session)
    unread = await event_repo.unread_count()
    events = []
    auto_sends = []

    if tab == "events":
        events = await event_repo.get_history(limit=EventRepository.HISTORY_LIMIT)
    else:
        sends = await ReminderRepository(session).get_recent(limit=100)
        user_repo = UserRepository(session)
        for send in sends:
            user = await user_repo.get_by_id(send.user_id)
            auto_sends.append(
                {
                    "send": send,
                    "user": user,
                    "label": _reminder_kind_label(send.kind),
                }
            )

    return templates.TemplateResponse(
        "admin_history.html",
        {
            "request": request,
            "tab": tab,
            "events": events,
            "auto_sends": auto_sends,
            "unread": unread,
            "error": request.query_params.get("err", ""),
            "ok": request.query_params.get("ok", ""),
        },
    )


@app.post("/admin/history/clear")
async def admin_history_clear(
    request: Request, session: AsyncSession = Depends(get_session)
):
    """Clear the admin notification history and feed."""
    require_admin(request)
    removed = await EventRepository(session).clear_history(keep=0)
    return redirect_with_message("/admin/history", ok=f"История очищена: {removed}")


@app.get("/admin/broadcast", response_class=HTMLResponse)
async def admin_broadcast(
    request: Request,
    filter: str = "",
    q: str = "",
    session: AsyncSession = Depends(get_session),
):
    """Prepare a Telegram broadcast for users with a linked Telegram ID."""
    require_admin(request)
    user_repo = UserRepository(session)
    linked = await user_repo.get_all_with_telegram()
    linked_count = len(linked)
    users = linked

    selected_filter = (filter or "").strip().lower()
    if selected_filter == "active":
        users = [u for u in users if u.is_active]
        filter_title = "Активные"
    elif selected_filter == "inactive":
        users = [u for u in users if not u.is_active]
        filter_title = "Неактивные"
    elif selected_filter == "approved":
        users = [u for u in users if u.is_approved]
        filter_title = "Одобренные"
    elif selected_filter == "trial_used":
        users = [u for u in users if u.trial_used]
        filter_title = "Триал использован"
    else:
        selected_filter = ""
        filter_title = ""

    q = (q or "").strip()
    if q:
        q_case = q.casefold()
        users = [
            u for u in users
            if q_case in (u.full_name or "").casefold()
            or q_case in (u.username or "").casefold()
            or q_case in str(u.tg_id)
        ]
        filter_title = f"{filter_title} · " if filter_title else ""
        filter_title += f"поиск: {q}"

    unread = await EventRepository(session).unread_count()
    return templates.TemplateResponse(
        "admin_broadcast.html",
        {
            "request": request,
            "users": users,
            "linked_count": linked_count,
            "filter": selected_filter,
            "filter_title": filter_title,
            "q": q,
            "q_query": f"&q={urllib.parse.quote(q)}" if q else "",
            "unread": unread,
            "error": request.query_params.get("err", ""),
            "ok": request.query_params.get("ok", ""),
        },
    )


@app.post("/admin/broadcast/send")
async def admin_broadcast_send(
    request: Request,
    message: str = Form(...),
    user_ids: List[int] = Form(default=[]),
    send_all: str = Form(default=""),
    panel_button: str = Form(default=""),
    session: AsyncSession = Depends(get_session),
):
    """Send the prepared message to selected users or everyone linked."""
    require_admin(request)
    text = (message or "").strip()
    if not text:
        return redirect_with_message("/admin/broadcast", error="Введите текст сообщения")
    if len(text) > 4096:
        return redirect_with_message(
            "/admin/broadcast", error="Сообщение длиннее 4096 символов"
        )

    send_to_all = (send_all or "").strip().lower() in {"1", "on", "true", "yes"}
    with_panel = (panel_button or "").strip().lower() in {"1", "on", "true", "yes"}

    user_repo = UserRepository(session)
    if send_to_all:
        recipients = await user_repo.get_all_with_telegram()
    else:
        recipients = []
        for user_id in dict.fromkeys(user_ids):
            user = await user_repo.get_by_id(user_id)
            if user and user.tg_id > 0:
                recipients.append(user)
        if not recipients:
            return redirect_with_message(
                "/admin/broadcast",
                error="Выберите хотя бы одного пользователя или отметьте «Отправить всем»",
            )

    import httpx

    event_repo = EventRepository(session)
    sent = 0
    failed = []
    async with httpx.AsyncClient(timeout=15.0) as client:
        for user in recipients:
            delivered = await send_broadcast_message(
                client, user.tg_id, text, with_panel
            )
            if delivered:
                sent += 1
                await event_repo.create(
                    title="📣 Рассылка",
                    type="broadcast",
                    text=text[:1000],
                    tg_id=user.tg_id,
                    user_id=user.id,
                )
            else:
                failed.append(user.full_name or f"ID {user.tg_id}")

    log.info(
        f"admin broadcast: sent={sent} of={len(recipients)} "
        f"panel_button={with_panel} admin={settings.ADMIN_TG_ID}"
    )
    if failed:
        preview = ", ".join(str(name) for name in failed[:5])
        if len(failed) > 5:
            preview += f" и ещё {len(failed) - 5}"
        return redirect_with_message(
            "/admin/broadcast",
            ok=f"Отправлено {sent} из {len(recipients)}. Не доставлено: {preview}",
        )
    return redirect_with_message(
        "/admin/broadcast", ok=f"Рассылка доставлена {sent} пользователям"
    )


@app.get("/admin/users", response_class=HTMLResponse)
async def admin_users(
    request: Request,
    filter: str = "",
    q: str = "",
    session: AsyncSession = Depends(get_session),
):
    """List all users with optional filtering and name search."""
    require_admin(request)
    user_repo = UserRepository(session)
    users = await user_repo.get_all()
    all_count = len(users)
    filter = (filter or "").strip().lower()
    q = (q or "").strip()

    if filter == "active":
        users = [u for u in users if u.is_active]
        filter_title = "Активные"
    elif filter == "approved":
        users = [u for u in users if u.is_approved]
        filter_title = "Одобренные"
    elif filter == "pending_requests":
        users = [u for u in users if not u.is_approved]
        filter_title = "Ожидают заявки"
    elif filter == "trial_used":
        users = [u for u in users if u.trial_used]
        filter_title = "Триал использован"
    elif filter == "inactive":
        users = [u for u in users if not u.is_active]
        filter_title = "Неактивные"
    elif filter == "pending_payments":
        payment_repo = PaymentRepository(session)
        pending = await payment_repo.get_pending()
        ids = {p.user_id for p in pending}
        users = [u for u in users if u.id in ids]
        filter_title = "Ожидают оплаты"
    else:
        filter = ""
        filter_title = ""

    if q:
        q_case = q.casefold()
        users = [u for u in users if q_case in (u.full_name or "").casefold()]
        filter_title = f"{filter_title} · " if filter_title else ""
        filter_title += f"поиск: {q}"

    return templates.TemplateResponse(
        "admin_users.html",
        {
            "request": request,
            "users": users,
            "all_count": all_count,
            "filter": filter,
            "filter_title": filter_title,
            "q": q,
            "q_query": f"&q={urllib.parse.quote(q)}" if q else "",
            "error": request.query_params.get("err", ""),
            "ok": request.query_params.get("ok", ""),
        },
    )


@app.get("/admin/payments", response_class=HTMLResponse)
async def admin_payments(
    request: Request,
    status: str = "pending",
    session: AsyncSession = Depends(get_session),
):
    """List payments with pending / confirmed / rejected history tabs."""
    require_admin(request)
    status = (status or "pending").strip().lower()
    if status not in {"pending", "confirmed", "rejected", "all"}:
        status = "pending"

    payment_repo = PaymentRepository(session)
    user_repo = UserRepository(session)
    payments = await payment_repo.get_by_status(status)
    counts = await payment_repo.status_counts()
    group_repo = PaymentGroupRepository(session)
    payments_with_users = []
    for p in payments:
        user = await user_repo.get_by_id(p.user_id)
        recipient = await user_repo.get_by_id(p.recipient_user_id or p.user_id)
        group = await group_repo.get_by_id(p.group_id) if p.group_id else None
        payments_with_users.append({"payment": p, "user": user, "recipient": recipient, "group": group})
    return templates.TemplateResponse(
        "admin_payments.html",
        {
            "request": request,
            "payments": payments_with_users,
            "status": status,
            "counts": counts,
            "currency": settings.PAYMENT_CURRENCY,
            "admin_tg_id": settings.ADMIN_TG_ID,
            "error": request.query_params.get("err", ""),
            "ok": request.query_params.get("ok", ""),
        },
    )


def _group_member_view(user: User) -> dict:
    now = datetime.utcnow()
    expires_at = user.subscription_expires_at
    if expires_at is None and user.is_active:
        days_left = None
    elif expires_at is None:
        days_left = 0
    else:
        days_left = max(0, (expires_at - now).days)
    return {
        "id": user.id,
        "full_name": user.full_name,
        "tg_id": user.tg_id,
        "days_left": days_left,
        "is_active": bool(user.is_active),
        "is_approved": bool(user.is_approved),
    }


@app.get("/admin/groups", response_class=HTMLResponse)
async def admin_groups(request: Request, session: AsyncSession = Depends(get_session)):
    require_admin(request)
    sync_report = None
    sync_error = ""
    do_sync = request.query_params.get("sync") == "1"
    service = GroupSyncService(session)
    if do_sync:
        try:
            sync_report = await service.sync_from_xui()
        except Exception as e:
            log.error(f"Groups sync failed: {e}")
            try:
                await session.rollback()
            except Exception:
                pass
            sync_error = str(e)[:300]

    group_repo = PaymentGroupRepository(session)
    user_repo = UserRepository(session)
    groups = await group_repo.get_all()
    group_views = []
    member_user_ids: set[int] = set()
    for group in groups:
        members = await group_repo.list_members(group.id)
        member_views = []
        for _, user in members:
            member_user_ids.add(user.id)
            member_views.append(_group_member_view(user))
        group_views.append({"id": group.id, "name": group.name, "xui_group_name": group.xui_group_name,
                            "sync_status": group.sync_status, "sync_error": group.sync_error,
                            "last_synced_at": group.last_synced_at, "members": member_views})

    all_users = await user_repo.get_all()
    available_users = [
        _group_member_view(u)
        for u in all_users
        if u.is_approved and u.id not in member_user_ids
    ]
    available_users.sort(key=lambda u: (u["full_name"] or "").lower())

    ok = request.query_params.get("ok", "")
    err = request.query_params.get("err", "") or sync_error
    if sync_report and sync_report.errors and not err:
        err = "; ".join(sync_report.errors[:3])
    if sync_report and not ok and not err:
        ok = (
            f"Синхронизация: групп +{sync_report.created_groups}, "
            f"обновлено {sync_report.updated_groups}, "
            f"участников +{sync_report.imported_members}/-{sync_report.removed_members}"
        )
        if sync_report.unmatched_emails:
            ok += f", не сопоставлено: {len(sync_report.unmatched_emails)}"

    last_synced_at = max((g.last_synced_at for g in groups if g.last_synced_at), default=None)

    return templates.TemplateResponse(
        "admin_groups.html",
        {
            "request": request,
            "groups": group_views,
            "available_users": available_users,
            "ok": ok,
            "err": err,
            "last_synced_at": last_synced_at,
        },
    )


@app.post("/admin/groups/sync")
async def admin_groups_sync(request: Request, session: AsyncSession = Depends(get_session)):
    require_admin(request)
    try:
        report = await GroupSyncService(session).sync_from_xui()
        msg = (
            f"Синхронизировано: +{report.created_groups} групп, "
            f"{report.updated_groups} изм., +{report.imported_members}/-{report.removed_members} участников"
        )
        if report.unmatched_emails:
            msg += f", не сопоставлено: {len(report.unmatched_emails)}"
        if report.errors:
            return redirect_with_message("/admin/groups?sync=1", error="; ".join(report.errors[:3]))
        return redirect_with_message("/admin/groups?sync=1", ok=msg)
    except Exception as e:
        log.error(f"Manual groups sync failed: {e}")
        try:
            await session.rollback()
        except Exception:
            pass
        return redirect_with_message("/admin/groups?sync=1", error=f"Ошибка синхронизации: {str(e)[:200]}")


@app.post("/admin/groups/create")
async def admin_groups_create(
    request: Request,
    name: str = Form(...),
    session: AsyncSession = Depends(get_session),
):
    require_admin(request)
    name = (name or "").strip()
    if not name:
        return redirect_with_message("/admin/groups", error="Название группы пустое")
    repo = PaymentGroupRepository(session)
    existing = await repo.get_by_name(name)
    if existing:
        if existing.sync_status == "deleted" or not existing.is_active:
            # Reuse soft-deleted local record to satisfy unique name index.
            await repo.update(
                existing.id,
                name=name,
                xui_group_name=name,
                is_active=True,
                sync_status="pending_push",
                sync_error=None,
            )
            group = await repo.get_by_id(existing.id)
        else:
            return redirect_with_message("/admin/groups", error="Группа с таким именем уже есть")
    else:
        group = await repo.create(name)
    try:
        await GroupSyncService(session).push_group(group.id)
    except Exception as e:
        log.error(f"Group create push failed: {e}")
        return redirect_with_message("/admin/groups", error=f"Группа создана локально, но 3x-ui: {str(e)[:180]}")
    return redirect_with_message("/admin/groups", ok=f"Группа «{name}» создана")


@app.post("/admin/groups/{group_id}/rename")
async def admin_groups_rename(
    group_id: int,
    request: Request,
    name: str = Form(...),
    session: AsyncSession = Depends(get_session),
):
    require_admin(request)
    name = (name or "").strip()
    if not name:
        return redirect_with_message("/admin/groups", error="Название группы пустое")
    repo = PaymentGroupRepository(session)
    group = await repo.get_by_id(group_id)
    if not group:
        return redirect_with_message("/admin/groups", error="Группа не найдена")
    other = await repo.get_by_name(name)
    if other and other.id != group.id:
        return redirect_with_message("/admin/groups", error="Группа с таким именем уже есть")
    old_name = group.name
    await repo.update(group.id, name=name, xui_group_name=group.xui_group_name or old_name, sync_status="pending_push")
    try:
        await GroupSyncService(session).push_group(group.id)
    except Exception as e:
        log.error(f"Group rename push failed: {e}")
        return redirect_with_message("/admin/groups", error=f"Переименование в 3x-ui не удалось: {str(e)[:180]}")
    return redirect_with_message("/admin/groups", ok=f"Группа переименована в «{name}»")


@app.post("/admin/groups/{group_id}/add")
async def admin_groups_add_member(
    group_id: int,
    request: Request,
    user_id: int = Form(...),
    session: AsyncSession = Depends(get_session),
):
    require_admin(request)
    repo = PaymentGroupRepository(session)
    user_repo = UserRepository(session)
    group = await repo.get_by_id(group_id)
    user = await user_repo.get_by_id(int(user_id))
    if not group or not user:
        return redirect_with_message("/admin/groups", error="Группа или пользователь не найдены")
    await repo.add_member(group.id, user.id, panel_client_id=user.panel_client_id)
    await repo.update(group.id, sync_status="pending_push", sync_error=None)
    try:
        await GroupSyncService(session).push_group(group.id)
    except Exception as e:
        log.error(f"Group add member push failed: {e}")
        return redirect_with_message("/admin/groups", error=f"Участник добавлен локально, но 3x-ui: {str(e)[:180]}")
    return RedirectResponse(
        url=f"/admin/groups?nosync=1&ok={urllib.parse.quote(f'{user.full_name} добавлен в «{group.name}»')}",
        status_code=303,
    )


@app.post("/admin/groups/{group_id}/remove/{user_id}")
async def admin_groups_remove_member(
    group_id: int,
    user_id: int,
    request: Request,
    session: AsyncSession = Depends(get_session),
):
    require_admin(request)
    repo = PaymentGroupRepository(session)
    user_repo = UserRepository(session)
    group = await repo.get_by_id(group_id)
    user = await user_repo.get_by_id(user_id)
    if not group or not user:
        return redirect_with_message("/admin/groups", error="Группа или пользователь не найдены")
    await repo.remove_member(group.id, user.id)
    await repo.update(group.id, sync_status="pending_push", sync_error=None)
    try:
        await GroupSyncService(session).push_group(group.id)
    except Exception as e:
        log.error(f"Group remove member push failed: {e}")
        return redirect_with_message("/admin/groups", error=f"Участник убран локально, но 3x-ui: {str(e)[:180]}")
    return RedirectResponse(
        url=f"/admin/groups?nosync=1&ok={urllib.parse.quote(f'{user.full_name} убран из «{group.name}»')}",
        status_code=303,
    )


@app.post("/admin/groups/{group_id}/delete")
async def admin_groups_delete(
    group_id: int,
    request: Request,
    session: AsyncSession = Depends(get_session),
):
    require_admin(request)
    repo = PaymentGroupRepository(session)
    group = await repo.get_by_id(group_id)
    if not group:
        return redirect_with_message("/admin/groups", error="Группа не найдена")

    name = group.name
    try:
        await GroupSyncService(session).delete_group_remote(name)
    except Exception as e:
        log.warning(f"Remote group detach failed for {name}: {e}")
        return redirect_with_message("/admin/groups", error=f"Не удалось отвязать участников в 3x-ui: {str(e)[:180]}")

    await repo.clear_members(group.id)
    await repo.update(
        group.id,
        is_active=False,
        sync_status="deleted",
        sync_error="Deleted in bot; detached from 3x-ui, group object may remain empty in 3x-ui",
        last_synced_at=datetime.utcnow(),
    )

    # Do not re-import the just-deleted group from 3x-ui on redirect.
    return RedirectResponse(
        url=f"/admin/groups?nosync=1&ok={urllib.parse.quote(f'Группа «{name}» удалена в боте. Участники отвязаны.')}",
        status_code=303,
    )


@app.get("/admin/clients", response_class=HTMLResponse)
async def admin_clients(request: Request):
    """List all clients from 3x-ui."""
    require_admin(request)
    xui_error = ""
    try:
        async with XUIClient() as xui:
            clients = await xui.get_all_clients()
            inbounds = await xui.get_inbound_list()
    except Exception as e:
        log.error(f"Error fetching clients: {e}")
        xui_error = str(e)[:200]
        clients = []
        inbounds = []

    xui_status = await check_xui_health()
    inbound_map = {i.get("id"): i for i in inbounds}
    return templates.TemplateResponse(
        "admin_clients.html",
        {
            "request": request,
            "clients": clients,
            "inbound_map": inbound_map,
            "xui_status": xui_status,
            "xui_error": xui_error,
        },
    )


# --------------------------------------------------------- user edit (admin)

@app.get("/admin/user/{user_id}/edit", response_class=HTMLResponse)
async def admin_user_edit_page(
    user_id: int, request: Request, session: AsyncSession = Depends(get_session)
):
    require_admin(request)
    user_repo = UserRepository(session)
    user = await user_repo.get_by_id(user_id)
    if not user:
        return redirect_with_message("/admin/users", error="Пользователь не найден")

    panel = None
    panel_error = ""
    if user.email:
        try:
            async with XUIClient() as xui:
                client = await xui.get_client(user.email)
                found = await xui.find_client_in_all_inbounds(user.email)
                traffic = await xui.get_client_traffic(user.email)
                sub_link = await xui.get_subscription_link(user.email, user.tg_id)
                inbounds = await xui.get_inbound_list()

            client_obj = (
                client.get("client")
                if isinstance(client, dict) and isinstance(client.get("client"), dict)
                else (client or {})
            )
            inbound_ids = []
            if found:
                inbound_ids = found.get("inboundIds") or []
            if not inbound_ids:
                inbound_ids = client_obj.get("inboundIds") or []
            inbound_map = {i.get("id"): i for i in inbounds}
            inbound_names = [
                str(inbound_map.get(int(iid), {}).get("remark") or iid)
                for iid in inbound_ids
                if iid is not None
            ]
            limit_bytes = int(traffic.get("limit") or 0)
            panel = {
                "enable": bool(client_obj.get("enable")),
                "expiry": _expiry_from_ms(client_obj.get("expiryTime")),
                "inbound_names": ", ".join(inbound_names) or "—",
                "traffic_used": _format_bytes(traffic.get("total") or 0),
                "traffic_limit": (
                    "без лимита" if not limit_bytes else _format_bytes(limit_bytes)
                ),
                "sub_link": sub_link or "—",
                "tg_id": client_obj.get("tgId"),
                "sub_id": client_obj.get("subId") or "—",
            }
            # 3x-ui is source of truth for subscription status.
            new_exp = panel["expiry"]
            new_active = bool(panel["enable"])
            if user.subscription_expires_at != new_exp or user.is_active != new_active:
                await user_repo.update_user_fields(
                    user.id, subscription_expires_at=new_exp, is_active=new_active
                )
                user = await user_repo.get_by_id(user_id) or user
        except Exception as e:
            log.error(f"Failed to load 3x-ui data for user {user_id}: {e}")
            panel_error = str(e)[:200]

    payments = await PaymentRepository(session).get_by_user(user.id)
    events = await EventRepository(session).get_by_user_id(user.id, limit=10)
    trial_used_global = await TrialUsageRepository(session).has_used(user.tg_id)

    return templates.TemplateResponse(
        "admin_user_edit.html",
        {
            "request": request,
            "user": user,
            "panel": panel,
            "panel_error": panel_error,
            "payments": payments,
            "events": events,
            "trial_used_global": trial_used_global,
            "plans": parse_plans(),
            "currency": settings.PAYMENT_CURRENCY,
            "error": request.query_params.get("err", ""),
            "ok": request.query_params.get("ok", ""),
        },
    )


@app.post("/admin/user/{user_id}/edit")
async def admin_user_edit_save(
    user_id: int,
    request: Request,
    tg_id: str = Form(""),
    full_name: str = Form(""),
    username: str = Form(""),
    session: AsyncSession = Depends(get_session),
):
    require_admin(request)
    user_repo = UserRepository(session)
    user = await user_repo.get_by_id(user_id)
    if not user:
        return redirect_with_message("/admin/users", error="Пользователь не найден")

    tg_id_raw = (tg_id or "").strip()
    try:
        new_tg_id = int(tg_id_raw)
    except (TypeError, ValueError):
        return redirect_with_message(
            f"/admin/user/{user_id}/edit", error="Telegram ID должен быть целым числом"
        )

    # uniqueness check
    existing = await user_repo.get_by_tg_id(new_tg_id)
    if existing and existing.id != user.id:
        return redirect_with_message(
            f"/admin/user/{user_id}/edit",
            error=f"Telegram ID {new_tg_id} уже используется пользователем #{existing.id} ({existing.full_name})",
        )

    values = {"tg_id": new_tg_id}
    fn = (full_name or "").strip()
    if fn:
        values["full_name"] = fn
    un = (username or "").strip()
    values["username"] = un if un else None

    # if assigning a real Telegram ID, treat as linked to real user
    if new_tg_id > 0:
        values["is_imported"] = False

    try:
        await user_repo.update_user_fields(user_id, **values)
    except Exception as e:
        log.error(f"Failed to update user {user_id}: {e}")
        return redirect_with_message(
            f"/admin/user/{user_id}/edit", error=f"Не удалось сохранить: {e}"
        )

    # Sync Telegram ID (and keep subId consistent) to 3x-ui panel
    panel_note = ""
    if user.email:
        try:
            async with XUIClient() as xui:
                # ensure client exists / update tgId; keep subId as email (subscription id)
                fields = {"tgId": new_tg_id, "subId": user.email}
                await xui.update_client(user.email, fields)
            panel_note = " Данные в 3x-ui обновлены."
        except Exception as e:
            log.warning(f"Failed to sync user {user_id} ({user.email}) to 3x-ui: {e}")
            panel_note = f" В 3x-ui не обновлено: {e}"

    return redirect_with_message("/admin/users", ok=f"Пользователь #{user_id} обновлён.{panel_note}")


@app.post("/admin/user/{user_id}/extend")
async def admin_user_extend(
    user_id: int,
    request: Request,
    days: int = Form(0),
    expires_at: str = Form(""),
    session: AsyncSession = Depends(get_session),
):
    """Manually extend a user's subscription from the admin user card."""
    require_admin(request)
    user = await UserRepository(session).get_by_id(user_id)
    if not user:
        return redirect_with_message("/admin/users", error="Пользователь не найден")

    expires_raw = (expires_at or "").strip()
    if expires_raw:
        try:
            # datetime-local comes as YYYY-MM-DDTHH:MM (Vladivostok UTC+10)
            dt_local = datetime.strptime(expires_raw, "%Y-%m-%dT%H:%M")
            dt_utc = dt_local - timedelta(hours=10)
        except Exception:
            return redirect_with_message(
                f"/admin/user/{user_id}/edit", error="Некорректная дата"
            )
        ok, message, new_expires = await SubscriptionService(session).admin_set_expiry(user, dt_utc)
        if not ok:
            return redirect_with_message(f"/admin/user/{user_id}/edit", error=message)
        if user.tg_id > 0:
            await notify_user(
                user.tg_id,
                (
                    "🔧 <b>Администратор установил срок подписки</b>\n\n"
                    f"⏰ Доступ до: {format_expiry(new_expires)}"
                ),
            )
        return redirect_with_message(
            f"/admin/user/{user_id}/edit", ok=f"Срок подписки установлен до {format_expiry(new_expires)}"
        )

    if days not in {plan.days for plan in parse_plans()}:
        return redirect_with_message(
            f"/admin/user/{user_id}/edit", error="Неизвестный тариф"
        )

    ok, message, new_expires = await SubscriptionService(session).admin_extend(user, days)
    if not ok:
        return redirect_with_message(f"/admin/user/{user_id}/edit", error=message)

    if user.tg_id > 0:
        await notify_user(
            user.tg_id,
            (
                "🔧 <b>Администратор продлил подписку</b>\n\n"
                f"Период: {days} дн.\n"
                f"⏰ Доступ до: {format_expiry(new_expires)}"
            ),
        )
    return redirect_with_message(
        f"/admin/user/{user_id}/edit", ok=f"Подписка продлена на {days} дн."
    )


@app.post("/admin/user/{user_id}/trial/reset")
async def admin_user_trial_reset(
    user_id: int,
    request: Request,
    session: AsyncSession = Depends(get_session),
):
    """Forget that the trial was used, without changing the subscription."""
    require_admin(request)
    user = await UserRepository(session).get_by_id(user_id)
    if not user:
        return redirect_with_message("/admin/users", error="Пользователь не найден")

    await UserRepository(session).reset_trial(user_id)
    await TrialUsageRepository(session).delete(user.tg_id)
    await EventRepository(session).create(
        title="🔄 Триал сброшен администратором",
        type="info",
        text="Пробный период можно активировать заново",
        tg_id=user.tg_id,
        user_id=user.id,
    )
    if user.tg_id > 0:
        await notify_user(
            user.tg_id,
            "🔧 Администратор сбросил пробный период. "
            "Вы можете активировать его заново.",
        )
    return redirect_with_message(
        f"/admin/user/{user_id}/edit", ok="Признак использованного триала снят"
    )


@app.post("/admin/user/{user_id}/trial/grant")
async def admin_user_trial_grant(
    user_id: int,
    request: Request,
    session: AsyncSession = Depends(get_session),
):
    """Grant a trial period regardless of the previous trial flag."""
    require_admin(request)
    user_repo = UserRepository(session)
    user = await user_repo.get_by_id(user_id)
    if not user:
        return redirect_with_message("/admin/users", error="Пользователь не найден")
    if user.tg_id <= 0:
        return redirect_with_message(
            f"/admin/user/{user_id}/edit",
            error="У пользователя нет реального Telegram ID — триал недоступен",
        )

    # A manually granted trial overrides both the flag and the permanent record.
    await user_repo.reset_trial(user_id)
    await TrialUsageRepository(session).delete(user.tg_id)
    fresh = await user_repo.get_by_id(user_id)
    ok, message, expires_at = await SubscriptionService(session).activate_trial(fresh)
    if not ok:
        return redirect_with_message(f"/admin/user/{user_id}/edit", error=message)

    await notify_user(
        user.tg_id,
        (
            "🎁 <b>Администратор выдал пробный период</b>\n\n"
            f"⏰ Доступ до: {format_expiry(expires_at)}"
        ),
    )
    return redirect_with_message(
        f"/admin/user/{user_id}/edit", ok=f"Триал выдан до {format_datetime(expires_at)}"
    )


# --------------------------------------------------------- 3x-ui import wizard

_IMPORT_SCANS: dict = {}
_IMPORT_SCAN_TTL_SEC = 3600


def _import_scan_put(scan: dict) -> str:
    scan_id = secrets.token_hex(8)
    _IMPORT_SCANS[scan_id] = {"at": datetime.utcnow(), "scan": scan}
    # cleanup old
    cutoff = datetime.utcnow() - timedelta(seconds=_IMPORT_SCAN_TTL_SEC)
    for k, v in list(_IMPORT_SCANS.items()):
        if v.get("at") and v["at"] < cutoff:
            _IMPORT_SCANS.pop(k, None)
    return scan_id


def _import_scan_get(scan_id: Optional[str]) -> Optional[dict]:
    if not scan_id:
        return None
    entry = _IMPORT_SCANS.get(scan_id)
    if not entry:
        return None
    if entry.get("at") and datetime.utcnow() - entry["at"] > timedelta(seconds=_IMPORT_SCAN_TTL_SEC):
        _IMPORT_SCANS.pop(scan_id, None)
        return None
    return entry.get("scan")

def _expiry_from_ms(ms: Optional[int]) -> Optional[datetime]:
    """Convert panel expiryTime (ms, 0 = unlimited) to naive UTC datetime."""
    if not ms:
        return None
    try:
        ms = int(ms)
    except (TypeError, ValueError):
        return None
    if ms <= 0:
        return None
    # panel may return seconds or milliseconds
    if ms < 10_000_000_000:
        ms *= 1000
    try:
        return datetime.utcfromtimestamp(ms / 1000)
    except (OverflowError, OSError, ValueError):
        return None


def _synthetic_tg_id(panel_id: Optional[int], email: str) -> int:
    """Stable negative tg_id for imported panel-only clients."""
    if panel_id is not None:
        try:
            return -(10_000_000_000 + int(panel_id))
        except (TypeError, ValueError):
            pass
    # fallback: stable hash-based negative id
    h = abs(hash((email or "").strip().lower())) % 2_000_000_000
    return -(1_000_000_000 + h)


async def _ensure_unique_synth_tg_id(session: AsyncSession, base: int, email: str) -> int:
    user_repo = UserRepository(session)
    candidate = base
    for i in range(50):
        existing = await user_repo.get_by_tg_id(candidate)
        if not existing or (existing.email or "").lower() == (email or "").lower():
            return candidate
        candidate = base - i - 1
    return candidate


def _build_import_rows(
    clients: list,
    inbounds: list,
    users: list,
) -> list:
    inbound_map = {i.get("id"): i for i in inbounds}
    by_email = {}
    by_panel = {}
    by_tg = {}
    for u in users:
        if u.email:
            by_email[u.email.strip().lower()] = u
        if u.panel_client_id is not None:
            by_panel[u.panel_client_id] = u
        if u.tg_id and u.tg_id > 0:
            by_tg[u.tg_id] = u

    rows = []
    for c in clients:
        email = (c.get("email") or "").strip()
        if not email:
            continue
        panel_id = c.get("id")
        try:
            panel_id_int = int(panel_id) if panel_id is not None else None
        except (TypeError, ValueError):
            panel_id_int = None
        tg_id = c.get("tgId") or 0
        try:
            tg_id_int = int(tg_id)
        except (TypeError, ValueError):
            tg_id_int = 0
        sub_id = c.get("subId")
        sub_id_tg = 0
        if sub_id is not None:
            try:
                s = str(sub_id).strip()
                if s.isdigit() or (s.startswith("-") and s[1:].isdigit()):
                    sub_id_tg = int(s)
            except Exception:
                sub_id_tg = 0

        inbound_ids = c.get("inboundIds") or []
        inbound_names = []
        primary_inbound = None
        protocol = "VLESS"
        for iid in inbound_ids:
            ib = inbound_map.get(iid) or {}
            if ib.get("remark"):
                inbound_names.append(str(ib.get("remark")))
            if primary_inbound is None:
                primary_inbound = iid
                protocol = (ib.get("protocol") or "VLESS").upper()

        matched_user = None
        match_reason = ""
        if panel_id_int is not None and panel_id_int in by_panel:
            matched_user = by_panel[panel_id_int]
            match_reason = "panel_client_id"
        elif email.lower() in by_email:
            matched_user = by_email[email.lower()]
            match_reason = "email"
        elif tg_id_int > 0 and tg_id_int in by_tg:
            matched_user = by_tg[tg_id_int]
            match_reason = "tgId"
        elif sub_id_tg > 0 and sub_id_tg in by_tg:
            matched_user = by_tg[sub_id_tg]
            match_reason = "subId"

        conflict = False
        if tg_id_int > 0 and tg_id_int in by_tg and matched_user and matched_user.tg_id != tg_id_int:
            conflict = True

        status = "new"
        suggested = "import"
        linked_user_id = None
        linked_label = ""
        if matched_user:
            linked_user_id = matched_user.id
            linked_label = f"{matched_user.full_name} (TG {matched_user.tg_id}, {matched_user.email})"
            status = "linked"
            suggested = "update"
            if matched_user.is_imported:
                status = "imported"
        if conflict:
            status = "conflict"
            suggested = "skip"
        if not matched_user and (tg_id_int > 0 and tg_id_int in by_tg):
            # direct tg match found above sets matched_user, so here means no
            pass

        # If panel has tgId matching a real user but email differs, still suggest link/update to that user
        if not matched_user and tg_id_int > 0 and tg_id_int in by_tg:
            matched_user = by_tg[tg_id_int]
            linked_user_id = matched_user.id
            linked_label = f"{matched_user.full_name} (TG {matched_user.tg_id}, {matched_user.email})"
            status = "match_tg"
            suggested = "link"
            match_reason = "tgId"

        expiry_dt = _expiry_from_ms(c.get("expiryTime"))
        rows.append(
            {
                "panel_id": panel_id_int,
                "email": email,
                "uuid": c.get("uuid") or c.get("id") or "",
                "enable": bool(c.get("enable")),
                "tg_id": tg_id_int,
                "sub_id": str(sub_id) if sub_id is not None else "",
                "inbound_ids": [int(i) for i in inbound_ids if i is not None],
                "inbound_names": ", ".join(inbound_names) if inbound_names else "—",
                "primary_inbound": int(primary_inbound) if primary_inbound is not None else None,
                "protocol": protocol,
                "expiry_time": c.get("expiryTime") or 0,
                "expiry_text": expiry_dt.strftime("%d.%m.%Y %H:%M") if expiry_dt else "бессрочно",
                "status": status,
                "suggested": suggested,
                "match_reason": match_reason,
                "linked_user_id": linked_user_id,
                "linked_label": linked_label,
                "conflict": conflict,
            }
        )

    # sort: conflicts, new, match_tg, linked/imported
    order = {"conflict": 0, "new": 1, "match_tg": 2, "linked": 3, "imported": 4}
    rows.sort(key=lambda r: (order.get(r["status"], 9), r["email"].lower()))
    return rows


@app.get("/admin/import", response_class=HTMLResponse)
async def admin_import_page(request: Request, session: AsyncSession = Depends(get_session)):
    """3x-ui clients import/linking wizard."""
    require_admin(request)
    user_repo = UserRepository(session)
    users = await user_repo.get_all()
    scan = _import_scan_get(request.session.get("import_scan_id"))
    last_errors = request.session.pop("import_last_errors", [])
    return templates.TemplateResponse(
        "admin_import.html",
        {
            "request": request,
            "scan": scan,
            "users": users,
            "last_errors": last_errors,
            "error": request.query_params.get("err", ""),
            "ok": request.query_params.get("ok", ""),
        },
    )


@app.post("/admin/import/scan")
async def admin_import_scan(request: Request, session: AsyncSession = Depends(get_session)):
    """Scan 3x-ui clients and compute matching suggestions."""
    require_admin(request)
    try:
        async with XUIClient() as xui:
            clients = await xui.get_all_clients()
            inbounds = await xui.get_inbound_list()
    except Exception as e:
        log.error(f"Import scan failed: {e}")
        return redirect_with_message("/admin/import", error=f"Не удалось получить клиентов из 3x-ui: {e}")

    user_repo = UserRepository(session)
    users = await user_repo.get_all()
    rows = _build_import_rows(clients or [], inbounds or [], users)

    counts = {"total": len(rows), "new": 0, "linked": 0, "imported": 0, "conflict": 0, "match_tg": 0}
    for r in rows:
        counts[r["status"]] = counts.get(r["status"], 0) + 1

    from utils.formatters import now_vl
    scan = {
        "rows": rows,
        "counts": counts,
        "scanned_at": now_vl().strftime("%d.%m.%Y %H:%M:%S") + " (Владивосток, UTC+10)",
    }
    request.session["import_scan_id"] = _import_scan_put(scan)
    return redirect_with_message("/admin/import", ok=f"Сканирование завершено: найдено {len(rows)} клиентов в 3x-ui")


@app.post("/admin/import/all")
async def admin_import_all(request: Request, session: AsyncSession = Depends(get_session)):
    """Import every panel client; Telegram binding is exclusively by ``tgId``."""
    require_admin(request)
    try:
        async with XUIClient() as xui:
            clients = await xui.get_all_clients()
            inbounds = await xui.get_inbound_list()
    except Exception as e:
        log.error(f"Automatic panel import failed to fetch clients: {e}")
        return redirect_with_message("/admin/import", error=f"Не удалось получить клиентов из 3x-ui: {e}")

    inbound_map = {item.get("id"): item for item in inbounds or []}
    user_repo = UserRepository(session)
    created = updated = panel_only = 0
    errors = []

    for client in clients or []:
        email = str(client.get("email") or "").strip()
        if not email:
            continue
        try:
            panel_id = int(client.get("id"))
        except (TypeError, ValueError):
            errors.append(f"{email}: некорректный ID клиента 3x-ui")
            continue
        try:
            tg_id = int(client.get("tgId") or 0)
        except (TypeError, ValueError):
            tg_id = 0
        has_tg_id = tg_id > 0
        inbound_ids = client.get("inboundIds") or []
        inbound_id = int(inbound_ids[0]) if inbound_ids else None
        protocol = str((inbound_map.get(inbound_id) or {}).get("protocol") or "VLESS")
        expiry = _expiry_from_ms(client.get("expiryTime"))
        client_uuid = str(client.get("uuid") or panel_id)

        try:
            panel_record = await user_repo.get_by_panel_client_id(panel_id)
            email_record = await user_repo.get_by_email(email)
            target = await user_repo.get_by_tg_id(tg_id) if has_tg_id else panel_record
            if not target and panel_record and panel_record.is_imported:
                target = panel_record
            if not target and email_record and email_record.is_imported:
                # Legacy migration only: never use an email to identify a
                # Telegram user; this prevents duplicate service records.
                target = email_record

            if target and has_tg_id:
                for legacy in (panel_record, email_record):
                    if legacy and legacy.id != target.id:
                        if legacy.is_imported:
                            await user_repo.delete_user(legacy.id)
                        else:
                            raise ValueError("клиент уже связан с другим пользователем бота")

            if target:
                await user_repo.update_imported(
                    target,
                    email=email if has_tg_id else None,
                    tg_id=tg_id if has_tg_id else None,
                    uuid=client_uuid,
                    inbound_id=inbound_id,
                    is_active=bool(client.get("enable")),
                    subscription_expires_at=expiry,
                    panel_client_id=panel_id,
                    protocol=protocol,
                    is_imported=not has_tg_id,
                    is_approved=True if has_tg_id else None,
                    trial_used=True if has_tg_id else None,
                )
                updated += 1
            else:
                synthetic = await _ensure_unique_synth_tg_id(
                    session, _synthetic_tg_id(panel_id, email), email
                )
                await user_repo.create_imported(
                    tg_id=tg_id if has_tg_id else synthetic,
                    full_name=email,
                    uuid=client_uuid,
                    email=email,
                    protocol=protocol,
                    inbound_id=inbound_id,
                    is_active=bool(client.get("enable")),
                    subscription_expires_at=expiry,
                    panel_client_id=panel_id,
                    is_imported=not has_tg_id,
                )
                created += 1
            if not has_tg_id:
                panel_only += 1
        except Exception as e:
            log.error(f"Automatic import error for {email}: {e}")
            errors.append(f"{email}: {e}")

    # Extra pass: sync expiry/is_active for all linked users from current panel state.
    try:
        synced_updated, synced_checked = await SubscriptionService(session).sync_panel_subscriptions()
    except Exception as e:
        log.error(f"Post-import subscription sync failed: {e}")
        synced_updated, synced_checked = 0, 0

    if errors:
        request.session["import_last_errors"] = errors[:30]
    return redirect_with_message(
        "/admin/import",
        ok=(
            f"Импорт завершён: добавлено {created}, обновлено {updated}, "
            f"без Telegram ID {panel_only}, ошибок {len(errors)}; "
            f"синхронизация сроков: обновлено {synced_updated} из {synced_checked}"
        ),
    )


@app.post("/admin/import/clear")
async def admin_import_clear(request: Request):
    require_admin(request)
    sid = request.session.pop("import_scan_id", None)
    if sid:
        _IMPORT_SCANS.pop(sid, None)
    return redirect_with_message("/admin/import", ok="Результаты сканирования очищены")


@app.post("/admin/import/apply")
async def admin_import_apply(request: Request, session: AsyncSession = Depends(get_session)):
    """Apply selected import/link/update actions."""
    require_admin(request)
    form = await request.form()
    dry_run = str(form.get("dry_run", "")) in {"1", "on", "true", "yes"}

    # re-fetch fresh data for correctness
    try:
        async with XUIClient() as xui:
            clients = await xui.get_all_clients()
            inbounds = await xui.get_inbound_list()
    except Exception as e:
        log.error(f"Import apply: failed to fetch clients: {e}")
        return redirect_with_message("/admin/import", error=f"Не удалось получить клиентов из 3x-ui: {e}")

    user_repo = UserRepository(session)
    users = await user_repo.get_all()
    rows = _build_import_rows(clients or [], inbounds or [], users)
    created = 0
    updated = 0
    linked = 0
    skipped = 0
    errors = []

    for row in rows:
        panel_id = row.get("panel_id")
        email = row.get("email") or ""
        # prefer stable panel_id key, fallback to email key
        action = None
        if panel_id is not None:
            action = form.get(f"action__{panel_id}")
        if action is None:
            action = form.get(f"action__email__{email}")
        if action is None:
            # also accept encoded/index-less legacy key
            action = form.get(f"action__{email}")
        action = str(action or "skip").strip()

        if action == "skip" or not action:
            skipped += 1
            continue

        email = row["email"]
        panel_id = row["panel_id"]
        proto_uuid = str(row.get("uuid") or email)
        is_active = bool(row.get("enable"))
        expiry_dt = _expiry_from_ms(row.get("expiry_time"))
        inbound_id = row.get("primary_inbound")
        protocol = row.get("protocol") or "VLESS"

        try:
            if dry_run:
                if action == "import":
                    created += 1
                elif action.startswith("update:") or action == "update":
                    updated += 1
                elif action.startswith("link:"):
                    linked += 1
                else:
                    skipped += 1
                continue

            if action == "import":
                # don't duplicate
                existing = await user_repo.get_by_email(email)
                if existing:
                    # refresh instead
                    await user_repo.update_imported(
                        existing,
                        uuid=proto_uuid,
                        inbound_id=inbound_id,
                        is_active=is_active,
                        subscription_expires_at=expiry_dt,
                        panel_client_id=panel_id,
                        protocol=protocol,
                    )
                    updated += 1
                    continue
                if panel_id is not None:
                    ex2 = await user_repo.get_by_panel_client_id(panel_id)
                    if ex2:
                        await user_repo.update_imported(
                            ex2,
                            uuid=proto_uuid,
                            inbound_id=inbound_id,
                            is_active=is_active,
                            subscription_expires_at=expiry_dt,
                            panel_client_id=panel_id,
                            protocol=protocol,
                        )
                        updated += 1
                        continue

                synth = _synthetic_tg_id(panel_id, email)
                synth = await _ensure_unique_synth_tg_id(session, synth, email)
                full_name = email
                await user_repo.create_imported(
                    tg_id=synth,
                    full_name=full_name,
                    uuid=proto_uuid,
                    email=email,
                    protocol=protocol,
                    inbound_id=inbound_id,
                    is_active=is_active,
                    subscription_expires_at=expiry_dt,
                    panel_client_id=panel_id,
                )
                created += 1

            elif action.startswith("update:") or action == "update":
                target = None
                if action.startswith("update:"):
                    try:
                        uid = int(action.split(":", 1)[1])
                        target = await user_repo.get_by_id(uid)
                    except Exception:
                        target = None
                if not target:
                    target = await user_repo.get_by_email(email)
                if not target and panel_id is not None:
                    target = await user_repo.get_by_panel_client_id(panel_id)
                if not target:
                    errors.append(f"{email}: пользователь для обновления не найден")
                    continue
                await user_repo.update_imported(
                    target,
                    uuid=proto_uuid,
                    inbound_id=inbound_id,
                    is_active=is_active,
                    subscription_expires_at=expiry_dt,
                    panel_client_id=panel_id,
                    protocol=protocol,
                )
                updated += 1

            elif action.startswith("link:") or action in {"link", "link_custom"}:
                uid = None
                if action.startswith("link:"):
                    try:
                        uid = int(action.split(":", 1)[1])
                    except Exception:
                        uid = None
                if uid is None:
                    raw = form.get(f"linkid__{panel_id}") or form.get(f"linkid__email__{email}")
                    try:
                        uid = int(str(raw).strip()) if raw is not None and str(raw).strip() else None
                    except Exception:
                        uid = None
                if uid is None:
                    errors.append(f"{email}: укажите ID пользователя для привязки")
                    continue
                target = await user_repo.get_by_id(uid)
                if not target:
                    errors.append(f"{email}: пользователь для привязки не найден")
                    continue
                # link panel client to real TG user without marking as imported-service
                values = {
                    "panel_client_id": panel_id,
                    "uuid": proto_uuid,
                    "inbound_id": inbound_id,
                    "is_active": is_active,
                    "subscription_expires_at": expiry_dt,
                    "protocol": protocol,
                    "updated_at": datetime.utcnow(),
                }
                # if target has no email or placeholder, prefer panel email? keep existing real-user email safe
                # only set email if it's the same or empty
                if not target.email or target.email == email:
                    values["email"] = email
                await session.execute(
                    update(User).where(User.id == target.id).values(**values)
                )
                await session.commit()
                linked += 1

            else:
                skipped += 1
        except Exception as e:
            log.error(f"Import apply error for {email}: {e}")
            errors.append(f"{email}: {e}")

    # refresh scan snapshot after apply
    try:
        async with XUIClient() as xui:
            clients2 = await xui.get_all_clients()
            inbounds2 = await xui.get_inbound_list()
        users2 = await user_repo.get_all()
        rows2 = _build_import_rows(clients2 or [], inbounds2 or [], users2)
        counts2 = {"total": len(rows2), "new": 0, "linked": 0, "imported": 0, "conflict": 0, "match_tg": 0}
        for r in rows2:
            counts2[r["status"]] = counts2.get(r["status"], 0) + 1
        from utils.formatters import now_vl
        scan2 = {
            "rows": rows2,
            "counts": counts2,
            "scanned_at": now_vl().strftime("%d.%m.%Y %H:%M:%S") + " (Владивосток, UTC+10)",
        }
        request.session["import_scan_id"] = _import_scan_put(scan2)
    except Exception:
        pass

    prefix = "[Проверка] " if dry_run else ""
    msg = f"{prefix}Готово: создано {created}, обновлено {updated}, привязано {linked}, пропущено {skipped}"
    if errors:
        msg += f", ошибок {len(errors)}"
        # keep short in query
        request.session["import_last_errors"] = errors[:30]
        return redirect_with_message("/admin/import", ok=msg)
    request.session.pop("import_last_errors", None)
    return redirect_with_message("/admin/import", ok=msg)


# ---------------------------------------------------------------- actions

@app.post("/admin/approve/{user_id}")
async def admin_approve(user_id: int, request: Request, session: AsyncSession = Depends(get_session)):
    """Approve a user request and create client in 3x-ui."""
    require_admin(request)
    back = admin_action_back(request)
    user_repo = UserRepository(session)
    request_repo = AccessRequestRepository(session)
    inbound_repo = ActiveInboundRepository(session)

    user = await user_repo.get_by_id(user_id)
    if not user:
        return redirect_with_message(back, error="Пользователь не найден")

    enabled_inbounds = await inbound_repo.get_enabled()
    if not enabled_inbounds:
        return redirect_with_message(
            back, error="Нет включённых инбаундов. Включите их в настройках."
        )

    inbound_ids = [ib.inbound_id for ib in enabled_inbounds]

    try:
        async with XUIClient() as xui:
            # Idempotent: attach to inbounds if the client already exists
            existing = await xui.find_client_in_all_inbounds(user.email)
            if existing:
                current_ids = set(int(i) for i in (existing.get("inboundIds") or []))
                missing = [i for i in inbound_ids if i not in current_ids]
                if missing:
                    await xui.attach_client(user.email, missing)
                # Make sure the subscription ID matches the user name
                if existing.get("subId") != user.email:
                    await xui.update_client(user.email, {"subId": user.email})
            else:
                await xui.create_client(
                    email=user.email,
                    uuid=user.uuid,
                    inbound_ids=inbound_ids,
                    enable=False,
                    tg_id=user.tg_id,
                )

        await user_repo.update_approval_status(user_id, True, inbound_ids[0])
        await user_repo.update_active_status(user_id, False)

        # Mark pending access request as approved
        pending = await request_repo.get_pending_requests()
        for req in pending:
            if req.user_id == user_id:
                await request_repo.update_status(req.id, "approved", settings.ADMIN_TG_ID)
                break

        # Notify the user in Telegram
        await notify_user(
            user.tg_id,
            (
                "🎉 <b>Ваша заявка одобрена!</b>\n\n"
                f"Доступные инбаунды: {', '.join(ib.remark for ib in enabled_inbounds)}\n\n"
                "Откройте веб-панель для управления подпиской."
            ),
        )

        # Notification feed entry
        await EventRepository(session).create(
            title="✅ Заявка одобрена",
            type="approve",
            text=f"{user.full_name} (tg_id={user.tg_id})",
            tg_id=user.tg_id,
            user_id=user.id,
        )

        return redirect_with_message(back, ok=f"{user.full_name} — одобрен")
    except XUIClientError as e:
        log.error(f"Error approving user {user_id}: {e}")
        return redirect_with_message(back, error=str(e)[:200])
    except Exception as e:
        log.error(f"Error approving user {user_id}: {e}")
        return redirect_with_message(back, error="Не удалось одобрить пользователя")


@app.post("/admin/reject/{user_id}")
async def admin_reject(user_id: int, request: Request, session: AsyncSession = Depends(get_session)):
    """Reject a user request."""
    require_admin(request)
    back = admin_action_back(request)
    user_repo = UserRepository(session)
    request_repo = AccessRequestRepository(session)

    user = await user_repo.get_by_id(user_id)
    if not user:
        return redirect_with_message(back, error="Пользователь не найден")

    pending = await request_repo.get_pending_requests()
    for req in pending:
        if req.user_id == user_id:
            await request_repo.update_status(req.id, "rejected", settings.ADMIN_TG_ID)
            break
    await user_repo.delete_user(user_id)

    # Notify the user in Telegram
    await notify_user(
        user.tg_id,
        (
            "❌ <b>Ваша заявка отклонена</b>\n\n"
            "Обратитесь к администратору для уточнения деталей."
        ),
    )

    return redirect_with_message(back, ok=f"{user.full_name} — отклонён")


@app.post("/admin/activate/{user_id}")
async def admin_activate(user_id: int, request: Request, session: AsyncSession = Depends(get_session)):
    """Activate a user in 3x-ui."""
    require_admin(request)
    user_repo = UserRepository(session)
    user = await user_repo.get_by_id(user_id)
    if not user:
        return redirect_with_message("/admin/users", error="Пользователь не найден")

    try:
        async with XUIClient() as xui:
            await xui.update_client_status(user.email, True)
        await user_repo.update_active_status(user_id, True)
    except XUIClientError as e:
        return redirect_with_message("/admin/users", error=str(e)[:200])

    return redirect_with_message("/admin/users", ok=f"{user.full_name} — включён")


@app.post("/admin/deactivate/{user_id}")
async def admin_deactivate(user_id: int, request: Request, session: AsyncSession = Depends(get_session)):
    """Deactivate a user in 3x-ui."""
    require_admin(request)
    user_repo = UserRepository(session)
    user = await user_repo.get_by_id(user_id)
    if not user:
        return redirect_with_message("/admin/users", error="Пользователь не найден")

    try:
        async with XUIClient() as xui:
            await xui.update_client_status(user.email, False)
        await user_repo.update_active_status(user_id, False)
    except XUIClientError as e:
        return redirect_with_message("/admin/users", error=str(e)[:200])

    return redirect_with_message("/admin/users", ok=f"{user.full_name} — выключен")


@app.post("/admin/delete/{user_id}")
async def admin_delete(user_id: int, request: Request, session: AsyncSession = Depends(get_session)):
    """Delete a user from bot DB and 3x-ui."""
    require_admin(request)
    user_repo = UserRepository(session)
    user = await user_repo.get_by_id(user_id)
    if not user:
        return redirect_with_message("/admin/users", error="Пользователь не найден")

    try:
        async with XUIClient() as xui:
            await xui.delete_client_from_all_inbounds(user.email)
    except Exception as xui_err:
        log.warning(f"XUI delete during user delete failed (ignored): {xui_err}")

    try:
        deleted = await user_repo.delete_user(user_id)
    except Exception as e:
        log.exception(f"Error deleting user {user_id}: {e}")
        return redirect_with_message("/admin/users", error="Не удалось удалить пользователя")

    if not deleted:
        return redirect_with_message("/admin/users", error="Пользователь не найден")

    return redirect_with_message("/admin/users", ok=f"{user.full_name} — удалён")


@app.get("/admin/settings", response_class=HTMLResponse)
async def admin_settings_page(
    request: Request,
    session: AsyncSession = Depends(get_session),
):
    """Payment details and download links."""
    require_admin(request)

    return templates.TemplateResponse(
        "admin_settings.html",
        {
            "request": request,
            "payment_details": settings.PAYMENT_DETAILS,
            "payment_contact": settings.PAYMENT_CONTACT,
            "payment_currency": settings.PAYMENT_CURRENCY,
            "plans_raw": settings.PLANS,
            "trial_days": str(settings.TRIAL_DAYS),
            "happ_download_url": settings.HAPP_DOWNLOAD_URL,
            "incy_download_url": settings.INCY_DOWNLOAD_URL,
            "happ_ios_download_url": settings.HAPP_IOS_DOWNLOAD_URL,
            "happ_android_download_url": settings.HAPP_ANDROID_DOWNLOAD_URL,
            "happ_windows_download_url": settings.HAPP_WINDOWS_DOWNLOAD_URL,
            "happ_macos_download_url": settings.HAPP_MACOS_DOWNLOAD_URL,
            "happ_linux_download_url": settings.HAPP_LINUX_DOWNLOAD_URL,
            "incy_ios_download_url": settings.INCY_IOS_DOWNLOAD_URL,
            "incy_android_download_url": settings.INCY_ANDROID_DOWNLOAD_URL,
            "error": request.query_params.get("err", ""),
            "ok": request.query_params.get("ok", ""),
        },
    )


@app.post("/admin/servers/{inbound_id}/toggle")
async def admin_toggle_server_availability(
    inbound_id: int,
    request: Request,
    enable: str = Form(""),
    session: AsyncSession = Depends(get_session),
):
    """Turn an inbound on/off in 3x-ui and sync new-user provisioning."""
    require_admin(request)

    requested = enable.strip().lower() in ("1", "true", "yes", "on") if enable else None
    try:
        async with XUIClient() as xui:
            inbound = await xui.get_inbound_obj(inbound_id)
            if not inbound:
                return redirect_with_message(
                    "/admin/dashboard#servers", error="Сервер не найден в 3x-ui"
                )
            desired = not bool(inbound.get("enable")) if requested is None else requested
            await xui.set_inbound_enabled(inbound_id, desired)
    except Exception as e:
        log.error(f"Failed to toggle inbound {inbound_id} in 3x-ui: {e}")
        return redirect_with_message(
            "/admin/dashboard#servers",
            error=f"Не удалось переключить сервер: {str(e)[:160]}",
        )

    await ActiveInboundRepository(session).create_or_update(
        inbound_id=inbound_id,
        remark=inbound.get("remark") or "Без названия",
        protocol=str(inbound.get("protocol") or "Unknown"),
        port=int(inbound.get("port") or 0),
        is_enabled=desired,
    )

    remark = inbound.get("remark") or "Без названия"
    log.info(f"Admin set 3x-ui inbound {inbound_id} ({remark}): enable={desired}")
    return redirect_with_message(
        "/admin/dashboard#servers",
        ok=f"Сервер «{remark}» — {'включён' if desired else 'отключён'}",
    )


@app.post("/admin/payment-settings")
async def admin_save_payment_settings(
    request: Request,
    payment_details: str = Form(""),
    payment_contact: str = Form(""),
    payment_currency: str = Form(""),
    plans_raw: str = Form(""),
    trial_days: str = Form("10"),
    happ_download_url: str = Form(""),
    incy_download_url: str = Form(""),
    happ_ios_download_url: str = Form(""),
    happ_android_download_url: str = Form(""),
    happ_windows_download_url: str = Form(""),
    happ_macos_download_url: str = Form(""),
    happ_linux_download_url: str = Form(""),
    incy_ios_download_url: str = Form(""),
    incy_android_download_url: str = Form(""),
):
    """Save payment and app-link settings shown to the user."""
    require_admin(request)

    details = payment_details.strip()
    contact = payment_contact.strip()
    currency = payment_currency.strip() or "₽"
    plans = plans_raw.strip()
    days = trial_days.strip() or "10"
    happ_url = happ_download_url.strip() or "https://www.happ.su/main/"
    incy_url = incy_download_url.strip() or "https://incy.app/"
    platform_urls = {
        "HAPP_IOS_DOWNLOAD_URL": happ_ios_download_url.strip() or settings.HAPP_IOS_DOWNLOAD_URL,
        "HAPP_ANDROID_DOWNLOAD_URL": happ_android_download_url.strip() or settings.HAPP_ANDROID_DOWNLOAD_URL,
        "HAPP_WINDOWS_DOWNLOAD_URL": happ_windows_download_url.strip() or settings.HAPP_WINDOWS_DOWNLOAD_URL,
        "HAPP_MACOS_DOWNLOAD_URL": happ_macos_download_url.strip() or settings.HAPP_MACOS_DOWNLOAD_URL,
        "HAPP_LINUX_DOWNLOAD_URL": happ_linux_download_url.strip() or settings.HAPP_LINUX_DOWNLOAD_URL,
        "INCY_IOS_DOWNLOAD_URL": incy_ios_download_url.strip() or settings.INCY_IOS_DOWNLOAD_URL,
        "INCY_ANDROID_DOWNLOAD_URL": incy_android_download_url.strip() or settings.INCY_ANDROID_DOWNLOAD_URL,
    }

    if not details:
        return redirect_with_message(
            "/admin/settings", error="Укажите реквизиты оплаты"
        )

    if not write_env_values(
        {
            "PAYMENT_DETAILS": details,
            "PAYMENT_CONTACT": contact,
            "PAYMENT_CURRENCY": currency,
            "PLANS": plans,
            "TRIAL_DAYS": days,
            "HAPP_DOWNLOAD_URL": happ_url,
            "INCY_DOWNLOAD_URL": incy_url,
            **platform_urls,
        }
    ):
        return redirect_with_message(
            "/admin/settings", error="Не удалось сохранить настройки"
        )

    # Apply immediately (without restarting the bot)
    settings.PAYMENT_DETAILS = details
    settings.PAYMENT_CONTACT = contact
    settings.PAYMENT_CURRENCY = currency
    settings.PLANS = plans
    settings.HAPP_DOWNLOAD_URL = happ_url
    settings.INCY_DOWNLOAD_URL = incy_url
    for key, value in platform_urls.items():
        setattr(settings, key, value)
    try:
        settings.TRIAL_DAYS = int(days)
    except ValueError:
        pass

    log.info("Settings updated from the web panel")

    return redirect_with_message(
        "/admin/settings", ok="Настройки сохранены"
    )


@app.post("/admin/confirm_payment/{payment_id}")
async def admin_confirm_payment(payment_id: int, request: Request, session: AsyncSession = Depends(get_session)):
    """Confirm a payment and activate the subscription for the recipient."""
    require_admin(request)
    status = (request.query_params.get("status") or "pending").strip().lower()
    if status not in {"pending", "confirmed", "rejected", "all"}:
        status = "pending"

    result = await PaymentService(session).confirm(payment_id, settings.ADMIN_TG_ID)
    if not result.ok:
        return redirect_with_message(f"/admin/payments?status={status}", error=result.message)

    payment = result.payment
    payer = result.payer
    recipient = result.recipient
    expires_at = result.expires_at

    if recipient and recipient.tg_id > 0:
        text = (
            "✅ <b>Оплата подтверждена!</b>\n\n"
            f"Тариф: {payment.plan_title}\n"
            f"⏰ Подписка активна до: {format_expiry(expires_at)}\n\n"
            "Ссылка на подписку доступна в боте по кнопке «🔗 Перейти в подписку»."
        )
        if payer and payer.id != recipient.id:
            text = (
                "✅ <b>Оплата подтверждена!</b>\n\n"
                f"За вас оплатил(а): {payer.full_name}\n"
                f"Тариф: {payment.plan_title}\n"
                f"⏰ Подписка активна до: {format_expiry(expires_at)}\n\n"
                "Ссылка на подписку доступна в боте по кнопке «🔗 Перейти в подписку»."
            )
        await notify_user(recipient.tg_id, text)

    if payer and recipient and payer.id != recipient.id and payer.tg_id > 0:
        await notify_user(
            payer.tg_id,
            (
                "✅ <b>Оплата подтверждена!</b>\n\n"
                f"Получатель: {recipient.full_name}\n"
                f"Тариф: {payment.plan_title}\n"
                f"⏰ Подписка активна до: {format_expiry(expires_at)}"
            ),
        )

    return redirect_with_message(f"/admin/payments?status={status}", ok="Оплата подтверждена, подписка активна")


@app.post("/admin/reject_payment/{payment_id}")
async def admin_reject_payment(
    payment_id: int,
    request: Request,
    reason: str = Form(""),
    session: AsyncSession = Depends(get_session),
):
    """Reject a payment and keep the reason in its history."""
    require_admin(request)
    status = (request.query_params.get("status") or "pending").strip().lower()
    if status not in {"pending", "confirmed", "rejected", "all"}:
        status = "pending"

    reason = (reason or "").strip()[:500]
    result = await PaymentService(session).reject(payment_id, settings.ADMIN_TG_ID, reason)
    if not result.ok:
        return redirect_with_message(f"/admin/payments?status={status}", error=result.message)

    payment = result.payment
    payer = result.payer
    if payer and payer.tg_id > 0:
        text = f"❌ Ваш платёж на тариф «{payment.plan_title}» отклонён администратором."
        if reason:
            text += f"\n\nПричина: {reason}"
        else:
            text += "\n\nОбратитесь в поддержку для уточнения деталей."
        await notify_user(payer.tg_id, text)

    return redirect_with_message(f"/admin/payments?status={status}", ok="Оплата отклонена")


@app.get("/json/{sub_id}")
async def subscription_json(sub_id: str):
    """Serve a JSON subscription feed for the given subscription ID."""
    from fastapi.responses import JSONResponse

    try:
        async with XUIClient() as xui:
            links = await xui.get_subscription_links(sub_id)
    except Exception as e:
        log.error(f"Error serving JSON subscription {sub_id}: {e}")
        links = []

    if not links:
        return JSONResponse({"error": "not found"}, status_code=404)

    configs = []
    for link in links:
        configs.append({"url": link})
    return JSONResponse(configs)


# ---------------------------------------------------------------- user panel

@app.post("/api/miniapp-token")
async def miniapp_token(request: Request):
    """Exchange Telegram Mini App initData for a personal session token."""
    init_data = request.headers.get("x-telegram-init-data", "")
    tg_id = verify_init_data(init_data) if init_data else None
    if tg_id is None:
        return JSONResponse(
            {"error": "not a mini app session"}, status_code=403
        )

    # Make sure the user exists in the bot database
    async with async_session_maker() as session:
        user_repo = UserRepository(session)
        user = await user_repo.get_by_tg_id(tg_id)
        if not user:
            return JSONResponse(
                {
                    "error": "no access",
                    "tg_id": tg_id,
                    "message": "Сначала подайте заявку на доступ через бота",
                },
                status_code=404,
            )

    return JSONResponse({"token": generate_user_token(tg_id), "tg_id": tg_id})


@app.get("/miniapp", response_class=HTMLResponse)
async def miniapp_entry_page(request: Request):
    """Permanent Telegram menu-button entry point.

    The URL intentionally has no user token: the page exchanges fresh,
    Telegram-signed Mini App initData for the appropriate role session.
    """
    return templates.TemplateResponse("miniapp_entry.html", {"request": request})


@app.post("/api/miniapp-entry")
async def miniapp_entry(request: Request):
    """Route a signed Telegram Mini App session to its role-specific panel."""
    init_data = request.headers.get("x-telegram-init-data", "")
    tg_id = verify_init_data(init_data) if init_data else None
    if tg_id is None:
        return JSONResponse(
            {"error": "Откройте панель кнопкой в Telegram"},
            status_code=403,
        )

    if tg_id == settings.ADMIN_TG_ID:
        # The signed, fresh Telegram initData proves the Telegram account.
        # Keep the usual secure, httpOnly admin session after the hand-off.
        request.session["is_admin"] = True
        return JSONResponse({"redirect": "/admin/dashboard", "role": "admin"})

    async with async_session_maker() as session:
        user = await UserRepository(session).get_by_tg_id(tg_id)

    if not user:
        # Internal navigation loses Telegram's initData. Retain the already
        # verified identity only in the signed, httpOnly session so /user can
        # show and submit the normal registration form.
        request.session["miniapp_tg_id"] = tg_id
        return JSONResponse({"redirect": "/user?miniapp=1", "role": "new"})
    return JSONResponse(
        {
            "redirect": f"/user/dashboard?token={urllib.parse.quote(generate_user_token(tg_id), safe='')}",
            "role": "user",
        }
    )


@app.get("/api/miniapp-status")
async def miniapp_status(request: Request):
    """Poll approval status from the verified Mini App browser session."""
    try:
        tg_id = int(request.session.get("miniapp_tg_id", 0)) or None
    except (TypeError, ValueError):
        tg_id = None
    if tg_id is None:
        return JSONResponse({"status": "unknown"}, status_code=403)

    registered = request.session.get("miniapp_registered") == tg_id
    async with async_session_maker() as session:
        user = await UserRepository(session).get_by_tg_id(tg_id)

    if user and user.is_approved:
        request.session.pop("miniapp_registered", None)
        return JSONResponse(
            {
                "status": "approved",
                "redirect": f"/user/dashboard?token={urllib.parse.quote(generate_user_token(tg_id), safe='')}",
            }
        )
    if not user and registered:
        # Rejected accounts are deleted so the user can apply again.
        request.session.pop("miniapp_registered", None)
        return JSONResponse({"status": "rejected"})
    if not user:
        return JSONResponse({"status": "new"})
    return JSONResponse({"status": "pending"})


def _web_payment_recipients(payer: User, members: list[tuple], now: datetime) -> list[dict]:
    recipients = []
    exp = payer.subscription_expires_at
    payer_unlimited = exp is None and payer.is_active
    if not payer_unlimited:
        payer_days = max(0, (exp - now).days) if exp else 0
        recipients.append({"id": payer.id, "name": payer.full_name, "self": True, "days_left": payer_days})
    for _, user in members:
        if user.id == payer.id or not user.is_approved:
            continue
        if user.subscription_expires_at is None and user.is_active:
            continue  # unlimited excluded
        exp_u = user.subscription_expires_at
        days_left = max(0, (exp_u - now).days) if exp_u else 0
        recipients.append({"id": user.id, "name": user.full_name, "self": False, "days_left": days_left})
    # If payer is unlimited but has no eligible group recipients, keep empty; caller handles.
    if not recipients and not payer_unlimited:
        recipients.append({"id": payer.id, "name": payer.full_name, "self": True, "days_left": 0})
    return recipients


@app.get("/user/pay/{plan_code}", response_class=HTMLResponse)
async def user_pay_page(
    plan_code: str,
    request: Request,
    token: str = "",
    session: AsyncSession = Depends(get_session),
):
    """Payment page: shows the requisites for the chosen plan."""
    user = await get_user_from_request(request, session, token)
    plan = get_plan(plan_code)
    if not plan:
        return RedirectResponse(url=f"/user/dashboard?token={token}", status_code=303)

    payment_repo = PaymentRepository(session)
    pending = await payment_repo.get_pending_by_user(user.id)
    group_repo = PaymentGroupRepository(session)
    group = await group_repo.get_user_group(user.id)
    members = await group_repo.list_members(group.id) if group else []
    now = datetime.utcnow()
    recipients = _web_payment_recipients(user, members, now)

    return templates.TemplateResponse(
        "user_payment.html",
        {
            "request": request,
            "user": user,
            "token": token,
            "plan": plan,
            "pending": pending,
            "recipients": recipients,
            "payment_details": settings.PAYMENT_DETAILS,
            "payment_contact": settings.PAYMENT_CONTACT,
            "currency": settings.PAYMENT_CURRENCY,
            "error": request.query_params.get("err", ""),
        },
    )


@app.post("/user/pay/{plan_code}/create")
async def user_create_payment(
    plan_code: str,
    request: Request,
    session: AsyncSession = Depends(get_session),
):
    """Create the payment request with proof and notify the admin."""
    form = await request.form()
    token = str(form.get("token") or "")
    user = await get_user_from_request(request, session, token)
    plan = get_plan(plan_code)
    if not plan:
        return RedirectResponse(url=f"/user/dashboard?token={token}", status_code=303)

    payment_repo = PaymentRepository(session)
    existing = await payment_repo.get_pending_by_user(user.id)
    if existing:
        return RedirectResponse(
            url=f"/user/order/{existing.id}?token={token}", status_code=303
        )

    proof = form.get("proof")
    filename = (getattr(proof, "filename", "") or "").strip()
    if not proof or not filename:
        return RedirectResponse(
            url=f"/user/pay/{plan_code}?token={token}&err="
            + urllib.parse.quote("Прикрепите файл подтверждения оплаты"),
            status_code=303,
        )

    data = await proof.read()
    if not data:
        return RedirectResponse(
            url=f"/user/pay/{plan_code}?token={token}&err="
            + urllib.parse.quote("Файл подтверждения пустой"),
            status_code=303,
        )
    # Telegram Bot API limit for files is ~50 MB; keep a safe bound
    if len(data) > 20 * 1024 * 1024:
        return RedirectResponse(
            url=f"/user/pay/{plan_code}?token={token}&err="
            + urllib.parse.quote("Файл слишком большой (макс. 20 МБ)"),
            status_code=303,
        )

    form = await request.form()
    recipient_raw = str(form.get("recipient_user_id") or user.id)
    try:
        recipient_user_id = int(recipient_raw)
    except (TypeError, ValueError):
        recipient_user_id = user.id

    group_repo = PaymentGroupRepository(session)
    group = await group_repo.get_user_group(user.id)
    members = await group_repo.list_members(group.id) if group else []
    now = datetime.utcnow()
    recipients = _web_payment_recipients(user, members, now)
    allowed_ids = {r["id"] for r in recipients}
    if recipient_user_id not in allowed_ids:
        return RedirectResponse(
            url=f"/user/pay/{plan_code}?token={token}&err="
            + urllib.parse.quote("Нельзя выбрать этого получателя"),
            status_code=303,
        )

    recipient = await UserRepository(session).get_by_id(recipient_user_id)
    if not recipient:
        return RedirectResponse(
            url=f"/user/pay/{plan_code}?token={token}&err="
            + urllib.parse.quote("Получатель не найден"),
            status_code=303,
        )

    payment = await payment_repo.create(
        user_id=user.id,
        recipient_user_id=recipient.id,
        group_id=group.id if group and recipient.id != user.id else None,
        plan_code=plan.code,
        plan_title=plan.title,
        plan_days=plan.days,
        amount=plan.price,
        kind="purchase",
    )

    await EventRepository(session).create(
        title="💳 Создан заказ на оплату",
        type="payment",
        text=(
            f"Тариф: {plan.title} — {plan.price} {settings.PAYMENT_CURRENCY}\n"
            f"Получатель: {recipient.full_name}\n"
            "Ожидает подтверждения администратором"
        ),
        tg_id=user.tg_id,
        user_id=user.id,
    )
    if recipient.id != user.id:
        await EventRepository(session).create(
            title="🎁 За вас создан заказ на оплату",
            type="payment",
            text=(
                f"Плательщик: {user.full_name}\n"
                f"Тариф: {plan.title} — {plan.price} {settings.PAYMENT_CURRENCY}\n"
                "Ожидает подтверждения администратором"
            ),
            tg_id=recipient.tg_id,
            user_id=recipient.id,
        )

    group_line = f"👥 Группа: {group.name}\n" if group and recipient.id != user.id else ""
    caption = (
        "💳 <b>Новый заказ на оплату</b>\n\n"
        f"👤 Плательщик: {user.full_name} (@{user.username or 'нет'})\n"
        f"🆔 Telegram ID плательщика: <code>{user.tg_id}</code>\n"
        f"🎯 Получатель: {recipient.full_name}\n"
        f"{group_line}"
        f"📧 Email получателя: <code>{recipient.email}</code>\n"
        f"📋 Тариф: {plan.title} ({plan.days} дн.)\n"
        f"💰 Сумма: {plan.price} {settings.PAYMENT_CURRENCY}\n"
        f"🆔 Заказ: #{payment.id}\n\n"
        "Подтвердите или отклоните оплату кнопками ниже."
    )
    payment_keyboard = {
        "inline_keyboard": [
            [
                {"text": "✅ Подтвердить", "callback_data": f"pay_approve:{payment.id}"},
                {"text": "❌ Не подтверждать", "callback_data": f"pay_reject:{payment.id}"},
            ]
        ]
    }
    proof_message_id = await notify_admin_payment_proof(
        settings.ADMIN_TG_ID,
        caption,
        filename,
        getattr(proof, "content_type", None) or "application/octet-stream",
        data,
        payment_keyboard,
    )
    if proof_message_id:
        await payment_repo.set_proof_message_id(payment.id, proof_message_id)
    if not proof_message_id:
        # Fallback: at least notify admin by text
        await notify_user(settings.ADMIN_TG_ID, caption, payment_keyboard)

    # Proof is forwarded to admin and not stored on disk
    del data

    return RedirectResponse(
        url=f"/user/order/{payment.id}?token={token}", status_code=303
    )


@app.get("/user/order/{payment_id}", response_class=HTMLResponse)
async def user_order_page(
    payment_id: int,
    request: Request,
    token: str = "",
    session: AsyncSession = Depends(get_session),
):
    """Order status page: requisites + processing state."""
    user = await get_user_from_request(request, session, token)

    payment_repo = PaymentRepository(session)
    payment = await payment_repo.get_by_id(payment_id)
    if not payment or payment.user_id != user.id:
        return RedirectResponse(url=f"/user/dashboard?token={token}", status_code=303)

    recipient = await UserRepository(session).get_by_id(payment.recipient_user_id or payment.user_id)
    recipient_expires = recipient.subscription_expires_at if recipient else user.subscription_expires_at
    status_info = {
        "pending": ("⏳ Ожидает оплаты", "Заказ создан. Оплатите по реквизитам ниже — администратор подтвердит оплату вручную.", "status-pending"),
        "confirmed": ("✅ Оплата подтверждена", f"Подписка активна. Доступ выдан до {recipient_expires.strftime('%d.%m.%Y') if recipient_expires else '—'}.", "status-active"),
        "rejected": ("❌ Оплата отклонена", "Обратитесь к администратору для уточнения деталей.", "status-inactive"),
    }.get(payment.status, ("Обрабатывается", "", "status-pending"))

    return templates.TemplateResponse(
        "user_order.html",
        {
            "request": request,
            "user": user,
            "token": token,
            "payment": payment,
            "recipient": recipient,
            "status_title": status_info[0],
            "status_text": status_info[1],
            "status_class": status_info[2],
            "payment_details": settings.PAYMENT_DETAILS,
            "payment_contact": settings.PAYMENT_CONTACT,
            "currency": settings.PAYMENT_CURRENCY,
        },
    )


@app.get("/user", response_class=HTMLResponse)
async def user_login_page(request: Request):
    """Show user login form (Mini App signs in automatically via initData)."""
    bot_username = (
        request.query_params.get("bot", "").strip().lstrip("@")
        or (settings.BOT_USERNAME or "").strip().lstrip("@")
    )
    return templates.TemplateResponse(
        "user_login.html",
        {
            "request": request,
            "bot_username": bot_username,
            "miniapp_session": bool(
                request.query_params.get("miniapp")
                and request.session.get("miniapp_tg_id")
            ),
        },
    )


async def get_user_from_token(token: str, session: AsyncSession) -> User:
    """Validate token and return the user."""
    tg_id = verify_user_token(token)
    if tg_id is None:
        raise HTTPException(status_code=403, detail="Invalid token")
    user_repo = UserRepository(session)
    user = await user_repo.get_by_tg_id(tg_id)
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    return user



@app.get("/user/dashboard", response_class=HTMLResponse)
async def user_dashboard(
    request: Request,
    token: str = "",
    session: AsyncSession = Depends(get_session),
):
    """User dashboard with subscription info."""
    # Without a token (or Mini App header) — send the user to the login page
    if not token and not request.headers.get("x-telegram-init-data"):
        return RedirectResponse(url="/user", status_code=303)

    try:
        user = await get_user_from_request(request, session, token)
    except HTTPException as e:
        if e.status_code == 404:
            return RedirectResponse(url="/user?err=not_access", status_code=303)
        raise

    # Get traffic
    traffic_used = "Недоступно"
    try:
        async with XUIClient() as xui:
            traffic = await xui.get_client_traffic(user.email)
            traffic_used = format_traffic_gb(traffic["total"])
    except Exception:
        pass

    # Get subscription link
    sub_link = None
    incy_link = None
    sub_info = None
    sub_id = None
    try:
        async with XUIClient() as xui:
            sub_link = await xui.get_subscription_link(user.email, user.tg_id)
            from services.incy_deeplink import make_incy_deeplink

            incy_link = make_incy_deeplink(sub_link, name="VPN") if sub_link else None
            client = await xui.get_client(user.email)
            if client:
                client_data = client.get("client") or {}
                sub_id = client_data.get("subId") or user.email
            else:
                sub_id = user.email
            if sub_id:
                sub_info = await xui.get_subscription_info(sub_id)
    except Exception as e:
        log.error(f"Error getting subscription data: {e}")
        incy_link = None

    plans = parse_plans()

    event_repo = EventRepository(session)
    events = await event_repo.get_for_user(
        user.tg_id, limit=EventRepository.FEED_LIMIT
    )
    history_count = await event_repo.history_count(tg_id=user.tg_id)
    unread = await event_repo.unread_count(tg_id=user.tg_id)

    payment_repo = PaymentRepository(session)
    pending_payment = await payment_repo.get_pending_by_user(user.id)
    group_repo = PaymentGroupRepository(session)
    my_group = await group_repo.get_user_group(user.id)
    now = datetime.utcnow()
    group_members = []
    viewer_unlimited = user.subscription_expires_at is None and user.is_active
    if my_group:
        for _, member in await group_repo.list_members(my_group.id):
            exp = member.subscription_expires_at
            member_unlimited = exp is None and member.is_active
            if member_unlimited and not viewer_unlimited:
                continue  # Безлимитных видят только безлимитные пользователи.
            days_left = None if member_unlimited else (0 if exp is None else max(0, (exp - now).days))
            group_members.append({"name": member.full_name, "days_left": days_left, "self": member.id == user.id})

    view = _build_subscription_view(user, sub_info, traffic_used, now)

    return templates.TemplateResponse(
        "user_dashboard.html",
        {
            "request": request,
            "user": user,
            "token": token,
            "traffic_used": traffic_used,
            "sub_link": sub_link,
            "incy_link": incy_link,
            "sub_info": sub_info,
            "sub_id": sub_id,
            "plans": plans,
            "events": events,
            "history_count": history_count,
            "unread": unread,
            "pending_payment": pending_payment,
            "my_group": my_group,
            "group_members": group_members,
            "payment_details": settings.PAYMENT_DETAILS,
            "payment_contact": settings.PAYMENT_CONTACT,
            "currency": settings.PAYMENT_CURRENCY,
            "bot_url": _bot_link(),
            "support_url": _telegram_link(settings.PAYMENT_CONTACT),
            "trial_days": settings.TRIAL_DAYS,
            "happ_download_url": settings.HAPP_DOWNLOAD_URL,
            "incy_download_url": settings.INCY_DOWNLOAD_URL,
            "happ_ios_download_url": settings.HAPP_IOS_DOWNLOAD_URL,
            "happ_android_download_url": settings.HAPP_ANDROID_DOWNLOAD_URL,
            "happ_windows_download_url": settings.HAPP_WINDOWS_DOWNLOAD_URL,
            "happ_macos_download_url": settings.HAPP_MACOS_DOWNLOAD_URL,
            "happ_linux_download_url": settings.HAPP_LINUX_DOWNLOAD_URL,
            "incy_ios_download_url": settings.INCY_IOS_DOWNLOAD_URL,
            "incy_android_download_url": settings.INCY_ANDROID_DOWNLOAD_URL,
            "now": now,
            "format_expiry": format_expiry,
            "error": request.query_params.get("err", ""),
            "ok": request.query_params.get("ok", ""),
            **view,
        },
    )


@app.get("/user/history", response_class=HTMLResponse)
async def user_history(
    request: Request,
    session: AsyncSession = Depends(get_session),
):
    """Full notification history for a user (up to 20 items)."""
    token = request.query_params.get("token", "")
    user = await get_user_from_request(request, session, token=token)

    event_repo = EventRepository(session)
    events = await event_repo.get_history(
        tg_id=user.tg_id, limit=EventRepository.HISTORY_LIMIT
    )
    unread = await event_repo.unread_count(tg_id=user.tg_id)

    return templates.TemplateResponse(
        "user_history.html",
        {
            "request": request,
            "user": user,
            "token": token,
            "events": events,
            "unread": unread,
            "error": request.query_params.get("err", ""),
            "ok": request.query_params.get("ok", ""),
        },
    )


@app.post("/user/history/clear")
async def user_history_clear(
    request: Request,
    token: str = Form(""),
    init_data: str = Form(""),
    session: AsyncSession = Depends(get_session),
):
    """Clear a user's notification history and feed."""
    user = await get_user_from_request(request, session, token, init_data)
    removed = await EventRepository(session).clear_history(tg_id=user.tg_id, keep=0)
    target = "/user/history"
    if token:
        target += "?token=" + urllib.parse.quote(token)
    return redirect_with_message(
        target, ok=f"История очищена: удалено {removed}"
    )


@app.post("/user/trial")
async def user_request_trial(
    request: Request,
    token: str = Form(""),
    init_data: str = Form(""),
    session: AsyncSession = Depends(get_session),
):
    """Request trial period."""
    user = await get_user_from_request(request, session, token, init_data)
    service = SubscriptionService(session)
    ok, message, expires_at = await service.activate_trial(user)
    back = f"/user/dashboard?token={token}" if token else "/user/dashboard"
    if not ok:
        return redirect_with_message(back, error=message)
    return redirect_with_message(back, ok="Пробный период активирован!")


@app.post("/user/buy/{plan_code}")
async def user_buy_plan(
    plan_code: str,
    request: Request,
    token: str = Form(""),
    init_data: str = Form(""),
    session: AsyncSession = Depends(get_session),
):
    """Create a payment request for a plan."""
    user = await get_user_from_request(request, session, token, init_data)
    back = f"/user/dashboard?token={token}" if token else "/user/dashboard"

    plan = get_plan(plan_code)
    if not plan:
        return redirect_with_message(back, error="Тариф не найден")

    payment_repo = PaymentRepository(session)
    existing = await payment_repo.get_pending_by_user(user.id)
    if existing:
        return redirect_with_message(back, error="У вас уже есть заявка на оплату")

    await payment_repo.create(
        user_id=user.id,
        plan_code=plan.code,
        plan_title=plan.title,
        plan_days=plan.days,
        amount=plan.price,
        kind="purchase",
    )

    return redirect_with_message(back, ok=f"Заявка на тариф «{plan.title}» создана")
