"""Applies validated actions to one garage's data, with a full audit trail.

Rules enforced here, in code, regardless of what the model returned:

* every job, part and vehicle touched must belong to this garage;
* low-confidence car matches are held and turned into a question, never applied;
* at most one question is asked per reply, the rest wait for the end-of-day check;
* every change is written to `job_events`, which is what makes "deshacer" possible.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from admtaller.extraction.schema import NEEDS_JOB, Action, ActionError, ParsedAction, parse_action
from admtaller.models import (
    OPEN_JOB_STATUSES,
    Clarification,
    Closure,
    EventSource,
    Garage,
    Job,
    JobEvent,
    JobStatus,
    Part,
    PartStatus,
    Vehicle,
)
from admtaller.planner_messages.render import Change, render_question

log = logging.getLogger(__name__)

BLOCKING_PART_STATUSES = (PartStatus.NEEDED, PartStatus.ORDERED)
MAX_QUESTION_OPTIONS = 6
_DATE_FIELDS = {"promised_date", "expected_date", "day"}
_DATETIME_FIELDS = {"closed_at", "arrived_at", "last_confirmed_at"}
_ENTITIES: dict[str, type[Any]] = {
    "vehicle": Vehicle,
    "job": Job,
    "part": Part,
    "closure": Closure,
}


@dataclass
class ApplyResult:
    changes: list[Change] = field(default_factory=list)
    question: str | None = None
    plan_requested: bool = False
    plan_day: date | None = None
    review_requested: bool = False
    undone_count: int | None = None  # set when "deshacer" was requested
    reply_text: str | None = None
    rejected: list[str] = field(default_factory=list)
    held: int = 0
    touched_job_ids: set[int] = field(default_factory=set)


def vehicle_label(vehicle: Vehicle) -> str:
    if vehicle.nickname:
        return vehicle.nickname
    parts = [p for p in (vehicle.make, vehicle.model, vehicle.color) if p]
    return " ".join(parts) or f"coche {vehicle.id}"


def _jsonable(value: Any) -> Any:
    if isinstance(value, datetime | date):
        return value.isoformat()
    return value


def _from_json(field_name: str, value: Any) -> Any:
    if value is None:
        return None
    if field_name in _DATE_FIELDS:
        return date.fromisoformat(value)
    if field_name in _DATETIME_FIELDS:
        return datetime.fromisoformat(value)
    return value


class _Recorder:
    """Writes `job_events` rows for one inbound message (one undo batch)."""

    def __init__(
        self,
        session: Session,
        garage_id: int,
        message_id: int | None,
        source: str,
        now: datetime,
    ):
        self.session = session
        self.garage_id = garage_id
        self.message_id = message_id
        self.source = source
        self.now = now

    def _add(self, **kw: Any) -> None:
        self.session.add(
            JobEvent(
                garage_id=self.garage_id,
                message_id=self.message_id,
                source=self.source,
                created_at=self.now,
                **kw,
            )
        )

    def created(self, entity_type: str, entity_id: int, job_id: int | None, snapshot: Any) -> None:
        self._add(
            entity_type=entity_type,
            entity_id=entity_id,
            job_id=job_id,
            action="create",
            new_value=snapshot,
        )

    def deleted(self, entity_type: str, entity_id: int, snapshot: Any) -> None:
        self._add(entity_type=entity_type, entity_id=entity_id, action="delete", old_value=snapshot)

    def set(
        self, entity: Any, entity_type: str, field_name: str, value: Any, job_id: int | None
    ) -> bool:
        """Set an attribute and record the change. Returns False if nothing changed."""
        old = getattr(entity, field_name)
        if old == value:
            return False
        setattr(entity, field_name, value)
        self._add(
            entity_type=entity_type,
            entity_id=entity.id,
            job_id=job_id,
            action="update",
            field=field_name,
            old_value=_jsonable(old),
            new_value=_jsonable(value),
        )
        return True


def _open_jobs(session: Session, garage_id: int) -> list[Job]:
    return list(
        session.scalars(
            select(Job)
            .where(Job.garage_id == garage_id, Job.status.in_(OPEN_JOB_STATUSES))
            .order_by(Job.id)
        )
    )


def _get_job(session: Session, garage_id: int, job_id: int | None) -> Job | None:
    if job_id is None:
        return None
    return session.scalars(
        select(Job).where(Job.id == job_id, Job.garage_id == garage_id)
    ).one_or_none()


def _summarize(parsed: ParsedAction) -> str | None:
    """The model's own short Spanish summary of a held update, if it gave one."""
    summary = parsed.values.get("held_summary")
    return str(summary) if summary else None


