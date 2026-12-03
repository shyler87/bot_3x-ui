"""REST API v1 for the Android client.

Authentication is a one-time Telegram hand-off:

1. ``POST /api/v1/auth/sessions`` creates a pending session and returns the
   bot deep link.
2. The user confirms it in Telegram (``/start app_<token>``).
3. ``GET /api/v1/auth/sessions/{token}`` binds the device (first login only)
   and returns an access JWT + a rotating refresh token.

Every authenticated call must send ``Authorization: Bearer <jwt>`` and the
device id in ``X-HWID``. Device policy: one device per account; the first one
is bound automatically, changing it is an admin-only action.

The older ``/api/app-link/*`` endpoints stay as a fallback for already
installed builds.
"""

import math
import secrets
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from core.config import settings
from core.logger import log
from database.database import async_session_maker, get_session
from database.models import AppDevice, AppLinkSession, Event, User
from database.repositories import (
    ActiveInboundRepository,
    AppDeviceRepository,
    AppRefreshTokenRepository,
    EventRepository,
    TrialUsageRepository,
    UserRepository,
)
from services.app_auth import (
    REFRESH_TOKEN_TTL,
    create_access_token,
    decode_access_token,
    hash_refresh_token,
    new_refresh_token,
)
from services.panel_servers import build_server_list
from services.subscription_service import (
    SubscriptionService,
    parse_plans,
    subscription_active,
)
from services.xui_client import XUIClient

router = APIRouter(prefix="/api/v1", tags=["app"])

_SESSION_TTL = timedelta(minutes=10)
_SESSION_RATE: Dict[str, List[float]] = {}
_SESSION_RATE_LIMIT = 10
_SESSION_RATE_WINDOW = 60


# ------------------------------------------------------------------ helpers


def _client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def _rate_allowed(ip: str) -> bool:
    now = datetime.utcnow().timestamp()
    hits = [
        ts
        for ts in _SESSION_RATE.get(ip, [])
        if now - ts < _SESSION_RATE_WINDOW
    ]
    if len(hits) >= _SESSION_RATE_LIMIT:
        _SESSION_RATE[ip] = hits
        return False
    hits.append(now)
    _SESSION_RATE[ip] = hits
    return True


def _iso(value: Optional[datetime]) -> Optional[str]:
    if not value:
        return None
    return value.replace(microsecond=0).isoformat() + "Z"


def _days_left(expires_at: Optional[datetime]) -> Optional[int]:
    if not expires_at:
        return None
    delta = expires_at - datetime.utcnow()
    if delta.total_seconds() <= 0:
        return 0
    return int(math.ceil(delta.total_seconds() / 86400))


def _user_status(user: User) -> str:
    if not user.is_approved:
        return "blocked"
    if subscription_active(user):
        return "active"
    if user.subscription_expires_at:
        return "expired"
    return "inactive"


def _device_json(device: Optional[AppDevice]) -> Dict[str, Any]:
    if not device:
        return {"bound": False}
    return {
        "bound": True,
        "platform": device.platform or "",
        "device_name": device.device_name or "",
        "bound_at": _iso(device.created_at),
        "last_seen_at": _iso(device.last_seen_at),
    }


def _device_mismatch(message: str) -> HTTPException:
    return HTTPException(
        status_code=403,
        detail={
            "code": "device_mismatch",
            "message": message,
            "admin_action_required": True,
        },
    )


def _normalize_hwid(value: Optional[str]) -> str:
    hwid = (value or "").strip()
    if len(hwid) < 8 or len(hwid) > 128:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "invalid_hwid",
                "message": "X-HWID must be 8-128 characters",
            },
        )
    return hwid


def _bearer_token(request: Request) -> str:
    header = request.headers.get("authorization", "")
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise HTTPException(
            status_code=401,
            detail={"code": "unauthorized", "message": "Bearer token required"},
        )
    return token.strip()


