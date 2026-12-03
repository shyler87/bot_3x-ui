"""Repository classes for database operations."""

from datetime import datetime, timedelta
from typing import Optional, List

from sqlalchemy import select, update, delete, func
from sqlalchemy.ext.asyncio import AsyncSession

from database.models import (
    User,
    AccessRequest,
    ActiveInbound,
    Payment,
    PaymentGroup,
    PaymentGroupMember,
    TrialUsage,
    Event,
    AppDevice,
    AppRefreshToken,
    ReminderSend,
)
from core.logger import log


class UserRepository:
    """Repository for User model operations."""
    
    def __init__(self, session: AsyncSession):
        self.session = session
    
    async def create(
        self,
        tg_id: int,
        username: Optional[str],
        full_name: str,
        uuid: str,
        email: str,
        protocol: str = "VLESS"
    ) -> User:
        """Create a new user."""
        user = User(
            tg_id=tg_id,
            username=username,
            full_name=full_name,
            uuid=uuid,
            email=email,
            protocol=protocol
        )
        self.session.add(user)
        await self.session.commit()
        await self.session.refresh(user)
        log.info(f"Created user: tg_id={tg_id}, email={email}")
        return user
    
    async def get_by_tg_id(self, tg_id: int) -> Optional[User]:
        """Get user by Telegram ID."""
        result = await self.session.execute(
            select(User).where(User.tg_id == tg_id)
        )
        return result.scalar_one_or_none()
    
    async def get_by_id(self, user_id: int) -> Optional[User]:
        """Get user by ID."""
        result = await self.session.execute(
            select(User).where(User.id == user_id)
        )
        return result.scalar_one_or_none()
    
    async def get_by_email(self, email: str) -> Optional[User]:
        """Get user by email."""
        result = await self.session.execute(
            select(User).where(User.email == email)
        )
        return result.scalar_one_or_none()

    async def get_by_panel_client_id(self, panel_client_id: int) -> Optional[User]:
        """Get user by 3x-ui panel client ID."""
        result = await self.session.execute(
            select(User).where(User.panel_client_id == panel_client_id)
        )
        return result.scalar_one_or_none()

    async def update_user_fields(
        self, user_id: int, *, commit: bool = True, **values
    ) -> Optional[User]:
        """Update arbitrary user fields."""
        if not values:
            return await self.get_by_id(user_id)
        values["updated_at"] = datetime.utcnow()
        await self.session.execute(
            update(User).where(User.id == user_id).values(**values)
        )
        if commit:
            await self.session.commit()
            return await self.get_by_id(user_id)
        await self.session.flush()
        return None
    
    async def get_all(self) -> List[User]:
        """Get all users."""
        result = await self.session.execute(select(User))
        return list(result.scalars().all())
    
    async def get_approved_users(self) -> List[User]:
        """Get all approved users."""
        result = await self.session.execute(
            select(User).where(User.is_approved == True)
        )
        return list(result.scalars().all())
    
    async def update_approval_status(self, user_id: int, is_approved: bool, inbound_id: Optional[int] = None) -> Optional[User]:
        """Update user approval status."""
        values = {"is_approved": is_approved, "updated_at": datetime.utcnow()}
        if inbound_id is not None:
            values["inbound_id"] = inbound_id
        
        await self.session.execute(
            update(User)
            .where(User.id == user_id)
            .values(**values)
        )
        await self.session.commit()
        log.info(f"Updated approval status for user_id={user_id}: is_approved={is_approved}, inbound_id={inbound_id}")
        return await self.get_by_id(user_id)
    
    async def update_active_status(self, user_id: int, is_active: bool) -> Optional[User]:
        """Update user active status."""
        await self.session.execute(
            update(User)
            .where(User.id == user_id)
            .values(is_active=is_active, updated_at=datetime.utcnow())
        )
        await self.session.commit()
        log.info(f"Updated active status for user_id={user_id}: is_active={is_active}")
        return await self.get_by_id(user_id)
    
    async def update_subscription(
        self,
        user_id: int,
        expires_at: datetime,
        inbound_id: Optional[int] = None,
        is_active: bool = True,
    ) -> Optional[User]:
        """Set subscription expiry and make the user active."""
        values = {
            "subscription_expires_at": expires_at,
            "is_active": is_active,
            "is_approved": True,
            "updated_at": datetime.utcnow(),
        }
        if inbound_id is not None:
            values["inbound_id"] = inbound_id

        await self.session.execute(
            update(User).where(User.id == user_id).values(**values)
        )
        await self.session.commit()
        log.info(
            f"Updated subscription for user_id={user_id}: "
            f"expires_at={expires_at}, is_active={is_active}"
        )
        return await self.get_by_id(user_id)

    async def mark_trial_used(
        self,
        user_id: int,
        expires_at: datetime,
        inbound_id: Optional[int] = None,
    ) -> Optional[User]:
        """Mark the trial as used and activate the subscription."""
        values = {
            "trial_used": True,
            "trial_used_at": datetime.utcnow(),
            "subscription_expires_at": expires_at,
            "is_active": True,
            "is_approved": True,
            "updated_at": datetime.utcnow(),
        }
        if inbound_id is not None:
            values["inbound_id"] = inbound_id

        await self.session.execute(
            update(User).where(User.id == user_id).values(**values)
        )
        await self.session.commit()
        log.info(
            f"Trial activated for user_id={user_id}: expires_at={expires_at}"
        )
        return await self.get_by_id(user_id)

    async def reset_trial(self, user_id: int) -> Optional[User]:
        """Clear the trial flag so the trial can be granted again."""
        await self.session.execute(
            update(User)
            .where(User.id == user_id)
            .values(
                trial_used=False,
                trial_used_at=None,
                updated_at=datetime.utcnow(),
            )
        )
        await self.session.commit()
        log.info(f"Trial flag reset for user_id={user_id}")
        return await self.get_by_id(user_id)

    async def update_last_payment(self, user_id: int, paid_at: datetime) -> None:
        """Remember the last successful payment timestamp."""
        await self.session.execute(
            update(User)
            .where(User.id == user_id)
            .values(last_payment_at=paid_at, updated_at=datetime.utcnow())
        )
        await self.session.commit()

    async def get_expired(self, now: Optional[datetime] = None) -> List[User]:
        """Get active users whose subscription has expired."""
        now = now or datetime.utcnow()
        result = await self.session.execute(
            select(User).where(
                User.subscription_expires_at.is_not(None),
                User.subscription_expires_at < now,
                User.is_active == True,
            )
        )
        return list(result.scalars().all())

    async def get_with_expiry_soon(
        self, now: datetime, max_days: int
    ) -> List[User]:
        """Get approved active users expiring within ``max_days``."""
        upper = now + timedelta(days=max_days)
        result = await self.session.execute(
            select(User).where(
                User.is_approved == True,
                User.is_active == True,
                User.tg_id > 0,
                User.subscription_expires_at.is_not(None),
                User.subscription_expires_at > now,
                User.subscription_expires_at <= upper,
            )
        )
        return list(result.scalars().all())

    async def get_all_with_telegram(self) -> List[User]:
        """All users with a real (positive) Telegram ID, for broadcasts."""
        result = await self.session.execute(
            select(User).where(User.tg_id > 0).order_by(User.id)
        )
        return list(result.scalars().all())

    async def create_imported(
        self,
        tg_id: int,
        full_name: str,
        uuid: str,
        email: str,
        protocol: str,
        inbound_id: Optional[int],
        is_active: bool,
        subscription_expires_at: Optional[datetime],
        panel_client_id: Optional[int] = None,
        is_imported: bool = True,
    ) -> User:
        """Create a service user imported from the 3x-ui panel."""
        user = User(
            tg_id=tg_id,
            username=None,
            full_name=full_name,
            uuid=uuid,
            email=email,
            protocol=protocol,
            inbound_id=inbound_id,
            is_active=is_active,
            is_approved=True,
            trial_used=True,
            is_imported=is_imported,
            panel_client_id=panel_client_id,
            subscription_expires_at=subscription_expires_at,
        )
        self.session.add(user)
        await self.session.commit()
        await self.session.refresh(user)
        log.info(f"Imported client from panel: email={email}, tg_id={tg_id}")
        return user

    async def update_imported(
        self,
        user: User,
        email: Optional[str] = None,
        tg_id: Optional[int] = None,
        uuid: Optional[str] = None,
        inbound_id: Optional[int] = None,
        is_active: Optional[bool] = None,
        subscription_expires_at: Optional[datetime] = None,
        panel_client_id: Optional[int] = None,
        protocol: Optional[str] = None,
        is_imported: Optional[bool] = None,
        is_approved: Optional[bool] = None,
        trial_used: Optional[bool] = None,
    ) -> User:
        """Refresh metadata of an imported client from the panel."""
        values = {"updated_at": datetime.utcnow()}
        if email:
            values["email"] = email
        if tg_id is not None:
            values["tg_id"] = tg_id
        if is_imported is not None:
            values["is_imported"] = is_imported
        else:
            values["is_imported"] = True
        if is_approved is not None:
            values["is_approved"] = is_approved
        if trial_used is not None:
            values["trial_used"] = trial_used
        if uuid:
            values["uuid"] = uuid
        if inbound_id is not None:
            values["inbound_id"] = inbound_id
        if is_active is not None:
            values["is_active"] = is_active
        if subscription_expires_at is not None:
            values["subscription_expires_at"] = subscription_expires_at
        if panel_client_id is not None:
            values["panel_client_id"] = panel_client_id
        if protocol:
            values["protocol"] = protocol

        await self.session.execute(
            update(User).where(User.id == user.id).values(**values)
        )
        await self.session.commit()
        return await self.get_by_id(user.id)

    async def delete_user(self, user_id: int) -> bool:
        """Delete user and dependent rows that must not block account removal."""
        user = await self.get_by_id(user_id)
        if not user:
            return False

        # FK enforcement is enabled in SQLite; clean up dependent rows that
        # should not prevent deleting a bot user. Keep Event.user_id as audit
        # history (nullable, no FK) and detach it from the removed user.
        await self.session.execute(
            update(Payment)
            .where(Payment.recipient_user_id == user_id)
            .values(recipient_user_id=None, group_id=None)
        )
        await self.session.execute(
            update(Event).where(Event.user_id == user_id).values(user_id=None)
        )
        await self.session.execute(delete(AccessRequest).where(AccessRequest.user_id == user_id))
        await self.session.execute(delete(PaymentGroupMember).where(PaymentGroupMember.user_id == user_id))
        await self.session.execute(delete(ReminderSend).where(ReminderSend.user_id == user_id))
        await self.session.execute(delete(AppDevice).where(AppDevice.user_id == user_id))
        await self.session.execute(delete(AppRefreshToken).where(AppRefreshToken.user_id == user_id))
        await self.session.execute(delete(Payment).where(Payment.user_id == user_id))

        result = await self.session.execute(delete(User).where(User.id == user_id))
        await self.session.commit()
        deleted = result.rowcount > 0
        if deleted:
            log.info(f"Deleted user_id={user_id}")
        return deleted


