"""Numbers for the Health screen: today's activity, what is failing, and usage per garage.

Costs are shown only when the owner has entered unit prices: this project does not ship
price lists, because none of them have been checked against the providers' current rates.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from admtaller.config import Settings
from admtaller.models import (
    Direction,
    Garage,
    Message,
    MessageStatus,
    MessageType,
    Setting,
)

OWNER_TZ = ZoneInfo("Europe/Madrid")
UNIT_PRICES_KEY = "unit_prices"
PRICE_FIELDS = (
    ("whatsapp_template_eur", "WhatsApp template message (each)"),
    ("transcription_per_minute_eur", "Transcription (per audio minute)"),
    ("llm_input_per_mtok_eur", "Claude input (per million tokens)"),
    ("llm_cache_read_per_mtok_eur", "Claude cached input (per million tokens)"),
    ("llm_output_per_mtok_eur", "Claude output (per million tokens)"),
)


@dataclass(frozen=True)
class Integration:
    name: str
    ready: bool
    detail: str


@dataclass(frozen=True)
class UsageRow:
    garage_id: int
    garage_name: str
    messages: int
    audio_minutes: float
    templates: int
    input_tokens: int
    cache_read_tokens: int
    output_tokens: int
    cost_eur: float | None


def integrations(settings: Settings) -> list[Integration]:
    whatsapp_ready = settings.whatsapp_mode == "live" and all(
        (
            settings.whatsapp_access_token,
            settings.whatsapp_phone_number_id,
            settings.whatsapp_app_secret,
            settings.whatsapp_verify_token,
        )
    )
    if settings.whatsapp_mode != "live":
        whatsapp_detail = "Log mode: messages are written to the log, not sent."
    elif whatsapp_ready:
        whatsapp_detail = "Credentials are set."
    else:
        whatsapp_detail = "Live mode, but a WhatsApp credential is missing."
    provider = settings.transcription_provider
    transcription_ready = (provider == "openai" and bool(settings.openai_api_key)) or (
        provider == "deepgram" and bool(settings.deepgram_api_key)
    )
    return [
        Integration("WhatsApp", whatsapp_ready, whatsapp_detail),
        Integration(
            "Voice note transcription",
            transcription_ready,
            f"Provider: {provider}." if transcription_ready else "No provider key is set.",
        ),
        Integration(
            "Claude (message understanding)",
            bool(settings.anthropic_api_key),
            f"Model: {settings.anthropic_model}."
            if settings.anthropic_api_key
            else "ANTHROPIC_API_KEY is not set.",
        ),
        Integration(
            "Error reporting (Sentry)",
            bool(settings.sentry_dsn),
            "Connected." if settings.sentry_dsn else "SENTRY_DSN is not set.",
        ),
    ]


def _count(session: Session, *conditions: Any) -> int:
    return int(session.scalar(select(func.count()).select_from(Message).where(*conditions)) or 0)


def today_summary(session: Session, now: datetime) -> dict[str, Any]:
    start = now.astimezone(OWNER_TZ).replace(hour=0, minute=0, second=0, microsecond=0)
    inbound = (Message.direction == Direction.IN, Message.created_at >= start)
    outbound = (Message.direction == Direction.OUT, Message.created_at >= start)
    failed = (*inbound, Message.status == MessageStatus.FAILED)
    oldest = session.scalar(
        select(func.min(Message.created_at)).where(
            Message.direction == Direction.IN, Message.status == MessageStatus.QUEUED
        )
    )
    last_sent = session.scalar(
        select(func.max(Message.processed_at)).where(
            Message.direction == Direction.OUT, Message.status == MessageStatus.SENT
        )
    )
    last_error = session.scalars(
        select(Message)
        .where(Message.direction == Direction.OUT, Message.status == MessageStatus.SEND_FAILED)
        .order_by(Message.id.desc())
        .limit(1)
    ).first()
    return {
        "received": _count(session, *inbound, Message.garage_id.is_not(None)),
        "processed": _count(session, *inbound, Message.status == MessageStatus.DONE),
        "held": _count(session, *inbound, Message.status == MessageStatus.HELD),
        "unknown_numbers": _count(session, *inbound, Message.garage_id.is_(None)),
        "failed": _count(session, *failed),
        "failed_audio": _count(
            session,
            *failed,
            Message.error.like("transcription%") | Message.error.like("media download%"),
        ),
        # Every other failure: the model call, applying its answer, or a missing API key.
        "failed_ai": _count(
            session,
            *failed,
            Message.error.is_(None)
            | ~(Message.error.like("transcription%") | Message.error.like("media download%")),
        ),
        "replies_sent": _count(session, *outbound, Message.status == MessageStatus.SENT),
        "templates_sent": _count(
            session,
            *outbound,
            Message.status == MessageStatus.SENT,
            Message.type == MessageType.TEMPLATE,
        ),
        "send_failed": _count(session, *outbound, Message.status == MessageStatus.SEND_FAILED),
        "queued": _count(
            session, Message.direction == Direction.IN, Message.status == MessageStatus.QUEUED
        ),
        "oldest_queued_minutes": int((now - oldest).total_seconds() // 60) if oldest else None,
        "last_sent_at": last_sent,
        "last_send_error": last_error,
    }


def recent_failures(session: Session, now: datetime, limit: int = 20) -> list[Message]:
    return list(
        session.scalars(
            select(Message)
            .where(
                Message.direction == Direction.IN,
                Message.status == MessageStatus.FAILED,
                Message.created_at >= now - timedelta(days=7),
            )
            .order_by(Message.id.desc())
            .limit(limit)
        )
    )


def retry_failed(session: Session, now: datetime, hours: int = 48) -> int:
    """Put recently failed inbound messages back in the queue."""
    failed = list(
        session.scalars(
            select(Message).where(
                Message.direction == Direction.IN,
                Message.status == MessageStatus.FAILED,
                Message.garage_id.is_not(None),
                Message.created_at >= now - timedelta(hours=hours),
            )
        )
    )
    for message in failed:
        message.status = MessageStatus.QUEUED
        message.attempts = 0
        message.meta = {k: v for k, v in message.meta.items() if k != "retry_at"}
    return len(failed)


def unit_prices(session: Session) -> dict[str, float]:
    row = session.get(Setting, UNIT_PRICES_KEY)
    stored = row.value if row is not None and isinstance(row.value, dict) else {}
    prices: dict[str, float] = {}
    for key, _label in PRICE_FIELDS:
        try:
            if stored.get(key) not in (None, ""):
                prices[key] = float(stored[key])
        except (TypeError, ValueError):
            continue
    return prices


def save_unit_prices(session: Session, form: dict[str, Any]) -> dict[str, float]:
    prices: dict[str, float] = {}
    for key, label in PRICE_FIELDS:
        raw = str(form.get(key, "")).strip().replace(",", ".")
        if not raw:
            continue
        try:
            value = float(raw)
        except ValueError as exc:
            raise ValueError(f"{label}: enter a number.") from exc
        if value < 0:
            raise ValueError(f"{label}: the price cannot be negative.")
        prices[key] = value
    row = session.get(Setting, UNIT_PRICES_KEY)
    if row is None:
        session.add(Setting(key=UNIT_PRICES_KEY, value=prices))
    else:
        row.value = prices
    return prices


def monthly_usage(session: Session, now: datetime) -> tuple[list[UsageRow], bool]:
    """Usage per garage for the current calendar month, and whether costs could be priced."""
    local = now.astimezone(OWNER_TZ)
    start = local.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    prices = unit_prices(session)
    priced = len(prices) == len(PRICE_FIELDS)

    inbound = {
        row[0]: row
        for row in session.execute(
            select(
                Message.garage_id,
                func.count(),
                func.coalesce(func.sum(Message.audio_seconds), 0),
                func.coalesce(func.sum(Message.llm_input_tokens), 0),
                func.coalesce(func.sum(Message.llm_cache_read_tokens), 0),
                func.coalesce(func.sum(Message.llm_output_tokens), 0),
            )
            .where(
                Message.direction == Direction.IN,
                Message.garage_id.is_not(None),
                Message.created_at >= start,
            )
            .group_by(Message.garage_id)
        )
    }
    templates = dict(
        session.execute(
            select(Message.garage_id, func.count())
            .where(
                Message.direction == Direction.OUT,
                Message.type == MessageType.TEMPLATE,
                Message.status == MessageStatus.SENT,
                Message.created_at >= start,
            )
            .group_by(Message.garage_id)
        ).all()
    )
    rows: list[UsageRow] = []
    for garage in session.scalars(select(Garage).order_by(func.lower(Garage.name))):
        _, messages, seconds, tokens_in, tokens_cache, tokens_out = inbound.get(
            garage.id, (garage.id, 0, 0, 0, 0, 0)
        )
        sent_templates = int(templates.get(garage.id, 0))
        if not messages and not sent_templates:
            continue
        minutes = float(seconds) / 60
        cost: float | None = None
        if priced:
            # Reported input tokens exclude the cached ones, which are priced separately.
            cost = (
                sent_templates * prices["whatsapp_template_eur"]
                + minutes * prices["transcription_per_minute_eur"]
                + int(tokens_in) / 1e6 * prices["llm_input_per_mtok_eur"]
                + int(tokens_cache) / 1e6 * prices["llm_cache_read_per_mtok_eur"]
                + int(tokens_out) / 1e6 * prices["llm_output_per_mtok_eur"]
            )
        rows.append(
            UsageRow(
                garage.id,
                garage.name,
                int(messages),
                round(minutes, 1),
                sent_templates,
                int(tokens_in),
                int(tokens_cache),
                int(tokens_out),
                round(cost, 2) if cost is not None else None,
            )
        )
    return rows, priced
