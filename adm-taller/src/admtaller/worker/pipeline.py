"""Processes one inbound message from start to finish.

Receive (already done by the webhook) -> transcribe -> load context -> extract -> apply ->
reply. Database changes are committed before the reply is sent, so the mechanic is never
told something was saved when it was not.
"""

from __future__ import annotations

import logging
import unicodedata
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from admtaller.config import Settings
from admtaller.extraction.apply import ApplyResult, apply_actions, undo_last_batch, vehicle_label
from admtaller.extraction.client import ExtractionError, ExtractionUnavailable, Extractor
from admtaller.extraction.context import build_context
from admtaller.models import (
    OPEN_JOB_STATUSES,
    Clarification,
    Direction,
    Garage,
    GarageStatus,
    Job,
    Mechanic,
    Message,
    MessageStatus,
    MessageType,
    PlanSnapshot,
)
from admtaller.planner_messages import render
from admtaller.scheduler.service import build_eod_view, build_plan_view, local_now, record_plan
from admtaller.transcription.base import Transcriber, TranscriptionError
from admtaller.whatsapp.client import WhatsAppClient, WhatsAppError
from admtaller.whatsapp.outbound import send_text
from admtaller.whatsapp.templates import BUTTON_PLAN, BUTTON_REVIEW

log = logging.getLogger(__name__)

RETRY_DELAYS = (timedelta(seconds=30), timedelta(minutes=2), timedelta(minutes=10))
# Single words handled without calling the model: cheap, instant and always the same.
_KEYWORDS = {
    "deshacer": "undo",
    "deshaz": "undo",
    "plan": "plan",
    "el plan": "plan",
    "ver plan": "plan",
    "repaso": "review",
    "ver repaso": "review",
}


@dataclass
class Deps:
    settings: Settings
    whatsapp: WhatsAppClient
    extractor: Extractor | None = None
    transcriber: Transcriber | None = None


RESEND_MIN_MINUTES = 60  # plannable time left today below which no changed plan is sent


class _Retry(Exception):
    """A temporary failure: try the message again later."""

    def __init__(self, reason: str, give_up_text: str):
        super().__init__(reason)
        self.give_up_text = give_up_text


class _GiveUp(Exception):
    """A failure that retrying will not fix."""

    def __init__(self, reason: str, tell: str | None):
        super().__init__(reason)
        self.tell = tell


def _keyword(text: str) -> str | None:
    plain = unicodedata.normalize("NFKD", text.lower()).encode("ascii", "ignore").decode()
    plain = " ".join(plain.replace("*", " ").strip(" .!?¿¡").split())
    return _KEYWORDS.get(plain)


# --- replies ------------------------------------------------------------------------------


def plan_texts(
    session: Session,
    garage: Garage,
    now: datetime,
    settings: Settings,
    *,
    kind: str,
    target_day: date | None = None,
    lead: str | None = None,
) -> list[str]:
    view, result = build_plan_view(session, garage, now, target_day=target_day)
    record_plan(session, garage, result, kind, now)
    return render.render_plan(view, max_chars=settings.plan_max_chars, lead=lead)


def review_text(session: Session, garage: Garage, now: datetime) -> str:
    """The end-of-day check. Questions it shows are counted as asked."""
    view = build_eod_view(session, garage, now)
    for item in session.scalars(
        select(Clarification).where(
            Clarification.garage_id == garage.id, Clarification.status == "pending"
        )
    ):
        item.status = "asked"
        item.ask_count += 1
        item.asked_at = now
    return render.render_eod_check(view) or render.MSG_REVIEW_NOTHING


def _plan_changed(session: Session, garage: Garage, now: datetime, touched: set[int]) -> bool:
    """True when the plan already sent for today needs sending again: the cars it listed
    are now in a different order, or a car that matters has entered today's list. A car
    matters if this message was about it, or it has a promised date, or it is urgent.
    A car without a date that merely fills a gap at the end of the day is not news."""
    today = local_now(garage, now).date()
    snapshot = session.scalars(
        select(PlanSnapshot)
        .where(PlanSnapshot.garage_id == garage.id, PlanSnapshot.plan_date == today)
        .order_by(PlanSnapshot.id.desc())
        .limit(1)
    ).first()
    if snapshot is None:
        return False  # no plan sent today: nothing to correct
    view, result = build_plan_view(session, garage, now)
    if view.day != today:
        return False
    if result.capacity_minutes < RESEND_MIN_MINUTES:
        return False  # the day is nearly over: a new plan now is noise
    before = [int(i) for i in snapshot.payload.get("slot_job_ids", [])]
    after = [slot.job_id for slot in result.slots]
    if [i for i in before if i in set(after)] != [i for i in after if i in set(before)]:
        return True
    entered = [i for i in after if i not in set(before)]
    if not entered:
        return False
    jobs = session.scalars(select(Job).where(Job.id.in_(entered)))
    return any(
        job.id in touched or job.promised_date is not None or job.priority_override for job in jobs
    )


