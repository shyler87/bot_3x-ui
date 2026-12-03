"""SQLAlchemy models for the VPN bot database."""

from datetime import datetime
from typing import Optional

from sqlalchemy import (
    String,
    Integer,
    Boolean,
    DateTime,
    ForeignKey,
    Float,
    Text,
    UniqueConstraint,
    Index,
    func,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    """Base class for all models."""
    pass


class User(Base):
    """User model for VPN clients."""
    
    __tablename__ = "users"
    
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tg_id: Mapped[int] = mapped_column(Integer, unique=True, index=True, nullable=False)
    username: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    full_name: Mapped[str] = mapped_column(String(255), nullable=False)
    uuid: Mapped[str] = mapped_column(String(36), unique=True, nullable=False)
    email: Mapped[str] = mapped_column(String(255), unique=True, nullable=False)
    inbound_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)  # ID инбаунда, к которому подключен
    protocol: Mapped[str] = mapped_column(String(50), default="VLESS", nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    is_approved: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    traffic_limit_gb: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    # Trial / subscription state
    trial_used: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    trial_used_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    subscription_expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    last_payment_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    # Imported 3x-ui clients do not have a real Telegram account
    is_imported: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    panel_client_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, 
        default=datetime.utcnow, 
        onupdate=datetime.utcnow, 
        nullable=False
    )
    
    # Relationship
    access_requests: Mapped[list["AccessRequest"]] = relationship(
        "AccessRequest", 
        back_populates="user",
        cascade="all, delete-orphan"
    )
    payments: Mapped[list["Payment"]] = relationship(
        "Payment",
        foreign_keys="Payment.user_id",
        back_populates="user",
        cascade="all, delete-orphan"
    )
    received_payments: Mapped[list["Payment"]] = relationship(
        "Payment",
        foreign_keys="Payment.recipient_user_id",
        back_populates="recipient",
    )
    payment_group_memberships: Mapped[list["PaymentGroupMember"]] = relationship(
        "PaymentGroupMember",
        back_populates="user",
        cascade="all, delete-orphan",
    )
    
    def __repr__(self) -> str:
        return f"<User(id={self.id}, tg_id={self.tg_id}, email={self.email}, is_approved={self.is_approved})>"


class AccessRequest(Base):
    """Access request model for tracking user approval workflow."""
    
    __tablename__ = "access_requests"
    
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id"), nullable=False)
    status: Mapped[str] = mapped_column(String(50), default="pending", nullable=False)  # pending, approved, rejected
    admin_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)
    processed_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    
    # Relationship
    user: Mapped["User"] = relationship("User", back_populates="access_requests")
    
    def __repr__(self) -> str:
        return f"<AccessRequest(id={self.id}, user_id={self.user_id}, status={self.status})>"


class ActiveInbound(Base):
    """Model for storing active inbounds selected by admin."""
    
    __tablename__ = "active_inbounds"
    
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    inbound_id: Mapped[int] = mapped_column(Integer, unique=True, nullable=False)
    remark: Mapped[str] = mapped_column(String(255), nullable=False)  # Название инбаунда
    protocol: Mapped[str] = mapped_column(String(50), nullable=False)  # VLESS, VMess, etc.
    port: Mapped[int] = mapped_column(Integer, nullable=False)
    is_enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)  # Включен ли для выбора
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)
    
    def __repr__(self) -> str:
        return f"<ActiveInbound(id={self.id}, inbound_id={self.inbound_id}, remark={self.remark})>"


class Payment(Base):
    """Payment request waiting for manual admin confirmation."""

    __tablename__ = "payments"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id"), nullable=False)
    recipient_user_id: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("users.id"), nullable=True, index=True
    )
    group_id: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("payment_groups.id"), nullable=True, index=True
    )
    plan_code: Mapped[str] = mapped_column(String(50), nullable=False)
    plan_title: Mapped[str] = mapped_column(String(255), nullable=False)
    plan_days: Mapped[int] = mapped_column(Integer, nullable=False)
    amount: Mapped[float] = mapped_column(Float, nullable=False, default=0)
    kind: Mapped[str] = mapped_column(String(50), default="purchase", nullable=False)  # purchase / renewal
    status: Mapped[str] = mapped_column(String(50), default="pending", nullable=False)  # pending / confirmed / rejected
    admin_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)
    processed_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    # Telegram message_id of the forwarded proof (the file itself is not stored)
    proof_message_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    reject_reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    user: Mapped["User"] = relationship(
        "User", foreign_keys=[user_id], back_populates="payments"
    )
    recipient: Mapped[Optional["User"]] = relationship(
        "User", foreign_keys=[recipient_user_id], back_populates="received_payments"
    )
    payment_group: Mapped[Optional["PaymentGroup"]] = relationship(
        "PaymentGroup", back_populates="payments"
    )

    def __repr__(self) -> str:
        return (
            f"<Payment(id={self.id}, user_id={self.user_id}, "
            f"recipient_user_id={self.recipient_user_id}, "
            f"plan='{self.plan_title}', status={self.status})>"
        )


