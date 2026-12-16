"""Payments recorded by hand, and what the paid-until date means for a garage.

At launch garages pay by Bizum, bank transfer or cash. Nothing here suspends a garage:
after the grace period the dashboard prompts the owner, and deactivating stays their call.
"""

from __future__ import annotations

import calendar
from dataclasses import dataclass
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy.orm import Session

from admtaller.models import Garage, GarageStatus, Payment, PaymentMethod

DUE_SOON_DAYS = 5


@dataclass(frozen=True)
class PaymentState:
    code: str  # not_set | paid | due_soon | grace | past_grace
    days_overdue: int = 0
    days_left: int = 0

    @property
    def needs_decision(self) -> bool:
        return self.code == "past_grace"


def payment_state(garage: Garage, today: date, grace_days: int) -> PaymentState:
    if garage.paid_until is None:
        return PaymentState("not_set")
    if today <= garage.paid_until:
        left = (garage.paid_until - today).days
        return PaymentState("due_soon" if left <= DUE_SOON_DAYS else "paid", days_left=left)
    overdue = (today - garage.paid_until).days
    return PaymentState("grace" if overdue <= grace_days else "past_grace", days_overdue=overdue)


def needs_deactivation_decision(garage: Garage, today: date, grace_days: int) -> bool:
    return (
        garage.status == GarageStatus.ACTIVE
        and payment_state(garage, today, grace_days).needs_decision
    )


def add_one_month(day: date) -> date:
    year, month = (day.year + 1, 1) if day.month == 12 else (day.year, day.month + 1)
    return date(year, month, min(day.day, calendar.monthrange(year, month)[1]))


def suggest_paid_until(garage: Garage, paid_on: date) -> date:
    """One more month from the current paid-until date, or from today if it has lapsed."""
    base = garage.paid_until if garage.paid_until and garage.paid_until >= paid_on else paid_on
    return add_one_month(base)


def amount_with_iva(price_eur: Decimal, iva_rate: float) -> Decimal:
    total = price_eur * (Decimal("1") + Decimal(str(iva_rate)))
    return total.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def record_payment(
    session: Session,
    garage: Garage,
    *,
    amount_eur: Decimal,
    method: str,
    paid_on: date,
    new_paid_until: date,
    note: str | None,
    now: datetime,
) -> Payment:
    if method not in tuple(PaymentMethod):
        raise ValueError("Choose Bizum, bank transfer or cash.")
    if amount_eur <= 0:
        raise ValueError("The amount must be greater than zero.")
    if new_paid_until < paid_on:
        raise ValueError("The new paid-until date cannot be before the payment date.")
    payment = Payment(
        garage_id=garage.id,
        amount_eur=amount_eur,
        method=method,
        paid_on=paid_on,
        new_paid_until=new_paid_until,
        note=(note or "").strip() or None,
        created_at=now,
    )
    session.add(payment)
    garage.paid_until = new_paid_until
    session.flush()
    return payment