async def _authenticate(
    request: Request, session: AsyncSession
) -> tuple[User, str, AppDevice]:
    """Validate JWT + device header and return ``(user, hwid, device)``."""
    payload = decode_access_token(_bearer_token(request))
    if not payload:
        raise HTTPException(
            status_code=401,
            detail={"code": "token_expired", "message": "Token is invalid"},
        )
    hwid = _normalize_hwid(request.headers.get("x-hwid"))
    token_hwid = str(payload.get("hwid") or "")
    if token_hwid != hwid:
        raise _device_mismatch("Токен выпущен для другого устройства.")

    try:
        user_id = int(payload.get("sub") or 0)
    except (TypeError, ValueError):
        user_id = 0
    user = await UserRepository(session).get_by_id(user_id)
    if not user:
        raise HTTPException(
            status_code=401,
            detail={"code": "unauthorized", "message": "User not found"},
        )

    device = await AppDeviceRepository(session).get_active(user.id)
    if not device:
        raise HTTPException(
            status_code=403,
            detail={
                "code": "device_not_bound",
                "message": "Устройство не привязано. Подтвердите вход через Telegram.",
                "admin_action_required": False,
            },
        )
    if device.hwid != hwid:
        raise _device_mismatch(
            "К аккаунту привязано другое устройство. "
            "Смену устройства выполняет администратор."
        )
    await AppDeviceRepository(session).touch(device.id, _client_ip(request))
    return user, hwid, device


async def _subscription_payload(
    session: AsyncSession,
    user: User,
    with_servers: bool = True,
) -> Dict[str, Any]:
    """Subscription URL + structured servers (panel is the source of truth)."""
    active = subscription_active(user)
    payload: Dict[str, Any] = {
        "active": bool(active and user.is_approved),
        "status": _user_status(user),
        "expires_at": _iso(user.subscription_expires_at),
        "days_left": _days_left(user.subscription_expires_at),
        "sub_url": "",
        "servers": [],
    }
    if not user.is_approved or not active:
        return payload

    try:
        async with XUIClient() as xui:
            payload["sub_url"] = (
                await xui.get_subscription_link(user.email, user.tg_id)
            ) or ""
            if with_servers:
                inbound_ids = [
                    ib.inbound_id
                    for ib in await ActiveInboundRepository(session).get_enabled()
                ]
                payload["servers"] = await build_server_list(
                    xui, user.email, inbound_ids
                )
    except Exception as e:  # noqa: BLE001 - never break auth on panel errors
        log.error(f"API v1: failed to read subscription for {user.email}: {e}")
        payload["panel_error"] = True
    return payload


async def _issue_tokens(
    session: AsyncSession, user: User, hwid: str, ip: str
) -> Dict[str, Any]:
    access_token, expires_in = create_access_token(user.id, hwid)
    refresh_token = new_refresh_token()
    await AppRefreshTokenRepository(session).create(
        user_id=user.id,
        token_hash=hash_refresh_token(refresh_token),
        hwid=hwid,
        expires_at=datetime.utcnow() + REFRESH_TOKEN_TTL,
    )
    await AppRefreshTokenRepository(session).prune()
    log.info(f"API v1: tokens issued for user_id={user.id}, ip={ip}")
    return {
        "token_type": "Bearer",
        "access_token": access_token,
        "expires_in": expires_in,
        "refresh_token": refresh_token,
        "refresh_expires_in": int(REFRESH_TOKEN_TTL.total_seconds()),
    }


async def _bind_device(
    session: AsyncSession,
    user: User,
    hwid: str,
    platform: Optional[str],
    device_name: Optional[str],
    ip: str,
) -> AppDevice:
    """Bind the first device or verify the currently bound one."""
    repo = AppDeviceRepository(session)
    active = await repo.get_active(user.id)
    if active and active.hwid != hwid:
        raise _device_mismatch(
            "К аккаунту уже привязано другое устройство. "
            "Смену устройства выполняет администратор."
        )
    if active:
        await repo.touch(active.id, ip)
        return active
    return await repo.bind(
        user_id=user.id,
        hwid=hwid,
        platform=platform,
        device_name=device_name,
        last_ip=ip,
    )


# ------------------------------------------------------------------ schemas


class SessionCreate(BaseModel):
    hwid: str = Field(min_length=8, max_length=128)
    platform: Optional[str] = Field(default=None, max_length=32)
    device_name: Optional[str] = Field(default=None, max_length=128)


class RefreshRequest(BaseModel):
    refresh_token: str = Field(min_length=16)
    hwid: str = Field(min_length=8, max_length=128)


class LogoutRequest(BaseModel):
    refresh_token: Optional[str] = None


class DeviceRequest(BaseModel):
    hwid: str = Field(min_length=8, max_length=128)
    platform: Optional[str] = Field(default=None, max_length=32)
    device_name: Optional[str] = Field(default=None, max_length=128)


# --------------------------------------------------------------- auth flow


