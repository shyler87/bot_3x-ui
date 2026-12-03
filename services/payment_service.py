"""Shared payment confirmation/rejection logic used by bot and web panel."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Optional

from sqlalchemy.ext.asyncio import AsyncSession

from core.logger import log
from database.repositories import EventRepository, PaymentGroupRepository, PaymentRepository, UserRepository
from services.subscription_service import SubscriptionService
from utils.formatters import format_expiry


@dataclass
class PaymentActionResult:
    ok: bool
    message: str
    payment: object = None
    payer: object = None
    recipient: object = None
    group: object = None
    expires_at: Optional[datetime] = None


class PaymentService:
    def __init__(self, session: AsyncSession):
        self.session = session
        self.payment_repo = PaymentRepository(session)
        self.user_repo = UserRepository(session)
        self.group_repo = PaymentGroupRepository(session)
        self.event_repo = EventRepository(session)
        self.sub_service = SubscriptionService(session)

    async def resolve_recipient(self, payer, recipient_user_id: Optional[int]) -> tuple[object, object | None, str | None]:
        if not recipient_user_id or recipient_user_id == payer.id:
            group = await self.group_repo.get_user_group(payer.id)
            return payer, group, None
        group = await self.group_repo.get_user_group(payer.id)
        if not group:
            return payer, None, "Плательщик не состоит в группе."
        member_ids = {u.id for _, u in await self.group_repo.list_members(group.id)}
        if recipient_user_id not in member_ids:
            return payer, group, "Получатель не состоит в группе плательщика."
        recipient = await self.user_repo.get_by_id(recipient_user_id)
        if not recipient:
            return payer, group, "Получатель не найден."
        if not recipient.is_approved:
            return recipient, group, "Получатель не одобрен."
        if recipient.subscription_expires_at is None and recipient.is_active:
            return recipient, group, "Нельзя оплатить безлимитную подписку."
        return recipient, group, None

    async def confirm(self, payment_id: int, admin_id: Optional[int]) -> PaymentActionResult:
        payment = await self.payment_repo.get_by_id(payment_id)
        if not payment:
            return PaymentActionResult(False, "Заявка не найдена.")
        if payment.status != "pending":
            return PaymentActionResult(False, f"Заявка уже обработана ({payment.status}).", payment=payment)

        payer = await self.user_repo.get_by_id(payment.user_id)
        if not payer:
            return PaymentActionResult(False, "Плательщик не найден.", payment=payment)

        recipient_id = payment.recipient_user_id or payment.user_id
        recipient = await self.user_repo.get_by_id(recipient_id)
        if not recipient:
            return PaymentActionResult(False, "Получатель не найден.", payment=payment, payer=payer)
        if recipient.subscription_expires_at is None and recipient.is_active:
            return PaymentActionResult(
                False,
                "Нельзя подтвердить оплату для безлимитной подписки.",
                payment=payment,
                payer=payer,
                recipient=recipient,
            )

        group = await self.group_repo.get_by_id(payment.group_id) if payment.group_id else await self.group_repo.get_user_group(payer.id)
        ok, message, expires_at = await self.sub_service.activate_plan(
            recipient, payment.plan_days, paid=True
        )
        if not ok:
            return PaymentActionResult(False, message, payment=payment, payer=payer, recipient=recipient, group=group)

        payment = await self.payment_repo.update_status(payment.id, "confirmed", admin_id)
        payer_text = f"Плательщик: {payer.full_name}"
        recipient_text = f"Получатель: {recipient.full_name}"
        await self.event_repo.create(
            title="💳 Оплата подтверждена",
            type="payment",
            text=(
                f"{recipient_text}\n"
                f"{payer_text}\n"
                f"Тариф: {payment.plan_title}\n"
                f"До: {format_expiry(expires_at)}"
            ),
            tg_id=payer.tg_id,
            user_id=payer.id,
        )
        if recipient.id != payer.id:
            await self.event_repo.create(
                title="🎁 Оплата получена за вас",
                type="payment",
                text=(
                    f"{payer_text}\n"
                    f"Тариф: {payment.plan_title}\n"
                    f"До: {format_expiry(expires_at)}"
                ),
                tg_id=recipient.tg_id,
                user_id=recipient.id,
            )
        log.info(
            f"Payment confirmed: payment_id={payment.id} payer={payer.id} recipient={recipient.id} admin={admin_id}"
        )
        return PaymentActionResult(
            True,
            "Оплата подтверждена, подписка активна",
            payment=payment,
            payer=payer,
            recipient=recipient,
            group=group,
            expires_at=expires_at,
        )

    async def reject(self, payment_id: int, admin_id: Optional[int], reason: str = "") -> PaymentActionResult:
        payment = await self.payment_repo.get_by_id(payment_id)
        if not payment:
            return PaymentActionResult(False, "Заявка не найдена.")
        if payment.status != "pending":
            return PaymentActionResult(False, f"Заявка уже обработана ({payment.status}).", payment=payment)
        payer = await self.user_repo.get_by_id(payment.user_id)
        recipient = await self.user_repo.get_by_id(payment.recipient_user_id or payment.user_id)
        group = await self.group_repo.get_by_id(payment.group_id) if payment.group_id else None
        payment = await self.payment_repo.update_status(payment.id, "rejected", admin_id, reject_reason=reason)
        return PaymentActionResult(True, "Оплата отклонена", payment=payment, payer=payer, recipient=recipient, group=group)
