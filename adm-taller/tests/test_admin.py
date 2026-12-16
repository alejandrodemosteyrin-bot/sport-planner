"""The owner's dashboard: who gets in, and what each action does."""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import date, datetime, timedelta
from decimal import Decimal

import pyotp
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from admtaller.admin import garages as garage_service
from admtaller.admin import routes, security
from admtaller.admin.garages import normalize_number
from admtaller.billing import service as billing
from admtaller.models import (
    AdminAuditLog,
    AdminUser,
    Direction,
    Garage,
    GarageStatus,
    Job,
    Mechanic,
    Message,
    MessageStatus,
    MessageType,
    Payment,
)
from admtaller.planner_messages import render
from admtaller.whatsapp.outbound import flush_outbox
from admtaller.worker.pipeline import due_messages
from admtaller.worker.scheduled import run_scheduled
from tests.conftest import NOW, make_garage, make_job
from tests.fakes import make_deps, receive, sent_texts

EMAIL = "owner@example.com"
PASSWORD = "a-long-test-password"


class Clock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    clock = Clock()
    monkeypatch.setattr(routes, "_now", clock)
    return clock


@pytest.fixture
def admin(session: Session) -> AdminUser:
    admin = security.create_admin(session, EMAIL, PASSWORD)
    session.commit()
    return admin


@pytest.fixture
def client(session: Session, clock: Clock) -> Iterator[TestClient]:
    from admtaller.main import create_app

    with TestClient(create_app(), follow_redirects=False) as test_client:
        yield test_client


def code_for(admin: AdminUser, at: datetime) -> str:
    return pyotp.TOTP(admin.totp_secret).at(at)


def csrf(client: TestClient, path: str = "/admin/garages") -> str:
    html = client.get(path).text
    marker = 'name="csrf_token" value="'
    return html.split(marker)[1].split('"')[0]


def sign_in(client: TestClient, admin: AdminUser, clock: Clock) -> None:
    response = client.post("/admin/login", data={"email": EMAIL, "password": PASSWORD})
    assert response.status_code == 303 and response.headers["location"] == "/admin/login/code"
    token = csrf(client, "/admin/login/code")
    response = client.post(
        "/admin/login/code", data={"csrf_token": token, "code": code_for(admin, clock.now)}
    )
    assert response.status_code == 303 and response.headers["location"] == "/admin/garages"


GARAGE_FORM = {
    "name": "Taller Nuevo",
    "mechanic_name": "Curro",
    "whatsapp_number": "612 345 678",
    "region": "AN",
    "timezone": "Europe/Madrid",
    "work_days": ["0", "1", "2", "3", "4"],
    "work_start": "08:00",
    "work_end": "18:00",
    "lunch_start": "13:00",
    "lunch_end": "15:00",
    "buffer_pct": "15",
    "plan_price_eur": "96",
    "paid_until": "",
    "morning_send_time": "07:30",
}


# --- access -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "path",
    ["/admin/garages", "/admin/garages/new", "/admin/garages/1", "/admin/health", "/admin/audit"],
)
def test_every_page_needs_a_signed_in_owner(client: TestClient, path: str):
    response = client.get(path)
    assert response.status_code == 303 and response.headers["location"] == "/admin/login"


def test_posting_without_a_session_changes_nothing(client: TestClient, session: Session):
    garage = make_garage(session)
    session.commit()
    response = client.post(f"/admin/garages/{garage.id}/deactivate", data={"reason": "x"})
    assert response.status_code == 303 and response.headers["location"] == "/admin/login"
    session.refresh(garage)
    assert garage.status == GarageStatus.ACTIVE


def test_password_alone_opens_nothing(client: TestClient, admin: AdminUser):
    client.post("/admin/login", data={"email": EMAIL, "password": PASSWORD})
    response = client.get("/admin/garages")
    assert response.status_code == 303 and response.headers["location"] == "/admin/login/code"


