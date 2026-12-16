"""The owner's dashboard. Server-rendered pages; every action needs a signed-in session
that has passed the authenticator step, and every form carries a CSRF token."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import segno
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.datastructures import FormData

from admtaller.admin import garages as garage_service
from admtaller.admin import health as health_service
from admtaller.admin import security
from admtaller.admin.garages import FormError, GarageInput
from admtaller.billing import service as billing
from admtaller.config import Settings, get_settings
from admtaller.db import get_db
from admtaller.models import (
    OPEN_JOB_STATUSES,
    AdminAuditLog,
    AdminSession,
    AdminUser,
    Direction,
    Garage,
    Job,
    Message,
    MessageStatus,
    Payment,
    PaymentMethod,
    utcnow,
)
from admtaller.scheduler.calendar import SPANISH_REGIONS

HERE = Path(__file__).parent
OWNER_TZ = ZoneInfo("Europe/Madrid")
templates = Jinja2Templates(directory=str(HERE / "templates"))
router = APIRouter(prefix="/admin", include_in_schema=False)

NOTICES = {
    "created": "Garage added. The welcome message is on its way to the mechanic.",
    "saved": "Changes saved.",
    "payment": "Payment recorded.",
    "deactivated": "Garage deactivated. The mechanic is being told the service is paused.",
    "reactivated": "Garage reactivated. The mechanic is being told the service is back.",
    "cancelled": "Garage cancelled. Its data will be deleted after the retention period.",
    "deleted": "Garage deleted, along with all of its data.",
    "welcome": "Welcome message queued again.",
    "retried": "Failed messages are back in the queue.",
    "prices": "Unit prices saved.",
    "signed_out": "You are signed out.",
}
WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
METHOD_LABELS = {"bizum": "Bizum", "transfer": "Bank transfer", "cash": "Cash"}
STATUS_LABELS = {"active": "Active", "suspended": "Suspended", "cancelled": "Cancelled"}
JOB_STATUS_LABELS = {
    "pending": "Not started",
    "in_progress": "In progress",
    "waiting_parts": "Waiting for parts",
    "paused": "Paused",
}
AUDIT_LABELS = {
    "garage_created": "Added garage",
    "garage_updated": "Edited garage",
    "garage_deactivated": "Deactivated garage",
    "garage_reactivated": "Reactivated garage",
    "garage_cancelled": "Cancelled garage",
    "garage_deleted": "Deleted garage and its data",
    "garage_exported": "Exported garage data",
    "payment_recorded": "Recorded payment",
    "welcome_resent": "Sent the welcome message again",
    "messages_retried": "Retried failed messages",
    "unit_prices_saved": "Saved unit prices",
    "signed_in": "Signed in",
}


def _now() -> datetime:
    return utcnow()


# --- formatting helpers available in templates --------------------------------------------


def fmt_date(value: date | None) -> str:
    return f"{value:%b} {value.day}, {value.year}" if value else "Not set"


def fmt_datetime(value: datetime | None) -> str:
    if value is None:
        return "Never"
    local = value.astimezone(OWNER_TZ)
    return f"{local:%b} {local.day}, {local:%H:%M}"


def fmt_day(value: datetime | None) -> str:
    return fmt_date(value.astimezone(OWNER_TZ).date()) if value else "Not set"


def fmt_ago(value: datetime | None) -> str:
    if value is None:
        return "Never"
    minutes = int((_now() - value).total_seconds() // 60)
    if minutes < 1:
        return "Just now"
    if minutes < 60:
        return f"{minutes} min ago"
    if minutes < 60 * 24:
        return f"{minutes // 60} h ago"
    days = minutes // (60 * 24)
    return "Yesterday" if days == 1 else f"{days} days ago"


def fmt_eur(value: Decimal | float | None) -> str:
    return "" if value is None else f"€{value:,.2f}"


def fmt_phone(number: str | None) -> str:
    if not number:
        return ""
    if number.startswith("+34") and len(number) == 12:
        return f"+34 {number[3:6]} {number[6:9]} {number[9:]}"
    return number


def fmt_minutes(value: int | None) -> str:
    if value is None:
        return "No estimate"
    hours, minutes = divmod(int(value), 60)
    if hours and minutes:
        return f"{hours} h {minutes} min"
    return f"{hours} h" if hours else f"{minutes} min"


templates.env.filters.update(
    date=fmt_date,
    datetime=fmt_datetime,
    day=fmt_day,
    ago=fmt_ago,
    eur=fmt_eur,
    phone=fmt_phone,
    minutes=fmt_minutes,
)
templates.env.globals.update(
    STATUS_LABELS=STATUS_LABELS,
    METHOD_LABELS=METHOD_LABELS,
    JOB_STATUS_LABELS=JOB_STATUS_LABELS,
    AUDIT_LABELS=AUDIT_LABELS,
    WEEKDAYS=WEEKDAYS,
    REGIONS=SPANISH_REGIONS,
)


# --- session handling ---------------------------------------------------------------------


@dataclass
class Signed:
    admin: AdminUser
    row: AdminSession


def _redirect(url: str) -> HTTPException:
    return HTTPException(status_code=303, headers={"Location": url})


def _session_row(request: Request, db: Session) -> AdminSession | None:
    return security.find_session(db, request.cookies.get(security.SESSION_COOKIE), _now())


def signed_in(request: Request, db: Session = Depends(get_db)) -> Signed:
    row = _session_row(request, db)
    if row is None:
        raise _redirect("/admin/login")
    if not row.totp_passed:
        raise _redirect("/admin/login/code")
    admin = db.get(AdminUser, row.admin_id)
    if admin is None:
        raise _redirect("/admin/login")
    return Signed(admin, row)


def _same_origin(request: Request) -> bool:
    origin = request.headers.get("origin")
    if not origin:
        return True  # not sent by some clients; the session cookie is SameSite=Strict
    return urlparse(origin).netloc == request.headers.get("host")


async def _form(request: Request, row: AdminSession | None = None) -> FormData:
    """Read a posted form. Rejects cross-site posts and, once signed in, a bad CSRF token."""
    if not _same_origin(request):
        raise HTTPException(status_code=403, detail="cross-site request refused")
    form = await request.form()
    if row is not None and not security.csrf_ok(row, str(form.get("csrf_token", ""))):
        raise HTTPException(status_code=403, detail="the form expired; reload the page")
    return form


def _page(
    request: Request,
    name: str,
    signed: Signed | None = None,
    status_code: int = 200,
    **context: Any,
) -> HTMLResponse:
    context.setdefault("notice", NOTICES.get(request.query_params.get("notice", "")))
    context["admin"] = signed.admin if signed else None
    context["csrf_token"] = signed.row.csrf_token if signed else ""
    context["path"] = request.url.path
    return templates.TemplateResponse(request, name, context, status_code=status_code)


def _garage(db: Session, garage_id: int) -> Garage:
    garage = db.get(Garage, garage_id)
    if garage is None:
        raise HTTPException(status_code=404, detail="garage not found")
    return garage


def _set_cookie(response: Response, token: str, settings: Settings) -> None:
    response.set_cookie(
        security.SESSION_COOKIE,
        token,
        max_age=settings.admin_session_hours * 3600,
        httponly=True,
        secure=settings.admin_secure_cookies,
        samesite="strict",
        path="/admin",
    )


# --- sign in ------------------------------------------------------------------------------


@router.get("")
@router.get("/")
def home() -> RedirectResponse:
    return RedirectResponse("/admin/garages", status_code=303)


@router.get("/login")
def login_page(request: Request) -> HTMLResponse:
    return _page(request, "login.html")


@router.post("/login")
async def login(
    request: Request, db: Session = Depends(get_db), settings: Settings = Depends(get_settings)
) -> Response:
    form = await _form(request)
    email, password = str(form.get("email", "")), str(form.get("password", ""))
    admin = security.check_password(db, email, password, settings, _now())
    if admin is None:
        db.commit()  # keep the failed-attempt count
        return _page(
            request,
            "login.html",
            status_code=401,
            error=(
                "That email and password do not match, or the account is locked for "
                f"{settings.admin_lockout_minutes} minutes after too many attempts."
            ),
            email=email,
        )
    token, _row = security.start_session(db, admin, settings, _now())
    response = RedirectResponse("/admin/login/code", status_code=303)
    _set_cookie(response, token, settings)
    return response


def _code_context(admin: AdminUser, settings: Settings) -> dict[str, Any]:
    if admin.totp_confirmed:
        return {"enrolling": False}
    uri = security.provisioning_uri(admin, settings)
    qr = segno.make(uri, error="m").svg_data_uri(scale=5, border=2, dark="#14262e")
    return {"enrolling": True, "qr": qr, "secret": admin.totp_secret}


@router.get("/login/code")
def code_page(
    request: Request, db: Session = Depends(get_db), settings: Settings = Depends(get_settings)
) -> Response:
    row = _session_row(request, db)
    if row is None:
        return RedirectResponse("/admin/login", status_code=303)
    if row.totp_passed:
        return RedirectResponse("/admin/garages", status_code=303)
    admin = db.get(AdminUser, row.admin_id)
    assert admin is not None
    return _page(request, "code.html", csrf=row.csrf_token, **_code_context(admin, settings))


@router.post("/login/code")
async def code(
    request: Request, db: Session = Depends(get_db), settings: Settings = Depends(get_settings)
) -> Response:
    row = _session_row(request, db)
    if row is None:
        return RedirectResponse("/admin/login", status_code=303)
    form = await _form(request, row)
    admin = db.get(AdminUser, row.admin_id)
    assert admin is not None
    if not security.check_totp(admin, str(form.get("code", "")), settings, _now()):
        locked = security.is_locked(admin, _now())
        db.commit()
        message = (
            f"Too many wrong codes. The account is locked for {settings.admin_lockout_minutes} "
            "minutes."
            if locked
            else "That code is not right. Enter the 6 digits your authenticator app shows now."
        )
        return _page(
            request,
            "code.html",
            status_code=401,
            error=message,
            csrf=row.csrf_token,
            **_code_context(admin, settings),
        )
    admin.totp_confirmed = True
    row.totp_passed = True
    garage_service.audit(db, admin.id, "signed_in", None, _now())
    return RedirectResponse("/admin/garages", status_code=303)


@router.post("/logout")
async def logout(request: Request, db: Session = Depends(get_db)) -> Response:
    row = _session_row(request, db)
    await _form(request, row)
    security.end_session(db, request.cookies.get(security.SESSION_COOKIE))
    response = RedirectResponse("/admin/login?notice=signed_out", status_code=303)
    response.delete_cookie(security.SESSION_COOKIE, path="/admin")
    return response


# --- garages ------------------------------------------------------------------------------


@router.get("/garages")
def garages_list(
    request: Request,
    status: str = "",
    q: str = "",
    signed: Signed = Depends(signed_in),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> HTMLResponse:
    today = _now().astimezone(OWNER_TZ).date()
    grace = settings.grace_days_after_paid_until
    rows = garage_service.list_garages(db, status=status or None, search=q)
    everyone = garage_service.list_garages(db)
    decisions = [r for r in everyone if billing.needs_deactivation_decision(r.garage, today, grace)]
    counts = {key: sum(1 for r in everyone if r.garage.status == key) for key in STATUS_LABELS}
    return _page(
        request,
        "garages.html",
        signed,
        rows=rows,
        decisions=decisions,
        counts=counts,
        total=len(everyone),
        status=status,
        q=q,
        states={r.garage.id: billing.payment_state(r.garage, today, grace) for r in everyone},
        grace_days=grace,
    )


def _form_values(data: GarageInput) -> dict[str, Any]:
    return {
        "name": data.name,
        "mechanic_name": data.mechanic_name,
        "whatsapp_number": data.whatsapp_number,
        "region": data.region or "",
        "timezone": data.timezone,
        "work_days": [str(d) for d in data.work_days],
        "work_start": f"{data.work_start:%H:%M}",
        "work_end": f"{data.work_end:%H:%M}",
        "lunch_start": f"{data.lunch_start:%H:%M}" if data.lunch_start else "",
        "lunch_end": f"{data.lunch_end:%H:%M}" if data.lunch_end else "",
        "buffer_pct": str(data.buffer_pct),
        "plan_price_eur": f"{data.plan_price_eur:.2f}",
        "paid_until": data.paid_until.isoformat() if data.paid_until else "",
        "auto_morning_plan": data.auto_morning_plan,
        "morning_send_time": f"{data.morning_send_time:%H:%M}",
        "auto_eod_check": data.auto_eod_check,
    }


def _posted_values(form: FormData) -> dict[str, Any]:
    values: dict[str, Any] = {k: str(v) for k, v in form.items() if k != "work_days"}
    values["work_days"] = [str(v) for v in form.getlist("work_days")]
    values["auto_morning_plan"] = bool(form.get("auto_morning_plan"))
    values["auto_eod_check"] = bool(form.get("auto_eod_check"))
    return values


def _existing_input(db: Session, garage: Garage) -> GarageInput:
    mechanic = garage_service.primary_mechanic(db, garage)
    return GarageInput(
        name=garage.name,
        mechanic_name=mechanic.name if mechanic else "",
        whatsapp_number=mechanic.whatsapp_number if mechanic else "",
        region=garage.region,
        timezone=garage.timezone,
        work_days=list(garage.work_days),
        work_start=garage.work_start,
        work_end=garage.work_end,
        lunch_start=garage.lunch_start,
        lunch_end=garage.lunch_end,
        buffer_pct=garage.buffer_pct,
        plan_price_eur=garage.plan_price_eur,
        paid_until=garage.paid_until,
        auto_morning_plan=garage.auto_morning_plan,
        morning_send_time=garage.morning_send_time,
        auto_eod_check=garage.auto_eod_check,
    )


@router.get("/garages/new")
def garage_new(request: Request, signed: Signed = Depends(signed_in)) -> HTMLResponse:
    return _page(
        request,
        "garage_form.html",
        signed,
        garage=None,
        values=_form_values(GarageInput()),
        errors={},
    )


@router.post("/garages/new")
async def garage_create(
    request: Request, signed: Signed = Depends(signed_in), db: Session = Depends(get_db)
) -> Response:
    form = await _form(request, signed.row)
    values = _posted_values(form)
    try:
        garage = garage_service.create_garage(
            db, garage_service.parse_garage_form(values), signed.admin.id, _now()
        )
    except FormError as exc:
        db.rollback()
        return _page(
            request,
            "garage_form.html",
            signed,
            status_code=422,
            garage=None,
            values=values,
            errors=exc.errors,
        )
    return RedirectResponse(f"/admin/garages/{garage.id}?notice=created", status_code=303)


@router.get("/garages/{garage_id}")
def garage_detail(
    request: Request,
    garage_id: int,
    signed: Signed = Depends(signed_in),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> HTMLResponse:
    garage = _garage(db, garage_id)
    return _detail_page(request, signed, db, settings, garage)


def _detail_page(
    request: Request,
    signed: Signed,
    db: Session,
    settings: Settings,
    garage: Garage,
    *,
    payment_error: str | None = None,
    payment_values: dict[str, str] | None = None,
    status_code: int = 200,
) -> HTMLResponse:
    today = _now().astimezone(OWNER_TZ).date()
    jobs = list(
        db.scalars(
            select(Job)
            .where(Job.garage_id == garage.id, Job.status.in_(OPEN_JOB_STATUSES))
            .order_by(Job.promised_date.is_(None), Job.promised_date, Job.id)
        )
    )
    messages = list(
        db.scalars(
            select(Message)
            .where(Message.garage_id == garage.id)
            .order_by(Message.id.desc())
            .limit(30)
        )
    )
    payments = list(
        db.scalars(
            select(Payment)
            .where(Payment.garage_id == garage.id)
            .order_by(Payment.paid_on.desc(), Payment.id.desc())
            .limit(12)
        )
    )
    held = sum(
        1
        for _ in db.scalars(
            select(Message.id).where(
                Message.garage_id == garage.id,
                Message.direction == Direction.IN,
                Message.status == MessageStatus.HELD,
            )
        )
    )
    defaults = {
        "amount_eur": f"{billing.amount_with_iva(garage.plan_price_eur, settings.iva_rate):.2f}",
        "method": "bizum",
        "paid_on": today.isoformat(),
        "new_paid_until": billing.suggest_paid_until(garage, today).isoformat(),
        "note": "",
    }
    return _page(
        request,
        "garage_detail.html",
        signed,
        status_code=status_code,
        garage=garage,
        mechanic=garage_service.primary_mechanic(db, garage),
        state=billing.payment_state(garage, today, settings.grace_days_after_paid_until),
        grace_days=settings.grace_days_after_paid_until,
        jobs=jobs,
        messages=messages,
        payments=payments,
        held=held,
        payment_values=payment_values or defaults,
        payment_error=payment_error,
        iva_percent=round(settings.iva_rate * 100),
        retention_days=settings.cancelled_retention_days,
    )


@router.get("/garages/{garage_id}/edit")
def garage_edit(
    request: Request,
    garage_id: int,
    signed: Signed = Depends(signed_in),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    garage = _garage(db, garage_id)
    return _page(
        request,
        "garage_form.html",
        signed,
        garage=garage,
        values=_form_values(_existing_input(db, garage)),
        errors={},
    )


@router.post("/garages/{garage_id}/edit")
async def garage_update(
    request: Request,
    garage_id: int,
    signed: Signed = Depends(signed_in),
    db: Session = Depends(get_db),
) -> Response:
    garage = _garage(db, garage_id)
    form = await _form(request, signed.row)
    values = _posted_values(form)
    try:
        garage_service.update_garage(
            db, garage, garage_service.parse_garage_form(values), signed.admin.id, _now()
        )
    except FormError as exc:
        db.rollback()
        return _page(
            request,
            "garage_form.html",
            signed,
            status_code=422,
            garage=garage,
            values=values,
            errors=exc.errors,
        )
    return RedirectResponse(f"/admin/garages/{garage.id}?notice=saved", status_code=303)


@router.post("/garages/{garage_id}/payments")
async def payment_create(
    request: Request,
    garage_id: int,
    signed: Signed = Depends(signed_in),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> Response:
    garage = _garage(db, garage_id)
    form = await _form(request, signed.row)
    values = {
        k: str(form.get(k, "")).strip()
        for k in ("amount_eur", "method", "paid_on", "new_paid_until", "note")
    }
    try:
        try:
            amount = Decimal(values["amount_eur"].replace(",", "."))
            paid_on = date.fromisoformat(values["paid_on"])
            new_paid_until = date.fromisoformat(values["new_paid_until"])
        except (InvalidOperation, ValueError) as exc:
            raise ValueError("Enter the amount and both dates.") from exc
        if values["method"] not in tuple(PaymentMethod):
            raise ValueError("Choose Bizum, bank transfer or cash.")
        billing.record_payment(
            db,
            garage,
            amount_eur=amount,
            method=values["method"],
            paid_on=paid_on,
            new_paid_until=new_paid_until,
            note=values["note"],
            now=_now(),
        )
    except ValueError as exc:
        db.rollback()
        return _detail_page(
            request,
            signed,
            db,
            settings,
            garage,
            payment_error=str(exc),
            payment_values=values,
            status_code=422,
        )
    garage_service.audit(
        db,
        signed.admin.id,
        "payment_recorded",
        garage,
        _now(),
        amount_eur=str(amount),
        method=values["method"],
        paid_until=new_paid_until,
    )
    return RedirectResponse(f"/admin/garages/{garage.id}?notice=payment", status_code=303)


CONFIRMATIONS = {"deactivate", "reactivate", "cancel", "delete"}


@router.get("/garages/{garage_id}/{action}")
def confirm_page(
    request: Request,
    garage_id: int,
    action: str,
    signed: Signed = Depends(signed_in),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> Response:
    garage = _garage(db, garage_id)
    if action == "export":
        garage_service.audit(db, signed.admin.id, "garage_exported", garage, _now())
        body = json.dumps(
            garage_service.export_garage(db, garage), ensure_ascii=False, indent=2, default=str
        )
        return Response(
            body,
            media_type="application/json",
            headers={
                "Content-Disposition": f'attachment; filename="garage-{garage.id}-export.json"'
            },
        )
    if action not in CONFIRMATIONS:
        raise HTTPException(status_code=404)
    return _confirm(request, signed, db, settings, garage, action)


def _confirm(
    request: Request,
    signed: Signed,
    db: Session,
    settings: Settings,
    garage: Garage,
    action: str,
    error: str | None = None,
    status_code: int = 200,
) -> HTMLResponse:
    held = len(
        list(
            db.scalars(
                select(Message.id).where(
                    Message.garage_id == garage.id,
                    Message.direction == Direction.IN,
                    Message.status == MessageStatus.HELD,
                )
            )
        )
    )
    return _page(
        request,
        "confirm.html",
        signed,
        status_code=status_code,
        garage=garage,
        action=action,
        held=held,
        error=error,
        retention_days=settings.cancelled_retention_days,
    )


@router.post("/garages/{garage_id}/{action}")
async def garage_action(
    request: Request,
    garage_id: int,
    action: str,
    signed: Signed = Depends(signed_in),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> Response:
    garage = _garage(db, garage_id)
    form = await _form(request, signed.row)
    now = _now()
    if action == "deactivate":
        garage_service.deactivate(db, garage, str(form.get("reason", "")), signed.admin.id, now)
        return RedirectResponse(f"/admin/garages/{garage.id}?notice=deactivated", status_code=303)
    if action == "reactivate":
        garage_service.reactivate(
            db, garage, signed.admin.id, now, process_pending=bool(form.get("process_pending"))
        )
        return RedirectResponse(f"/admin/garages/{garage.id}?notice=reactivated", status_code=303)
    if action == "cancel":
        garage_service.cancel(db, garage, signed.admin.id, now)
        return RedirectResponse(f"/admin/garages/{garage.id}?notice=cancelled", status_code=303)
    if action == "delete":
        if str(form.get("confirm_name", "")).strip() != garage.name:
            return _confirm(
                request,
                signed,
                db,
                settings,
                garage,
                "delete",
                error="The name does not match. Type the garage's name exactly to delete it.",
                status_code=422,
            )
        garage_service.delete_garage(db, garage, signed.admin.id, now)
        return RedirectResponse("/admin/garages?notice=deleted", status_code=303)
    if action == "welcome":
        garage_service.send_welcome(db, garage, signed.admin.id, now)
        return RedirectResponse(f"/admin/garages/{garage.id}?notice=welcome", status_code=303)
    raise HTTPException(status_code=404)


# --- health and audit ---------------------------------------------------------------------


def _health_page(
    request: Request,
    signed: Signed,
    db: Session,
    settings: Settings,
    error: str | None = None,
    status_code: int = 200,
) -> HTMLResponse:
    now = _now()
    usage, priced = health_service.monthly_usage(db, now)
    return _page(
        request,
        "health.html",
        signed,
        status_code=status_code,
        summary=health_service.today_summary(db, now),
        integrations=health_service.integrations(settings),
        failures=health_service.recent_failures(db, now),
        usage=usage,
        priced=priced,
        prices=health_service.unit_prices(db),
        price_fields=health_service.PRICE_FIELDS,
        month=f"{now.astimezone(OWNER_TZ):%B %Y}",
        garage_names={g.id: g.name for g in db.scalars(select(Garage))},
        error=error,
    )


@router.get("/health")
def health(
    request: Request,
    signed: Signed = Depends(signed_in),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> HTMLResponse:
    return _health_page(request, signed, db, settings)


@router.post("/health/retry")
async def health_retry(
    request: Request, signed: Signed = Depends(signed_in), db: Session = Depends(get_db)
) -> Response:
    await _form(request, signed.row)
    count = health_service.retry_failed(db, _now())
    garage_service.audit(db, signed.admin.id, "messages_retried", None, _now(), messages=count)
    return RedirectResponse("/admin/health?notice=retried", status_code=303)


@router.post("/health/prices")
async def health_prices(
    request: Request,
    signed: Signed = Depends(signed_in),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> Response:
    form = await _form(request, signed.row)
    try:
        health_service.save_unit_prices(db, dict(form))
    except ValueError as exc:
        db.rollback()
        return _health_page(request, signed, db, settings, error=str(exc), status_code=422)
    garage_service.audit(db, signed.admin.id, "unit_prices_saved", None, _now())
    return RedirectResponse("/admin/health?notice=prices", status_code=303)


@router.get("/audit")
def audit_log(
    request: Request, signed: Signed = Depends(signed_in), db: Session = Depends(get_db)
) -> HTMLResponse:
    entries = list(db.scalars(select(AdminAuditLog).order_by(AdminAuditLog.id.desc()).limit(200)))
    admins = {a.id: a.email for a in db.scalars(select(AdminUser))}
    return _page(request, "audit.html", signed, entries=entries, admins=admins)


# --- wiring -------------------------------------------------------------------------------

SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; "
        "font-src 'self'; frame-ancestors 'none'; form-action 'self'; base-uri 'none'"
    ),
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
}


def mount_admin(app: FastAPI) -> None:
    app.mount("/admin/static", StaticFiles(directory=str(HERE / "static")), name="admin-static")
    app.include_router(router)

    @app.middleware("http")
    async def admin_headers(request: Request, call_next: Any) -> Response:
        response: Response = await call_next(request)
        if request.url.path.startswith("/admin"):
            for name, value in SECURITY_HEADERS.items():
                response.headers.setdefault(name, value)
            if not request.url.path.startswith("/admin/static"):
                response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/", include_in_schema=False)
    def root() -> RedirectResponse:
        return RedirectResponse("/admin/garages", status_code=303)
