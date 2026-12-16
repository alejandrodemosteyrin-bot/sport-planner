"""Everything the owner can do to a garage. Each action is written to the audit log."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from admtaller.models import (
    OPEN_JOB_STATUSES,
    AdminAuditLog,
    Clarification,
    Closure,
    Direction,
    Garage,
    GarageStatus,
    Job,
    JobEvent,
    Mechanic,
    Message,
    MessageStatus,
    Part,
    Payment,
    PlanSnapshot,
    Vehicle,
)
from admtaller.scheduler.calendar import SPANISH_REGIONS
from admtaller.whatsapp.outbound import queue_template

_E164 = re.compile(r"^\+[1-9]\d{7,14}$")


class FormError(ValueError):
    """Invalid input, with messages the owner can act on."""

    def __init__(self, errors: dict[str, str]):
        super().__init__("; ".join(errors.values()))
        self.errors = errors


def normalize_number(raw: str) -> str:
    """E.164. A bare 9-digit Spanish mobile number gets the +34 prefix."""
    compact = re.sub(r"[\s\-().]", "", raw.strip())
    if compact.startswith("00"):
        compact = "+" + compact[2:]
    if re.fullmatch(r"[67]\d{8}", compact):
        compact = "+34" + compact
    if not _E164.match(compact):
        raise ValueError("Enter the number with its country code, for example +34 612 345 678.")
    return compact


@dataclass
class GarageInput:
    name: str = ""
    mechanic_name: str = ""
    whatsapp_number: str = ""
    region: str | None = None
    timezone: str = "Europe/Madrid"
    work_days: list[int] = field(default_factory=lambda: [0, 1, 2, 3, 4])
    work_start: time = time(8, 0)
    work_end: time = time(18, 0)
    lunch_start: time | None = time(13, 0)
    lunch_end: time | None = time(15, 0)
    buffer_pct: int = 15
    plan_price_eur: Decimal = Decimal("96.00")
    paid_until: date | None = None
    auto_morning_plan: bool = False
    morning_send_time: time = time(7, 30)
    auto_eod_check: bool = False


def _time(value: str | None) -> time | None:
    value = (value or "").strip()
    return time.fromisoformat(value) if value else None


def parse_garage_form(form: dict[str, Any]) -> GarageInput:
    """Validate the add/edit form. Raises FormError with one message per bad field."""
    errors: dict[str, str] = {}
    data = GarageInput()

    data.name = str(form.get("name", "")).strip()
    if not data.name:
        errors["name"] = "Enter the garage's name."
    data.mechanic_name = str(form.get("mechanic_name", "")).strip()
    if not data.mechanic_name:
        errors["mechanic_name"] = "Enter the mechanic's name."
    try:
        data.whatsapp_number = normalize_number(str(form.get("whatsapp_number", "")))
    except ValueError as exc:
        errors["whatsapp_number"] = str(exc)

    region = str(form.get("region", "")).strip() or None
    if region is not None and region not in SPANISH_REGIONS:
        errors["region"] = "Choose a region from the list."
    data.region = region

    data.timezone = str(form.get("timezone", "")).strip() or "Europe/Madrid"
    try:
        ZoneInfo(data.timezone)
    except (ZoneInfoNotFoundError, ValueError):
        errors["timezone"] = "Unknown time zone. Use a name such as Europe/Madrid."

    days = form.get("work_days") or []
    try:
        data.work_days = sorted({int(d) for d in days if 0 <= int(d) <= 6})
    except (TypeError, ValueError):
        data.work_days = []
    if not data.work_days:
        errors["work_days"] = "Choose at least one working day."

    try:
        start, end = _time(form.get("work_start")), _time(form.get("work_end"))
        if start is None or end is None or start >= end:
            raise ValueError
        data.work_start, data.work_end = start, end
    except ValueError:
        errors["work_start"] = "Opening time must be before closing time."
    try:
        lunch_start, lunch_end = _time(form.get("lunch_start")), _time(form.get("lunch_end"))
        if (lunch_start is None) != (lunch_end is None):
            raise ValueError
        if (
            lunch_start
            and lunch_end
            and not (data.work_start <= lunch_start < lunch_end <= data.work_end)
        ):
            raise ValueError
        data.lunch_start, data.lunch_end = lunch_start, lunch_end
    except ValueError:
        errors["lunch_start"] = (
            "The lunch break needs a start and an end inside working hours, or leave both empty."
        )

    try:
        data.buffer_pct = int(str(form.get("buffer_pct", "15")).strip() or "15")
        if not 0 <= data.buffer_pct <= 50:
            raise ValueError
    except ValueError:
        errors["buffer_pct"] = "Unplanned time must be between 0 and 50 percent."
    try:
        data.plan_price_eur = Decimal(str(form.get("plan_price_eur", "96")).replace(",", "."))
        if data.plan_price_eur < 0:
            raise InvalidOperation
    except InvalidOperation:
        errors["plan_price_eur"] = "Enter the monthly price in euros, for example 96."
    try:
        raw_paid = str(form.get("paid_until", "")).strip()
        data.paid_until = date.fromisoformat(raw_paid) if raw_paid else None
    except ValueError:
        errors["paid_until"] = "Enter a valid date."

    data.auto_morning_plan = bool(form.get("auto_morning_plan"))
    data.auto_eod_check = bool(form.get("auto_eod_check"))
    try:
        data.morning_send_time = _time(form.get("morning_send_time")) or time(7, 30)
    except ValueError:
        errors["morning_send_time"] = "Enter a valid time."

    if errors:
        raise FormError(errors)
    return data


def audit(
    session: Session,
    admin_id: int | None,
    action: str,
    garage: Garage | None = None,
    now: datetime | None = None,
    **detail: Any,
) -> None:
    entry = AdminAuditLog(
        admin_id=admin_id,
        action=action,
        garage_id=garage.id if garage else None,
        garage_name=garage.name if garage else None,
        detail={k: (v.isoformat() if isinstance(v, date | time) else v) for k, v in detail.items()},
    )
    if now is not None:
        entry.created_at = now
    session.add(entry)


def primary_mechanic(session: Session, garage: Garage) -> Mechanic | None:
    return session.scalars(
        select(Mechanic).where(Mechanic.garage_id == garage.id).order_by(Mechanic.id).limit(1)
    ).first()


def _number_owner(session: Session, number: str) -> Mechanic | None:
    return session.scalars(select(Mechanic).where(Mechanic.whatsapp_number == number)).one_or_none()


def _apply(garage: Garage, data: GarageInput) -> None:
    garage.name = data.name
    garage.region = data.region
    garage.timezone = data.timezone
    garage.work_days = data.work_days
    garage.work_start = data.work_start
    garage.work_end = data.work_end
    garage.lunch_start = data.lunch_start
    garage.lunch_end = data.lunch_end
    garage.buffer_pct = data.buffer_pct
    garage.plan_price_eur = data.plan_price_eur
    garage.paid_until = data.paid_until
    garage.auto_morning_plan = data.auto_morning_plan
    garage.morning_send_time = data.morning_send_time
    garage.auto_eod_check = data.auto_eod_check


def create_garage(
    session: Session, data: GarageInput, admin_id: int | None, now: datetime
) -> Garage:
    if _number_owner(session, data.whatsapp_number) is not None:
        raise FormError({"whatsapp_number": "Another garage already uses this WhatsApp number."})
    garage = Garage(created_at=now)
    _apply(garage, data)
    mechanic = Mechanic(name=data.mechanic_name, whatsapp_number=data.whatsapp_number)
    garage.mechanics.append(mechanic)
    session.add(garage)
    session.flush()
    send_welcome(session, garage, admin_id, now)
    audit(session, admin_id, "garage_created", garage, now, number=data.whatsapp_number)
    return garage


def send_welcome(session: Session, garage: Garage, admin_id: int | None, now: datetime) -> None:
    mechanic = primary_mechanic(session, garage)
    if mechanic is None:
        return
    queue_template(session, garage, mechanic, "bienvenida", [mechanic.name, garage.name], now)
    if garage.welcome_sent_at is not None:
        audit(session, admin_id, "welcome_resent", garage, now)
    garage.welcome_sent_at = now


def update_garage(
    session: Session, garage: Garage, data: GarageInput, admin_id: int | None, now: datetime
) -> None:
    mechanic = primary_mechanic(session, garage)
    owner = _number_owner(session, data.whatsapp_number)
    if owner is not None and (mechanic is None or owner.id != mechanic.id):
        raise FormError({"whatsapp_number": "Another garage already uses this WhatsApp number."})
    _apply(garage, data)
    if mechanic is None:
        garage.mechanics.append(
            Mechanic(name=data.mechanic_name, whatsapp_number=data.whatsapp_number)
        )
    else:
        mechanic.name = data.mechanic_name
        mechanic.whatsapp_number = data.whatsapp_number
    session.flush()
    audit(session, admin_id, "garage_updated", garage, now)


def deactivate(
    session: Session, garage: Garage, reason: str | None, admin_id: int | None, now: datetime
) -> None:
    """Stop the service for a garage. Its data is kept and incoming messages are held."""
    if garage.status != GarageStatus.ACTIVE:
        return
    garage.status = GarageStatus.SUSPENDED
    garage.suspended_at = now
    garage.suspend_reason = (reason or "").strip() or None
    mechanic = primary_mechanic(session, garage)
    if mechanic is not None:
        queue_template(
            session, garage, mechanic, "cuenta_suspendida", [mechanic.name, garage.name], now
        )
    audit(session, admin_id, "garage_deactivated", garage, now, reason=garage.suspend_reason)


def reactivate(
    session: Session,
    garage: Garage,
    admin_id: int | None,
    now: datetime,
    *,
    process_pending: bool = False,
) -> int:
    """Restore the service. Held messages stay unprocessed unless the owner asks.

    Returns how many held messages were put back in the queue.
    """
    if garage.status != GarageStatus.SUSPENDED:
        return 0
    garage.status = GarageStatus.ACTIVE
    garage.suspended_at = None
    garage.suspend_reason = None
    garage.last_paused_notice_on = None
    requeued = 0
    if process_pending:
        held = session.scalars(
            select(Message).where(
                Message.garage_id == garage.id,
                Message.direction == Direction.IN,
                Message.status == MessageStatus.HELD,
            )
        )
        for message in held:
            message.status = MessageStatus.QUEUED
            requeued += 1
    mechanic = primary_mechanic(session, garage)
    if mechanic is not None:
        queue_template(
            session, garage, mechanic, "cuenta_reactivada", [mechanic.name, garage.name], now
        )
    audit(session, admin_id, "garage_reactivated", garage, now, requeued_messages=requeued)
    return requeued


def cancel(session: Session, garage: Garage, admin_id: int | None, now: datetime) -> None:
    """End the contract. The data is deleted after the retention period."""
    if garage.status == GarageStatus.CANCELLED:
        return
    garage.status = GarageStatus.CANCELLED
    garage.cancelled_at = now
    audit(session, admin_id, "garage_cancelled", garage, now)


def delete_garage(session: Session, garage: Garage, admin_id: int | None, now: datetime) -> None:
    """Erase every record of a garage. The audit log keeps only that it happened."""
    audit(session, admin_id, "garage_deleted", garage, now)
    session.flush()
    session.execute(delete(Message).where(Message.garage_id == garage.id))
    session.delete(garage)
    session.flush()


def purge_cancelled(session: Session, now: datetime, retention_days: int) -> int:
    """Delete garages cancelled longer ago than the retention period."""
    cutoff = now - timedelta(days=retention_days)
    expired = list(
        session.scalars(
            select(Garage).where(
                Garage.status == GarageStatus.CANCELLED, Garage.cancelled_at < cutoff
            )
        )
    )
    for garage in expired:
        delete_garage(session, garage, None, now)
    return len(expired)


def _row(obj: Any) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for column in obj.__table__.columns:
        value = getattr(obj, column.key)
        if isinstance(value, datetime | date | time):
            value = value.isoformat()
        elif isinstance(value, Decimal):
            value = str(value)
        out[column.key] = value
    return out


def export_garage(session: Session, garage: Garage) -> dict[str, Any]:
    """Everything stored about one garage, for a data-access request."""

    def rows(model: Any) -> list[dict[str, Any]]:
        query = select(model).where(model.garage_id == garage.id).order_by(model.id)
        return [_row(item) for item in session.scalars(query)]

    return {
        "garage": _row(garage),
        "mechanics": rows(Mechanic),
        "vehicles": rows(Vehicle),
        "jobs": rows(Job),
        "parts": rows(Part),
        "closures": rows(Closure),
        "messages": rows(Message),
        "job_events": rows(JobEvent),
        "clarifications": rows(Clarification),
        "plan_snapshots": rows(PlanSnapshot),
        "payments": rows(Payment),
    }


@dataclass(frozen=True)
class GarageRow:
    garage: Garage
    mechanic: Mechanic | None
    open_jobs: int
    last_message_at: datetime | None


def list_garages(
    session: Session, *, status: str | None = None, search: str | None = None
) -> list[GarageRow]:
    query = select(Garage).order_by(func.lower(Garage.name))
    if status in tuple(GarageStatus):
        query = query.where(Garage.status == status)
    garages = list(session.scalars(query))
    term = (search or "").strip().lower()
    digits = re.sub(r"\D", "", term)

    open_counts = dict(
        session.execute(
            select(Job.garage_id, func.count())
            .where(Job.status.in_(OPEN_JOB_STATUSES))
            .group_by(Job.garage_id)
        ).all()
    )
    last_inbound = dict(
        session.execute(
            select(Message.garage_id, func.max(Message.created_at))
            .where(Message.direction == Direction.IN, Message.garage_id.is_not(None))
            .group_by(Message.garage_id)
        ).all()
    )
    rows: list[GarageRow] = []
    for garage in garages:
        mechanic = garage.mechanics[0] if garage.mechanics else None
        if term:
            haystack = f"{garage.name} {mechanic.name if mechanic else ''}".lower()
            number = re.sub(r"\D", "", mechanic.whatsapp_number) if mechanic else ""
            if term not in haystack and not (digits and digits in number):
                continue
        rows.append(
            GarageRow(garage, mechanic, open_counts.get(garage.id, 0), last_inbound.get(garage.id))
        )
    return rows