def test_first_sign_in_enrolls_the_authenticator_then_asks_only_for_the_code(
    client: TestClient, admin: AdminUser, clock: Clock, session: Session
):
    client.post("/admin/login", data={"email": EMAIL, "password": PASSWORD})
    page = client.get("/admin/login/code").text
    assert "Set up your authenticator app" in page and admin.totp_secret in page

    wrong = client.post(
        "/admin/login/code",
        data={"csrf_token": csrf(client, "/admin/login/code"), "code": "000000"},
    )
    assert wrong.status_code == 401
    assert client.get("/admin/garages").status_code == 303

    sign_in(client, admin, clock)
    assert client.get("/admin/garages").status_code == 200
    session.refresh(admin)
    assert admin.totp_confirmed

    client.post("/admin/logout", data={"csrf_token": csrf(client)})
    assert client.get("/admin/garages").status_code == 303
    clock.now += timedelta(minutes=2)
    client.post("/admin/login", data={"email": EMAIL, "password": PASSWORD})
    page = client.get("/admin/login/code").text
    assert "Enter your code" in page and admin.totp_secret not in page


def test_a_code_cannot_be_used_twice(client: TestClient, admin: AdminUser, clock: Clock):
    sign_in(client, admin, clock)
    used = code_for(admin, clock.now)
    client.post("/admin/logout", data={"csrf_token": csrf(client)})

    client.post("/admin/login", data={"email": EMAIL, "password": PASSWORD})
    again = client.post(
        "/admin/login/code", data={"csrf_token": csrf(client, "/admin/login/code"), "code": used}
    )
    assert again.status_code == 401


def test_five_wrong_passwords_lock_the_account_for_fifteen_minutes(
    client: TestClient, admin: AdminUser, clock: Clock, session: Session
):
    for _ in range(5):
        assert (
            client.post("/admin/login", data={"email": EMAIL, "password": "wrong"}).status_code
            == 401
        )
    session.refresh(admin)
    assert admin.locked_until == NOW + timedelta(minutes=15)

    locked = client.post("/admin/login", data={"email": EMAIL, "password": PASSWORD})
    assert locked.status_code == 401  # the right password does not help while locked

    clock.now = NOW + timedelta(minutes=16)
    assert (
        client.post("/admin/login", data={"email": EMAIL, "password": PASSWORD}).status_code == 303
    )


def test_unknown_email_gets_the_same_answer_as_a_wrong_password(
    client: TestClient, admin: AdminUser
):
    unknown = client.post("/admin/login", data={"email": "nobody@example.com", "password": "x"})
    wrong = client.post("/admin/login", data={"email": EMAIL, "password": "x"})
    assert unknown.status_code == wrong.status_code == 401
    assert "do not match" in unknown.text and "do not match" in wrong.text


def test_session_ends_after_twelve_hours(client: TestClient, admin: AdminUser, clock: Clock):
    sign_in(client, admin, clock)
    clock.now = NOW + timedelta(hours=11, minutes=59)
    assert client.get("/admin/garages").status_code == 200
    clock.now = NOW + timedelta(hours=12, minutes=1)
    assert client.get("/admin/garages").status_code == 303


def test_forms_need_the_csrf_token_and_the_same_origin(
    client: TestClient, admin: AdminUser, clock: Clock, session: Session
):
    garage = make_garage(session)
    session.commit()
    sign_in(client, admin, clock)
    url = f"/admin/garages/{garage.id}/deactivate"

    assert client.post(url, data={"reason": "x"}).status_code == 403
    assert client.post(url, data={"reason": "x", "csrf_token": "guess"}).status_code == 403
    cross_site = client.post(
        url, data={"csrf_token": csrf(client)}, headers={"Origin": "https://evil.example"}
    )
    assert cross_site.status_code == 403
    session.refresh(garage)
    assert garage.status == GarageStatus.ACTIVE


