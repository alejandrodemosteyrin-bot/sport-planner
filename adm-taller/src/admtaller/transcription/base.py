"""Speech to text for voice notes.

Two providers are implemented behind one interface so the choice can be made after
testing both on real workshop audio (noise and regional accents are the main risk).
Neither has been run against the live service from this repository yet.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol

import httpx

from admtaller.config import Settings

# Workshop vocabulary given to the transcription model as a hint.
VOCABULARY = (
    "Nota de voz de un mecánico en un taller de coches en España. "
    "Coches: Seat León, Seat Ibiza, Volkswagen Golf, Passat, Polo, Renault Clio, Mégane, "
    "Kangoo, Peugeot 208, 308, Partner, Citroën C3, C4, Berlingo, Ford Focus, Fiesta, Transit, "
    "Opel Corsa, Astra, Dacia Sandero, Duster, Toyota Corolla, Yaris, Nissan Qashqai, "
    "Hyundai Tucson, Kia Sportage, Fiat Punto, Ducato, Audi A3, A4, BMW Serie 3, Mercedes "
    "Clase A, Sprinter. "
    "Trabajos y piezas: pastillas, discos, embrague, correa de distribución, bomba de agua, "
    "amortiguadores, junta de culata, culata, alternador, motor de arranque, bujías, "
    "calentadores, filtro de partículas, turbo, inyectores, rótula, silentblock, cojinete, "
    "manguito, termostato, radiador, escape, catalizador, batería, neumáticos, cambio de "
    "aceite, ITV, diagnosis, matrícula, presupuesto, recambios."
)


class TranscriptionError(Exception):
    def __init__(self, message: str, *, transient: bool = False):
        super().__init__(message)
        self.transient = transient


@dataclass(frozen=True)
class Transcript:
    text: str
    duration_seconds: float | None = None


class Transcriber(Protocol):
    def transcribe(self, audio: bytes, mime: str) -> Transcript: ...


def _extension(mime: str) -> str:
    kind = mime.split(";")[0].strip().lower()
    return {
        "audio/ogg": "ogg",
        "audio/opus": "ogg",
        "audio/mpeg": "mp3",
        "audio/mp4": "m4a",
        "audio/aac": "aac",
        "audio/amr": "amr",
        "audio/wav": "wav",
        "audio/webm": "webm",
    }.get(kind, "ogg")


def _post(http: httpx.Client, url: str, **kw: Any) -> httpx.Response:
    try:
        response = http.post(url, **kw)
    except httpx.HTTPError as exc:
        raise TranscriptionError(f"network error: {type(exc).__name__}", transient=True) from exc
    if response.status_code >= 400:
        transient = response.status_code >= 500 or response.status_code in (408, 429)
        raise TranscriptionError(f"HTTP {response.status_code}", transient=transient)
    return response


class OpenAITranscriber:
    URL = "https://api.openai.com/v1/audio/transcriptions"

    def __init__(self, api_key: str, model: str, http: httpx.Client | None = None) -> None:
        self._key = api_key
        self._model = model
        self._http = http or httpx.Client(timeout=120.0)

    def transcribe(self, audio: bytes, mime: str) -> Transcript:
        kind = mime.split(";")[0].strip() or "audio/ogg"
        response = _post(
            self._http,
            self.URL,
            headers={"Authorization": f"Bearer {self._key}"},
            data={
                "model": self._model,
                "language": "es",
                "prompt": VOCABULARY,
                "response_format": "json",
            },
            files={"file": (f"nota.{_extension(mime)}", audio, kind)},
        )
        data = response.json()
        duration = data.get("duration")
        if duration is None:
            duration = (data.get("usage") or {}).get("seconds")
        return Transcript(
            text=str(data.get("text", "")).strip(),
            duration_seconds=float(duration) if duration is not None else None,
        )


class DeepgramTranscriber:
    URL = "https://api.deepgram.com/v1/listen"

    def __init__(self, api_key: str, model: str, http: httpx.Client | None = None) -> None:
        self._key = api_key
        self._model = model
        self._http = http or httpx.Client(timeout=120.0)

    def transcribe(self, audio: bytes, mime: str) -> Transcript:
        response = _post(
            self._http,
            self.URL,
            params={"model": self._model, "language": "es", "smart_format": "true"},
            headers={
                "Authorization": f"Token {self._key}",
                "Content-Type": mime.split(";")[0].strip() or "audio/ogg",
            },
            content=audio,
        )
        data = response.json()
        try:
            text = data["results"]["channels"][0]["alternatives"][0]["transcript"]
        except (KeyError, IndexError, TypeError) as exc:
            raise TranscriptionError("unexpected response shape") from exc
        duration = (data.get("metadata") or {}).get("duration")
        return Transcript(
            text=str(text).strip(),
            duration_seconds=float(duration) if duration is not None else None,
        )


@dataclass
class FakeTranscriber:
    """For tests and local simulation: returns canned text per audio payload."""

    texts: dict[bytes, str] = field(default_factory=dict)
    default: str | None = None
    fail_with: TranscriptionError | None = None
    calls: int = 0

    def transcribe(self, audio: bytes, mime: str) -> Transcript:
        self.calls += 1
        if self.fail_with is not None:
            raise self.fail_with
        text = self.texts.get(audio, self.default)
        if text is None:
            raise TranscriptionError("no canned transcript for this audio")
        return Transcript(text=text, duration_seconds=12.0)


def make_transcriber(settings: Settings) -> Transcriber | None:
    """The configured provider, or None when voice notes cannot be transcribed yet."""
    if settings.transcription_provider == "openai" and settings.openai_api_key:
        return OpenAITranscriber(settings.openai_api_key, settings.openai_transcription_model)
    if settings.transcription_provider == "deepgram" and settings.deepgram_api_key:
        return DeepgramTranscriber(settings.deepgram_api_key, settings.deepgram_model)
    return None