def _hold(
    session: Session,
    garage: Garage,
    message_id: int | None,
    parsed: ParsedAction,
    question: str,
    now: datetime,
    *,
    fallback_to_all_open: bool = True,
) -> Clarification:
    """Store an update we could not place, with the cars it might belong to."""
    candidates: list[Job] = []
    seen: set[int] = set()
    for job_id in (*parsed.candidate_job_ids, parsed.job_id):
        job = _get_job(session, garage.id, job_id)
        if job is not None and job.id not in seen and job.status in OPEN_JOB_STATUSES:
            candidates.append(job)
            seen.add(job.id)
    if len(candidates) < 2:
        candidates = _open_jobs(session, garage.id) if fallback_to_all_open else []
    candidates = candidates[:MAX_QUESTION_OPTIONS]
    options = [
        {"n": n, "job_id": job.id, "label": vehicle_label(job.vehicle)}
        for n, job in enumerate(candidates, start=1)
    ]
    clarification = Clarification(
        garage_id=garage.id,
        message_id=message_id,
        question=question,
        options=options,
        held_summary=_summarize(parsed),
        created_at=now,
    )
    session.add(clarification)
    return clarification


def _apply_vehicle_fields(
    rec: _Recorder, vehicle: Vehicle, job: Job, values: dict[str, Any], details: dict[str, Any]
) -> None:
    for name in ("make", "model", "color", "plate", "owner_name"):
        if name in values and rec.set(vehicle, "vehicle", name, values[name], job.id):
            details[name] = values[name]
            if name != "plate" and name != "owner_name":
                details["show_vehicle_fields"] = True
    if "nickname" in values and values["nickname"] != vehicle.nickname:
        old = vehicle.nickname
        aliases = [a for a in vehicle.aliases if a != values["nickname"]]
        if old and old not in aliases:
            aliases.append(old)
        rec.set(vehicle, "vehicle", "aliases", aliases, job.id)
        rec.set(vehicle, "vehicle", "nickname", values["nickname"], job.id)
        details["nickname"] = values["nickname"]
        details["renamed"] = True
    if "alias" in values and values["alias"] not in vehicle.aliases:
        rec.set(vehicle, "vehicle", "aliases", [*vehicle.aliases, values["alias"]], job.id)


def _apply_job_fields(
    rec: _Recorder, job: Job, values: dict[str, Any], details: dict[str, Any], now: datetime
) -> bool:
    """Returns True when the status was set explicitly."""
    explicit_status = False
    for name in ("description", "work_needed", "promised_date", "splittable"):
        if name in values and rec.set(job, "job", name, values[name], job.id):
            details[name] = values[name]
    if "priority" in values and rec.set(
        job, "job", "priority_override", values["priority"], job.id
    ):
        details["priority_override"] = values["priority"]
    if "estimate_minutes" in values and rec.set(
        job, "job", "estimate_minutes", values["estimate_minutes"], job.id
    ):
        details["estimate_minutes"] = values["estimate_minutes"]
        rec.set(job, "job", "estimate_confidence", "high", job.id)
    if "remaining_minutes" in values:
        total = job.time_spent_minutes + values["remaining_minutes"]
        if rec.set(job, "job", "estimate_minutes", total, job.id):
            details["estimate_minutes"] = values["remaining_minutes"]
            rec.set(job, "job", "estimate_confidence", "high", job.id)
    if "status" in values:
        explicit_status = True
        if rec.set(job, "job", "status", values["status"], job.id):
            details["status"] = values["status"]
        if values["status"] == JobStatus.IN_PROGRESS:
            rec.set(job, "job", "started", True, job.id)
        if job.closed_at is not None:  # reopening a closed job
            rec.set(job, "job", "closed_at", None, job.id)
    job.updated_at = now
    return explicit_status