def test_pages_carry_security_headers_and_a_locked_down_cookie(
    client: TestClient, admin: AdminUser
):
    response = client.post("/admin/login", data={"email": EMAIL, "password": PASSWORD})
    cookie = response.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=strict" in cookie and "path=/admin" in cookie
    page = client.get("/admin/login")
    assert page.headers["x-frame-options"] == "DENY"
    assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
    assert page.headers["cache-control"] == "no-store"


def test_weak_passwords_are_refused(session: Session):
    with pytest.raises(ValueError):
        security.create_admin(session, "x@example.com", "short")


# --- garages ----------------------------------------------------------------------------


def test_adding_a_garage_sends_the_welcome_template_and_is_logged(
    client: TestClient, admin: AdminUser, clock: Clock, session: Session
):
    sign_in(client, admin, clock)
    response = client.post("/admin/garages/new", data={**GARAGE_FORM, "csrf_token": csrf(client)})
    assert response.status_code == 303

    garage = session.scalars(select(Garage)).one()
    mechanic = session.scalars(select(Mechanic)).one()
    assert (garage.name, garage.region, garage.status) == ("Taller Nuevo", "AN", "active")
    assert not garage.auto_morning_plan and not garage.auto_eod_check  # the mechanic asks
    assert mechanic.whatsapp_number == "+34612345678"

    deps = make_deps()
    flush_outbox(session, deps.whatsapp, clock.now)
    (welcome,) = sent_texts(deps)
    assert welcome.startswith("Hola Curro, soy ADM Taller")
    actions = [e.action for e in session.scalars(select(AdminAuditLog).order_by(AdminAuditLog.id))]
    assert actions == ["signed_in", "garage_created"]

    listing = client.get("/admin/garages").text
    assert "Taller Nuevo" in listing and "+34 612 345 678" in listing
    assert "Taller Nuevo" in client.get("/admin/garages?q=612345").text
    assert "No garage matches" in client.get("/admin/garages?q=zzz").text


def test_garage_form_explains_what_is_wrong(
    client: TestClient, admin: AdminUser, clock: Clock, session: Session
):
    make_garage(session, number="+34612345678")
    session.commit()
    sign_in(client, admin, clock)
    token = csrf(client)

    taken = client.post("/admin/garages/new", data={**GARAGE_FORM, "csrf_token": token})
    assert taken.status_code == 422 and "already uses this WhatsApp number" in taken.text

    bad = {**GARAGE_FORM, "name": "", "whatsapp_number": "12", "work_end": "07:00", "work_days": []}
    response = client.post("/admin/garages/new", data={**bad, "csrf_token": token})
    assert response.status_code == 422
    for message in (
        "Enter the garage&#39;s name.",
        "country code",
        "Opening time must be before closing time.",
        "Choose at least one working day.",
    ):
        assert message in response.text
    assert len(session.scalars(select(Garage)).all()) == 1


def test_editing_a_garage_switches_on_automatic_sends(
    client: TestClient, admin: AdminUser, clock: Clock, session: Session
):
    garage = make_garage(session)
    session.commit()
    sign_in(client, admin, clock)
    form = {
        **GARAGE_FORM,
        "name": "Taller Paco",
        "whatsapp_number": garage.mechanics[0].whatsapp_number,
        "auto_morning_plan": "1",
        "morning_send_time": "07:00",
        "csrf_token": csrf(client),
    }
    assert client.post(f"/admin/garages/{garage.id}/edit", data=form).status_code == 303
    session.refresh(garage)
    assert garage.auto_morning_plan and garage.morning_send_time.hour == 7
    assert not garage.auto_eod_check


