"""Loads what the model needs to place one message: this garage's records, nothing else."""

from __future__ import annotations

from datetime import date, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from admtaller.extraction.prompt import (
    CALENDAR_DAYS,
    ExtractionContext,
    JobContext,
    PartContext,
    QuestionContext,
    TurnContext,
)
from admtaller.models import (
    OPEN_JOB_STATUSES,
    Clarification,
    Closure,
    Direction,
    Garage,
    Job,
    JobStatus,
    Message,
    MessageStatus,
    MessageType,
    PartStatus,
)
from admtaller.scheduler.calendar import spanish_holiday
from admtaller.scheduler.service import local_now

FINISHED_JOBS_DAYS = 30
FINISHED_JOBS_MAX = 15


def _job_context(job: Job, garage: Garage) -> JobContext:
    vehicle = job.vehicle
    return JobContext(
        job_id=job.id,
        nickname=vehicle.nickname,
        status=job.status,
        make=vehicle.make,
        model=vehicle.model,
        color=vehicle.color,
        plate=vehicle.plate,
        owner_name=vehicle.owner_name,
        aliases=tuple(vehicle.aliases or ()),
        description=job.description,
        work_needed=job.work_needed,
        estimate_minutes=job.estimate_minutes,
        time_spent_minutes=job.time_spent_minutes,
        promised_date=job.promised_date,
        priority=job.priority_override,
        splittable=job.splittable,
        created_on=local_now(garage, job.created_at).date(),
        parts=tuple(
            PartContext(p.id, p.description, p.status, p.expected_date, p.supplier_note)
            for p in sorted(job.parts, key=lambda p: p.id)
            if p.status != PartStatus.CANCELLED
        ),
    )


def build_context(
    session: Session,
    garage: Garage,
    message: Message,
    text: str,
    now: datetime,
    *,
    history: int = 10,
) -> ExtractionContext:
    now_local = local_now(garage, now)
    today = now_local.date()

    open_jobs = list(
        session.scalars(
            select(Job)
            .where(Job.garage_id == garage.id, Job.status.in_(OPEN_JOB_STATUSES))
            .order_by(Job.id)
        )
    )
    finished = list(
        session.scalars(
            select(Job)
            .where(
                Job.garage_id == garage.id,
                Job.status == JobStatus.DONE,
                Job.closed_at >= now - timedelta(days=FINISHED_JOBS_DAYS),
            )
            .order_by(Job.closed_at.desc())
            .limit(FINISHED_JOBS_MAX)
        )
    )

    last_day = today + timedelta(days=CALENDAR_DAYS)
    closed_days: dict[date, str] = {}
    for offset in range(CALENDAR_DAYS):
        day = today + timedelta(days=offset)
        holiday = spanish_holiday(garage.region, day)
        if holiday:
            closed_days[day] = f"festivo ({holiday})"
    for closure in session.scalars(
        select(Closure).where(
            Closure.garage_id == garage.id, Closure.day >= today, Closure.day < last_day
        )
    ):
        closed_days[closure.day] = closure.reason or "cerrado"

    questions = [
        QuestionContext(
            question=c.question,
            options=tuple((int(o["n"]), int(o["job_id"]), str(o["label"])) for o in c.options),
            held_summary=c.held_summary,
            asked=c.status == "asked",
        )
        for c in session.scalars(
            select(Clarification)
            .where(
                Clarification.garage_id == garage.id,
                Clarification.status.in_(("asked", "pending")),
            )
            .order_by(Clarification.id)
        )
    ]

    recent = list(
        session.scalars(
            select(Message)
            .where(
                Message.garage_id == garage.id,
                Message.id != message.id,
                Message.id < message.id,
                Message.status.not_in((MessageStatus.IGNORED, MessageStatus.HELD)),
            )
            .order_by(Message.id.desc())
            .limit(history)
        )
    )
    turns = []
    for item in reversed(recent):
        spoken = item.transcript or item.body
        if not spoken or item.type == MessageType.BUTTON:
            continue
        sender = "mecánico" if item.direction == Direction.IN else "asistente"
        turns.append(TurnContext(sender, local_now(garage, item.created_at), spoken))

    return ExtractionContext(
        now_local=now_local,
        work_days=tuple(garage.work_days),
        work_start=garage.work_start,
        work_end=garage.work_end,
        lunch_start=garage.lunch_start,
        lunch_end=garage.lunch_end,
        closed_days=closed_days,
        open_jobs=tuple(_job_context(j, garage) for j in open_jobs),
        finished_jobs=tuple(_job_context(j, garage) for j in finished),
        questions=tuple(questions),
        conversation=tuple(turns),
        message_text=text,
        message_kind="audio transcrito" if message.type == MessageType.AUDIO else "texto",
    )
