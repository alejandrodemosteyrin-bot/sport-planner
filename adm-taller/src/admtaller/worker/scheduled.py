"""Messages the system starts on its own, for garages that have them switched on.

By default the mechanic asks for the plan and for the end-of-day review. A garage can
also have either one sent automatically: the plan at its morning send time, the review at
closing time. Times are compared in the garage's own time zone, so daylight saving
changes need no special handling, and days the garage is closed are skipped.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from admtaller.models import Garage, GarageStatus, Mechanic
from admtaller.planner_messages import es, render
from admtaller.scheduler.calendar import day_calendar
from admtaller.scheduler.service import (
    build_eod_view,
    build_plan_view,
    closure_days,
    garage_hours,
    local_now,
    record_plan,
)
from admtaller.whatsapp.outbound import send_template, send_text, window_open
from admtaller.worker.pipeline import Deps, review_text

log = logging.getLogger(__name__)

# If the worker was down at send time, still send when it comes back, but not hours late.
MORNING_GRACE = timedelta(hours=3)
EOD_GRACE = timedelta(hours=2)


def _primary_mechanic(session: Session, garage: Garage) -> Mechanic | None:
    return session.scalars(
        select(Mechanic)
        .where(Mechanic.garage_id == garage.id, Mechanic.active.is_(True))
        .order_by(Mechanic.id)
        .limit(1)
    ).first()


def is_working_day(session: Session, garage: Garage, now: datetime) -> bool:
    today = local_now(garage, now).date()
    closures = closure_days(session, garage.id, today)
    return day_calendar(garage_hours(garage), today, closures).is_working


def _due(now_local: datetime, at: datetime, grace: timedelta) -> bool:
    return at <= now_local < at + grace


def send_morning_plan(
    session: Session, deps: Deps, garage: Garage, mechanic: Mechanic, now: datetime
) -> bool:
    """Free text while the 24-hour window is open, the approved template otherwise."""
    view, result = build_plan_view(session, garage, now)
    if view.open_job_count == 0:
        return False
    record_plan(session, garage, result, "morning", now)
    if window_open(mechanic, now):
        for text in render.render_plan(view, max_chars=deps.settings.plan_max_chars):
            send_text(session, deps.whatsapp, garage, mechanic, text, now)
    else:
        cars = len({slot.job_id for slot in result.slots})
        params = [mechanic.name, es.day_header(view.day), str(cars), str(len(view.part_checks))]
        send_template(session, deps.whatsapp, garage, mechanic, "plan_del_dia", params, now)
    return True


def send_eod_check(
    session: Session, deps: Deps, garage: Garage, mechanic: Mechanic, now: datetime
) -> bool:
    view = build_eod_view(session, garage, now)
    if render.render_eod_check(view) is None:
        return False  # nothing to ask: stay quiet
    if window_open(mechanic, now):
        text = review_text(session, garage, now)
        send_text(session, deps.whatsapp, garage, mechanic, text, now)
    else:
        count = (
            len(view.untouched)
            + len(view.pending_questions)
            + len(view.missing_estimate)
            + len(view.missing_plate)
        )
        params = [mechanic.name, str(count)]
        send_template(session, deps.whatsapp, garage, mechanic, "revision_fin_de_dia", params, now)
    return True


def run_scheduled(session: Session, deps: Deps, now: datetime) -> dict[str, int]:
    """Called every minute. Safe to call more often: each send happens once per day."""
    sent = {"morning": 0, "eod": 0}
    garages = session.scalars(
        select(Garage).where(
            Garage.status == GarageStatus.ACTIVE,
            Garage.auto_morning_plan.is_(True) | Garage.auto_eod_check.is_(True),
        )
    )
    for garage in garages:
        now_local = local_now(garage, now)
        today = now_local.date()
        mechanic = _primary_mechanic(session, garage)
        if mechanic is None or not is_working_day(session, garage, now):
            continue
        try:
            morning_at = datetime.combine(today, garage.morning_send_time, tzinfo=now_local.tzinfo)
            if (
                garage.auto_morning_plan
                and garage.last_morning_plan_on != today
                and _due(now_local, morning_at, MORNING_GRACE)
            ):
                garage.last_morning_plan_on = today
                sent["morning"] += send_morning_plan(session, deps, garage, mechanic, now)
            closing_at = datetime.combine(today, garage.work_end, tzinfo=now_local.tzinfo)
            if (
                garage.auto_eod_check
                and garage.last_eod_check_on != today
                and _due(now_local, closing_at, EOD_GRACE)
            ):
                garage.last_eod_check_on = today
                sent["eod"] += send_eod_check(session, deps, garage, mechanic, now)
            session.commit()
        except Exception:
            session.rollback()
            log.exception("scheduled send failed", extra={"garage_id": garage.id})
    return sent
