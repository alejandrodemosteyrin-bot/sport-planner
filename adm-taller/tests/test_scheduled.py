"""Automatic sends and everything that depends on the clock and the calendar."""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from admtaller.extraction.context import build_context
from admtaller.extraction.prompt import build_user_message
from admtaller.models import Closure, Direction, Garage, Message, MessageType, PlanSnapshot
from admtaller.whatsapp.client import LogClient
from admtaller.worker.scheduled import run_scheduled
from tests.conftest import NOW, make_garage, make_job
from tests.fakes import make_deps, receive, sent_texts

# NOW is Monday 2027-02-08 10:00 in Madrid. 06:30 UTC is 07:30 local in winter.
MONDAY_0730 = datetime(2027, 2, 8, 6, 30, tzinfo=UTC)


def auto_garage(session: Session, **kw: object) -> Garage:
    garage = make_garage(session, auto_morning_plan=True, auto_eod_check=True, **kw)
    make_job(session, garage, "Golf azul", estimate_minutes=120)
    return garage


def test_nothing_is_sent_unless_the_garage_has_automatic_sends_on(session: Session):
    garage = make_garage(session)  # default: the mechanic asks
    make_job(session, garage, "Golf azul", estimate_minutes=120)
    deps = make_deps()

    assert run_scheduled(session, deps, MONDAY_0730) == {"morning": 0, "eod": 0}
    assert sent_texts(deps) == []


def test_morning_plan_uses_the_template_when_the_window_is_closed(session: Session):
    garage = auto_garage(session)
    deps = make_deps()
    assert isinstance(deps.whatsapp, LogClient)

    assert run_scheduled(session, deps, MONDAY_0730 - timedelta(minutes=1))["morning"] == 0
    assert run_scheduled(session, deps, MONDAY_0730)["morning"] == 1
    assert run_scheduled(session, deps, MONDAY_0730 + timedelta(minutes=1))["morning"] == 0

    (entry,) = deps.whatsapp.sent
    assert entry["kind"] == "template" and entry["template"] == "plan_del_dia"
    assert entry["params"] == ["Paco", "lunes 8 feb", "1", "0"]
    assert garage.last_morning_plan_on == date(2027, 2, 8)
    assert session.scalars(select(PlanSnapshot)).one().kind == "morning"
    stored = session.scalars(select(Message).where(Message.direction == Direction.OUT)).one()
    assert stored.type == MessageType.TEMPLATE and "[Ver plan]" in (stored.body or "")


def test_morning_plan_goes_as_free_text_when_the_window_is_open(session: Session):
    garage = auto_garage(session)
    garage.mechanics[0].last_inbound_at = MONDAY_0730 - timedelta(hours=10)
    deps = make_deps()

    run_scheduled(session, deps, MONDAY_0730)

    (plan,) = sent_texts(deps)
    assert plan.startswith("*Plan lunes 8 feb* · 8:00–18:00")
    assert "1. 8:00–10:00 · Golf azul" in plan


def test_weekends_holidays_and_closures_are_skipped(session: Session):
    garage = auto_garage(session)  # region AN (Andalucía)
    deps = make_deps()
    saturday = datetime(2027, 2, 13, 6, 30, tzinfo=UTC)
    andalucia_day = datetime(2027, 3, 1, 6, 30, tzinfo=UTC)  # regional holiday, a Monday
    labor_day_eve = datetime(2027, 4, 30, 5, 30, tzinfo=UTC)  # a normal Friday
    session.add(Closure(garage_id=garage.id, day=date(2027, 2, 9), reason="feria"))
    session.flush()
    town_fair = datetime(2027, 2, 9, 6, 30, tzinfo=UTC)

    for moment in (saturday, andalucia_day, town_fair):
        assert run_scheduled(session, deps, moment) == {"morning": 0, "eod": 0}, moment
    assert run_scheduled(session, deps, labor_day_eve)["morning"] == 1

    madrid = auto_garage(session, region="MD")  # 1 March is a normal Monday in Madrid
    assert run_scheduled(session, deps, andalucia_day)["morning"] == 1
    assert madrid.last_morning_plan_on == date(2027, 3, 1)