def _find_part(job: Job, parsed: ParsedAction) -> Part | None:
    if parsed.part_id is not None:
        return next((p for p in job.parts if p.id == parsed.part_id), None)
    wanted = str(parsed.values.get("part_description", "")).lower()
    live = [p for p in job.parts if p.status != PartStatus.CANCELLED]
    exact = [p for p in live if p.description.lower() == wanted]
    if len(exact) == 1:
        return exact[0]
    loose = [p for p in live if wanted in p.description.lower() or p.description.lower() in wanted]
    if len(loose) == 1:
        return loose[0]
    blocking = [p for p in live if p.status in BLOCKING_PART_STATUSES]
    return blocking[0] if len(blocking) == 1 and not wanted else None


def _apply_part_fields(
    rec: _Recorder, part: Part, job: Job, values: dict[str, Any], now: datetime
) -> dict[str, Any]:
    changed = "part_status" in values and rec.set(
        part, "part", "status", values["part_status"], job.id
    )
    if changed and values["part_status"] == PartStatus.ARRIVED:
        rec.set(part, "part", "arrived_at", now, job.id)
    if "expected_date" in values:
        rec.set(part, "part", "expected_date", values["expected_date"], job.id)
    if "supplier_note" in values:
        rec.set(part, "part", "supplier_note", values["supplier_note"], job.id)
    rec.set(part, "part", "last_confirmed_at", now, job.id)
    return {"part": part.description, "status": part.status, "expected_date": part.expected_date}


def _sync_parts_status(rec: _Recorder, job: Job, explicit_status: bool) -> bool:
    """Keep the job status in step with its parts. Returns True if it became ready again."""
    blocking = any(p.status in BLOCKING_PART_STATUSES for p in job.parts)
    if blocking:
        workable = (JobStatus.PENDING, JobStatus.IN_PROGRESS, JobStatus.PAUSED)
        if job.status in workable and not explicit_status:
            rec.set(job, "job", "status", JobStatus.WAITING_PARTS, job.id)
        return False
    if job.status == JobStatus.WAITING_PARTS and not explicit_status:
        ready = JobStatus.IN_PROGRESS if job.started else JobStatus.PENDING
        rec.set(job, "job", "status", ready, job.id)
        return True
    return False


