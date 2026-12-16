"""Webhook security and delivery rules, and the shape of what is sent to Meta."""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from admtaller.config import Settings
from admtaller.models import Direction, Message, MessageStatus, MessageType
from admtaller.whatsapp.client import CloudApiClient, LogClient, WhatsAppError
from admtaller.whatsapp.outbound import (
    flush_outbox,
    queue_template,
    queue_text,
    send_text,
    window_open,
)
from admtaller.whatsapp.signature import expected_signature, verify_signature
from tests.conftest import NOW, make_garage

SECRET = "app-secret-for-tests"
VERIFY = "verify-token-for-tests"


@pytest.fixture
def client(session: Session, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setenv("WHATSAPP_APP_SECRET", SECRET)
    monkeypatch.setenv("WHATSAPP_VERIFY_TOKEN", VERIFY)
    from admtaller.config import get_settings
    from admtaller.main import create_app

    get_settings.cache_clear()
    with TestClient(create_app()) as test_client:
        yield test_client


def payload(*messages: dict[str, Any]) -> bytes:
    body = {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "id": "1",
                "changes": [
                    {
                        "field": "messages",
                        "value": {
                            "messaging_product": "whatsapp",
                            "metadata": {"phone_number_id": "555"},
                            "messages": list(messages),
                        },
                    }
                ],
            }
        ],
    }
    return json.dumps(body).encode()


def post(client: TestClient, body: bytes, signature: str | None = None) -> httpx.Response:
    headers = {"Content-Type": "application/json"}
    if signature is not None:
        headers["X-Hub-Signature-256"] = signature
    return client.post("/webhooks/whatsapp", content=body, headers=headers)


def text_message(number: str, wa_id: str = "wamid.1", body: str = "hola") -> dict[str, Any]:
    return {"from": number.lstrip("+"), "id": wa_id, "type": "text", "text": {"body": body}}


def test_signature_must_match_the_raw_body():
    body = b'{"a": 1}'
    good = expected_signature(SECRET, body)
    assert verify_signature(SECRET, body, good)
    assert not verify_signature(SECRET, body + b" ", good)
    assert not verify_signature(SECRET, body, None)
    assert not verify_signature(None, body, good)
    assert not verify_signature("other-secret", body, good)


def test_unsigned_and_badly_signed_requests_are_rejected(client: TestClient, session: Session):
    garage = make_garage(session)
    body = payload(text_message(garage.mechanics[0].whatsapp_number))

    assert post(client, body).status_code == 401
    assert post(client, body, "sha256=" + "0" * 64).status_code == 401
    assert session.scalars(select(Message)).all() == []


def test_signed_message_is_stored_and_queued(client: TestClient, session: Session):
    garage = make_garage(session)
    number = garage.mechanics[0].whatsapp_number
    body = payload(text_message(number, body="el golf está listo"))

    response = post(client, body, expected_signature(SECRET, body))

    assert response.status_code == 200 and response.json() == {"received": 1}
    stored = session.scalars(select(Message)).one()
    assert stored.garage_id == garage.id and stored.status == MessageStatus.QUEUED
    assert stored.body == "el golf está listo" and stored.from_number == number
    session.refresh(garage.mechanics[0])
    assert garage.mechanics[0].last_inbound_at is not None


def test_duplicate_delivery_is_stored_once(client: TestClient, session: Session):
    garage = make_garage(session)
    body = payload(text_message(garage.mechanics[0].whatsapp_number, wa_id="wamid.same"))
    signature = expected_signature(SECRET, body)

    assert post(client, body, signature).json() == {"received": 1}
    assert post(client, body, signature).json() == {"received": 0}
    assert len(session.scalars(select(Message)).all()) == 1


def test_unknown_number_is_logged_and_never_answered(client: TestClient, session: Session):
    make_garage(session)
    body = payload(text_message("+34999000111", body="¿esto qué es?"))

    assert post(client, body, expected_signature(SECRET, body)).status_code == 200

    stored = session.scalars(select(Message)).one()
    assert stored.status == MessageStatus.IGNORED and stored.garage_id is None
    outbound = session.scalars(select(Message).where(Message.direction == Direction.OUT)).all()
    assert outbound == []


def test_audio_image_and_button_payloads_are_understood(client: TestClient, session: Session):
    garage = make_garage(session)
    sender = garage.mechanics[0].whatsapp_number.lstrip("+")
    body = payload(
        {
            "from": sender,
            "id": "w1",
            "type": "audio",
            "audio": {"id": "media-9", "mime_type": "audio/ogg; codecs=opus", "voice": True},
        },
        {
            "from": sender,
            "id": "w2",
            "type": "image",
            "image": {"id": "media-10", "mime_type": "image/jpeg", "caption": "la matrícula"},
        },
        {
            "from": sender,
            "id": "w3",
            "type": "button",
            "button": {"payload": "ver_plan", "text": "Ver plan"},
        },
        {"from": sender, "id": "w4", "type": "reaction", "reaction": {"emoji": "👍"}},
    )

    assert post(client, body, expected_signature(SECRET, body)).json() == {"received": 4}

    audio, image, button, reaction = session.scalars(select(Message).order_by(Message.id)).all()
    assert (audio.type, audio.media_id) == (MessageType.AUDIO, "media-9")
    assert (image.type, image.body) == (MessageType.IMAGE, "la matrícula")
    assert (button.type, button.body) == (MessageType.BUTTON, "ver_plan")
    assert reaction.status == MessageStatus.IGNORED


