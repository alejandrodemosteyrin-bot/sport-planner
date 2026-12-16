"""The web application: WhatsApp webhook, health check and the owner's dashboard."""

from __future__ import annotations

import logging
from typing import Any

import sentry_sdk
from fastapi import Depends, FastAPI, HTTPException
from sqlalchemy import text
from sqlalchemy.orm import Session

from admtaller import __version__
from admtaller.config import get_settings
from admtaller.db import get_db
from admtaller.log import configure_logging
from admtaller.whatsapp.webhook import router as whatsapp_router

log = logging.getLogger(__name__)


def create_app() -> FastAPI:
    settings = get_settings()
    configure_logging(settings.log_level)
    if settings.sentry_dsn:
        # Errors only: no user details and no request bodies leave the server.
        sentry_sdk.init(
            dsn=settings.sentry_dsn,
            environment=settings.app_env,
            data_collection={"user_info": False, "http_bodies": []},
        )
    if settings.app_env == "production" and settings.secret_key.startswith("dev-only"):
        raise RuntimeError("SECRET_KEY must be set in production")

    app = FastAPI(
        title="ADM Taller",
        version=__version__,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )

    @app.get("/healthz")
    def healthz(session: Session = Depends(get_db)) -> dict[str, Any]:
        try:
            session.execute(text("SELECT 1"))
        except Exception as exc:
            raise HTTPException(status_code=503, detail="database unavailable") from exc
        return {"status": "ok", "version": __version__}

    app.include_router(whatsapp_router)

    from admtaller.admin.routes import mount_admin

    mount_admin(app)
    return app


app = create_app()