def test_deactivating_stops_plans_and_processing_and_reactivating_resumes(
    client: TestClient, admin: AdminUser, clock: Clock, session: Session
):
    garage = make_garage(session, auto_morning_plan=True)
    make_job(session, garage, "Golf azul", estimate_minutes=120)
    session.commit()
    sign_in(client, admin, clock)
    assert "Deactivate Taller Paco?" in client.get(f"/admin/garages/{garage.id}/deactivate").text

    response = client.post(
        f"/admin/garages/{garage.id}/deactivate",
        data={"csrf_token": csrf(client), "reason": "Payment 12 days overdue"},
    )
    assert response.status_code == 303
    session.refresh(garage)
    assert garage.status == GarageStatus.SUSPENDED
    assert garage.suspend_reason == "Payment 12 days overdue"

    deps = make_deps()
    flush_outbox(session, deps.whatsapp, clock.now)
    assert "está en pausa" in sent_texts(deps)[0]  # the suspended template, once

    morning = datetime(2027, 2, 9, 6, 30, tzinfo=NOW.tzinfo)
    assert run_scheduled(session, deps, morning) == {"morning": 0, "eod": 0}
    held = receive(session, garage, morning, text="el golf está listo")
    assert held.status == MessageStatus.HELD and due_messages(session, morning) == []
    flush_outbox(session, deps.whatsapp, morning)
    assert sent_texts(deps)[-1] == render.MSG_PAUSED
    session.commit()

    confirm = client.get(f"/admin/garages/{garage.id}/reactivate").text
    assert "1 message was received while the garage was paused" in confirm
    client.post(f"/admin/garages/{garage.id}/reactivate", data={"csrf_token": csrf(client)})
    session.refresh(garage)
    session.refresh(held)
    assert garage.status == GarageStatus.ACTIVE
    assert held.status == MessageStatus.HELD  # nothing processed retroactively by default

    flush_outbox(session, deps.whatsapp, morning)
    assert "vuelve a estar activo" in sent_texts(deps)[-1]
    assert run_scheduled(session, deps, morning)["morning"] == 1
    fresh = receive(session, garage, morning, text="hola")
    assert fresh.status == MessageStatus.QUEUED

    actions = [e.action for e in session.scalars(select(AdminAuditLog).order_by(AdminAuditLog.id))]
    assert actions == ["signed_in", "garage_deactivated", "garage_reactivated"]


def test_reactivating_can_process_the_messages_that_were_held(session: Session):
    garage = make_garage(session, status=GarageStatus.SUSPENDED)
    held = receive(session, garage, NOW, text="el golf está listo")

    assert garage_service.reactivate(session, garage, None, NOW, process_pending=True) == 1
    assert held.status == MessageStatus.QUEUED and due_messages(session, NOW) == [held]


def test_recording_a_payment_moves_the_paid_until_date(
    client: TestClient, admin: AdminUser, clock: Clock, session: Session
):
    garage = make_garage(session, paid_until=date(2027, 2, 1))
    session.commit()
    sign_in(client, admin, clock)
    page = client.get(f"/admin/garages/{garage.id}").text
    assert 'value="116.16"' in page  # 96 euros plus 21% IVA
    assert 'value="2027-03-08"' in page  # lapsed: one month from today

    bad = client.post(
        f"/admin/garages/{garage.id}/payments",
        data={
            "csrf_token": csrf(client),
            "amount_eur": "abc",
            "method": "bizum",
            "paid_on": "2027-02-08",
            "new_paid_until": "2027-03-08",
        },
    )
    assert bad.status_code == 422 and "Enter the amount and both dates." in bad.text

    ok = client.post(
        f"/admin/garages/{garage.id}/payments",
        data={
            "csrf_token": csrf(client),
            "amount_eur": "116,16",
            "method": "cash",
            "paid_on": "2027-02-08",
            "new_paid_until": "2027-03-08",
            "note": "en mano",
        },
    )
    assert ok.status_code == 303
    session.refresh(garage)
    payment = session.scalars(select(Payment)).one()
    assert garage.paid_until == date(2027, 3, 8)
    assert (payment.amount_eur, payment.method, payment.note) == (
        Decimal("116.16"),
        "cash",
        "en mano",
    )
    last = session.scalars(select(AdminAuditLog).order_by(AdminAuditLog.id.desc())).first()
    assert last is not None and last.action == "payment_recorded"
    assert last.detail == {"amount_eur": "116.16", "method": "cash", "paid_until": "2027-03-08"}