class AccessRequestRepository:
    """Repository for AccessRequest model operations."""
    
    def __init__(self, session: AsyncSession):
        self.session = session
    
    async def create(self, user_id: int) -> AccessRequest:
        """Create a new access request."""
        access_request = AccessRequest(
            user_id=user_id,
            status="pending"
        )
        self.session.add(access_request)
        await self.session.commit()
        await self.session.refresh(access_request)
        log.info(f"Created access request for user_id={user_id}")
        return access_request
    
    async def get_by_id(self, request_id: int) -> Optional[AccessRequest]:
        """Get access request by ID."""
        result = await self.session.execute(
            select(AccessRequest).where(AccessRequest.id == request_id)
        )
        return result.scalar_one_or_none()
    
    async def get_pending_requests(self) -> List[AccessRequest]:
        """Get all pending access requests."""
        result = await self.session.execute(
            select(AccessRequest).where(AccessRequest.status == "pending")
        )
        return list(result.scalars().all())
    
    async def update_status(
        self,
        request_id: int,
        status: str,
        admin_id: Optional[int] = None
    ) -> Optional[AccessRequest]:
        """Update access request status."""
        await self.session.execute(
            update(AccessRequest)
            .where(AccessRequest.id == request_id)
            .values(
                status=status,
                admin_id=admin_id,
                processed_at=datetime.utcnow()
            )
        )
        await self.session.commit()
        log.info(f"Updated access request {request_id}: status={status}, admin_id={admin_id}")
        return await self.get_by_id(request_id)


