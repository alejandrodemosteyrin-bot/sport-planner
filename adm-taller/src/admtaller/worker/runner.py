"""The background worker: one loop that processes messages and sends what is due."""

from __future__ import annotations

import logging
import signal
import time
from datetime import date, datetime
from types import FrameType

import sentry_sdk

from admtaller.admin.garages import purge_cancelled
from admtaller.config import Settings, get_settings
from admtaller.db import get_session_factory
from admtaller.extraction.client import ClaudeExtractor
from admtaller.models import Message, MessageStatus, utcnow
from admtaller.transcription.base import make_transcriber
from admtaller.whatsapp.client import make_whatsapp_client
from admtaller.whatsapp.outbound import flush_outbox
from admtaller.worker.pipeline import Deps, due_messages, process_message, recover_interrupted
from admtaller.worker.scheduled import run_scheduled

log = logging.getLogger(__name__)


def make_deps(settings: Settings) -> Deps:
    extractor = ClaudeExtractor(settings) if settings.anthropic_api_key else None
    if extractor is None:
        log.warning("ANTHROPIC_API_KEY is not set: messages cannot be interpreted")
    transcriber = make_transcriber(settings)
    if transcriber is None:
        log.warning("no transcription provider configured: voice notes cannot be read")
    return Deps(
        settings=settings,
        whatsapp=make_whatsapp_client(settings),
        extractor=extractor,
        transcriber=transcriber,
    )


def process_due(deps: Deps, now: datetime) -> int:
    """Process every message that is ready. One failure never blocks the others."""
    factory = get_session_factory()
    with factory() as session:
        ids = [m.id for m in due_messages(session, now)]
    handled = 0
    for message_id in ids:
        with factory() as session:
            message = session.get(Message, message_id)
            if message is None or message.status != MessageStatus.QUEUED:
                continue
            try:
                process_message(session, message, deps, now)
                handled += 1
            except Exception as exc:
                session.rollback()
                log.exception("message processing crashed", extra={"message_id": message_id})
                sentry_sdk.capture_exception(exc)
                message = session.get(Message, message_id)
                if message is not None:
                    message.status = MessageStatus.FAILED
                    message.error = f"crash: {type(exc).__name__}"
                    session.commit()
    return handled


def tick(deps: Deps, now: datetime, *, scheduled: bool = True) -> None:
    process_due(deps, now)
    factory = get_session_factory()
    with factory() as session:
        flush_outbox(session, deps.whatsapp, now)
        session.commit()
    if scheduled:
        with factory() as session:
            run_scheduled(session, deps, now)
            session.commit()


def housekeeping(settings: Settings, now: datetime) -> int:
    """Once a day: erase garages cancelled longer ago than the retention period."""
    with get_session_factory()() as session:
        purged = purge_cancelled(session, now, settings.cancelled_retention_days)
        session.commit()
    if purged:
        log.info("cancelled garages erased", extra={"count": purged})
    return purged


def run_forever(settings: Settings | None = None) -> None:
    settings = settings or get_settings()
    deps = make_deps(settings)
    stopping = False

    def stop(_signum: int, _frame: FrameType | None) -> None:
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)

    with get_session_factory()() as session:
        recovered = recover_interrupted(session)
    log.info("worker started", extra={"recovered": recovered, "mode": settings.whatsapp_mode})

    last_minute: tuple[int, int] | None = None
    last_housekeeping: date | None = None
    while not stopping:
        now = utcnow()
        minute = (now.hour, now.minute)
        try:
            tick(deps, now, scheduled=minute != last_minute)
            last_minute = minute
            if now.date() != last_housekeeping:
                last_housekeeping = now.date()
                housekeeping(settings, now)
        except Exception as exc:  # keep the loop alive: the next tick may succeed
            log.exception("worker tick failed")
            sentry_sdk.capture_exception(exc)
        time.sleep(settings.worker_poll_seconds)
    log.info("worker stopped")
