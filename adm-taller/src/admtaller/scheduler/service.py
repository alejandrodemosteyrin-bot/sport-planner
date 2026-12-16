"""Bridges the database and the pure scheduling engine, and builds the views to render."""

from __future__ import annotations

from dataclasses import fields as dataclass_fields
from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from admtaller.extraction.apply import BLOCKING_PART_STATUSES, vehicle_label
from admtaller.models import (
    OPEN_JOB_STATUSES,
    Clarification,
    Closure,
    Garage,
    Job,
    JobEvent,
    JobStatus,
    PartStatus,
    PlanSnapshot,
    Setting,
)
from admtaller.planner_messages import es
from admtaller.planner_messages.render import (
    BlockedLine,
    EodView,
    EstimateLine,
    PartCheck,
    PlanLine,
    PlanView,
    RiskLine,
)
from admtaller.scheduler.calendar import (
    DayCalendar,
    GarageHours,
    build_calendars,
    day_calendar,
    next_working_day,
)
from admtaller.scheduler.engine import (
    MIN_CHUNK_MINUTES,
    ROUND_MINUTES,
    JobInput,
    PlanResult,
    Weights,
    build_plan,
    plannable_blocks,
)

HORIZON_DAYS = 45
WEIGHTS_SETTING_KEY = "scheduler_weights"
PARTS_ARRIVED_WINDOW = timedelta(hours=48)
WORK_TEXT_MAX = 70
# Changes that say how the work on a car is going (as opposed to its date or its parts).
PROGRESS_FIELDS = ("time_spent_minutes", "status", "estimate_minutes")


def garage_hours(garage: Garage) -> GarageHours:
    return GarageHours(
        timezone=garage.timezone,
        work_days=tuple(garage.work_days),
        work_start=garage.work_start,
        work_end=garage.work_end,
        lunch_start=garage.lunch_start,
        lunch_end=garage.lunch_end,
        region=garage.region,
    )


def local_now(garage: Garage, now: datetime) -> datetime:
    return now.astimezone(garage_hours(garage).tz)


def load_weights(session: Session) -> Weights:
    """Scoring weights from the `settings` table, falling back to the defaults."""
    row = session.get(Setting, WEIGHTS_SETTING_KEY)
    if row is None or not isinstance(row.value, dict):
        return Weights()
    known = {f.name for f in dataclass_fields(Weights)}
    overrides: dict[str, Any] = {k: v for k, v in row.value.items() if k in known}
    try:
        return Weights(**overrides)
    except (TypeError, ValueError):
        return Weights()


def closure_days(session: Session, garage_id: int, from_day: date) -> set[date]:
    return set(
        session.scalars(
            select(Closure.day).where(Closure.garage_id == garage_id, Closure.day >= from_day)
        )
    )


def open_jobs(session: Session, garage_id: int) -> list[Job]:
    return list(
        session.scalars(
            select(Job)
            .where(Job.garage_id == garage_id, Job.status.in_(OPEN_JOB_STATUSES))
            .options(selectinload(Job.vehicle), selectinload(Job.parts))
            .order_by(Job.id)
        )
    )


def _closed_reason_es(calendar: DayCalendar) -> str:
    reason = calendar.closed_reason or ""
    if reason.startswith("holiday: "):
        return f"festivo: {reason.removeprefix('holiday: ')}"
    if reason == "closure":
        return "día cerrado"
    return "no es día de trabajo"