def test_meta_verification_handshake(client: TestClient):
    ok = client.get(
        "/webhooks/whatsapp",
        params={"hub.mode": "subscribe", "hub.verify_token": VERIFY, "hub.challenge": "12345"},
    )
    assert ok.status_code == 200 and ok.text == "12345"
    bad = client.get(
        "/webhooks/whatsapp",
        params={"hub.mode": "subscribe", "hub.verify_token": "wrong", "hub.challenge": "12345"},
    )
    assert bad.status_code == 403


def test_health_endpoint(client: TestClient):
    assert client.get("/healthz").json()["status"] == "ok"


# --- outbound ---------------------------------------------------------------------------


def cloud_client(handler: Any) -> CloudApiClient:
    settings = Settings(
        whatsapp_access_token="token", whatsapp_phone_number_id="555", whatsapp_mode="live"
    )
    return CloudApiClient(settings, httpx.Client(transport=httpx.MockTransport(handler)))


def test_text_and_template_requests_have_the_cloud_api_shape():
    seen: list[tuple[str, dict[str, Any], str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(
            (str(request.url), json.loads(request.content), request.headers["Authorization"])
        )
        return httpx.Response(200, json={"messages": [{"id": "wamid.out"}]})

    api = cloud_client(handler)
    assert api.send_text("+34600000001", "Hola") == "wamid.out"
    assert api.send_template("+34600000001", "plan_del_dia", ["Paco", "lunes 8 feb", "5", "2"])

    url, text, auth = seen[0]
    assert url == "https://graph.facebook.com/v21.0/555/messages" and auth == "Bearer token"
    assert text["messaging_product"] == "whatsapp" and text["to"] == "34600000001"
    assert text["text"]["body"] == "Hola"
    template = seen[1][1]["template"]
    assert template["name"] == "plan_del_dia" and template["language"] == {"code": "es_ES"}
    body, button = template["components"]
    assert [p["text"] for p in body["parameters"]] == ["Paco", "lunes 8 feb", "5", "2"]
    assert button["sub_type"] == "quick_reply"
    assert button["parameters"] == [{"type": "payload", "payload": "ver_plan"}]


def test_closed_window_and_server_errors_are_told_apart():
    def closed(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": {"code": 131047, "message": "Re-engagement"}})

    with pytest.raises(WhatsAppError) as window:
        cloud_client(closed).send_text("+34600000001", "Hola")
    assert window.value.window_closed and not window.value.transient

    def down(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="unavailable")

    with pytest.raises(WhatsAppError) as outage:
        cloud_client(down).send_text("+34600000001", "Hola")
    assert outage.value.transient


def test_media_download_takes_two_authenticated_steps():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == "Bearer token"
        if request.url.path.endswith("/media-9"):
            return httpx.Response(
                200, json={"url": "https://lookaside.example/file", "mime_type": "audio/ogg"}
            )
        return httpx.Response(200, content=b"OGG")

    assert cloud_client(handler).download_media("media-9") == (b"OGG", "audio/ogg")


def test_free_text_needs_an_open_window_and_templates_do_not(session: Session):
    garage = make_garage(session)
    mechanic = garage.mechanics[0]
    whatsapp = LogClient()

    assert not window_open(mechanic, NOW)  # never wrote: only templates allowed
    queue_text(session, garage, mechanic, "texto libre", NOW)
    queue_template(session, garage, mechanic, "bienvenida", ["Paco", "Taller Paco"], NOW)
    session.flush()
    assert flush_outbox(session, whatsapp, NOW) == 1

    text, template = session.scalars(select(Message).order_by(Message.id)).all()
    assert text.status == MessageStatus.SEND_FAILED and "24-hour" in (text.error or "")
    assert template.status == MessageStatus.SENT
    assert whatsapp.sent[0]["template"] == "bienvenida"
    assert "Hola Paco, soy ADM Taller" in whatsapp.sent[0]["body"]

    mechanic.last_inbound_at = NOW - timedelta(hours=23)
    assert window_open(mechanic, NOW)
    mechanic.last_inbound_at = NOW - timedelta(hours=24, minutes=1)
    assert not window_open(mechanic, NOW)


def test_a_brief_outage_leaves_the_message_in_the_outbox(session: Session):
    garage = make_garage(session)
    mechanic = garage.mechanics[0]
    mechanic.last_inbound_at = NOW
    whatsapp = LogClient(fail_with=WhatsAppError("HTTP 503", transient=True))

    message = send_text(session, whatsapp, garage, mechanic, "Apuntado", NOW)
    assert message.status == MessageStatus.QUEUED

    whatsapp.fail_with = None
    assert flush_outbox(session, whatsapp, NOW) == 1
    assert message.status == MessageStatus.SENT