def test_owner_is_prompted_only_after_the_ten_day_grace_period(
    client: TestClient, admin: AdminUser, clock: Clock, session: Session
):
    today = date(2027, 2, 8)
    make_garage(session, name="Taller Al Día", paid_until=today + timedelta(days=20))
    make_garage(session, name="Taller En Gracia", paid_until=today - timedelta(days=10))
    late = make_garage(session, name="Taller Vencido", paid_until=today - timedelta(days=11))
    make_garage(
        session,
        name="Taller Pausado",
        paid_until=today - timedelta(days=40),
        status=GarageStatus.SUSPENDED,
    )
    session.commit()
    sign_in(client, admin, clock)

    page = client.get("/admin/garages").text
    assert "1 garage is past the 10-day grace period" in page
    band = page.split('class="decide"')[1].split("</section>")[0]
    assert "Taller Vencido" in band and "Taller En Gracia" not in band
    assert "Taller Pausado" not in band  # already deactivated: no decision left
    assert "10 days late" in page and "11 days overdue" in page
    session.refresh(late)
    assert late.status == GarageStatus.ACTIVE  # prompting never deactivates on its own


def test_payment_state_boundaries():
    garage = Garage(name="x", paid_until=date(2027, 2, 8))
    state = lambda day: billing.payment_state(garage, day, 10).code  # noqa: E731
    assert state(date(2027, 2, 1)) == "paid"
    assert state(date(2027, 2, 3)) == "due_soon"
    assert state(date(2027, 2, 8)) == "due_soon"
    assert state(date(2027, 2, 9)) == "grace"
    assert state(date(2027, 2, 18)) == "grace"
    assert state(date(2027, 2, 19)) == "past_grace"
    assert billing.payment_state(Garage(name="x"), date(2027, 2, 8), 10).code == "not_set"
    assert billing.add_one_month(date(2027, 1, 31)) == date(2027, 2, 28)
    assert billing.add_one_month(date(2027, 12, 15)) == date(2028, 1, 15)
    assert billing.amount_with_iva(Decimal("96.00"), 0.21) == Decimal("116.16")


def test_export_holds_one_garage_and_delete_erases_it(
    client: TestClient, admin: AdminUser, clock: Clock, session: Session
):
    mine = make_garage(session, name="Taller Paco")
    other = make_garage(session, name="Taller Luis")
    make_job(session, mine, "Golf azul", estimate_minutes=60)
    make_job(session, other, "Passat de Luis", estimate_minutes=60)
    receive(session, mine, NOW, text="mensaje de Paco")
    receive(session, other, NOW, text="mensaje de Luis")
    session.commit()
    sign_in(client, admin, clock)

    export = client.get(f"/admin/garages/{mine.id}/export")
    assert "attachment" in export.headers["content-disposition"]
    data = json.loads(export.text)
    assert [v["nickname"] for v in data["vehicles"]] == ["Golf azul"]
    assert [m["body"] for m in data["messages"]] == ["mensaje de Paco"]
    assert "Luis" not in export.text

    token = csrf(client)
    wrong = client.post(
        f"/admin/garages/{mine.id}/delete", data={"csrf_token": token, "confirm_name": "taller"}
    )
    assert wrong.status_code == 422
    done = client.post(
        f"/admin/garages/{mine.id}/delete",
        data={"csrf_token": token, "confirm_name": "Taller Paco"},
    )
    assert done.status_code == 303
    session.expire_all()
    assert [g.name for g in session.scalars(select(Garage))] == ["Taller Luis"]
    assert [j.vehicle.nickname for j in session.scalars(select(Job))] == ["Passat de Luis"]
    assert [m.body for m in session.scalars(select(Message))] == ["mensaje de Luis"]
    last = session.scalars(select(AdminAuditLog).order_by(AdminAuditLog.id.desc())).first()
    assert last is not None and (last.action, last.garage_name) == ("garage_deleted", "Taller Paco")