class ActiveInboundRepository:
    """Repository for ActiveInbound model operations."""
    
    def __init__(self, session: AsyncSession):
        self.session = session
    
    async def create_or_update(
        self,
        inbound_id: int,
        remark: str,
        protocol: str,
        port: int,
        is_enabled: bool = True
    ) -> ActiveInbound:
        """Create or update active inbound."""
        # Check if exists
        result = await self.session.execute(
            select(ActiveInbound).where(ActiveInbound.inbound_id == inbound_id)
        )
        existing = result.scalar_one_or_none()
        
        if existing:
            # Update
            await self.session.execute(
                update(ActiveInbound)
                .where(ActiveInbound.inbound_id == inbound_id)
                .values(
                    remark=remark,
                    protocol=protocol,
                    port=port,
                    is_enabled=is_enabled
                )
            )
            await self.session.commit()
            log.info(f"Updated active inbound: inbound_id={inbound_id}")
            return await self.get_by_inbound_id(inbound_id)
        else:
            # Create
            inbound = ActiveInbound(
                inbound_id=inbound_id,
                remark=remark,
                protocol=protocol,
                port=port,
                is_enabled=is_enabled
            )
            self.session.add(inbound)
            await self.session.commit()
            await self.session.refresh(inbound)
            log.info(f"Created active inbound: inbound_id={inbound_id}, remark={remark}")
            return inbound
    
    async def get_by_inbound_id(self, inbound_id: int) -> Optional[ActiveInbound]:
        """Get active inbound by inbound ID."""
        result = await self.session.execute(
            select(ActiveInbound).where(ActiveInbound.inbound_id == inbound_id)
        )
        return result.scalar_one_or_none()
    
    async def get_all(self) -> List[ActiveInbound]:
        """Get all active inbounds."""
        result = await self.session.execute(select(ActiveInbound))
        return list(result.scalars().all())
    
    async def get_enabled(self) -> List[ActiveInbound]:
        """Get all enabled active inbounds."""
        result = await self.session.execute(
            select(ActiveInbound).where(ActiveInbound.is_enabled == True)
        )
        return list(result.scalars().all())
    
    async def toggle_enabled(self, inbound_id: int, is_enabled: bool) -> Optional[ActiveInbound]:
        """Toggle inbound enabled status."""
        await self.session.execute(
            update(ActiveInbound)
            .where(ActiveInbound.inbound_id == inbound_id)
            .values(is_enabled=is_enabled)
        )
        await self.session.commit()
        log.info(f"Toggled inbound {inbound_id}: is_enabled={is_enabled}")
        return await self.get_by_inbound_id(inbound_id)
    
    async def delete_by_inbound_id(self, inbound_id: int) -> bool:
        """Delete active inbound by inbound ID."""
        result = await self.session.execute(
            delete(ActiveInbound).where(ActiveInbound.inbound_id == inbound_id)
        )
        await self.session.commit()
        deleted = result.rowcount > 0
        if deleted:
            log.info(f"Deleted active inbound: inbound_id={inbound_id}")
        return deleted


