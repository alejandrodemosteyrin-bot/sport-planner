"""Sending messages to a mechanic and keeping a record of every one.

Two paths: `send_*` calls WhatsApp right away (used by the worker), and `queue_*` writes
the message to the outbox for the worker to send (used by the webhook and the dashboard,
which must answer fast and must not lose a message if WhatsApp is briefly down).
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from admtaller.models import Direction, Garage, Mechanic, Message, MessageStatus, MessageType
from admtaller.whatsapp.client import WhatsAppClient, WhatsAppError
from admtaller.whatsapp.templates import render_template

log = logging.getLogger(__name__)

# WhatsApp allows free-form replies for 24 hours after the mechanic's last message.
# A small margin avoids racing the limit.
REPLY_WINDOW = timedelta(hours=24) - timedelta(minutes=5)
MAX_SEND_ATTEMPTS = 5


def window_open(mechanic: Mechanic, now: datetime) -> bool:
    return mechanic.last_inbound_at is not None and now - mechanic.last_inbound_at < REPLY_WINDOW


def _row(
    garage: Garage,
    mechanic: Mechanic,
    now: datetime,
    *,
    body: str,
    template: str | None,
    params: Sequence[str] = (),
    reply_to: int | None = None,
) -> Message:
    meta: dict[str, object] = {}
    if template:
        meta = {"template": template, "params": [str(p) for p in params]}
    if reply_to is not None:
        meta["reply_to"] = reply_to
    return Message(
        garage_id=garage.id,
        mechanic_id=mechanic.id,
        direction=Direction.OUT,
        type=MessageType.TEMPLATE if template else MessageType.TEXT,
        body=body,
        status=MessageStatus.QUEUED,
        meta=meta,
        created_at=now,
    )


def _deliver(client: WhatsAppClient, mechanic: Mechanic, message: Message, now: datetime) -> bool:
    """Try to send one stored message. Returns True when WhatsApp accepted it."""
    message.attempts += 1
    try:
        if message.type == MessageType.TEMPLATE:
            wa_id = client.send_template(
                mechanic.whatsapp_number, message.meta["template"], message.meta["params"]
            )
        else:
            wa_id = client.send_text(mechanic.whatsapp_number, message.body or "")
    except WhatsAppError as exc:
        message.error = str(exc)[:500]
        if not exc.transient or message.attempts >= MAX_SEND_ATTEMPTS:
            message.status = MessageStatus.SEND_FAILED
        log.warning(
            "whatsapp send failed",
            extra={"message_id": message.id, "code": exc.code, "transient": exc.transient},
        )
        return False
    message.wa_message_id = wa_id or None
    message.status = MessageStatus.SENT
    message.error = None
    message.processed_at = now
    return True


def send_text(
    session: Session,
    client: WhatsAppClient,
    garage: Garage,
    mechanic: Mechanic,
    body: str,
    now: datetime,
    *,
    reply_to: int | None = None,
) -> Message:
    message = _row(garage, mechanic, now, body=body, template=None, reply_to=reply_to)
    session.add(message)
    session.flush()
    if not _deliver(client, mechanic, message, now) and message.status == MessageStatus.QUEUED:
        log.info("left in outbox for retry", extra={"message_id": message.id})
    session.flush()
    return message


def send_template(
    session: Session,
    client: WhatsAppClient,
    garage: Garage,
    mechanic: Mechanic,
    name: str,
    params: Sequence[str],
    now: datetime,
) -> Message:
    message = _row(
        garage, mechanic, now, body=render_template(name, params), template=name, params=params
    )
    session.add(message)
    session.flush()
    _deliver(client, mechanic, message, now)
    session.flush()
    return message


def queue_text(
    session: Session, garage: Garage, mechanic: Mechanic, body: str, now: datetime
) -> Message:
    message = _row(garage, mechanic, now, body=body, template=None)
    session.add(message)
    return message


def queue_template(
    session: Session,
    garage: Garage,
    mechanic: Mechanic,
    name: str,
    params: Sequence[str],
    now: datetime,
) -> Message:
    message = _row(
        garage, mechanic, now, body=render_template(name, params), template=name, params=params
    )
    session.add(message)
    return message


def flush_outbox(session: Session, client: WhatsAppClient, now: datetime, limit: int = 50) -> int:
    """Send messages waiting in the outbox. Returns how many were accepted."""
    waiting = list(
        session.scalars(
            select(Message)
            .where(Message.direction == Direction.OUT, Message.status == MessageStatus.QUEUED)
            .order_by(Message.id)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
    )
    sent = 0
    for message in waiting:
        mechanic = session.get(Mechanic, message.mechanic_id) if message.mechanic_id else None
        if mechanic is None:
            message.status = MessageStatus.SEND_FAILED
            message.error = "mechanic no longer exists"
            continue
        if message.type == MessageType.TEXT and not window_open(mechanic, now):
            message.status = MessageStatus.SEND_FAILED
            message.error = "24-hour window closed before the message could be sent"
            continue
        if _deliver(client, mechanic, message, now):
            sent += 1
    session.flush()
    return sent
