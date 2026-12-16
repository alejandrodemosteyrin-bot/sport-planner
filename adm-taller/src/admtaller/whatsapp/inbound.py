"""Turns Meta's webhook payload into stored messages.

Nothing is processed here: the webhook stores the message and returns at once, and the
worker picks it up. This is also where the "who is allowed in" rules live: unknown numbers
are logged and never answered, and messages for a suspended garage are held, not processed.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from admtaller.models import (
    Direction,
    Garage,
    GarageStatus,
    Mechanic,
    Message,
    MessageStatus,
    MessageType,
)
from admtaller.planner_messages.render import MSG_PAUSED
from admtaller.whatsapp.outbound import queue_text

log = logging.getLogger(__name__)

UNKNOWN_BODY_MAX = 500
# Things a mechanic sends by accident or as a courtesy: stored, never answered.
_SILENT_TYPES = {"sticker", "reaction", "ephemeral", "system", "unsupported"}


@dataclass(frozen=True)
class Inbound:
    wa_id: str
    from_number: str  # E.164 with "+"
    type: str  # MessageType value
    raw_type: str
    body: str | None = None
    media_id: str | None = None
    media_mime: str | None = None


def _number(raw: Any) -> str:
    digits = "".join(ch for ch in str(raw) if ch.isdigit())
    return f"+{digits}"


def _parse_message(item: dict[str, Any]) -> Inbound | None:
    wa_id = item.get("id")
    sender = item.get("from")
    raw_type = str(item.get("type", "unknown"))
    if not wa_id or not sender:
        return None
    base = {"wa_id": str(wa_id), "from_number": _number(sender), "raw_type": raw_type}
    if raw_type == "text":
        return Inbound(
            type=MessageType.TEXT, body=str(item.get("text", {}).get("body", "")), **base
        )
    if raw_type in ("audio", "voice"):
        audio = item.get("audio") or item.get("voice") or {}
        return Inbound(
            type=MessageType.AUDIO,
            media_id=audio.get("id"),
            media_mime=audio.get("mime_type"),
            **base,
        )
    if raw_type == "image":
        image = item.get("image", {})
        return Inbound(
            type=MessageType.IMAGE,
            body=image.get("caption"),
            media_id=image.get("id"),
            media_mime=image.get("mime_type"),
            **base,
        )
    if raw_type == "button":
        button = item.get("button", {})
        return Inbound(
            type=MessageType.BUTTON,
            body=str(button.get("payload") or button.get("text") or ""),
            **base,
        )
    if raw_type == "interactive":
        reply = item.get("interactive", {}).get("button_reply", {})
        return Inbound(
            type=MessageType.BUTTON, body=str(reply.get("id") or reply.get("title") or ""), **base
        )
    return Inbound(type=MessageType.OTHER, **base)


def parse_webhook(payload: dict[str, Any], phone_number_id: str | None = None) -> list[Inbound]:
    """Extract inbound messages. Delivery receipts and other business numbers are skipped."""
    found: list[Inbound] = []
    for entry in payload.get("entry", []) or []:
        for change in entry.get("changes", []) or []:
            value = change.get("value", {}) or {}
            target = (value.get("metadata") or {}).get("phone_number_id")
            if phone_number_id and target and str(target) != str(phone_number_id):
                continue
            for item in value.get("messages", []) or []:
                parsed = _parse_message(item)
                if parsed is not None:
                    found.append(parsed)
    return found


def ingest(session: Session, inbound: Inbound, now: datetime) -> Message | None:
    """Store one inbound message. Returns None for a duplicate delivery."""
    duplicate = session.scalar(select(Message.id).where(Message.wa_message_id == inbound.wa_id))
    if duplicate is not None:
        return None

    mechanic = session.scalars(
        select(Mechanic).where(
            Mechanic.whatsapp_number == inbound.from_number, Mechanic.active.is_(True)
        )
    ).one_or_none()
    garage = session.get(Garage, mechanic.garage_id) if mechanic else None

    message = Message(
        direction=Direction.IN,
        wa_message_id=inbound.wa_id,
        from_number=inbound.from_number,
        type=inbound.type,
        body=inbound.body,
        media_id=inbound.media_id,
        media_mime=inbound.media_mime,
        meta={"wa_type": inbound.raw_type},
        created_at=now,
    )
    notice = False
    if mechanic is None or garage is None or garage.status == GarageStatus.CANCELLED:
        # Not a customer: keep a minimal record for the owner, send nothing back.
        message.status = MessageStatus.IGNORED
        message.body = (inbound.body or "")[:UNKNOWN_BODY_MAX] or None
        message.media_id = None
        message.media_mime = None
    else:
        message.garage_id = garage.id
        message.mechanic_id = mechanic.id
        mechanic.last_inbound_at = now
        if garage.status == GarageStatus.SUSPENDED:
            message.status = MessageStatus.HELD
            today = now.astimezone(ZoneInfo(garage.timezone)).date()
            if garage.last_paused_notice_on != today:
                garage.last_paused_notice_on = today
                notice = True
        elif inbound.raw_type in _SILENT_TYPES:
            message.status = MessageStatus.IGNORED
        else:
            message.status = MessageStatus.QUEUED

    try:
        with session.begin_nested():
            session.add(message)
            session.flush()
    except IntegrityError:
        return None  # delivered twice at the same moment
    if notice and mechanic is not None and garage is not None:
        queue_text(session, garage, mechanic, MSG_PAUSED, now)
    return message