def apply_actions(
    session: Session,
    garage: Garage,
    actions: list[Action],
    *,
    message_id: int | None,
    now: datetime,
    today: date,
    confidence_threshold: float = 0.7,
    source: str = EventSource.AI,
) -> ApplyResult:
    result = ApplyResult()
    rec = _Recorder(session, garage.id, message_id, source, now)
    clarifications: list[Clarification] = []
    last_created: Job | None = None
    explicit_status: set[int] = set()
    parts_changed: dict[int, Job] = {}
    part_arrived: set[int] = set()
    job_changes: dict[int, Change] = {}

    def job_change(job: Job, kind: str = "job_updated") -> dict[str, Any]:
        if job.id not in job_changes:
            change = Change(kind, vehicle_label(job.vehicle), {})
            job_changes[job.id] = change
            result.changes.append(change)
        return job_changes[job.id].details

    for action in actions:
        try:
            parsed = parse_action(action, today)
        except ActionError as exc:
            log.warning("action rejected", extra={"garage_id": garage.id, "reason": str(exc)})
            result.rejected.append(str(exc))
            continue
        if parsed.dropped_fields:
            log.info(
                "fields dropped",
                extra={"garage_id": garage.id, "fields": list(parsed.dropped_fields)},
            )
        kind = parsed.type
        v = parsed.values

        if kind == "undo_last":
            result.undone_count = undo_last_batch(session, garage.id, exclude_message_id=message_id)
            continue
        if kind == "request_plan":
            result.plan_requested = True
            result.plan_day = v.get("day")
            continue
        if kind == "request_review":
            result.review_requested = True
            continue
        if kind == "reply":
            result.reply_text = result.reply_text or parsed.text
            continue
        if kind == "ask_clarification":
            clarifications.append(
                _hold(
                    session,
                    garage,
                    message_id,
                    parsed,
                    parsed.text,
                    now,
                    fallback_to_all_open=False,
                )
            )
            continue
        if kind == "set_closure":
            _apply_closure(session, rec, garage, v, result)
            continue

        if kind == "create_job":
            if parsed.confidence < confidence_threshold:
                question = f"¿«{v['nickname']}» es un coche nuevo o es uno de estos?"
                clarifications.append(_hold(session, garage, message_id, parsed, question, now))
                result.held += 1
                continue
            last_created = _create_job(session, rec, garage, v, now)
            shown = ("work_needed", "description", "estimate_minutes", "promised_date", "plate")
            details: dict[str, Any] = {k: v[k] for k in shown if k in v}
            if v.get("priority"):
                details["priority_override"] = True
            if v.get("status") in (JobStatus.IN_PROGRESS, JobStatus.PAUSED):
                details["status"] = v["status"]
            change = Change("job_created", vehicle_label(last_created.vehicle), details)
            job_changes[last_created.id] = change
            result.changes.append(change)
            result.touched_job_ids.add(last_created.id)
            if "status" in v:
                explicit_status.add(last_created.id)
            continue

        assert kind in NEEDS_JOB
        if parsed.job_id is None and last_created is not None:
            job: Job | None = last_created
            confident = True
        else:
            job = _get_job(session, garage.id, parsed.job_id)
            confident = parsed.confidence >= confidence_threshold
        if job is None:
            result.rejected.append(f"{kind}: job {parsed.job_id} not found in this garage")
            continue
        if not confident:
            question = "No tengo claro a qué coche te refieres. ¿Cuál es?"
            clarifications.append(_hold(session, garage, message_id, parsed, question, now))
            result.held += 1
            continue

        result.touched_job_ids.add(job.id)
        label = vehicle_label(job.vehicle)

        if kind == "update_job":
            details = job_change(job)
            _apply_vehicle_fields(rec, job.vehicle, job, v, details)
            if _apply_job_fields(rec, job, v, details, now):
                explicit_status.add(job.id)
        elif kind == "add_part":
            part = Part(
                garage_id=garage.id,
                job=job,
                description=v["part_description"],
                status=v.get("part_status", PartStatus.NEEDED),
                expected_date=v.get("expected_date"),
                supplier_note=v.get("supplier_note"),
                last_confirmed_at=now,
                created_at=now,
            )
            if part.status == PartStatus.ARRIVED:
                part.arrived_at = now
            session.add(part)
            session.flush()
            rec.created("part", part.id, job.id, {"description": part.description})
            parts_changed[job.id] = job
            result.changes.append(
                Change(
                    "part_added",
                    label,
                    {
                        "part": part.description,
                        "status": part.status,
                        "expected_date": part.expected_date,
                    },
                )
            )
        elif kind == "update_part":
            found = _find_part(job, parsed)
            if found is None:
                result.rejected.append(f"update_part: no matching part on job {job.id}")
                continue
            before = found.status
            details = _apply_part_fields(rec, found, job, v, now)
            parts_changed[job.id] = job
            if found.status == PartStatus.ARRIVED and before != PartStatus.ARRIVED:
                part_arrived.add(job.id)
            result.changes.append(Change("part_updated", label, details))
        elif kind == "log_time":
            rec.set(job, "job", "time_spent_minutes", job.time_spent_minutes + v["minutes"], job.id)
            rec.set(job, "job", "started", True, job.id)
            if job.status == JobStatus.PENDING:
                rec.set(job, "job", "status", JobStatus.IN_PROGRESS, job.id)
            if "remaining_minutes" in v:
                total = job.time_spent_minutes + v["remaining_minutes"]
                rec.set(job, "job", "estimate_minutes", total, job.id)
            job.updated_at = now
            result.changes.append(
                Change(
                    "time_logged",
                    label,
                    {"minutes": v["minutes"], "remaining_minutes": job.remaining_minutes},
                )
            )
        elif kind == "close_job":
            rec.set(job, "job", "status", v["outcome"], job.id)
            rec.set(job, "job", "closed_at", now, job.id)
            job.updated_at = now
            explicit_status.add(job.id)
            result.changes.append(Change("job_closed", label, {"status": v["outcome"]}))

    session.flush()
    for job in parts_changed.values():
        if job.status not in OPEN_JOB_STATUSES:
            continue
        session.refresh(job, ["parts"])
        became_ready = _sync_parts_status(rec, job, job.id in explicit_status)
        if became_ready and job.id in part_arrived:
            result.changes.append(Change("job_ready", vehicle_label(job.vehicle), {}))

    # Drop "job_updated" changes that ended up with nothing to report.
    result.changes = [c for c in result.changes if c.kind != "job_updated" or c.details]

    if clarifications:
        first = clarifications[0]
        first.status = "asked"
        first.ask_count = 1
        first.asked_at = now
        result.question = render_question(
            first.question, [(o["n"], o["label"]) for o in first.options]
        )
    session.flush()
    return result


