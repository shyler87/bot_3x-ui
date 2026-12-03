"""Subscription, trial and payment business logic."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import List, Optional, Tuple

from sqlalchemy.ext.asyncio import AsyncSession

from core.config import settings
from core.logger import log
from database.models import User
from database.repositories import (
    ActiveInboundRepository,
    TrialUsageRepository,
    UserRepository,
    EventRepository,
)
from services.xui_client import XUIClient, XUIClientError
from utils.formatters import format_datetime, format_date, to_vl


@dataclass(frozen=True)
class Plan:
    """Subscription plan parsed from the ``PLANS`` setting."""

    code: str
    days: int
    price: float
    title: str

    @property
    def price_text(self) -> str:
        price = f"{self.price:.2f}".rstrip("0").rstrip(".")
        return f"{price} {settings.PAYMENT_CURRENCY}"


def parse_plans(raw: Optional[str] = None) -> List[Plan]:
    """Parse ``days:price:title`` entries separated by commas."""
    raw = raw if raw is not None else settings.PLANS
    plans: List[Plan] = []
    seen_days = set()

    for item in (raw or "").split(","):
        item = item.strip()
        if not item:
            continue
        parts = item.split(":", 2)
        if len(parts) < 2:
            log.warning(f"Skipping invalid plan entry: {item}")
            continue
        try:
            days = int(parts[0].strip())
            price = float(parts[1].strip())
        except ValueError:
            log.warning(f"Skipping invalid plan entry: {item}")
            continue
        if days <= 0 or days in seen_days:
            continue
        title = parts[2].strip() if len(parts) > 2 and parts[2].strip() else f"{days} дней"
        seen_days.add(days)
        plans.append(Plan(code=f"plan{days}", days=days, price=price, title=title))

    return plans


def get_plan(code: str) -> Optional[Plan]:
    """Return a plan by its callback code."""
    return next((plan for plan in parse_plans() if plan.code == code), None)


def to_panel_ms(value: datetime) -> int:
    """Convert a naive UTC datetime to the panel's millisecond timestamp."""
    aware = value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    return int(aware.timestamp() * 1000)


def from_panel_ms(value: Optional[int]) -> Optional[datetime]:
    """Convert a panel millisecond timestamp to naive UTC datetime."""
    if not value:
        return None
    try:
        return datetime.utcfromtimestamp(int(value) / 1000)
    except (TypeError, ValueError, OverflowError):
        return None


def subscription_active(user: User, now: Optional[datetime] = None) -> bool:
    """Return True when the user's subscription has not expired yet."""
    if not user.subscription_expires_at:
        # No expiry set means unlimited (typical for imported clients).
        return bool(user.is_active)
    now = now or datetime.utcnow()
    return user.subscription_expires_at > now