class PaymentRepository:
    """Repository for Payment model operations."""

    def __init__(self, session: AsyncSession):
        self.session = session

    async def create(
        self,
        user_id: int,
        plan_code: str,
        plan_title: str,
        plan_days: int,
        amount: float,
        kind: str = "purchase",
        recipient_user_id: Optional[int] = None,
        group_id: Optional[int] = None,
    ) -> Payment:
        """Create a pending payment request."""
        payment = Payment(
            user_id=user_id,
            recipient_user_id=recipient_user_id or user_id,
            group_id=group_id,
            plan_code=plan_code,
            plan_title=plan_title,
            plan_days=plan_days,
            amount=amount,
            kind=kind,
            status="pending",
        )
        self.session.add(payment)
        await self.session.commit()
        await self.session.refresh(payment)
        log.info(
            f"Created payment request: user_id={user_id}, "
            f"plan={plan_title}, amount={amount}"
        )
        return payment

    async def get_by_id(self, payment_id: int) -> Optional[Payment]:
        """Get a payment request by ID."""
        result = await self.session.execute(
            select(Payment).where(Payment.id == payment_id)
        )
        return result.scalar_one_or_none()

    async def get_pending(self) -> List[Payment]:
        """Get all payment requests waiting for confirmation."""
        result = await self.session.execute(
            select(Payment)
            .where(Payment.status == "pending")
            .order_by(Payment.created_at.asc())
        )
        return list(result.scalars().all())

    async def get_pending_by_user(self, user_id: int) -> Optional[Payment]:
        """Get the latest pending payment for a user."""
        result = await self.session.execute(
            select(Payment)
            .where(Payment.user_id == user_id, Payment.status == "pending")
            .order_by(Payment.created_at.desc())
        )
        return result.scalars().first()

    async def get_by_user(self, user_id: int) -> List[Payment]:
        """Get payment history for a user."""
        result = await self.session.execute(
            select(Payment)
            .where(Payment.user_id == user_id)
            .order_by(Payment.created_at.desc())
        )
        return list(result.scalars().all())

    async def get_by_status(self, status: str, limit: int = 200) -> List[Payment]:
        """Get payments for the admin history tabs ("all" means every status)."""
        stmt = select(Payment)
        if status and status != "all":
            stmt = stmt.where(Payment.status == status)
        stmt = (
            stmt.order_by(Payment.created_at.desc(), Payment.id.desc())
            .limit(limit)
        )
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def status_counts(self) -> dict:
        """Number of payments in each status, plus the total."""
        result = await self.session.execute(
            select(Payment.status, func.count(Payment.id)).group_by(Payment.status)
        )
        counts = {row[0]: int(row[1]) for row in result.all()}
        counts["all"] = sum(counts.values())
        return counts

    async def set_proof_message_id(
        self, payment_id: int, message_id: Optional[int]
    ) -> None:
        """Remember where the forwarded proof message can be opened."""
        if not message_id:
            return
        await self.session.execute(
            update(Payment)
            .where(Payment.id == payment_id)
            .values(proof_message_id=int(message_id))
        )
        await self.session.commit()

    async def update_status(
        self,
        payment_id: int,
        status: str,
        admin_id: Optional[int] = None,
        reject_reason: Optional[str] = None,
    ) -> Optional[Payment]:
        """Confirm or reject a payment request."""
        values = {
            "status": status,
            "admin_id": admin_id,
            "processed_at": datetime.utcnow(),
        }
        if reject_reason is not None:
            values["reject_reason"] = reject_reason.strip() or None
        await self.session.execute(
            update(Payment)
            .where(Payment.id == payment_id)
            .values(**values)
        )
        await self.session.commit()
        log.info(
            f"Updated payment {payment_id}: status={status}, admin_id={admin_id}"
        )
        return await self.get_by_id(payment_id)