def _create_job(
    session: Session, rec: _Recorder, garage: Garage, v: dict[str, Any], now: datetime
) -> Job:
    vehicle = Vehicle(
        garage_id=garage.id,
        nickname=v["nickname"],
        make=v.get("make"),
        model=v.get("model"),
        color=v.get("color"),
        plate=v.get("plate"),
        owner_name=v.get("owner_name"),
        aliases=[v["alias"]] if v.get("alias") else [],
        created_at=now,
    )
    status = v.get("status", JobStatus.PENDING)
    job = Job(
        garage_id=garage.id,
        vehicle=vehicle,
        description=v.get("description"),
        work_needed=v.get("work_needed"),
        status=status,
        estimate_minutes=v.get("estimate_minutes"),
        estimate_confidence="high" if v.get("estimate_minutes") else None,
        promised_date=v.get("promised_date"),
        priority_override=bool(v.get("priority", False)),
        splittable=bool(v.get("splittable", False)),
        started=status == JobStatus.IN_PROGRESS,
        created_at=now,
        updated_at=now,
    )
    session.add_all([vehicle, job])
    session.flush()
    rec.created("vehicle", vehicle.id, job.id, {"nickname": vehicle.nickname})
    rec.created("job", job.id, job.id, {"vehicle_id": vehicle.id})
    return job


def _apply_closure(
    session: Session, rec: _Recorder, garage: Garage, v: dict[str, Any], result: ApplyResult
) -> None:
    day: date = v["day"]
    closed = v.get("closed", True)
    existing = session.scalars(
        select(Closure).where(Closure.garage_id == garage.id, Closure.day == day)
    ).one_or_none()
    if closed and existing is None:
        closure = Closure(garage_id=garage.id, day=day, reason=v.get("reason"))
        session.add(closure)
        session.flush()
        rec.created("closure", closure.id, None, {"day": day.isoformat()})
        result.changes.append(Change("closure_set", "", {"day": day}))
    elif not closed and existing is not None:
        rec.deleted(
            "closure", existing.id, {"day": existing.day.isoformat(), "reason": existing.reason}
        )
        session.delete(existing)
        result.changes.append(Change("closure_removed", "", {"day": day}))


def undo_last_batch(session: Session, garage_id: int, exclude_message_id: int | None = None) -> int:
    """Revert every change made from the most recent message that changed something.

    Returns the number of changes reverted (0 when there is nothing to undo).
    """
    query = select(func.max(JobEvent.message_id)).where(
        JobEvent.garage_id == garage_id,
        JobEvent.undone.is_(False),
        JobEvent.source == EventSource.AI,
        JobEvent.message_id.is_not(None),
    )
    if exclude_message_id is not None:
        query = query.where(JobEvent.message_id != exclude_message_id)
    batch = session.scalar(query)
    if batch is None:
        return 0
    events = list(
        session.scalars(
            select(JobEvent)
            .where(
                JobEvent.garage_id == garage_id,
                JobEvent.message_id == batch,
                JobEvent.undone.is_(False),
            )
            .order_by(JobEvent.id.desc())
        )
    )
    for event in events:
        model = _ENTITIES.get(event.entity_type)
        if model is None:
            continue
        if event.action == "delete" and event.entity_type == "closure":
            old = event.old_value or {}
            session.add(
                Closure(
                    garage_id=garage_id,
                    day=date.fromisoformat(old["day"]),
                    reason=old.get("reason"),
                )
            )
        else:
            entity = session.get(model, event.entity_id)
            if entity is not None and getattr(entity, "garage_id", garage_id) == garage_id:
                if event.action == "create":
                    session.refresh(entity)  # children may already be gone
                    session.delete(entity)
                elif event.action == "update" and event.field:
                    setattr(entity, event.field, _from_json(event.field, event.old_value))
        event.undone = True
        session.flush()
    return len(events)
