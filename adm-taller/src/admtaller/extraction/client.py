"""Calls Claude to turn one message into actions.

The call uses structured outputs, so the response always matches the `Extraction` schema.
Thinking is left at the model's default (adaptive) and depth is set with `effort`.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Protocol

import anthropic

from admtaller.config import Settings
from admtaller.extraction.prompt import SYSTEM_PROMPT, ExtractionContext, build_user_message
from admtaller.extraction.schema import Action, Extraction

log = logging.getLogger(__name__)

FALLBACK_BETA = "server-side-fallback-2026-07-01"
REQUEST_TIMEOUT_SECONDS = 90.0


class ExtractionError(Exception):
    """The message could not be interpreted. Not worth retrying as is."""


class ExtractionUnavailable(ExtractionError):
    """Claude could not be reached or is overloaded. Safe to retry later."""


@dataclass(frozen=True)
class Usage:
    model: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0


@dataclass(frozen=True)
class ExtractionResult:
    actions: list[Action]
    usage: Usage = Usage()


class Extractor(Protocol):
    def extract(self, ctx: ExtractionContext) -> ExtractionResult: ...


class ClaudeExtractor:
    def __init__(self, settings: Settings, client: anthropic.Anthropic | None = None) -> None:
        self._settings = settings
        if client is None:
            if not settings.anthropic_api_key:
                raise ExtractionError("ANTHROPIC_API_KEY is not set")
            client = anthropic.Anthropic(
                api_key=settings.anthropic_api_key, timeout=REQUEST_TIMEOUT_SECONDS
            )
        self._client = client

    def extract(self, ctx: ExtractionContext) -> ExtractionResult:
        settings = self._settings
        request: dict[str, Any] = {
            "model": settings.anthropic_model,
            "max_tokens": settings.anthropic_max_tokens,
            # The system prompt never changes, so it is cached; the garage's records and
            # the new message come after the cache breakpoint.
            "system": [
                {"type": "text", "text": SYSTEM_PROMPT, "cache_control": {"type": "ephemeral"}}
            ],
            "messages": [{"role": "user", "content": build_user_message(ctx)}],
            "output_config": {"effort": settings.anthropic_effort},
            "output_format": Extraction,
        }
        try:
            response: Any
            if settings.anthropic_fallbacks == "default":
                # If a safety classifier declines the request, the API retries it on a
                # fallback model instead of returning a refusal.
                response = self._client.beta.messages.parse(
                    **request, betas=[FALLBACK_BETA], fallbacks="default"
                )
            else:
                response = self._client.messages.parse(**request)
        except (anthropic.APIConnectionError, anthropic.RateLimitError) as exc:
            raise ExtractionUnavailable(type(exc).__name__) from exc
        except anthropic.APIStatusError as exc:
            if exc.status_code >= 500 or exc.status_code == 408:
                raise ExtractionUnavailable(f"HTTP {exc.status_code}") from exc
            raise ExtractionError(
                f"Claude API rejected the request: HTTP {exc.status_code}"
            ) from exc

        usage = Usage(
            model=str(response.model),
            input_tokens=response.usage.input_tokens or 0,
            output_tokens=response.usage.output_tokens or 0,
            cache_read_tokens=response.usage.cache_read_input_tokens or 0,
            cache_write_tokens=response.usage.cache_creation_input_tokens or 0,
        )
        if response.stop_reason == "refusal":
            raise ExtractionError("Claude declined the request")
        if response.stop_reason == "max_tokens":
            raise ExtractionError("Claude's answer was cut off (max_tokens)")
        parsed = response.parsed_output
        if parsed is None:
            raise ExtractionError(f"no structured output (stop_reason={response.stop_reason})")
        log.info(
            "extraction done",
            extra={
                "model": usage.model,
                "actions": len(parsed.actions),
                "input_tokens": usage.input_tokens,
                "output_tokens": usage.output_tokens,
                "cache_read_tokens": usage.cache_read_tokens,
            },
        )
        return ExtractionResult(actions=list(parsed.actions), usage=usage)