class PaymentGroupRepository:
    """Repository for payment groups and their members."""

    def __init__(self, session: AsyncSession):
        self.session = session

    async def get_all(self, include_deleted: bool = False) -> List[PaymentGroup]:
        stmt = select(PaymentGroup)
        if not include_deleted:
            stmt = stmt.where(PaymentGroup.sync_status != "deleted")
        stmt = stmt.order_by(func.lower(PaymentGroup.name))
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def get_by_id(self, group_id: int) -> Optional[PaymentGroup]:
        result = await self.session.execute(
            select(PaymentGroup).where(PaymentGroup.id == group_id)
        )
        return result.scalar_one_or_none()

    async def get_by_name(self, name: str) -> Optional[PaymentGroup]:
        name = (name or "").strip()
        if not name:
            return None
        # Exact match first (handles Cyrillic where SQLite lower() is ASCII-only).
        result = await self.session.execute(
            select(PaymentGroup).where(PaymentGroup.name == name)
        )
        row = result.scalar_one_or_none()
        if row:
            return row
        # Fallback: case-insensitive for ASCII names; also SQL lower() on both sides.
        result = await self.session.execute(
            select(PaymentGroup).where(func.lower(PaymentGroup.name) == func.lower(name))
        )
        row = result.scalar_one_or_none()
        if row:
            return row
        # Final fallback for legacy/collation edge cases.
        rows = (await self.session.execute(select(PaymentGroup))).scalars().all()
        needle = name.casefold()
        for g in rows:
            if (g.name or "").casefold() == needle:
                return g
        return None

    async def create(
        self, name: str, xui_group_name: Optional[str] = None, commit: bool = True
    ) -> PaymentGroup:
        group = PaymentGroup(
            name=name.strip(),
            xui_group_name=xui_group_name or name.strip(),
            is_active=True,
            sync_status="pending_push",
        )
        self.session.add(group)
        if commit:
            await self.session.commit()
            await self.session.refresh(group)
        else:
            await self.session.flush()
        return group

    async def update(self, group_id: int, commit: bool = True, **values) -> Optional[PaymentGroup]:
        if not values:
            return await self.get_by_id(group_id)
        values["updated_at"] = datetime.utcnow()
        await self.session.execute(
            update(PaymentGroup).where(PaymentGroup.id == group_id).values(**values)
        )
        if commit:
            await self.session.commit()
            return await self.get_by_id(group_id)
        await self.session.flush()
        return await self.get_by_id(group_id)

    async def has_payments(self, group_id: int) -> bool:
        result = await self.session.execute(
            select(Payment.id).where(Payment.group_id == group_id).limit(1)
        )
        return result.first() is not None

    async def delete(self, group_id: int) -> bool:
        result = await self.session.execute(
            delete(PaymentGroup).where(PaymentGroup.id == group_id)
        )
        await self.session.commit()
        return result.rowcount > 0

    async def clear_members(self, group_id: int) -> int:
        result = await self.session.execute(
            delete(PaymentGroupMember).where(PaymentGroupMember.group_id == group_id)
        )
        await self.session.commit()
        return result.rowcount or 0

    async def list_members(self, group_id: int) -> List[tuple[PaymentGroupMember, User]]:
        result = await self.session.execute(
            select(PaymentGroupMember, User)
            .join(User, User.id == PaymentGroupMember.user_id)
            .where(PaymentGroupMember.group_id == group_id)
            .order_by(func.lower(User.full_name))
        )
        return list(result.all())

    async def get_user_group(self, user_id: int) -> Optional[PaymentGroup]:
        result = await self.session.execute(
            select(PaymentGroup)
            .join(PaymentGroupMember, PaymentGroupMember.group_id == PaymentGroup.id)
            .where(PaymentGroupMember.user_id == user_id)
        )
        return result.scalar_one_or_none()

    async def get_user_membership(self, user_id: int) -> Optional[PaymentGroupMember]:
        result = await self.session.execute(
            select(PaymentGroupMember).where(PaymentGroupMember.user_id == user_id)
        )
        return result.scalar_one_or_none()

    async def add_member(
        self, group_id: int, user_id: int, panel_client_id: Optional[int] = None
    ) -> PaymentGroupMember:
        existing = await self.get_user_membership(user_id)
        if existing and existing.group_id == group_id:
            if panel_client_id and existing.panel_client_id != panel_client_id:
                existing.panel_client_id = panel_client_id
                await self.session.commit()
                await self.session.refresh(existing)
            return existing
        if existing:
            await self.session.execute(
                delete(PaymentGroupMember).where(PaymentGroupMember.id == existing.id)
            )
        member = PaymentGroupMember(
            group_id=group_id,
            user_id=user_id,
            panel_client_id=panel_client_id,
        )
        self.session.add(member)
        await self.session.commit()
        await self.session.refresh(member)
        return member

    async def remove_member(self, group_id: int, user_id: int) -> bool:
        result = await self.session.execute(
            delete(PaymentGroupMember).where(
                PaymentGroupMember.group_id == group_id,
                PaymentGroupMember.user_id == user_id,
            )
        )
        await self.session.commit()
        return result.rowcount > 0

    async def set_members(
        self, group_id: int, members: List[tuple[int, Optional[int]]], commit: bool = True
    ) -> None:
        # One user can belong to only one group; remove stale memberships first.
        user_ids = [int(uid) for uid, _ in members]
        await self.session.execute(
            delete(PaymentGroupMember).where(PaymentGroupMember.group_id == group_id)
        )
        if user_ids:
            await self.session.execute(
                delete(PaymentGroupMember).where(
                    PaymentGroupMember.user_id.in_(user_ids),
                    PaymentGroupMember.group_id != group_id,
                )
            )
        for user_id, panel_client_id in members:
            self.session.add(
                PaymentGroupMember(
                    group_id=group_id,
                    user_id=int(user_id),
                    panel_client_id=panel_client_id,
                )
            )
        if commit:
            await self.session.commit()
        else:
            await self.session.flush()