@router.post("/auth/sessions", status_code=201)
async def create_session(body: SessionCreate, request: Request):
    """Create a pending Telegram hand-off for the app."""
    ip = _client_ip(request)
    if not _rate_allowed(ip):
        raise HTTPException(
            status_code=429,
            detail={"code": "rate_limited", "message": "Too many requests"},
        )

    username = settings.BOT_USERNAME.strip().lstrip("@")
    if not username:
        raise HTTPException(
            status_code=503,
            detail={
                "code": "bot_not_configured",
                "message": "BOT_USERNAME is not set",
            },
        )

    token = secrets.token_urlsafe(24)
    async with async_session_maker() as session:
        session.add(
            AppLinkSession(
                token=token,
                expires_at=datetime.utcnow() + _SESSION_TTL,
                hwid=body.hwid.strip(),
                platform=(body.platform or "").strip() or None,
                device_name=(body.device_name or "").strip() or None,
            )
        )
        await session.commit()

    response = JSONResponse(
        {
            "token": token,
            "status": "pending",
            "telegram_url": f"https://t.me/{username}?start=app_{token}",
            "expires_in": int(_SESSION_TTL.total_seconds()),
        },
        status_code=201,
    )
    response.headers["Cache-Control"] = "no-store"
    return response


@router.get("/auth/sessions/{token}")
async def read_session(
    token: str,
    request: Request,
    hwid: str = "",
    session: AsyncSession = Depends(get_session),
):
    """Poll the hand-off. On ``ready`` returns tokens (once) and binds device."""
    result = await session.execute(
        select(AppLinkSession).where(AppLinkSession.token == token)
    )
    handoff = result.scalar_one_or_none()
    if not handoff or handoff.expires_at <= datetime.utcnow():
        raise HTTPException(
            status_code=404,
            detail={"code": "session_expired", "message": "Request expired"},
        )

    if handoff.status != "ready" or not handoff.user_id:
        return {"status": handoff.status}

    device_hwid = _normalize_hwid(hwid or handoff.hwid or request.headers.get("x-hwid"))
    user = await UserRepository(session).get_by_id(handoff.user_id)
    if not user:
        raise HTTPException(
            status_code=404,
            detail={"code": "user_not_found", "message": "User not found"},
        )

    ip = _client_ip(request)
    device = await _bind_device(
        session,
        user,
        device_hwid,
        handoff.platform,
        handoff.device_name,
        ip,
    )
    handoff.status = "consumed"
    await session.commit()

    tokens = await _issue_tokens(session, user, device.hwid, ip)
    payload = {
        "status": "ready",
        **tokens,
        "me": {
            "user_id": user.id,
            "full_name": user.full_name,
            "status": _user_status(user),
            "device": _device_json(device),
        },
        "subscription": await _subscription_payload(session, user),
    }
    response = JSONResponse(payload)
    response.headers["Cache-Control"] = "no-store"
    return response


@router.post("/auth/refresh")
async def refresh_tokens(
    body: RefreshRequest,
    request: Request,
    session: AsyncSession = Depends(get_session),
):
    """Rotate the refresh token and issue a new access token."""
    repo = AppRefreshTokenRepository(session)
    stored = await repo.get_by_hash(hash_refresh_token(body.refresh_token))
    if (
        not stored
        or stored.revoked_at is not None
        or stored.expires_at <= datetime.utcnow()
    ):
        raise HTTPException(
            status_code=401,
            detail={
                "code": "refresh_invalid",
                "message": "Refresh token is invalid or expired",
            },
        )
    if stored.hwid != body.hwid.strip():
        raise _device_mismatch("Токен обновления выпущен для другого устройства.")

    user = await UserRepository(session).get_by_id(stored.user_id)
    if not user:
        raise HTTPException(status_code=401, detail={"code": "unauthorized"})

    device = await AppDeviceRepository(session).get_active(user.id)
    if not device:
        raise HTTPException(
            status_code=403,
            detail={
                "code": "device_not_bound",
                "message": "Устройство не привязано. Подтвердите вход через Telegram.",
                "admin_action_required": False,
            },
        )
    if device.hwid != stored.hwid:
        raise _device_mismatch(
            "К аккаунту привязано другое устройство. "
            "Смену устройства выполняет администратор."
        )

    await repo.mark_used(stored.id, revoked=True)
    tokens = await _issue_tokens(session, user, stored.hwid, _client_ip(request))
    return tokens


@router.post("/auth/logout")
async def logout(
    request: Request,
    body: Optional[LogoutRequest] = None,
    session: AsyncSession = Depends(get_session),
):
    """Revoke every refresh token of the current user."""
    user, _hwid, _device = await _authenticate(request, session)
    revoked = await AppRefreshTokenRepository(session).revoke_all(user.id)
    return {"ok": True, "revoked": revoked}


