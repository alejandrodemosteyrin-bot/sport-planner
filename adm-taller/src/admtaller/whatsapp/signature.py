"""Verification of Meta's webhook signature."""

from __future__ import annotations

import hashlib
import hmac


def expected_signature(app_secret: str, body: bytes) -> str:
    digest = hmac.new(app_secret.encode(), body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def verify_signature(app_secret: str | None, body: bytes, header: str | None) -> bool:
    """True only when `X-Hub-Signature-256` matches the raw request body."""
    if not app_secret or not header:
        return False
    return hmac.compare_digest(expected_signature(app_secret, body), header.strip())
