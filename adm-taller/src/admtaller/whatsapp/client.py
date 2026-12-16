"""Outbound WhatsApp: the Meta Cloud API client and a logging stand-in.

"log" mode (the default outside production) prints messages instead of calling Meta, so
the whole system can be run and tested without a WhatsApp Business account.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

import httpx

from admtaller.config import Settings
from admtaller.whatsapp.templates import TEMPLATES, render_template

log = logging.getLogger(__name__)

GRAPH_BASE = "https://graph.facebook.com"
# Meta error code for "more than 24 hours since the customer's last message".
ERROR_WINDOW_CLOSED = 131047
MAX_TEXT_CHARS = 4096
MAX_MEDIA_BYTES = 25 * 1024 * 1024


class WhatsAppError(Exception):
    def __init__(self, message: str, *, code: int | None = None, transient: bool = False):
        super().__init__(message)
        self.code = code
        self.transient = transient

    @property
    def window_closed(self) -> bool:
        return self.code == ERROR_WINDOW_CLOSED


class WhatsAppClient(Protocol):
    def send_text(self, to: str, body: str) -> str: ...

    def send_template(self, to: str, name: str, params: Sequence[str]) -> str: ...

    def download_media(self, media_id: str) -> tuple[bytes, str]: ...


def _recipient(number: str) -> str:
    return number.lstrip("+")


class CloudApiClient:
    """WhatsApp Business Cloud API, called directly."""

    def __init__(self, settings: Settings, http: httpx.Client | None = None) -> None:
        missing = [
            name
            for name, value in (
                ("WHATSAPP_ACCESS_TOKEN", settings.whatsapp_access_token),
                ("WHATSAPP_PHONE_NUMBER_ID", settings.whatsapp_phone_number_id),
            )
            if not value
        ]
        if missing:
            raise WhatsAppError(f"WhatsApp is not configured: missing {', '.join(missing)}")
        self._settings = settings
        self._http = http or httpx.Client(timeout=20.0)
        self._base = f"{GRAPH_BASE}/{settings.whatsapp_graph_version}"
        self._auth = {"Authorization": f"Bearer {settings.whatsapp_access_token}"}

    def _request(self, method: str, url: str, **kw: Any) -> httpx.Response:
        try:
            response = self._http.request(method, url, headers=self._auth, **kw)
        except httpx.HTTPError as exc:
            raise WhatsAppError(f"network error: {type(exc).__name__}", transient=True) from exc
        if response.status_code >= 400:
            code: int | None = None
            detail = f"HTTP {response.status_code}"
            try:
                error = response.json().get("error", {})
                code = error.get("code")
                detail = f"{detail}: {error.get('message', '')}".strip(": ")
            except ValueError:
                pass
            transient = response.status_code >= 500 or response.status_code == 429
            raise WhatsAppError(detail, code=code, transient=transient)
        return response

    def _send(self, payload: dict[str, Any]) -> str:
        url = f"{self._base}/{self._settings.whatsapp_phone_number_id}/messages"
        data = self._request("POST", url, json={"messaging_product": "whatsapp", **payload}).json()
        messages = data.get("messages") or [{}]
        return str(messages[0].get("id", ""))

    def send_text(self, to: str, body: str) -> str:
        return self._send(
            {
                "recipient_type": "individual",
                "to": _recipient(to),
                "type": "text",
                "text": {"preview_url": False, "body": body[:MAX_TEXT_CHARS]},
            }
        )

    def send_template(self, to: str, name: str, params: Sequence[str]) -> str:
        template = TEMPLATES[name]
        components: list[dict[str, Any]] = []
        if params:
            components.append(
                {
                    "type": "body",
                    "parameters": [{"type": "text", "text": str(p)} for p in params],
                }
            )
        if template.button_payload:
            components.append(
                {
                    "type": "button",
                    "sub_type": "quick_reply",
                    "index": "0",
                    "parameters": [{"type": "payload", "payload": template.button_payload}],
                }
            )
        return self._send(
            {
                "to": _recipient(to),
                "type": "template",
                "template": {
                    "name": name,
                    "language": {"code": self._settings.whatsapp_template_lang},
                    "components": components,
                },
            }
        )

    def download_media(self, media_id: str) -> tuple[bytes, str]:
        """Two steps: ask Meta for a short-lived URL, then fetch the file with the token."""
        info = self._request("GET", f"{self._base}/{media_id}").json()
        url = info.get("url")
        if not url:
            raise WhatsAppError("media has no download URL")
        size = int(info.get("file_size") or 0)
        if size > MAX_MEDIA_BYTES:
            raise WhatsAppError(f"media too large ({size} bytes)")
        content = self._request("GET", url).content
        return content, str(info.get("mime_type") or "application/octet-stream")


@dataclass
class LogClient:
    """Stand-in that records what would have been sent. Used in development and tests."""

    sent: list[dict[str, Any]] = field(default_factory=list)
    media: dict[str, tuple[bytes, str]] = field(default_factory=dict)
    fail_with: WhatsAppError | None = None

    def _record(self, entry: dict[str, Any]) -> str:
        if self.fail_with is not None:
            raise self.fail_with
        entry["id"] = f"log-{uuid.uuid4().hex[:16]}"
        self.sent.append(entry)
        log.info("whatsapp (log mode)", extra={"to": entry["to"], "kind": entry["kind"]})
        return str(entry["id"])

    def send_text(self, to: str, body: str) -> str:
        return self._record({"kind": "text", "to": to, "body": body})

    def send_template(self, to: str, name: str, params: Sequence[str]) -> str:
        return self._record(
            {
                "kind": "template",
                "to": to,
                "template": name,
                "params": list(params),
                "body": render_template(name, params),
            }
        )

    def download_media(self, media_id: str) -> tuple[bytes, str]:
        if media_id not in self.media:
            raise WhatsAppError("media is not available in log mode")
        return self.media[media_id]


def make_whatsapp_client(settings: Settings) -> WhatsAppClient:
    if settings.whatsapp_mode == "live":
        return CloudApiClient(settings)
    return LogClient()
