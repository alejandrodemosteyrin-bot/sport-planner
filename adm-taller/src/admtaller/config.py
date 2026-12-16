"""Typed configuration, read from environment variables (and `.env` in development).

Secrets never live in the repository: see `.env.example` for the full list of names.
"""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # --- Core -----------------------------------------------------------------
    app_env: Literal["development", "test", "production"] = "development"
    database_url: str = "postgresql+psycopg://postgres:postgres@127.0.0.1:5432/admtaller_dev"
    secret_key: str = Field(default="dev-only-change-me", min_length=16)
    log_level: str = "INFO"
    sentry_dsn: str | None = None

    # --- Admin dashboard ------------------------------------------------------
    admin_session_hours: int = 12
    admin_max_failed_logins: int = 5
    admin_lockout_minutes: int = 15
    admin_totp_issuer: str = "ADM Taller"
    # Set to false only for local development over plain HTTP.
    admin_secure_cookies: bool = True

    # --- WhatsApp Business Cloud API (Meta) ----------------------------------
    whatsapp_access_token: str | None = None
    whatsapp_phone_number_id: str | None = None
    whatsapp_app_secret: str | None = None
    whatsapp_verify_token: str | None = None
    # Graph API version. Not pinned by this project: confirm the current version in
    # Meta's developer docs when you create the app.
    whatsapp_graph_version: str = "v21.0"
    whatsapp_template_lang: str = "es_ES"
    # "log" prints outbound messages instead of calling Meta (development and tests).
    whatsapp_mode: Literal["live", "log"] = "log"

    # --- Speech to text -------------------------------------------------------
    transcription_provider: Literal["openai", "deepgram", "none"] = "none"
    openai_api_key: str | None = None
    openai_transcription_model: str = "gpt-4o-transcribe"
    deepgram_api_key: str | None = None
    deepgram_model: str = "nova-3"

    # --- Claude (Anthropic API) ----------------------------------------------
    anthropic_api_key: str | None = None
    anthropic_model: str = "claude-sonnet-5-5"
    anthropic_effort: Literal["low", "medium", "high", "xhigh", "max"] = "medium"
    anthropic_max_tokens: int = 12000
    # Server-side refusal fallback (beta). "default" lets the API route a declined
    # request to a fallback model; "off" sends the plain request.
    anthropic_fallbacks: Literal["default", "off"] = "default"

    # --- Pipeline behavior ----------------------------------------------------
    # Tool calls whose vehicle match is below this confidence are held and asked about.
    match_confidence_threshold: float = 0.7
    context_message_count: int = 10
    max_processing_attempts: int = 3
    plan_max_chars: int = 1500
    worker_poll_seconds: float = 2.0
    grace_days_after_paid_until: int = 10
    # Spanish VAT added to the monthly price when suggesting a payment amount.
    iva_rate: float = 0.21
    cancelled_retention_days: int = 90


@lru_cache
def get_settings() -> Settings:
    return Settings()