def test_cancelled_garages_are_purged_after_the_retention_period(session: Session):
    old = make_garage(session, name="Taller Viejo")
    recent = make_garage(session, name="Taller Reciente")
    garage_service.cancel(session, old, None, NOW - timedelta(days=91))
    garage_service.cancel(session, recent, None, NOW - timedelta(days=89))
    silent = receive(session, old, NOW, text="¿hola?")
    assert silent.status == MessageStatus.IGNORED  # cancelled garages are not answered

    assert garage_service.purge_cancelled(session, NOW, retention_days=90) == 1
    assert [g.name for g in session.scalars(select(Garage))] == ["Taller Reciente"]


def test_garage_detail_shows_cars_and_messages_read_only(
    client: TestClient, admin: AdminUser, clock: Clock, session: Session
):
    garage = make_garage(session)
    make_job(session, garage, "Golf azul", estimate_minutes=150, work_needed="cambiar pastillas")
    receive(session, garage, NOW, text="el golf necesita pastillas")
    session.commit()
    sign_in(client, admin, clock)

    page = client.get(f"/admin/garages/{garage.id}").text
    assert "Golf azul" in page and "2 h 30 min" in page
    assert "el golf necesita pastillas" in page
    assert client.get("/admin/garages/999999").status_code == 404


def test_health_page_counts_failures_and_can_retry_them(
    client: TestClient, admin: AdminUser, clock: Clock, session: Session
):
    garage = make_garage(session)
    failed = receive(session, garage, NOW, text="el golf necesita embrague")
    failed.status = MessageStatus.FAILED
    failed.error = "extraction: HTTP 529"
    session.add(
        Message(
            garage_id=garage.id,
            direction=Direction.IN,
            type=MessageType.AUDIO,
            status=MessageStatus.DONE,
            audio_seconds=90,
            llm_input_tokens=1000,
            llm_output_tokens=200,
            llm_cache_read_tokens=3000,
            created_at=NOW,
        )
    )
    session.commit()
    sign_in(client, admin, clock)

    page = client.get("/admin/health").text
    assert "extraction: HTTP 529" in page and "Not priced" in page
    assert "Log mode: messages are written to the log, not sent." in page

    prices = {
        "whatsapp_template_eur": "0.05",
        "transcription_per_minute_eur": "0.01",
        "llm_input_per_mtok_eur": "2",
        "llm_cache_read_per_mtok_eur": "0.1",
        "llm_output_per_mtok_eur": "10",
        "csrf_token": csrf(client),
    }
    assert client.post("/admin/health/prices", data=prices).status_code == 303
    # 1.5 audio minutes, 1,000 input, 3,000 cached and 200 output tokens.
    assert "€0.02" in client.get("/admin/health").text

    assert client.post("/admin/health/retry", data={"csrf_token": csrf(client)}).status_code == 303
    session.refresh(failed)
    assert failed.status == MessageStatus.QUEUED and failed.attempts == 0


def test_audit_log_lists_actions(client: TestClient, admin: AdminUser, clock: Clock):
    sign_in(client, admin, clock)
    client.post("/admin/garages/new", data={**GARAGE_FORM, "csrf_token": csrf(client)})
    page = client.get("/admin/audit").text
    assert "Added garage" in page and "Taller Nuevo" in page and EMAIL in page


def test_phone_numbers_are_normalized_to_e164():
    assert normalize_number("612 345 678") == "+34612345678"
    assert normalize_number("+34 (612) 345-678") == "+34612345678"
    assert normalize_number("0034612345678") == "+34612345678"
    assert normalize_number("+351912345678") == "+351912345678"
    for bad in ("12345", "abc", "", "912345678"):
        with pytest.raises(ValueError):
            normalize_number(bad)
