"""Subscription expiry reminders and one-off remaining-days broadcast.

A reminder is sent at most once per user, per threshold and per expiry date.
Users without a real Telegram ID are skipped and are not marked as notified,
so they receive the reminder automatically after an admin links their ID.
"""

from datetime import datetime
from typing import List, Optional

from aiogram import Bot
from sqlalchemy.ext.asyncio import AsyncSession

from bot.handlers.admin import _panel_keyboard
from core.config import settings
from core.logger import log
from database.repositories import EventRepository, ReminderRepository, UserRepository
from database.models import User
from utils.formatters import format_expiry


# Stable sentinel for the one-off broadcast. Separate from expiry-based
# reminders so a later renewal cannot trigger the broadcast again.
BROADCAST_KIND = "broadcast_remaining_days_20261120"
BROADCAST_SENTINEL = datetime(2026, 11, 20, 0, 0, 0)


def _thresholds() -> List[int]:
    """Configured reminder thresholds, ascending (1, 3, 10 by default)."""
    try:
        values = {
            int(part.strip())
            for part in settings.EXPIRY_REMINDER_DAYS.split(",")
            if part.strip()
        }
    except Exception:
        values = set()
    return sorted(v for v in values if v > 0) or [1, 3, 10]


def _threshold_for(days_left: int) -> Optional[int]:
    """Pick the next upcoming threshold for the remaining day count."""
    for threshold in _thresholds():
        if days_left <= threshold:
            return threshold
    return None


def _remaining_text(user: User, now: datetime) -> str:
    expiry = user.subscription_expires_at
    if not expiry:
        return "Срок подписки не ограничен."
    if expiry <= now:
        return "Срок подписки истёк, доступ ограничен."
    return f"До окончания доступа: {format_expiry(expiry)}."


async def _send(bot: Bot, tg_id: int, text: str) -> bool:
    """Send a bot notification with the single panel-open button."""
    try:
        await bot.send_message(tg_id, text, reply_markup=_panel_keyboard(tg_id))
        return True
    except Exception as e:
        log.warning(f"Failed to send reminder to tg_id={tg_id}: {e}")
        return False


async def _record_event(
    session: AsyncSession, user: User, title: str, text: str
) -> None:
    """Mirror the bot notification into the web-panel feed."""
    await EventRepository(session).create(
        title=title,
        type="expire_soon",
        text=text,
        tg_id=user.tg_id,
        user_id=user.id,
    )


async def send_expiry_reminders(bot: Bot, session: AsyncSession) -> int:
    """Send due 10/3/1-day reminders. Returns the number of sent messages."""
    if not settings.EXPIRY_REMINDER_ENABLED:
        return 0

    now = datetime.utcnow()
    max_days = max(_thresholds())
    users = await UserRepository(session).get_with_expiry_soon(now, max_days)
    reminders = ReminderRepository(session)
    sent = 0

    for user in users:
        expiry = user.subscription_expires_at
        if not expiry or expiry <= now:
            continue
        days_left = (expiry - now).days
        threshold = _threshold_for(days_left)
        if threshold is None:
            continue

        kind = f"expiry_{threshold}d"
        if await reminders.is_sent(user.id, kind, expiry):
            continue

        label = f"{days_left} дн." if days_left > 0 else "менее суток"
        text = (
            "⏰ <b>Подписка заканчивается</b>\n"
            f"До окончания доступа осталось {label}.\n\n"
            f"{_remaining_text(user, now)}\n\n"
            "Пополните подписку в панели, чтобы доступ не прервался."
        )
        if not await _send(bot, user.tg_id, text):
            continue

        await reminders.mark_sent(user.id, user.tg_id, kind, expiry)
        await _record_event(
            session,
            user,
            f"⏰ Подписка заканчивается: осталось {label}",
            "Пополните подписку в панели, чтобы сохранить доступ",
        )
        sent += 1

    return sent


async def send_remaining_days_broadcast(bot: Bot, session: AsyncSession) -> int:
    """One-off message to every user with a real Telegram ID."""
    users = await UserRepository(session).get_all_with_telegram()
    reminders = ReminderRepository(session)
    sent = 0

    for user in users:
        if await reminders.is_sent(user.id, BROADCAST_KIND, BROADCAST_SENTINEL):
            continue

        now = datetime.utcnow()
        text = (
            "💳 <b>Ваша подписка</b>\n"
            f"{_remaining_text(user, now)}\n\n"
            "Пополнить подписку можно в панели."
        )
        if not await _send(bot, user.tg_id, text):
            continue

        await reminders.mark_sent(
            user.id, user.tg_id, BROADCAST_KIND, BROADCAST_SENTINEL
        )
        await _record_event(
            session,
            user,
            "💳 Информация о подписке",
            _remaining_text(user, now),
        )
        sent += 1

    return sent