class TrialUsageRepository:
    """Repository remembering which Telegram IDs used the trial."""

    def __init__(self, session: AsyncSession):
        self.session = session

    async def has_used(self, tg_id: int) -> bool:
        """Return True if the Telegram ID already had a trial."""
        result = await self.session.execute(
            select(TrialUsage).where(TrialUsage.tg_id == tg_id)
        )
        return result.scalar_one_or_none() is not None

    async def mark_used(self, tg_id: int) -> TrialUsage:
        """Permanently remember that the Telegram ID used the trial."""
        existing = await self.session.execute(
            select(TrialUsage).where(TrialUsage.tg_id == tg_id)
        )
        usage = existing.scalar_one_or_none()
        if usage:
            return usage

        usage = TrialUsage(tg_id=tg_id)
        self.session.add(usage)
        await self.session.commit()
        await self.session.refresh(usage)
        log.info(f"Trial usage recorded for tg_id={tg_id}")
        return usage

    async def delete(self, tg_id: int) -> bool:
        """Forget that a Telegram ID already used the trial."""
        deleted = await self.session.execute(
            delete(TrialUsage).where(TrialUsage.tg_id == tg_id)
        )
        await self.session.commit()
        removed = bool(deleted.rowcount)
        if removed:
            log.info(f"Trial usage record removed for tg_id={tg_id}")
        return removed