def test_send_time_follows_the_clock_change_in_march_and_october(session: Session):
    auto_garage(session, morning_send_time=time(7, 30))
    deps = make_deps()
    # Clocks go forward on Sunday 2027-03-28: 07:30 local becomes 05:30 UTC.
    assert run_scheduled(session, deps, datetime(2027, 3, 29, 5, 29, tzinfo=UTC))["morning"] == 0
    assert run_scheduled(session, deps, datetime(2027, 3, 29, 5, 30, tzinfo=UTC))["morning"] == 1
    # Clocks go back on Sunday 2027-10-31 (1 November is a holiday): 07:30 local is 06:30 UTC.
    assert run_scheduled(session, deps, datetime(2027, 11, 2, 5, 30, tzinfo=UTC))["morning"] == 0
    assert run_scheduled(session, deps, datetime(2027, 11, 2, 6, 30, tzinfo=UTC))["morning"] == 1


def test_a_late_start_still_sends_but_not_hours_late(session: Session):
    auto_garage(session)
    deps = make_deps()
    assert run_scheduled(session, deps, MONDAY_0730 + timedelta(hours=4))["morning"] == 0
    assert run_scheduled(session, deps, MONDAY_0730 + timedelta(hours=2))["morning"] == 1


def test_end_of_day_check_is_sent_at_closing_only_when_there_is_something_to_ask(
    session: Session,
):
    quiet = make_garage(session, auto_eod_check=True)
    make_job(session, quiet, "Passat gris", estimate_minutes=60, plate="1234 BCD")
    asking = make_garage(session, auto_eod_check=True)
    make_job(session, asking, "Clio blanco")  # no time estimate
    asking.mechanics[0].last_inbound_at = NOW
    deps = make_deps()
    closing = datetime(2027, 2, 8, 17, 0, tzinfo=UTC)  # 18:00 in Madrid

    assert run_scheduled(session, deps, closing - timedelta(minutes=1))["eod"] == 0
    assert run_scheduled(session, deps, closing)["eod"] == 1
    assert run_scheduled(session, deps, closing + timedelta(minutes=5))["eod"] == 0

    (check,) = sent_texts(deps)
    assert check.startswith("*Repaso del lunes 8 feb*")
    assert "*¿Cuánto tiempo necesitan?*\n• Clio blanco" in check


def test_suspended_garages_get_no_automatic_messages(session: Session):
    garage = auto_garage(session)
    garage.status = "suspended"
    deps = make_deps()
    assert run_scheduled(session, deps, MONDAY_0730) == {"morning": 0, "eod": 0}
    assert sent_texts(deps) == []


def test_today_and_tomorrow_follow_the_garages_local_date(session: Session):
    garage = make_garage(session)
    late_winter = datetime(2027, 2, 8, 22, 50, tzinfo=UTC)  # 23:50 in Madrid, still Monday
    message = receive(session, garage, late_winter, text="mañana cierro")
    context = build_context(session, garage, message, "mañana cierro", late_winter)
    prompt = build_user_message(context)
    assert "Hoy: lunes 2027-02-08, 23:50" in prompt
    assert "2027-02-09 martes (mañana)" in prompt

    summer_night = datetime(2027, 7, 5, 22, 30, tzinfo=UTC)  # already 00:30 on Tuesday there
    message = receive(session, garage, summer_night, text="mañana cierro")
    prompt = build_user_message(build_context(session, garage, message, "x", summer_night))
    assert "Hoy: martes 2027-07-06, 0:30" in prompt
    assert "2027-07-07 miércoles (mañana)" in prompt


def test_calendar_given_to_the_model_marks_holidays_and_closures(session: Session):
    garage = make_garage(session)
    session.add(Closure(garage_id=garage.id, day=date(2027, 2, 26), reason="feria del pueblo"))
    session.flush()
    moment = datetime(2027, 2, 22, 9, 0, tzinfo=UTC)
    message = receive(session, garage, moment, text="hola")
    prompt = build_user_message(build_context(session, garage, message, "hola", moment))
    assert "2027-02-26 viernes (cerrado: feria del pueblo)" in prompt
    assert "2027-02-27 sábado (no se trabaja)" in prompt
    assert "2027-03-01 lunes (cerrado: festivo (" in prompt


def test_daily_housekeeping_erases_garages_cancelled_past_retention(session: Session):
    from admtaller.admin.garages import cancel
    from admtaller.config import Settings
    from admtaller.worker.runner import housekeeping

    old = make_garage(session, name="Taller Viejo")
    recent = make_garage(session, name="Taller Reciente")
    make_garage(session, name="Taller Activo")
    cancel(session, old, None, NOW - timedelta(days=91))
    cancel(session, recent, None, NOW - timedelta(days=30))
    session.commit()

    assert housekeeping(Settings(), NOW) == 1
    session.expire_all()
    assert sorted(g.name for g in session.scalars(select(Garage))) == [
        "Taller Activo",
        "Taller Reciente",
    ]