def assumed_progress(session: Session, garage: Garage, now: datetime) -> dict[int, int]:
    """Minutes each car is taken to have had since the last plan sent today.

    Mechanics report at the end of a job, not during it. So when the plan is worked out
    again in the middle of the day, the cars of the last plan are counted as worked on for
    the time that plan gave them up to now. Without this, a car that is simply not
    reported yet looks untouched and raises a false alarm. A car the mechanic has said
    anything about since that plan is left to the records. Nothing is written back: this
    is a planning assumption, and the plan message says so.
    """
    today = local_now(garage, now).date()
    snapshot = session.scalars(
        select(PlanSnapshot)
        .where(PlanSnapshot.garage_id == garage.id, PlanSnapshot.plan_date == today)
        .order_by(PlanSnapshot.id.desc())
        .limit(1)
    ).first()
    if snapshot is None or snapshot.created_at > now:
        return {}
    reported = set(
        session.scalars(
            select(JobEvent.job_id).where(
                JobEvent.garage_id == garage.id,
                JobEvent.created_at > snapshot.created_at,
                JobEvent.job_id.is_not(None),
                JobEvent.entity_type == "job",
                JobEvent.field.in_(PROGRESS_FIELDS),
                JobEvent.undone.is_(False),
            )
        )
    )
    # What earlier plans of the day had already counted carries over.
    credit: dict[int, int] = {
        int(job_id): int(minutes)
        for job_id, minutes in snapshot.payload.get("credit", {}).items()
        if int(job_id) not in reported
    }
    for slot in snapshot.payload.get("slots", []):
        job_id = int(slot["job_id"])
        if job_id in reported:
            continue
        worked = 0
        for start_text, end_text in slot["pieces"]:
            start = max(datetime.fromisoformat(start_text), snapshot.created_at)
            end = min(datetime.fromisoformat(end_text), now)
            if end > start:
                worked += int((end - start).total_seconds() // 60)
        if worked > 0:
            credit[job_id] = credit.get(job_id, 0) + worked
    return credit


def job_input(job: Job, garage: Garage, now: datetime, credit: int = 0) -> JobInput:
    blocking = [p for p in job.parts if p.status in BLOCKING_PART_STATUSES]
    blocked = job.status == JobStatus.WAITING_PARTS
    expected: date | None = None
    if blocking and all(p.expected_date is not None for p in blocking):
        expected = max(p.expected_date for p in blocking if p.expected_date is not None)
    just_arrived = not blocked and any(
        p.status == PartStatus.ARRIVED
        and p.arrived_at is not None
        and now - p.arrived_at <= PARTS_ARRIVED_WINDOW
        for p in job.parts
    )
    remaining = job.remaining_minutes
    if remaining is not None and credit:
        remaining = max(remaining - credit, 0)
        remaining += -remaining % ROUND_MINUTES  # keep the clock times on round minutes
    return JobInput(
        job_id=job.id,
        remaining_minutes=remaining,
        promised_date=job.promised_date,
        in_progress=job.started or credit > 0,
        blocked=blocked,
        parts_expected=expected,
        parts_just_arrived=just_arrived,
        priority=job.priority_override,
        splittable=job.splittable,
        created_on=local_now(garage, job.created_at).date(),
    )


def _work_text(job: Job) -> str | None:
    text = job.work_needed or job.description
    if not text:
        return None
    text = " ".join(text.split())
    return text if len(text) <= WORK_TEXT_MAX else text[: WORK_TEXT_MAX - 1].rstrip() + "…"


def build_plan_view(
    session: Session,
    garage: Garage,
    now: datetime,
    *,
    target_day: date | None = None,
) -> tuple[PlanView, PlanResult]:
    """Plan for today (recomputed from `now`), the next working day if today is over,
    or a specific `target_day` when the mechanic asks for one."""
    hours = garage_hours(garage)
    now_local = local_now(garage, now)
    today = now_local.date()
    closures = closure_days(session, garage.id, today)

    closed_today_reason: str | None = None
    if target_day is not None and target_day > today:
        plan_day = target_day
    else:
        today_calendar = build_calendars(hours, today, 1, closures, now=now)[0]
        left = sum(b.minutes for b in plannable_blocks(today_calendar, garage.buffer_pct))
        if left >= MIN_CHUNK_MINUTES:
            plan_day = today
        else:
            if not day_calendar(hours, today, closures).is_working:
                closed_today_reason = _closed_reason_es(day_calendar(hours, today, closures))
            plan_day = next_working_day(hours, today, closures) or today + timedelta(days=1)

    calendars = build_calendars(
        hours, plan_day, HORIZON_DAYS, closures, now=now if plan_day == today else None
    )
    jobs = open_jobs(session, garage.id)
    credit = assumed_progress(session, garage, now) if plan_day == today else {}
    # Cars whose whole planned time has already gone by: taken as finished until the
    # mechanic says otherwise. They get no new time block and raise no alarm.
    presumed_done = [
        job
        for job in jobs
        if credit.get(job.id)
        and job.remaining_minutes is not None
        and credit[job.id] >= job.remaining_minutes
        and job.status != JobStatus.WAITING_PARTS
    ]
    presumed_ids = {job.id for job in presumed_done}
    inputs = [
        job_input(job, garage, now, credit.get(job.id, 0))
        for job in jobs
        if job.id not in presumed_ids
    ]
    result = build_plan(inputs, calendars, garage.buffer_pct, load_weights(session))
    by_id = {job.id: job for job in jobs}

    lines = tuple(
        PlanLine(
            start=slot.start,
            end=slot.end,
            vehicle=vehicle_label(by_id[slot.job_id].vehicle),
            work=_work_text(by_id[slot.job_id]),
            promised_date=by_id[slot.job_id].promised_date,
            finishes=slot.finishes,
            pieces=slot.pieces,
        )
        for slot in result.slots
    )

    checks: list[PartCheck] = []
    for job in jobs:
        for part in job.parts:
            if part.status == PartStatus.ORDERED:
                if part.expected_date is not None and part.expected_date <= plan_day:
                    checks.append(
                        PartCheck(
                            part.description, vehicle_label(job.vehicle), True, part.expected_date
                        )
                    )
            elif part.status == PartStatus.NEEDED:
                checks.append(PartCheck(part.description, vehicle_label(job.vehicle), False))
    checks.sort(key=lambda c: (not c.ordered, c.expected_date or date.max, c.vehicle))

    blocked_lines: list[BlockedLine] = []
    for job_id in result.blocked:
        job = by_id[job_id]
        blocking = [p for p in job.parts if p.status in BLOCKING_PART_STATUSES]
        names = ", ".join(p.description for p in blocking) or "piezas"
        dated = [p.expected_date for p in blocking if p.expected_date is not None]
        expected = max(dated) if dated and len(dated) == len(blocking) else None
        blocked_lines.append(BlockedLine(vehicle_label(job.vehicle), names, expected))

    risks = tuple(
        RiskLine(
            vehicle_label(by_id[r.job_id].vehicle), r.promised_date, r.reason, r.remaining_minutes
        )
        for r in result.at_risk
    )
    estimates = tuple(
        EstimateLine(vehicle_label(by_id[i].vehicle), _work_text(by_id[i]))
        for i in result.needs_estimate
    )

    plan_calendar = day_calendar(hours, plan_day, closures)
    hours_label = (
        f"{es.clock(hours.work_start)}–{es.clock(hours.work_end)}"
        if plan_calendar.is_working
        else None
    )
    view = PlanView(
        day=plan_day,
        today=today,
        hours_label=hours_label,
        part_checks=tuple(checks),
        lines=lines,
        blocked=tuple(blocked_lines),
        at_risk=risks,
        needs_estimate=estimates,
        deferred_count=len(result.deferred),
        open_job_count=len(jobs),
        closed_today_reason=closed_today_reason,
        presumed_done=tuple(vehicle_label(job.vehicle) for job in presumed_done),
        assumes_progress=any(
            credit.get(slot.job_id) for slot in result.slots if slot.job_id not in presumed_ids
        ),
    )
    return view, result


def record_plan(
    session: Session, garage: Garage, result: PlanResult, kind: str, now: datetime
) -> PlanSnapshot:
    credit: dict[int, int] = {}
    if result.day == local_now(garage, now).date():
        credit = assumed_progress(session, garage, now)
    snapshot = PlanSnapshot(
        garage_id=garage.id,
        plan_date=result.day,
        kind=kind,
        payload={
            "slot_job_ids": [s.job_id for s in result.slots],
            "slots": [
                {
                    "job_id": s.job_id,
                    "pieces": [[a.isoformat(), b.isoformat()] for a, b in s.pieces],
                }
                for s in result.slots
            ],
            "credit": {str(job_id): minutes for job_id, minutes in credit.items()},
            "blocked": list(result.blocked),
            "at_risk": [r.job_id for r in result.at_risk],
            "planned_minutes": result.planned_minutes,
            "capacity_minutes": result.capacity_minutes,
        },
        created_at=now,
    )
    session.add(snapshot)
    return snapshot


def build_eod_view(session: Session, garage: Garage, now: datetime) -> EodView:
    """What to ask at closing time: planned cars with no news, and missing details."""
    hours = garage_hours(garage)
    now_local = local_now(garage, now)
    today = now_local.date()
    day_start = datetime.combine(today, datetime.min.time(), tzinfo=hours.tz)

    # The plan in force is the last one sent today. Cars an earlier plan of the day had
    # already counted as worked on come first: they are the ones most likely finished.
    snapshot = session.scalars(
        select(PlanSnapshot)
        .where(PlanSnapshot.garage_id == garage.id, PlanSnapshot.plan_date == today)
        .order_by(PlanSnapshot.id.desc())
        .limit(1)
    ).first()
    planned_ids: list[int] = []
    if snapshot is not None:
        earlier = [int(job_id) for job_id in snapshot.payload.get("credit", {})]
        current = [int(job_id) for job_id in snapshot.payload.get("slot_job_ids", [])]
        planned_ids = list(dict.fromkeys(earlier + current))

    # "News" about a car is a word on its progress after the plan in force was sent.
    since = snapshot.created_at if snapshot is not None else day_start
    touched = set(
        session.scalars(
            select(JobEvent.job_id).where(
                JobEvent.garage_id == garage.id,
                JobEvent.created_at > since,
                JobEvent.job_id.is_not(None),
                JobEvent.entity_type == "job",
                JobEvent.field.in_(PROGRESS_FIELDS),
                JobEvent.undone.is_(False),
            )
        )
    )
    jobs = open_jobs(session, garage.id)
    by_id = {job.id: job for job in jobs}
    untouched = tuple(
        vehicle_label(by_id[i].vehicle) for i in planned_ids if i in by_id and i not in touched
    )
    missing_estimate = tuple(
        vehicle_label(j.vehicle)
        for j in jobs
        if j.status != JobStatus.WAITING_PARTS and j.remaining_minutes is None
    )
    # Plates are optional: ask once, on the day the car was added.
    missing_plate = tuple(
        vehicle_label(j.vehicle)
        for j in jobs
        if not j.vehicle.plate and local_now(garage, j.created_at).date() == today
    )
    pending = list(
        session.scalars(
            select(Clarification)
            .where(Clarification.garage_id == garage.id, Clarification.status == "pending")
            .order_by(Clarification.id)
        )
    )
    questions: list[str] = []
    for item in pending:
        labels = ", ".join(str(o.get("label")) for o in item.options)
        text = item.question
        if item.held_summary:
            text = f"«{item.held_summary}»: {text}"
        questions.append(f"{text} ({labels})" if labels else text)
    return EodView(
        today=today,
        untouched=untouched,
        missing_estimate=missing_estimate,
        missing_plate=missing_plate,
        pending_questions=tuple(questions),
    )
