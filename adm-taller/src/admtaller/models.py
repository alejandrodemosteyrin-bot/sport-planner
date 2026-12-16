"""Database models.

Every business row belongs to one garage and every query filters by `garage_id`.
Timestamps are timezone-aware UTC; local dates are derived with the garage's IANA zone.
Units are explicit in column names (minutes, euros).
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time
from decimal import Decimal
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    Time,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def utcnow() -> datetime:
    return datetime.now(UTC)


class GarageStatus(StrEnum):
    ACTIVE = "active"
    SUSPENDED = "suspended"
    CANCELLED = "cancelled"


class JobStatus(StrEnum):
    PENDING = "pending"
    IN_PROGRESS = "in_progress"
    WAITING_PARTS = "waiting_parts"
    PAUSED = "paused"
    DONE = "done"
    DELIVERED = "delivered"
    CANCELLED = "cancelled"


OPEN_JOB_STATUSES: tuple[str, ...] = (
    JobStatus.PENDING,
    JobStatus.IN_PROGRESS,
    JobStatus.WAITING_PARTS,
    JobStatus.PAUSED,
)


class PartStatus(StrEnum):
    NEEDED = "needed"
    ORDERED = "ordered"
    ARRIVED = "arrived"
    CANCELLED = "cancelled"


class Confidence(StrEnum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


class Direction(StrEnum):
    IN = "in"
    OUT = "out"


class MessageType(StrEnum):
    TEXT = "text"
    AUDIO = "audio"
    IMAGE = "image"
    BUTTON = "button"
    TEMPLATE = "template"
    OTHER = "other"


class MessageStatus(StrEnum):
    QUEUED = "queued"  # inbound, waiting for the worker
    PROCESSING = "processing"
    DONE = "done"
    FAILED = "failed"
    HELD = "held"  # inbound while the garage is suspended: stored, not processed
    IGNORED = "ignored"  # unknown number, sticker, reaction...
    SENT = "sent"  # outbound accepted by WhatsApp (or logged in "log" mode)
    SEND_FAILED = "send_failed"


class EventSource(StrEnum):
    AI = "ai"
    MECHANIC_CORRECTION = "mechanic_correction"
    ADMIN = "admin"
    SYSTEM = "system"


class PaymentMethod(StrEnum):
    BIZUM = "bizum"
    TRANSFER = "transfer"
    CASH = "cash"


class Base(DeclarativeBase):
    type_annotation_map = {
        dict[str, Any]: JSONB,
        list[Any]: JSONB,
        list[int]: JSONB,
        list[str]: JSONB,
        datetime: DateTime(timezone=True),
    }


class Garage(Base):
    __tablename__ = "garages"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    status: Mapped[str] = mapped_column(String(20), default=GarageStatus.ACTIVE, index=True)
    plan_price_eur: Mapped[Decimal] = mapped_column(Numeric(8, 2), default=Decimal("96.00"))
    paid_until: Mapped[date | None] = mapped_column(Date)
    timezone: Mapped[str] = mapped_column(String(64), default="Europe/Madrid")
    # Spanish autonomous community code used for regional holidays (e.g. "AN", "MD").
    region: Mapped[str | None] = mapped_column(String(8))
    # ISO weekdays as Python weekday numbers: 0 = Monday ... 6 = Sunday.
    work_days: Mapped[list[int]] = mapped_column(default=lambda: [0, 1, 2, 3, 4])
    work_start: Mapped[time] = mapped_column(Time, default=time(8, 0))
    work_end: Mapped[time] = mapped_column(Time, default=time(18, 0))
    lunch_start: Mapped[time | None] = mapped_column(Time, default=time(13, 0))
    lunch_end: Mapped[time | None] = mapped_column(Time, default=time(15, 0))
    # The mechanic asks for the plan and the end-of-day check. Each can also be sent
    # automatically (plan at `morning_send_time`, check at closing time) when switched on.
    auto_morning_plan: Mapped[bool] = mapped_column(Boolean, default=False)
    auto_eod_check: Mapped[bool] = mapped_column(Boolean, default=False)
    morning_send_time: Mapped[time] = mapped_column(Time, default=time(7, 30))
    buffer_pct: Mapped[int] = mapped_column(Integer, default=15)

    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    suspended_at: Mapped[datetime | None] = mapped_column()
    suspend_reason: Mapped[str | None] = mapped_column(Text)
    cancelled_at: Mapped[datetime | None] = mapped_column()
    welcome_sent_at: Mapped[datetime | None] = mapped_column()

    # Scheduler bookkeeping: local dates on which each automatic message went out.
    last_morning_plan_on: Mapped[date | None] = mapped_column(Date)
    last_eod_check_on: Mapped[date | None] = mapped_column(Date)
    last_paused_notice_on: Mapped[date | None] = mapped_column(Date)

    mechanics: Mapped[list[Mechanic]] = relationship(
        back_populates="garage", cascade="all, delete-orphan"
    )


class Mechanic(Base):
    __tablename__ = "mechanics"

    id: Mapped[int] = mapped_column(primary_key=True)
    garage_id: Mapped[int] = mapped_column(ForeignKey("garages.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(200))
    # E.164 with leading "+", unique across the whole system: it identifies the garage.
    whatsapp_number: Mapped[str] = mapped_column(String(20), unique=True)
    role: Mapped[str] = mapped_column(String(30), default="owner_mechanic")
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    # Last inbound message: decides whether WhatsApp's 24-hour reply window is open.
    last_inbound_at: Mapped[datetime | None] = mapped_column()

    garage: Mapped[Garage] = relationship(back_populates="mechanics")


class Vehicle(Base):
    __tablename__ = "vehicles"

    id: Mapped[int] = mapped_column(primary_key=True)
    garage_id: Mapped[int] = mapped_column(ForeignKey("garages.id", ondelete="CASCADE"), index=True)
    nickname: Mapped[str] = mapped_column(String(200))
    make: Mapped[str | None] = mapped_column(String(100))
    model: Mapped[str | None] = mapped_column(String(100))
    color: Mapped[str | None] = mapped_column(String(50))
    plate: Mapped[str | None] = mapped_column(String(20))
    owner_name: Mapped[str | None] = mapped_column(String(200))
    aliases: Mapped[list[str]] = mapped_column(default=list)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)

    jobs: Mapped[list[Job]] = relationship(back_populates="vehicle", cascade="all, delete-orphan")


class Job(Base):
    __tablename__ = "jobs"

    id: Mapped[int] = mapped_column(primary_key=True)
    garage_id: Mapped[int] = mapped_column(ForeignKey("garages.id", ondelete="CASCADE"), index=True)
    vehicle_id: Mapped[int] = mapped_column(ForeignKey("vehicles.id", ondelete="CASCADE"))
    description: Mapped[str | None] = mapped_column(Text)  # what is wrong
    work_needed: Mapped[str | None] = mapped_column(Text)  # what has to be done
    status: Mapped[str] = mapped_column(String(20), default=JobStatus.PENDING, index=True)
    # Total estimate given by the mechanic. Never invented by the system.
    estimate_minutes: Mapped[int | None] = mapped_column(Integer)
    estimate_confidence: Mapped[str | None] = mapped_column(String(10))
    time_spent_minutes: Mapped[int] = mapped_column(Integer, default=0)
    promised_date: Mapped[date | None] = mapped_column(Date)
    priority_override: Mapped[bool] = mapped_column(Boolean, default=False)
    splittable: Mapped[bool] = mapped_column(Boolean, default=False)
    # True once work has begun (car stripped down, occupying a lift).
    started: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow)
    closed_at: Mapped[datetime | None] = mapped_column()

    vehicle: Mapped[Vehicle] = relationship(back_populates="jobs")
    parts: Mapped[list[Part]] = relationship(back_populates="job", cascade="all, delete-orphan")

    @property
    def remaining_minutes(self) -> int | None:
        """Minutes of work left, or None when the mechanic has not given a usable estimate."""
        if self.estimate_minutes is None:
            return None
        left = self.estimate_minutes - self.time_spent_minutes
        return left if left > 0 else None


class Part(Base):
    __tablename__ = "parts"

    id: Mapped[int] = mapped_column(primary_key=True)
    garage_id: Mapped[int] = mapped_column(ForeignKey("garages.id", ondelete="CASCADE"), index=True)
    job_id: Mapped[int] = mapped_column(ForeignKey("jobs.id", ondelete="CASCADE"), index=True)
    description: Mapped[str] = mapped_column(String(300))
    status: Mapped[str] = mapped_column(String(20), default=PartStatus.NEEDED)
    # The mechanic's own estimate of arrival. Not a tracked delivery.
    expected_date: Mapped[date | None] = mapped_column(Date)
    supplier_note: Mapped[str | None] = mapped_column(Text)
    last_confirmed_at: Mapped[datetime | None] = mapped_column()
    arrived_at: Mapped[datetime | None] = mapped_column()
    created_at: Mapped[datetime] = mapped_column(default=utcnow)

    job: Mapped[Job] = relationship(back_populates="parts")


class Message(Base):
    __tablename__ = "messages"

    id: Mapped[int] = mapped_column(primary_key=True)
    # Null for messages from unknown numbers (logged for the owner, never answered).
    garage_id: Mapped[int | None] = mapped_column(
        ForeignKey("garages.id", ondelete="CASCADE"), index=True
    )
    mechanic_id: Mapped[int | None] = mapped_column(ForeignKey("mechanics.id", ondelete="SET NULL"))
    direction: Mapped[str] = mapped_column(String(3))
    wa_message_id: Mapped[str | None] = mapped_column(String(200), unique=True)
    from_number: Mapped[str | None] = mapped_column(String(20))
    type: Mapped[str] = mapped_column(String(20), default=MessageType.TEXT)
    body: Mapped[str | None] = mapped_column(Text)
    # WhatsApp media id. Raw audio is never stored by this system; Meta keeps the
    # media for a limited time and the transcript is what we retain.
    media_id: Mapped[str | None] = mapped_column(String(200))
    media_mime: Mapped[str | None] = mapped_column(String(100))
    transcript: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(20), default=MessageStatus.QUEUED, index=True)
    error: Mapped[str | None] = mapped_column(Text)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    meta: Mapped[dict[str, Any]] = mapped_column(default=dict)
    # Usage, for the per-garage cost report.
    audio_seconds: Mapped[float | None] = mapped_column(Numeric(10, 2))
    llm_input_tokens: Mapped[int | None] = mapped_column(Integer)
    llm_output_tokens: Mapped[int | None] = mapped_column(Integer)
    llm_cache_read_tokens: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(default=utcnow, index=True)
    processed_at: Mapped[datetime | None] = mapped_column()


class JobEvent(Base):
    """Audit trail of every change to vehicles, jobs and parts. Drives "deshacer"."""

    __tablename__ = "job_events"

    id: Mapped[int] = mapped_column(primary_key=True)
    garage_id: Mapped[int] = mapped_column(ForeignKey("garages.id", ondelete="CASCADE"), index=True)
    job_id: Mapped[int | None] = mapped_column(Integer, index=True)
    message_id: Mapped[int | None] = mapped_column(
        ForeignKey("messages.id", ondelete="SET NULL"), index=True
    )
    entity_type: Mapped[str] = mapped_column(String(20))  # vehicle | job | part | closure
    entity_id: Mapped[int] = mapped_column(Integer)
    action: Mapped[str] = mapped_column(String(10))  # create | update
    field: Mapped[str | None] = mapped_column(String(50))
    old_value: Mapped[Any | None] = mapped_column(JSONB)
    new_value: Mapped[Any | None] = mapped_column(JSONB)
    source: Mapped[str] = mapped_column(String(30), default=EventSource.AI)
    undone: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(default=utcnow, index=True)


class Clarification(Base):
    """A question the assistant owes the mechanic about an update it could not place."""

    __tablename__ = "clarifications"

    id: Mapped[int] = mapped_column(primary_key=True)
    garage_id: Mapped[int] = mapped_column(ForeignKey("garages.id", ondelete="CASCADE"), index=True)
    message_id: Mapped[int | None] = mapped_column(ForeignKey("messages.id", ondelete="SET NULL"))
    question: Mapped[str] = mapped_column(Text)
    # [{"n": 1, "job_id": 12, "label": "Seat León rojo"}, ...]
    options: Mapped[list[Any]] = mapped_column(default=list)
    # Plain-language summary of the update being held (shown back to the model).
    held_summary: Mapped[str | None] = mapped_column(Text)
    # pending (not shown yet) | asked | resolved | expired (asked twice, never answered)
    status: Mapped[str] = mapped_column(String(10), default="pending")
    ask_count: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    asked_at: Mapped[datetime | None] = mapped_column()
    resolved_at: Mapped[datetime | None] = mapped_column()


class Closure(Base):
    """A day the garage is closed, as told by the mechanic (town holidays, days off)."""

    __tablename__ = "closures"
    __table_args__ = (UniqueConstraint("garage_id", "day", name="uq_closure_garage_day"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    garage_id: Mapped[int] = mapped_column(ForeignKey("garages.id", ondelete="CASCADE"), index=True)
    day: Mapped[date] = mapped_column(Date)
    reason: Mapped[str | None] = mapped_column(String(200))
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


class PlanSnapshot(Base):
    """The plan as it was sent, kept for the end-of-day check and for support."""

    __tablename__ = "plan_snapshots"

    id: Mapped[int] = mapped_column(primary_key=True)
    garage_id: Mapped[int] = mapped_column(ForeignKey("garages.id", ondelete="CASCADE"), index=True)
    plan_date: Mapped[date] = mapped_column(Date)
    kind: Mapped[str] = mapped_column(String(20))  # morning | on_demand
    payload: Mapped[dict[str, Any]] = mapped_column(default=dict)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)

    __table_args__ = (Index("ix_plan_snapshots_garage_date", "garage_id", "plan_date"),)


class Payment(Base):
    __tablename__ = "payments"

    id: Mapped[int] = mapped_column(primary_key=True)
    garage_id: Mapped[int] = mapped_column(ForeignKey("garages.id", ondelete="CASCADE"), index=True)
    amount_eur: Mapped[Decimal] = mapped_column(Numeric(8, 2))
    method: Mapped[str] = mapped_column(String(20))
    paid_on: Mapped[date] = mapped_column(Date)
    new_paid_until: Mapped[date] = mapped_column(Date)
    note: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


class AdminUser(Base):
    __tablename__ = "admin_users"

    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(320), unique=True)
    password_hash: Mapped[str] = mapped_column(String(300))
    totp_secret: Mapped[str] = mapped_column(String(64))
    totp_confirmed: Mapped[bool] = mapped_column(Boolean, default=False)
    # Time step of the last accepted code, so a code cannot be used twice.
    last_totp_step: Mapped[int | None] = mapped_column(Integer)
    failed_logins: Mapped[int] = mapped_column(Integer, default=0)
    locked_until: Mapped[datetime | None] = mapped_column()
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


class AdminSession(Base):
    __tablename__ = "admin_sessions"

    id: Mapped[int] = mapped_column(primary_key=True)
    admin_id: Mapped[int] = mapped_column(ForeignKey("admin_users.id", ondelete="CASCADE"))
    # SHA-256 of the cookie token; the raw token is never stored.
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    csrf_token: Mapped[str] = mapped_column(String(64))
    # False until the TOTP step is passed: a password alone grants nothing.
    totp_passed: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    expires_at: Mapped[datetime] = mapped_column()


class AdminAuditLog(Base):
    __tablename__ = "admin_audit_log"

    id: Mapped[int] = mapped_column(primary_key=True)
    admin_id: Mapped[int | None] = mapped_column(ForeignKey("admin_users.id", ondelete="SET NULL"))
    action: Mapped[str] = mapped_column(String(50))
    garage_id: Mapped[int | None] = mapped_column(Integer)
    garage_name: Mapped[str | None] = mapped_column(String(200))
    detail: Mapped[dict[str, Any]] = mapped_column(default=dict)
    created_at: Mapped[datetime] = mapped_column(default=utcnow, index=True)


class Setting(Base):
    """Tunable values (scheduler weights, unit prices) editable without a deploy."""

    __tablename__ = "settings"

    key: Mapped[str] = mapped_column(String(100), primary_key=True)
    value: Mapped[Any] = mapped_column(JSONB)
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow)