class SubscriptionService:
    """High-level operations on trials, payments and renewals."""

    def __init__(self, session: AsyncSession):
        self.session = session
        self.user_repo = UserRepository(session)
        self.inbound_repo = ActiveInboundRepository(session)
        self.trial_repo = TrialUsageRepository(session)
        self.event_repo = EventRepository(session)

    async def _pick_inbound(self, xui: XUIClient, user: User) -> int:
        """Pick a usable inbound for a new client."""
        if user.inbound_id:
            return user.inbound_id

        preferred = ("vless", "vmess", "trojan")
        enabled = await self.inbound_repo.get_enabled()
        candidates = [
            inbound for inbound in enabled
            if (inbound.protocol or "").lower() in preferred
        ]
        if not candidates:
            # Fall back to every inbound known to the panel.
            try:
                raw_inbounds = await xui.get_inbound_list()
            except XUIClientError:
                raw_inbounds = []
            candidates = [
                inbound for inbound in raw_inbounds
                if (inbound.get("protocol") or "").lower() in preferred
            ]
            if not candidates and raw_inbounds:
                candidates = raw_inbounds

        if not candidates:
            raise XUIClientError(
                "Нет доступных инбаундов для создания клиента. "
                "Включите инбаунд в настройках бота."
            )

        # Prefer VLESS when several protocols are available.
        candidates.sort(key=lambda item: 0 if (
            (getattr(item, "protocol", None) or item.get("protocol") or "").lower()
            == "vless"
        ) else 1)
        inbound = candidates[0]
        return getattr(inbound, "inbound_id", None) or inbound.get("id")

    async def sync_active_inbounds(
        self, xui: Optional[XUIClient] = None
    ) -> Tuple[List[int], List[int]]:
        """Keep the bot's inbound list in sync with the 3x-ui panel.

        Removes inbounds that no longer exist in the panel (otherwise client
        creation fails with "record not found") and registers newly added ones.
        Returns ``(added_ids, removed_ids)``.
        """
        owns_client = xui is None
        client = xui or XUIClient()
        if owns_client:
            await client.__aenter__()
        try:
            raw = await client.get_inbound_list()
            panel = {
                int(i["id"]): i for i in raw if i.get("id") is not None
            }
            known = await self.inbound_repo.get_all()
            known_ids = {ib.inbound_id for ib in known}

            removed: List[int] = []
            for inbound_id in sorted(known_ids - set(panel)):
                await self.inbound_repo.delete_by_inbound_id(inbound_id)
                removed.append(inbound_id)
                log.warning(
                    f"Active inbound {inbound_id} no longer exists in 3x-ui "
                    f"panel — removed from bot settings"
                )

            added: List[int] = []
            for inbound_id, data in sorted(panel.items()):
                if inbound_id in known_ids:
                    continue
                await self.inbound_repo.create_or_update(
                    inbound_id=inbound_id,
                    remark=data.get("remark") or "Без названия",
                    protocol=(data.get("protocol") or "unknown"),
                    port=int(data.get("port") or 0),
                    is_enabled=True,
                )
                added.append(inbound_id)
                log.info(
                    f"New inbound {inbound_id} found in 3x-ui panel — "
                    f"registered and enabled in bot"
                )

            if added or removed:
                log.info(
                    f"Active inbounds synced: added={added}, removed={removed}"
                )
            return added, removed
        finally:
            if owns_client:
                await client.__aexit__(None, None, None)

    async def _ensure_panel_client(
        self, xui: XUIClient, user: User
    ) -> int:
        """Make sure the user has a client in the panel, attached to ALL enabled inbounds.

        Returns the primary inbound ID (first enabled) for DB storage.
        """
        enabled = await self.inbound_repo.get_enabled()
        try:
            raw = await xui.get_inbound_list()
        except XUIClientError:
            raw = []
        panel = {int(i["id"]): i for i in raw if i.get("id") is not None}

        enabled_ids = [ib.inbound_id for ib in enabled]
        if panel:
            # Drop stale bot settings pointing at inbounds deleted in the panel.
            for inbound_id in [i for i in enabled_ids if i not in panel]:
                log.warning(
                    f"Enabled inbound {inbound_id} is missing in 3x-ui panel — "
                    f"removing it from bot settings"
                )
                await self.inbound_repo.delete_by_inbound_id(inbound_id)
            enabled_ids = [i for i in enabled_ids if i in panel]

        if not enabled_ids and panel:
            # Fall back to panel inbounds (prefer VLESS/VMess/Trojan).
            preferred = ("vless", "vmess", "trojan")
            candidates = [
                data for data in panel.values()
                if (data.get("protocol") or "").lower() in preferred
            ] or list(panel.values())
            for data in candidates:
                inbound_id = int(data["id"])
                await self.inbound_repo.create_or_update(
                    inbound_id=inbound_id,
                    remark=data.get("remark") or "Без названия",
                    protocol=(data.get("protocol") or "unknown"),
                    port=int(data.get("port") or 0),
                    is_enabled=True,
                )
                enabled_ids.append(inbound_id)

        if not enabled_ids:
            raise XUIClientError(
                "Нет доступных инбаундов для создания клиента. "
                "Включите инбаунд в настройках бота."
            )

        existing = await xui.find_client_in_all_inbounds(user.email)
        if existing:
            # Attach to any enabled inbounds the client is not yet on.
            existing_ids = set(
                int(i) for i in (existing.get("inboundIds") or [])
            )
            to_attach = [i for i in enabled_ids if i not in existing_ids]
            if to_attach:
                await xui.attach_client(user.email, to_attach)
            return existing_ids.pop() if existing_ids else enabled_ids[0]

        # Create client attached to ALL enabled inbounds at once.
        await xui.create_client(
            email=user.email,
            uuid=user.uuid,
            inbound_ids=enabled_ids,
            enable=False,
            tg_id=user.tg_id,
        )
        return enabled_ids[0]

    async def activate_trial(self, user: User) -> Tuple[bool, str, Optional[datetime]]:
        """Activate the one-time trial period for a user."""
        if user.trial_used or await self.trial_repo.has_used(user.tg_id):
            return False, "Пробный период уже был использован для этого Telegram ID.", None

        now = datetime.utcnow()
        base = max(now, user.subscription_expires_at or now)
        expires_at = base + timedelta(days=settings.TRIAL_DAYS)

        try:
            async with XUIClient() as xui:
                inbound_id = await self._ensure_panel_client(xui, user)
                await xui.set_client_expiry(user.email, expires_at, enable=True)
        except XUIClientError as e:
            log.error(f"Failed to activate trial for {user.email}: {e}")
            return False, f"Не удалось активировать пробный период: {e}", None
        except Exception as e:  # pragma: no cover - defensive
            log.error(f"Unexpected trial activation error for {user.email}: {e}")
            return False, "Не удалось активировать пробный период. Попробуйте позже.", None

        await self.user_repo.mark_trial_used(user.id, expires_at, inbound_id)
        await self.trial_repo.mark_used(user.tg_id)
        await self.event_repo.create(
            title="🎁 Пробный период активирован",
            type="trial",
            text=f"Доступ открыт до {format_date(expires_at)}",
            tg_id=user.tg_id,
            user_id=user.id,
        )

        log.info(
            f"Trial activated: tg_id={user.tg_id}, email={user.email}, "
            f"expires_at={expires_at}"
        )
        return True, "Пробный период активирован!", expires_at

    async def activate_plan(
        self, user: User, days: int, paid: bool = True
    ) -> Tuple[bool, str, Optional[datetime]]:
        """Extend (or start) a subscription by ``days`` days."""
        if days <= 0:
            return False, "Некорректная длительность тарифа.", None

        now = datetime.utcnow()
        base = max(now, user.subscription_expires_at or now)
        expires_at = base + timedelta(days=days)

        try:
            async with XUIClient() as xui:
                inbound_id = await self._ensure_panel_client(xui, user)
                await xui.set_client_expiry(user.email, expires_at, enable=True)
        except XUIClientError as e:
            log.error(f"Failed to activate plan for {user.email}: {e}")
            return False, f"Не удалось обновить клиента в панели: {e}", None
        except Exception as e:  # pragma: no cover - defensive
            log.error(f"Unexpected plan activation error for {user.email}: {e}")
            return False, "Не удалось активировать подписку. Попробуйте позже.", None

        await self.user_repo.update_subscription(user.id, expires_at, inbound_id)
        if paid:
            await self.user_repo.update_last_payment(user.id, now)
        await self.event_repo.create(
            title="💳 Оплата подтверждена — подписка продлена",
            type="payment",
            text=(
                f"Тариф: {days} дней\n"
                f"Доступ до {format_datetime(expires_at)}"
            ),
            tg_id=user.tg_id,
            user_id=user.id,
        )

        log.info(
            f"Subscription updated: tg_id={user.tg_id}, email={user.email}, "
            f"days={days}, expires_at={expires_at}"
        )
        return True, "Подписка успешно продлена!", expires_at

    async def admin_extend(
        self, user: User, days: int
    ) -> Tuple[bool, str, Optional[datetime]]:
        """Extend a subscription manually from the admin user card.

        Unlike ``activate_plan`` this does not create a payment event and does
        not touch the last-payment timestamp — it is a manual adjustment.
        """
        if days <= 0:
            return False, "Некорректная длительность тарифа.", None

        now = datetime.utcnow()
        base = max(now, user.subscription_expires_at or now)
        expires_at = base + timedelta(days=days)

        try:
            async with XUIClient() as xui:
                inbound_id = await self._ensure_panel_client(xui, user)
                await xui.set_client_expiry(user.email, expires_at, enable=True)
        except XUIClientError as e:
            log.error(f"Admin extension failed for {user.email}: {e}")
            return False, f"Не удалось обновить клиента в панели: {e}", None
        except Exception as e:  # pragma: no cover - defensive
            log.error(f"Unexpected admin extension error for {user.email}: {e}")
            return False, "Не удалось продлить подписку. Попробуйте позже.", None

        await self.user_repo.update_subscription(user.id, expires_at, inbound_id)
        await self.event_repo.create(
            title="🔧 Подписка продлена администратором",
            type="approve",
            text=f"На {days} дн. · доступ до {format_datetime(expires_at)}",
            tg_id=user.tg_id,
            user_id=user.id,
        )
        log.info(
            f"Admin extended subscription: tg_id={user.tg_id}, days={days}, "
            f"expires_at={expires_at}"
        )
        return True, "Подписка продлена", expires_at

    async def admin_set_expiry(
        self, user: User, expires_at: datetime
    ) -> Tuple[bool, str, Optional[datetime]]:
        """Set subscription expiry to a specific UTC datetime (naive)."""
        if expires_at <= datetime.utcnow():
            return False, "Дата должна быть в будущем.", None

        try:
            async with XUIClient() as xui:
                inbound_id = await self._ensure_panel_client(xui, user)
                await xui.set_client_expiry(user.email, expires_at, enable=True)
        except XUIClientError as e:
            log.error(f"Admin set expiry failed for {user.email}: {e}")
            return False, f"Не удалось обновить клиента в панели: {e}", None
        except Exception as e:  # pragma: no cover - defensive
            log.error(f"Unexpected admin set expiry error for {user.email}: {e}")
            return False, "Не удалось обновить срок подписки. Попробуйте позже.", None

        await self.user_repo.update_subscription(user.id, expires_at, inbound_id)
        await self.event_repo.create(
            title="🔧 Срок подписки установлен администратором",
            type="approve",
            text=f"Доступ до {format_datetime(expires_at)}",
            tg_id=user.tg_id,
            user_id=user.id,
        )
        log.info(
            f"Admin set subscription expiry: tg_id={user.tg_id}, expires_at={expires_at}"
        )
        return True, "Срок подписки обновлён", expires_at

    async def deactivate_expired(self) -> List[User]:
        """Disable every client whose subscription has expired."""
        expired = await self.user_repo.get_expired(datetime.utcnow())
        if not expired:
            return []

        try:
            async with XUIClient() as xui:
                for user in expired:
                    try:
                        await xui.update_client_status(user.email, False)
                    except Exception as e:
                        log.error(
                            f"Failed to disable expired client {user.email}: {e}"
                        )
                    await self.user_repo.update_active_status(user.id, False)
                    await self.event_repo.create(
                        title="⏰ Срок подписки истёк — доступ отключён",
                        type="expire",
                        text="Продлите подписку, чтобы вернуть доступ",
                        tg_id=user.tg_id,
                        user_id=user.id,
                    )
                    log.info(
                        f"Expired subscription disabled: tg_id={user.tg_id}, "
                        f"email={user.email}"
                    )
        except Exception as e:  # pragma: no cover - panel unavailable
            log.error(f"Expiry check failed: {e}")

        # Reconcile clients deleted directly in 3x-ui panel
        try:
            removed = await self.sync_deleted_panel_clients()
            if removed:
                log.info(f"Removed {len(removed)} bot users deleted from 3x-ui panel")
        except Exception as e:
            log.error(f"Panel clients reconciliation failed: {e}")

        return expired

    async def sync_panel_subscriptions(self) -> Tuple[int, int]:
        """Sync expiry/is_active from 3x-ui for users linked to panel clients.

        Returns (updated, checked).
        """
        users = await self.user_repo.get_all()
        candidates = [u for u in users if u.panel_client_id is not None or u.email]
        if not candidates:
            return 0, 0

        try:
            async with XUIClient() as xui:
                clients = await xui.get_all_clients()
        except Exception as e:
            log.error(f"Failed to fetch panel clients for subscription sync: {e}")
            return 0, 0

        by_id = {}
        by_email = {}
        for c in (clients or []):
            cid = c.get("id")
            try:
                if cid is not None:
                    by_id[int(cid)] = c
            except (TypeError, ValueError):
                pass
            email = str(c.get("email") or "").strip().lower()
            if email:
                by_email[email] = c

        updated = 0
        checked = 0
        dirty = False
        for user in candidates:
            client = None
            if user.panel_client_id is not None:
                client = by_id.get(int(user.panel_client_id))
            if client is None and user.email:
                client = by_email.get(user.email.strip().lower())
            if not client:
                continue
            checked += 1
            expiry = from_panel_ms(client.get("expiryTime"))
            is_active = bool(client.get("enable"))
            panel_id = client.get("id")
            try:
                panel_id = int(panel_id) if panel_id is not None else user.panel_client_id
            except (TypeError, ValueError):
                panel_id = user.panel_client_id
            values = {}
            if user.subscription_expires_at != expiry:
                values["subscription_expires_at"] = expiry
            if user.is_active != is_active:
                values["is_active"] = is_active
            if panel_id != user.panel_client_id:
                values["panel_client_id"] = panel_id
            email = str(client.get("email") or "").strip()
            if email and user.email != email:
                values["email"] = email
            if not values:
                continue
            try:
                await self.user_repo.update_user_fields(user.id, commit=False, **values)
                updated += 1
                dirty = True
            except Exception as e:
                log.error(f"Failed to sync subscription for user {user.id}: {e}")

        if dirty:
            try:
                await self.session.commit()
            except Exception as e:
                await self.session.rollback()
                log.error(f"Failed to commit panel subscription sync: {e}")
                return 0, checked

        if updated:
            log.info(f"Synced subscriptions from 3x-ui: updated={updated}, checked={checked}")
        return updated, checked

    async def sync_deleted_panel_clients(self) -> List[User]:
        """Remove bot users whose clients were deleted in the 3x-ui panel.

        Applies to imported records and users linked to a panel client
        (panel_client_id set). If the corresponding client no longer exists
        in 3x-ui, the bot user record is deleted.
        """
        users = await self.user_repo.get_all()
        candidates = [u for u in users if u.is_imported or u.panel_client_id is not None]
        if not candidates:
            return []

        try:
            async with XUIClient() as xui:
                clients = await xui.get_all_clients()
        except Exception as e:
            log.error(f"Failed to fetch panel clients for reconciliation: {e}")
            return []

        panel_emails = {
            (c.get("email") or "").strip().lower()
            for c in (clients or [])
            if c.get("email")
        }
        panel_ids = set()
        for c in (clients or []):
            cid = c.get("id")
            try:
                if cid is not None:
                    panel_ids.add(int(cid))
            except (TypeError, ValueError):
                pass

        removed: List[User] = []
        for user in candidates:
            exists = False
            if user.panel_client_id is not None and user.panel_client_id in panel_ids:
                exists = True
            if not exists and user.email and user.email.strip().lower() in panel_emails:
                exists = True
            if exists:
                continue

            try:
                deleted = await self.user_repo.delete_user(user.id)
                if deleted:
                    removed.append(user)
                    log.info(
                        f"Deleted bot user missing in 3x-ui: id={user.id}, "
                        f"tg_id={user.tg_id}, email={user.email}, "
                        f"panel_client_id={user.panel_client_id}"
                    )
            except Exception as e:
                log.error(f"Failed to delete bot user {user.id} during reconciliation: {e}")

        return removed