# ------------------------------------------------------------------- profile


@router.get("/me")
async def me(request: Request, session: AsyncSession = Depends(get_session)):
    user, _hwid, device = await _authenticate(request, session)
    trial_used = user.trial_used or await TrialUsageRepository(session).has_used(
        user.tg_id
    )
    return {
        "user_id": user.id,
        "full_name": user.full_name,
        "status": _user_status(user),
        "is_active": bool(user.is_active),
        "trial_available": not trial_used,
        "subscription": {
            "active": subscription_active(user),
            "expires_at": _iso(user.subscription_expires_at),
            "days_left": _days_left(user.subscription_expires_at),
        },
        "device": _device_json(device),
    }


@router.get("/subscription")
async def subscription(
    request: Request,
    servers: bool = True,
    session: AsyncSession = Depends(get_session),
):
    user, _hwid, _device = await _authenticate(request, session)
    return await _subscription_payload(session, user, with_servers=servers)


@router.get("/plans")
async def plans():
    """Public price list (same plans the bot offers)."""
    return {
        "currency": settings.PAYMENT_CURRENCY,
        "trial_days": settings.TRIAL_DAYS,
        "items": [
            {
                "code": plan.code,
                "days": plan.days,
                "price": plan.price,
                "price_text": plan.price_text,
                "title": plan.title,
            }
            for plan in parse_plans()
        ],
    }


@router.post("/trial")
async def activate_trial(
    request: Request, session: AsyncSession = Depends(get_session)
):
    """Activate the one-time trial (same rules as in the bot)."""
    user, _hwid, _device = await _authenticate(request, session)
    trial_used = user.trial_used or await TrialUsageRepository(session).has_used(
        user.tg_id
    )
    if trial_used:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "trial_used",
                "message": "Пробный период уже был использован.",
            },
        )

    ok, message, expires_at = await SubscriptionService(session).activate_trial(user)
    if not ok:
        raise HTTPException(
            status_code=502,
            detail={"code": "trial_failed", "message": message},
        )
    refreshed = await UserRepository(session).get_by_id(user.id)
    return {
        "ok": True,
        "message": message,
        "expires_at": _iso(expires_at),
        "subscription": await _subscription_payload(session, refreshed or user),
    }


# -------------------------------------------------------------------- events


def _event_json(event: Event) -> Dict[str, Any]:
    return {
        "id": event.id,
        "type": event.type,
        "title": event.title,
        "text": event.text or "",
        "is_read": bool(event.is_read),
        "created_at": _iso(event.created_at),
    }


@router.get("/events")
async def events(
    request: Request,
    limit: int = 20,
    offset: int = 0,
    session: AsyncSession = Depends(get_session),
):
    user, _hwid, _device = await _authenticate(request, session)
    limit = max(1, min(limit, 50))
    offset = max(0, offset)
    result = await session.execute(
        select(Event)
        .where(Event.tg_id == user.tg_id)
        .order_by(Event.created_at.desc(), Event.id.desc())
        .offset(offset)
        .limit(limit)
    )
    items = [_event_json(e) for e in result.scalars().all()]
    unread = await EventRepository(session).unread_count(user.tg_id)
    return {"items": items, "unread": unread, "limit": limit, "offset": offset}


@router.post("/events/read")
async def events_read(
    request: Request, session: AsyncSession = Depends(get_session)
):
    user, _hwid, _device = await _authenticate(request, session)
    updated = await EventRepository(session).mark_all_read(user.tg_id)
    return {"ok": True, "updated": updated}


# -------------------------------------------------------------------- device


@router.get("/device")
async def get_device(
    request: Request, session: AsyncSession = Depends(get_session)
):
    user, _hwid, device = await _authenticate(request, session)
    return _device_json(device)


@router.post("/device")
async def check_device(
    body: DeviceRequest,
    request: Request,
    session: AsyncSession = Depends(get_session),
):
    """Verify the current device.

    A new device is never bound here: after an admin reset the app must repeat
    the Telegram hand-off, so changing hardware always needs an admin.
    """
    user, hwid, device = await _authenticate(request, session)
    if hwid != body.hwid.strip():
        raise _device_mismatch("Устройство не совпадает с привязанным.")
    if body.platform or body.device_name:
        await AppDeviceRepository(session).bind(
            user_id=user.id,
            hwid=hwid,
            platform=body.platform,
            device_name=body.device_name,
            last_ip=_client_ip(request),
        )
    return _device_json(device)
