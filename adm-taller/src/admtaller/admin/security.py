"""Owner login: password (Argon2) plus a mandatory authenticator-app code (TOTP).

A password alone opens nothing: the session it creates is only good for entering the
code. Sessions expire after a fixed time, repeated failures lock the account for a
while, and every form carries a per-session CSRF token.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
from datetime import datetime, timedelta

import pyotp
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from admtaller.config import Settings
from admtaller.models import AdminSession, AdminUser

SESSION_COOKIE = "admtaller_session"
MIN_PASSWORD_LENGTH = 12
_hasher = PasswordHasher()
# Checked when the email is unknown, so both cases take the same time.
_DUMMY_HASH = _hasher.hash("not-a-real-password")


def hash_password(password: str) -> str:
    if len(password) < MIN_PASSWORD_LENGTH:
        raise ValueError(f"The password needs at least {MIN_PASSWORD_LENGTH} characters.")
    return _hasher.hash(password)


def _password_matches(stored_hash: str, password: str) -> bool:
    try:
        return _hasher.verify(stored_hash, password)
    except (VerificationError, InvalidHashError):
        return False


def create_admin(session: Session, email: str, password: str) -> AdminUser:
    admin = AdminUser(
        email=email.strip().lower(),
        password_hash=hash_password(password),
        totp_secret=pyotp.random_base32(),
    )
    session.add(admin)
    session.flush()
    return admin


def is_locked(admin: AdminUser, now: datetime) -> bool:
    return admin.locked_until is not None and admin.locked_until > now


def _register_failure(admin: AdminUser, settings: Settings, now: datetime) -> None:
    admin.failed_logins += 1
    if admin.failed_logins >= settings.admin_max_failed_logins:
        admin.locked_until = now + timedelta(minutes=settings.admin_lockout_minutes)
        admin.failed_logins = 0


def check_password(
    session: Session, email: str, password: str, settings: Settings, now: datetime
) -> AdminUser | None:
    """The admin when the password is right and the account is not locked."""
    admin = session.scalars(
        select(AdminUser).where(AdminUser.email == email.strip().lower())
    ).one_or_none()
    if admin is None:
        _password_matches(_DUMMY_HASH, password)
        return None
    if is_locked(admin, now):
        return None
    if not _password_matches(admin.password_hash, password):
        _register_failure(admin, settings, now)
        return None
    return admin


def check_totp(admin: AdminUser, code: str, settings: Settings, now: datetime) -> bool:
    """Accepts the current code (and the one just before or after), once each."""
    if is_locked(admin, now):
        return False
    digits = "".join(ch for ch in code if ch.isdigit())
    totp = pyotp.TOTP(admin.totp_secret)
    current = int(now.timestamp()) // totp.interval
    for step in (current, current - 1, current + 1):
        expected = totp.at(step * totp.interval)
        if hmac.compare_digest(expected, digits):
            if admin.last_totp_step is not None and step <= admin.last_totp_step:
                break  # already used
            admin.last_totp_step = step
            admin.failed_logins = 0
            admin.locked_until = None
            return True
    _register_failure(admin, settings, now)
    return False


def provisioning_uri(admin: AdminUser, settings: Settings) -> str:
    return pyotp.TOTP(admin.totp_secret).provisioning_uri(
        name=admin.email, issuer_name=settings.admin_totp_issuer
    )


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def start_session(
    session: Session, admin: AdminUser, settings: Settings, now: datetime
) -> tuple[str, AdminSession]:
    """A new session that still needs the authenticator code. Returns the cookie value."""
    session.execute(delete(AdminSession).where(AdminSession.expires_at < now))
    token = secrets.token_urlsafe(32)
    row = AdminSession(
        admin_id=admin.id,
        token_hash=_hash_token(token),
        csrf_token=secrets.token_urlsafe(32),
        totp_passed=False,
        created_at=now,
        expires_at=now + timedelta(hours=settings.admin_session_hours),
    )
    session.add(row)
    session.flush()
    return token, row


def find_session(session: Session, token: str | None, now: datetime) -> AdminSession | None:
    if not token:
        return None
    row = session.scalars(
        select(AdminSession).where(AdminSession.token_hash == _hash_token(token))
    ).one_or_none()
    if row is None or row.expires_at <= now:
        return None
    return row


def end_session(session: Session, token: str | None) -> None:
    if token:
        session.execute(delete(AdminSession).where(AdminSession.token_hash == _hash_token(token)))


def csrf_ok(row: AdminSession, submitted: str | None) -> bool:
    return bool(submitted) and hmac.compare_digest(row.csrf_token, str(submitted))