def _missing_estimates(session: Session, garage: Garage, job_ids: set[int]) -> list[str]:
    if not job_ids:
        return []
    jobs = session.scalars(
        select(Job)
        .where(Job.garage_id == garage.id, Job.id.in_(job_ids), Job.status.in_(OPEN_JOB_STATUSES))
        .order_by(Job.id)
    )
    return [vehicle_label(j.vehicle) for j in jobs if j.remaining_minutes is None]


def _settle_questions(
    session: Session, garage: Garage, message: Message, result: ApplyResult, now: datetime
) -> None:
    """Close the questions the mechanic had in front of them when this message arrived.

    Answered ones are resolved. Ignored ones go back to the list for the end-of-day
    check, and are dropped after being asked twice so the assistant never nags.
    """
    created = any(c.kind == "job_created" for c in result.changes)
    asked_again = result.question is not None
    for item in session.scalars(
        select(Clarification).where(
            Clarification.garage_id == garage.id, Clarification.status == "asked"
        )
    ):
        if item.message_id == message.id:
            continue  # asked by this very message
        option_jobs = {int(o["job_id"]) for o in item.options}
        answered = not option_jobs or bool(option_jobs & result.touched_job_ids) or created
        if answered or asked_again:
            item.status = "resolved"
            item.resolved_at = now
        elif item.ask_count >= 2:
            item.status = "expired"
        else:
            item.status = "pending"


# --- the pipeline -------------------------------------------------------------------------


def _text_of(session: Session, message: Message, deps: Deps) -> str:
    """The words of the message: its text, or the transcript of its audio."""
    if message.type != MessageType.AUDIO:
        return (message.body or "").strip()
    if message.transcript:
        return message.transcript  # transcribed on an earlier attempt
    if deps.transcriber is None:
        raise _GiveUp("transcription is not configured", render.MSG_AUDIO_NOT_AVAILABLE)
    if not message.media_id:
        raise _GiveUp("audio without media id", render.MSG_AUDIO_FAILED)
    try:
        audio, mime = deps.whatsapp.download_media(message.media_id)
    except WhatsAppError as exc:
        if exc.transient:
            raise _Retry(f"media download: {exc}", render.MSG_AUDIO_FAILED) from exc
        raise _GiveUp(f"media download: {exc}", render.MSG_AUDIO_FAILED) from exc
    try:
        transcript = deps.transcriber.transcribe(audio, message.media_mime or mime)
    except TranscriptionError as exc:
        if exc.transient:
            raise _Retry(f"transcription: {exc}", render.MSG_AUDIO_FAILED) from exc
        raise _GiveUp(f"transcription: {exc}", render.MSG_AUDIO_FAILED) from exc
    # The audio itself is never written to disk or to the database.
    if not transcript.text:
        raise _GiveUp("empty transcript", render.MSG_AUDIO_FAILED)
    message.transcript = transcript.text
    if transcript.duration_seconds is not None:
        message.audio_seconds = transcript.duration_seconds
    session.commit()
    return transcript.text


def _replies(
    session: Session, garage: Garage, message: Message, deps: Deps, now: datetime
) -> list[str]:
    settings = deps.settings
    today = local_now(garage, now).date()

    if message.type == MessageType.OTHER:
        return [render.MSG_UNSUPPORTED]
    if message.type == MessageType.IMAGE and not (message.body or "").strip():
        return [render.MSG_IMAGE_STORED]
    if message.type == MessageType.BUTTON and message.body == BUTTON_PLAN:
        return plan_texts(session, garage, now, settings, kind="on_demand")
    if message.type == MessageType.BUTTON and message.body == BUTTON_REVIEW:
        return [review_text(session, garage, now)]

    text = _text_of(session, message, deps)
    if not text:
        return []

    shortcut = _keyword(text)
    if shortcut == "undo":
        undone = undo_last_batch(session, garage.id, exclude_message_id=message.id)
        return [render.render_undo(undone)]
    if shortcut == "plan":
        return plan_texts(session, garage, now, settings, kind="on_demand")
    if shortcut == "review":
        return [review_text(session, garage, now)]

    if deps.extractor is None:
        raise _GiveUp("the Claude API is not configured", render.MSG_PROCESSING_FAILED)
    context = build_context(
        session, garage, message, text, now, history=settings.context_message_count
    )
    try:
        extraction = deps.extractor.extract(context)
    except ExtractionUnavailable as exc:
        raise _Retry(f"extraction: {exc}", render.MSG_PROCESSING_FAILED) from exc
    except ExtractionError as exc:
        raise _GiveUp(f"extraction: {exc}", render.MSG_COULD_NOT_PROCESS) from exc

    usage = extraction.usage
    # Cache writes are counted with the regular input tokens.
    message.llm_input_tokens = usage.input_tokens + usage.cache_write_tokens
    message.llm_output_tokens = usage.output_tokens
    message.llm_cache_read_tokens = usage.cache_read_tokens
    message.meta = {
        **message.meta,
        "model": usage.model,
        "actions": [a.model_dump() for a in extraction.actions],
    }

    try:
        with session.begin_nested():
            result = apply_actions(
                session,
                garage,
                extraction.actions,
                message_id=message.id,
                now=now,
                today=today,
                confidence_threshold=settings.match_confidence_threshold,
            )
            _settle_questions(session, garage, message, result, now)
    except Exception as exc:
        log.exception("apply failed", extra={"message_id": message.id})
        raise _GiveUp(f"apply: {type(exc).__name__}", render.MSG_COULD_NOT_PROCESS) from exc
    if result.rejected:
        message.meta = {**message.meta, "rejected": result.rejected}

    texts: list[str] = []
    if result.undone_count is not None:
        texts.append(render.render_undo(result.undone_count))
    confirmation = render.render_confirmation(
        result.changes,
        today,
        question=result.question,
        reply=result.reply_text,
        rejected=len(result.rejected),
        missing_estimates=_missing_estimates(session, garage, result.touched_job_ids),
    )
    if confirmation:
        texts.append(confirmation)
    if result.plan_requested:
        texts += plan_texts(
            session, garage, now, settings, kind="on_demand", target_day=result.plan_day
        )
    elif (result.changes or result.undone_count) and _plan_changed(
        session, garage, now, result.touched_job_ids
    ):
        texts += plan_texts(
            session, garage, now, settings, kind="on_demand", lead=render.PLAN_CHANGED_LEAD
        )
    if result.review_requested:
        texts.append(review_text(session, garage, now))
    if not texts and extraction.actions:
        texts.append(render.MSG_NOTHING_UNDERSTOOD)
    return texts