class EventRepository:
    """Repository for the web-panel notification feed.

    Notifications are split into a short "latest" feed (``FEED_LIMIT`` items)
    and a history (``HISTORY_LIMIT`` items). Only ``FEED_LIMIT + HISTORY_LIMIT``
    events are kept per user; older ones are trimmed on every insert.
    """

    FEED_LIMIT = 3
    HISTORY_LIMIT = 20

    def __init__(self, session: AsyncSession):
        self.session = session

    async def create(
        self,
        title: str,
        type: str = "info",
        text: Optional[str] = None,
        tg_id: Optional[int] = None,
        user_id: Optional[int] = None,
    ) -> Event:
        """Create a new notification event and trim the user's old history."""
        event = Event(
            title=title,
            type=type,
            text=text,
            tg_id=tg_id,
            user_id=user_id,
        )
        self.session.add(event)
        await self.session.commit()
        await self.session.refresh(event)
        if tg_id is not None:
            await self._trim(tg_id, self.FEED_LIMIT + self.HISTORY_LIMIT)
        log.info(f"Event created: [{type}] {title}")
        return event

    async def _trim(self, tg_id: int, keep: int) -> int:
        """Delete all but the newest ``keep`` events of a single user."""
        result = await self.session.execute(
            select(Event.id)
            .where(Event.tg_id == tg_id)
            .order_by(Event.created_at.desc(), Event.id.desc())
            .offset(keep)
        )
        stale_ids = [row[0] for row in result.all()]
        if not stale_ids:
            return 0
        deleted = await self.session.execute(
            delete(Event).where(Event.id.in_(stale_ids))
        )
        await self.session.commit()
        return deleted.rowcount or 0

    async def get_all(self, limit: int = 50) -> List[Event]:
        """Latest events (admin feed)."""
        result = await self.session.execute(
            select(Event)
            .order_by(Event.created_at.desc(), Event.id.desc())
            .limit(limit)
        )
        return list(result.scalars().all())

    async def get_for_user(self, tg_id: int, limit: int = 3) -> List[Event]:
        """Latest events of a single user."""
        result = await self.session.execute(
            select(Event)
            .where(Event.tg_id == tg_id)
            .order_by(Event.created_at.desc(), Event.id.desc())
            .limit(limit)
        )
        return list(result.scalars().all())

    async def get_by_user_id(self, user_id: int, limit: int = 10) -> List[Event]:
        """Recent events linked to one bot user (admin user card)."""
        result = await self.session.execute(
            select(Event)
            .where(Event.user_id == user_id)
            .order_by(Event.created_at.desc(), Event.id.desc())
            .limit(limit)
        )
        return list(result.scalars().all())

    async def get_history(
        self,
        tg_id: Optional[int] = None,
        limit: int = HISTORY_LIMIT,
        offset: int = FEED_LIMIT,
    ) -> List[Event]:
        """Events older than the latest feed, newest first.

        With ``tg_id=None`` the history is global (admin view).
        """
        stmt = select(Event)
        if tg_id is not None:
            stmt = stmt.where(Event.tg_id == tg_id)
        stmt = (
            stmt.order_by(Event.created_at.desc(), Event.id.desc())
            .offset(offset)
            .limit(limit)
        )
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def history_count(
        self, tg_id: Optional[int] = None, feed_limit: int = FEED_LIMIT
    ) -> int:
        """Number of events that live in the history (beyond the feed)."""
        stmt = select(func.count(Event.id))
        if tg_id is not None:
            stmt = stmt.where(Event.tg_id == tg_id)
        total = (await self.session.execute(stmt)).scalar() or 0
        return max(0, int(total) - feed_limit)

    async def clear_history(
        self, tg_id: Optional[int] = None, keep: int = 0
    ) -> int:
        """Delete events, keeping the newest ``keep`` items (0 clears all)."""
        stmt = select(Event.id)
        if tg_id is not None:
            stmt = stmt.where(Event.tg_id == tg_id)
        stmt = (
            stmt.order_by(Event.created_at.desc(), Event.id.desc()).limit(keep)
        )
        keep_ids = [row[0] for row in (await self.session.execute(stmt)).all()]

        del_stmt = delete(Event)
        if tg_id is not None:
            del_stmt = del_stmt.where(Event.tg_id == tg_id)
        if keep_ids:
            del_stmt = del_stmt.where(Event.id.notin_(keep_ids))
        result = await self.session.execute(del_stmt)
        await self.session.commit()
        log.info(
            f"History cleared (tg_id={tg_id}, keep={keep}): "
            f"{result.rowcount or 0} events removed"
        )
        return result.rowcount or 0

    async def unread_count(self, tg_id: Optional[int] = None) -> int:
        """Number of unread events (all, or for one user)."""
        stmt = select(Event).where(Event.is_read == False)
        if tg_id is not None:
            stmt = stmt.where(Event.tg_id == tg_id)
        result = await self.session.execute(stmt)
        return len(list(result.scalars().all()))

    async def mark_all_read(self, tg_id: Optional[int] = None) -> int:
        """Mark events as read (all, or for one user)."""
        stmt = update(Event).where(Event.is_read == False).values(is_read=True)
        if tg_id is not None:
            stmt = stmt.where(Event.tg_id == tg_id)
        result = await self.session.execute(stmt)
        await self.session.commit()
        return result.rowcount or 0

