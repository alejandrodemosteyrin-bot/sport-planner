"""Stand-ins for the external services, so no test ever leaves the machine."""

from __future__ import annotations

import itertools
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy.orm import Session

from admtaller.config import Settings
from admtaller.extraction.client import ExtractionResult, Usage
from admtaller.extraction.prompt import ExtractionContext
from admtaller.extraction.schema import Action
from admtaller.models import Garage, Message
from admtaller.transcription.base import FakeTranscriber
from admtaller.whatsapp.client import LogClient
from admtaller.whatsapp.inbound import Inbound, ingest
from admtaller.worker.pipeline import Deps

_ids = itertools.count(1)


@dataclass
class FakeExtractor:
    """Returns scripted actions: one list per call, or whatever `respond` computes."""

    script: list[list[Action]] = field(default_factory=list)
    respond: Callable[[ExtractionContext], list[Action]] | None = None
    fail_with: Exception | None = None
    contexts: list[ExtractionContext] = field(default_factory=list)

    def extract(self, ctx: ExtractionContext) -> ExtractionResult:
        self.contexts.append(ctx)
        if self.fail_with is not None:
            raise self.fail_with
        actions = self.respond(ctx) if self.respond else self.script.pop(0)
        return ExtractionResult(
            actions=actions,
            usage=Usage(model="fake", input_tokens=900, output_tokens=120, cache_read_tokens=700),
        )


def make_deps(
    extractor: FakeExtractor | None = None,
    transcriber: FakeTranscriber | None = None,
    **settings: object,
) -> Deps:
    return Deps(
        settings=Settings(**settings),  # type: ignore[arg-type]
        whatsapp=LogClient(),
        extractor=extractor,
        transcriber=transcriber,
    )


def receive(
    session: Session,
    garage: Garage,
    now: datetime,
    *,
    text: str | None = None,
    type: str = "text",
    raw_type: str | None = None,
    media_id: str | None = None,
    number: str | None = None,
) -> Message:
    """Deliver a message the way the webhook would."""
    inbound = Inbound(
        wa_id=f"wamid.test{next(_ids)}",
        from_number=number or garage.mechanics[0].whatsapp_number,
        type=type,
        raw_type=raw_type or type,
        body=text,
        media_id=media_id,
        media_mime="audio/ogg; codecs=opus" if type == "audio" else None,
    )
    message = ingest(session, inbound, now)
    assert message is not None
    session.flush()
    return message


def sent_texts(deps: Deps) -> list[str]:
    client = deps.whatsapp
    assert isinstance(client, LogClient)
    return [str(entry["body"]) for entry in client.sent]