def process_message(session: Session, message: Message, deps: Deps, now: datetime) -> None:
    """Process one stored inbound message and reply. Commits its own work."""
    garage = session.get(Garage, message.garage_id) if message.garage_id else None
    mechanic = session.get(Mechanic, message.mechanic_id) if message.mechanic_id else None
    if garage is None or mechanic is None:
        message.status = MessageStatus.IGNORED
        session.commit()
        return
    if garage.status != GarageStatus.ACTIVE:
        # Suspended in the meantime: keep the message, spend nothing on it.
        message.status = MessageStatus.HELD
        session.commit()
        return

    message.status = MessageStatus.PROCESSING
    message.attempts += 1
    session.commit()

    texts: list[str]
    try:
        texts = _replies(session, garage, message, deps, now)
        message.status = MessageStatus.DONE
        message.error = None
    except _Retry as retry:
        session.rollback()
        if message.attempts < deps.settings.max_processing_attempts:
            delay = RETRY_DELAYS[min(message.attempts - 1, len(RETRY_DELAYS) - 1)]
            message.status = MessageStatus.QUEUED
            message.error = str(retry)[:500]
            message.meta = {**message.meta, "retry_at": (now + delay).isoformat()}
            session.commit()
            log.warning("will retry", extra={"message_id": message.id, "reason": str(retry)})
            return
        message.status = MessageStatus.FAILED
        message.error = str(retry)[:500]
        texts = [retry.give_up_text]
    except _GiveUp as failure:
        session.rollback()
        message.status = MessageStatus.FAILED
        message.error = str(failure)[:500]
        texts = [failure.tell] if failure.tell else []
    message.processed_at = now
    session.commit()

    for text in texts:
        send_text(session, deps.whatsapp, garage, mechanic, text, now, reply_to=message.id)
    session.commit()
    log.info(
        "message processed",
        extra={"message_id": message.id, "garage_id": garage.id, "status": message.status},
    )


def due_messages(session: Session, now: datetime, limit: int = 20) -> list[Message]:
    """Queued inbound messages ready to process, oldest first, in order within a garage."""
    queued = session.scalars(
        select(Message)
        .where(Message.direction == Direction.IN, Message.status == MessageStatus.QUEUED)
        .order_by(Message.id)
        .limit(200)
    )
    waiting_garages: set[int | None] = set()
    due: list[Message] = []
    for message in queued:
        if message.garage_id in waiting_garages:
            continue  # an earlier message of this garage is waiting for a retry
        retry_at = message.meta.get("retry_at")
        if retry_at and datetime.fromisoformat(retry_at) > now:
            waiting_garages.add(message.garage_id)
            continue
        due.append(message)
        if len(due) >= limit:
            break
    return due


def recover_interrupted(session: Session) -> int:
    """Messages left in `processing` by a crash go back to the queue."""
    stuck = list(
        session.scalars(
            select(Message).where(
                Message.direction == Direction.IN, Message.status == MessageStatus.PROCESSING
            )
        )
    )
    for message in stuck:
        message.status = MessageStatus.QUEUED
    session.commit()
    return len(stuck)