class AppDeviceRepository:
    """Device (HWID) bindings for the Android app."""

    def __init__(self, session: AsyncSession):
        self.session = session

    async def get_active(self, user_id: int) -> Optional[AppDevice]:
        """Return the one active device of a user."""
        result = await self.session.execute(
            select(AppDevice).where(
                AppDevice.user_id == user_id,
                AppDevice.is_active == True,
            )
        )
        return result.scalars().first()

    async def get_by_hwid(self, user_id: int, hwid: str) -> Optional[AppDevice]:
        """Return any (including revoked) binding of this HWID."""
        result = await self.session.execute(
            select(AppDevice).where(
                AppDevice.user_id == user_id,
                AppDevice.hwid == hwid,
            )
        )
        return result.scalar_one_or_none()

    async def bind(
        self,
        user_id: int,
        hwid: str,
        platform: Optional[str] = None,
        device_name: Optional[str] = None,
        last_ip: Optional[str] = None,
    ) -> AppDevice:
        """Bind a device, reusing an existing row when the HWID is known."""
        device = await self.get_by_hwid(user_id, hwid)
        now = datetime.utcnow()
        if device:
            device.is_active = True
            device.revoked_at = None
            device.platform = platform or device.platform
            device.device_name = device_name or device.device_name
            device.last_ip = last_ip or device.last_ip
            device.last_seen_at = now
        else:
            device = AppDevice(
                user_id=user_id,
                hwid=hwid,
                platform=platform,
                device_name=device_name,
                is_active=True,
                last_ip=last_ip,
                last_seen_at=now,
            )
            self.session.add(device)
        await self.session.commit()
        await self.session.refresh(device)
        log.info(f"Device bound: user_id={user_id}, hwid={hwid[:8]}...")
        return device

    async def touch(self, device_id: int, last_ip: Optional[str] = None) -> None:
        """Update last-seen timestamp/IP of an active device."""
        values = {"last_seen_at": datetime.utcnow()}
        if last_ip:
            values["last_ip"] = last_ip
        await self.session.execute(
            update(AppDevice).where(AppDevice.id == device_id).values(**values)
        )
        await self.session.commit()

    async def deactivate_all(self, user_id: int) -> int:
        """Revoke every device of a user (admin action)."""
        result = await self.session.execute(
            update(AppDevice)
            .where(AppDevice.user_id == user_id, AppDevice.is_active == True)
            .values(is_active=False, revoked_at=datetime.utcnow())
        )
        await self.session.commit()
        log.info(
            f"Devices revoked: user_id={user_id}, count={result.rowcount or 0}"
        )
        return result.rowcount or 0


class AppRefreshTokenRepository:
    """Storage for hashed refresh tokens of the Android app."""

    def __init__(self, session: AsyncSession):
        self.session = session

    async def create(
        self,
        user_id: int,
        token_hash: str,
        hwid: str,
        expires_at: datetime,
    ) -> AppRefreshToken:
        row = AppRefreshToken(
            user_id=user_id,
            token_hash=token_hash,
            hwid=hwid,
            expires_at=expires_at,
        )
        self.session.add(row)
        await self.session.commit()
        await self.session.refresh(row)
        return row

    async def get_by_hash(self, token_hash: str) -> Optional[AppRefreshToken]:
        result = await self.session.execute(
            select(AppRefreshToken).where(
                AppRefreshToken.token_hash == token_hash
            )
        )
        return result.scalar_one_or_none()

    async def mark_used(self, token_id: int, revoked: bool = True) -> None:
        values = {"last_used_at": datetime.utcnow()}
        if revoked:
            values["revoked_at"] = datetime.utcnow()
        await self.session.execute(
            update(AppRefreshToken)
            .where(AppRefreshToken.id == token_id)
            .values(**values)
        )
        await self.session.commit()

    async def revoke_all(self, user_id: int) -> int:
        result = await self.session.execute(
            update(AppRefreshToken)
            .where(
                AppRefreshToken.user_id == user_id,
                AppRefreshToken.revoked_at.is_(None),
            )
            .values(revoked_at=datetime.utcnow())
        )
        await self.session.commit()
        return result.rowcount or 0

    async def prune(self, keep_days: int = 30) -> int:
        """Delete tokens that expired more than ``keep_days`` ago."""
        cutoff = datetime.utcnow() - timedelta(days=keep_days)
        result = await self.session.execute(
            delete(AppRefreshToken).where(AppRefreshToken.expires_at < cutoff)
        )
        await self.session.commit()
        return result.rowcount or 0


class ReminderRepository:
    """One-time guard for bot reminders and broadcasts."""

    def __init__(self, session: AsyncSession):
        self.session = session

    async def is_sent(self, user_id: int, kind: str, expiry_at: datetime) -> bool:
        result = await self.session.execute(
            select(ReminderSend.id).where(
                ReminderSend.user_id == user_id,
                ReminderSend.kind == kind,
                ReminderSend.expiry_at == expiry_at,
            )
        )
        return result.first() is not None

    async def mark_sent(
        self, user_id: int, tg_id: int, kind: str, expiry_at: datetime
    ) -> bool:
        """Record a successful send. Returns False if already recorded."""
        if await self.is_sent(user_id, kind, expiry_at):
            return False
        self.session.add(
            ReminderSend(
                user_id=user_id,
                tg_id=tg_id,
                kind=kind,
                expiry_at=expiry_at,
            )
        )
        await self.session.commit()
        return True

    async def get_recent(self, limit: int = 100) -> List[ReminderSend]:
        """Latest reminder/broadcast sends with successful delivery."""
        result = await self.session.execute(
            select(ReminderSend)
            .order_by(ReminderSend.sent_at.desc(), ReminderSend.id.desc())
            .limit(limit)
        )
        return list(result.scalars().all())