class TrialUsage(Base):
    """Permanent record that a Telegram ID already used the trial period."""

    __tablename__ = "trial_usages"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tg_id: Mapped[int] = mapped_column(Integer, unique=True, index=True, nullable=False)
    used_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)

    def __repr__(self) -> str:
        return f"<TrialUsage(tg_id={self.tg_id}, used_at={self.used_at})>"


class Event(Base):
    """Notification/event feed for the web panel (admin and user)."""

    __tablename__ = "events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tg_id: Mapped[Optional[int]] = mapped_column(Integer, index=True, nullable=True)
    user_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    type: Mapped[str] = mapped_column(String(50), default="info", nullable=False)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    text: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    is_read: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)

    def __repr__(self) -> str:
        return f"<Event(id={self.id}, type={self.type}, title={self.title})>"


class AppLinkSession(Base):
    """Short-lived hand-off between the Android app and a Telegram user."""

    __tablename__ = "app_link_sessions"

    token: Mapped[str] = mapped_column(String(64), primary_key=True)
    status: Mapped[str] = mapped_column(String(20), default="pending", nullable=False)
    subscription_url: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    # Filled by the bot when the Telegram user confirms the hand-off. Needed by
    # ``/api/v1`` to bind the device and issue access/refresh tokens.
    user_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    hwid: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    platform: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    device_name: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, nullable=False
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)

    def __repr__(self) -> str:
        return f"<AppLinkSession(status={self.status}, expires_at={self.expires_at})>"


class AppDevice(Base):
    """A single device (HWID) bound to a user account.

    Policy: one active device per account. The first device is bound
    automatically during the Telegram hand-off; changing or resetting the
    device is only possible from the admin web panel.
    """

    __tablename__ = "app_devices"
    __table_args__ = (
        UniqueConstraint("user_id", "hwid", name="uq_app_device_user_hwid"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id"), index=True, nullable=False
    )
    hwid: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    platform: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    device_name: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    last_ip: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, nullable=False
    )
    last_seen_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    revoked_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)

    def __repr__(self) -> str:
        return (
            f"<AppDevice(user_id={self.user_id}, hwid={self.hwid[:8]}..., "
            f"active={self.is_active})>"
        )


class AppRefreshToken(Base):
    """Hashed refresh token issued to an authenticated Android device."""

    __tablename__ = "app_refresh_tokens"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id"), index=True, nullable=False
    )
    token_hash: Mapped[str] = mapped_column(
        String(64), unique=True, index=True, nullable=False
    )
    hwid: Mapped[str] = mapped_column(String(128), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, nullable=False
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    last_used_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    revoked_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)

    def __repr__(self) -> str:
        return f"<AppRefreshToken(user_id={self.user_id}, expires_at={self.expires_at})>"


class ReminderSend(Base):
    """One-time bot notification guard (expiry warnings and broadcasts)."""

    __tablename__ = "reminder_sends"
    __table_args__ = (
        UniqueConstraint(
            "user_id", "kind", "expiry_at", name="uq_reminder_user_kind_expiry"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id"), index=True, nullable=False
    )
    tg_id: Mapped[int] = mapped_column(Integer, nullable=False)
    kind: Mapped[str] = mapped_column(String(64), nullable=False)
    expiry_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    sent_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, nullable=False
    )

    def __repr__(self) -> str:
        return f"<ReminderSend(user_id={self.user_id}, kind={self.kind})>"


class PaymentGroup(Base):
    """A named payment group synced with 3x-ui client groups."""

    __tablename__ = "payment_groups"
    __table_args__ = (
        Index("ix_payment_groups_name_lower", func.lower("name"), unique=True),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    xui_group_name: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    sync_status: Mapped[str] = mapped_column(
        String(32), default="pending_push", nullable=False
    )
    last_synced_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    sync_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False
    )

    members: Mapped[list["PaymentGroupMember"]] = relationship(
        "PaymentGroupMember", back_populates="group", cascade="all, delete-orphan"
    )
    payments: Mapped[list["Payment"]] = relationship("Payment", back_populates="payment_group")

    def __repr__(self) -> str:
        return f"<PaymentGroup(id={self.id}, name={self.name}, sync={self.sync_status})>"


class PaymentGroupMember(Base):
    """Membership link between a bot user and a payment group."""

    __tablename__ = "payment_group_members"
    __table_args__ = (
        UniqueConstraint("group_id", "user_id", name="uq_payment_group_member"),
        UniqueConstraint("user_id", name="uq_payment_group_member_user"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    group_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("payment_groups.id"), nullable=False, index=True
    )
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id"), nullable=False, index=True
    )
    panel_client_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    joined_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)

    group: Mapped["PaymentGroup"] = relationship("PaymentGroup", back_populates="members")
    user: Mapped["User"] = relationship("User", back_populates="payment_group_memberships")

    def __repr__(self) -> str:
        return f"<PaymentGroupMember(group_id={self.group_id}, user_id={self.user_id})>"
