"""Database -> engine -> Spanish plan text."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

from sqlalchemy.orm import Session

from admtaller.models import Clarification, Closure, JobEvent, Setting
from admtaller.planner_messages.render import render_eod_check, render_plan
from admtaller.scheduler.service import build_eod_view, build_plan_view, record_plan
from tests.conftest import NOW, TODAY, make_garage, make_job

EARLY = datetime(2027, 2, 8, 6, 30, tzinfo=UTC)  # 07:30 in Madrid, before opening


def test_morning_plan_reads_like_the_spec_example(session: Session):
    garage = make_garage(session)
    make_job(
        session,
        garage,
        "Golf azul",
        work_needed="cambiar pastillas y discos",
        estimate_minutes=150,
        promised_date=TODAY,
        status="in_progress",
        started=True,
    )
    make_job(
        session,
        garage,
        "Seat León",
        work_needed="revisión 60.000 km",
        estimate_minutes=150,
        promised_date=date(2027, 2, 10),
    )
    make_job(
        session,
        garage,
        "Ford Focus",
        work_needed="embrague",
        estimate_minutes=300,
        status="waiting_parts",
        parts=[
            {
                "description": "kit de embrague",
                "status": "ordered",
                "expected_date": date(2027, 2, 11),
            }
        ],
    )
    make_job(
        session,
        garage,
        "Ibiza rojo",
        work_needed="culata",
        estimate_minutes=900,
        promised_date=date(2027, 2, 9),
    )
    make_job(session, garage, "Clio blanco", work_needed="ruido motor")
    make_job(
        session,
        garage,
        "Passat gris",
        estimate_minutes=60,
        status="waiting_parts",
        parts=[{"description": "pastillas traseras", "status": "ordered", "expected_date": TODAY}],
    )
    view, result = build_plan_view(session, garage, EARLY)
    text = "\n\n".join(render_plan(view))
    print(text)
    assert text.startswith("*Plan lunes 8 feb* · 8:00–18:00")
    assert "*Confirma piezas*\n1. Pastillas traseras (Passat gris): ¿ha llegado?" in text
    assert "1. 8:00–10:30 · Golf azul · cambiar pastillas y discos (entrega hoy)" in text
    assert (
        "*Esperando piezas*" in text and "• Ford Focus · kit de embrague · llega el jueves" in text
    )
    assert "• Passat gris · pastillas traseras · llega hoy" in text
    assert "*En riesgo*\n• Ibiza rojo · prometido mañana, faltan 15 h de trabajo" in text
    assert "*Falta tiempo estimado*\n• Clio blanco · ruido motor: ¿cuánto tiempo necesitas?" in text
    assert text.endswith("Responde con un audio si algo cambia.")
    assert len(text) < 1500
    assert result.capacity_minutes == 405


def test_empty_garage_asks_for_a_first_audio(session: Session):
    garage = make_garage(session)
    view, _ = build_plan_view(session, garage, EARLY)
    assert "No tengo ningún coche apuntado" in render_plan(view)[0]


def test_after_hours_plan_is_for_the_next_working_day(session: Session):
    garage = make_garage(session)
    make_job(session, garage, "Golf azul", estimate_minutes=60)
    evening = datetime(2027, 2, 8, 19, 0, tzinfo=UTC)  # 20:00 Madrid
    view, result = build_plan_view(session, garage, evening)
    assert view.day == date(2027, 2, 9) and result.slots[0].start.hour == 8
    text = render_plan(view)[0]
    assert text.startswith(
        "Por hoy ya no quedan horas de trabajo. Te paso el plan del martes 9 feb."
    )


def test_weekend_holiday_and_closure_roll_forward(session: Session):
    garage = make_garage(session)
    make_job(session, garage, "Golf azul", estimate_minutes=60)
    friday_night = datetime(2027, 2, 26, 20, 0, tzinfo=UTC)
    # Monday March 1 is a regional holiday in Andalucía: next plan is Tuesday.
    view, _ = build_plan_view(session, garage, friday_night)
    assert view.day == date(2027, 3, 2)
    saturday = datetime(2027, 2, 13, 9, 0, tzinfo=UTC)
    view, _ = build_plan_view(session, garage, saturday)
    assert view.day == date(2027, 2, 15)
    assert "Hoy el taller está cerrado (no es día de trabajo)" in render_plan(view)[0]
    session.add(Closure(garage_id=garage.id, day=date(2027, 2, 15), reason="fiesta local"))
    session.flush()
    view, _ = build_plan_view(session, garage, saturday)
    assert view.day == date(2027, 2, 16)


def test_mechanic_can_ask_for_a_specific_day(session: Session):
    garage = make_garage(session)
    make_job(session, garage, "Golf azul", estimate_minutes=60)
    view, result = build_plan_view(session, garage, NOW, target_day=date(2027, 2, 10))
    assert view.day == date(2027, 2, 10) and result.slots[0].start.day == 10


def test_replan_mid_morning_starts_from_now(session: Session):
    garage = make_garage(session)
    make_job(session, garage, "Golf azul", estimate_minutes=60)
    view, result = build_plan_view(session, garage, NOW)  # 10:00 Madrid
    assert (result.slots[0].start.hour, result.slots[0].start.minute) == (10, 0)
    assert "1. 10:00–11:00 · Golf azul" in render_plan(view)[0]


def test_long_plan_moves_blocked_cars_to_a_second_message(session: Session):
    garage = make_garage(session)
    for n in range(14):
        make_job(
            session,
            garage,
            f"Coche número {n} con un nombre bastante largo",
            estimate_minutes=30,
            work_needed="trabajo con una descripción larga " * 2,
        )
    for n in range(6):
        make_job(
            session,
            garage,
            f"Bloqueado {n}",
            estimate_minutes=30,
            status="waiting_parts",
            parts=[{"description": "pieza con nombre largo", "status": "ordered"}],
        )
    view, _ = build_plan_view(session, garage, EARLY)
    messages = render_plan(view, max_chars=1500)
    assert len(messages) == 2
    assert messages[1].startswith("*Esperando piezas*") and "Esperando piezas" not in messages[0]


def test_weights_come_from_the_settings_table(session: Session):
    garage = make_garage(session)
    a = make_job(
        session, garage, "En marcha", estimate_minutes=60, started=True, status="in_progress"
    )
    b = make_job(
        session,
        garage,
        "Con pieza recién llegada",
        estimate_minutes=60,
        parts=[
            {"description": "filtro", "status": "arrived", "arrived_at": EARLY - timedelta(hours=3)}
        ],
    )
    _, result = build_plan_view(session, garage, EARLY)
    assert [s.job_id for s in result.slots] == [a.id, b.id]
    session.add(
        Setting(key="scheduler_weights", value={"in_progress_bonus": 1, "parts_arrived_bonus": 80})
    )
    session.flush()
    _, result = build_plan_view(session, garage, EARLY)
    assert [s.job_id for s in result.slots] == [b.id, a.id]


def test_end_of_day_check_lists_planned_cars_with_no_news(session: Session):
    garage = make_garage(session)
    golf = make_job(session, garage, "Golf azul", estimate_minutes=60)
    leon = make_job(session, garage, "Seat León", estimate_minutes=60)
    make_job(session, garage, "Clio blanco")  # no estimate, added today, no plate
    _, result = build_plan_view(session, garage, EARLY)
    record_plan(session, garage, result, "morning", EARLY)
    session.add(
        JobEvent(
            garage_id=garage.id,
            job_id=golf.id,
            entity_type="job",
            entity_id=golf.id,
            action="update",
            field="status",
            created_at=NOW,
        )
    )
    session.add(
        Clarification(
            garage_id=garage.id,
            question="¿De qué coche era?",
            held_summary="pastillas pedidas",
            options=[{"n": 1, "job_id": leon.id, "label": "Seat León"}],
        )
    )
    session.flush()
    closing = datetime(2027, 2, 8, 17, 0, tzinfo=UTC)
    text = render_eod_check(build_eod_view(session, garage, closing))
    assert text is not None
    assert (
        "*¿Cómo quedaron?*\n• Seat León" in text and "• Golf azul" not in text.split("*¿Cuánto")[0]
    )
    assert "«pastillas pedidas»: ¿De qué coche era? (Seat León)" in text
    assert "*¿Cuánto tiempo necesitan?*\n• Clio blanco" in text
    assert "*Sin matrícula*" in text


def test_end_of_day_check_is_skipped_when_nothing_to_ask(session: Session):
    garage = make_garage(session)
    make_job(
        session,
        garage,
        "Golf azul",
        estimate_minutes=60,
        plate="1234 BCD",
        created_at=NOW - timedelta(days=3),
    )
    closing = datetime(2027, 2, 8, 17, 0, tzinfo=UTC)
    assert render_eod_check(build_eod_view(session, garage, closing)) is None


# --- plans worked out again in the middle of the day ---------------------------------------


def _at(hour: int, minute: int = 0) -> datetime:
    """A Madrid clock time on the test Monday (UTC+1 in February)."""
    return datetime(2027, 2, 8, hour - 1, minute, tzinfo=UTC)


def _progress(session: Session, garage_id: int, job_id: int, field: str, when: datetime) -> None:
    session.add(
        JobEvent(
            garage_id=garage_id,
            job_id=job_id,
            entity_type="job",
            entity_id=job_id,
            action="update",
            field=field,
            created_at=when,
        )
    )
    session.flush()


def test_slot_across_lunch_shows_both_stretches(session: Session):
    garage = make_garage(session)
    make_job(session, garage, "Golf azul", estimate_minutes=150, promised_date=TODAY)
    make_job(session, garage, "Seat León", estimate_minutes=180)
    view, _ = build_plan_view(session, garage, EARLY)
    text = render_plan(view)[0]
    assert "2. 10:30–13:00 y 15:00–15:30 · Seat León" in text


def test_midday_plan_counts_on_the_last_plan_being_followed(session: Session):
    garage = make_garage(session)
    golf = make_job(session, garage, "Golf azul", estimate_minutes=120, promised_date=TODAY)
    leon = make_job(
        session, garage, "Seat León", estimate_minutes=180, promised_date=date(2027, 2, 9)
    )
    make_job(session, garage, "Clio blanco", estimate_minutes=60)
    _, result = build_plan_view(session, garage, EARLY)
    record_plan(session, garage, result, "morning", EARLY)
    session.flush()
    assert [s.job_id for s in result.slots][:2] == [golf.id, leon.id]  # 8:00-10:00, 10:00-13:00

    # 11:00, not a word from the mechanic: the Golf is taken as done, the León as one
    # hour in. Nothing is flagged, and the records are not touched.
    view, result = build_plan_view(session, garage, _at(11))
    text = render_plan(view)[0]
    assert view.presumed_done == ("Golf azul",) and view.assumes_progress
    assert "1. 11:00–13:00 · Seat León" in text
    assert "*Según el plan, ya terminados*\n• Golf azul\nSi alguno no lo está, dímelo." in text
    assert "_Cuento con que vas según el plan. Si no, dímelo._" in text
    assert view.at_risk == () and "*En riesgo*" not in text
    assert golf.time_spent_minutes == 0 and leon.time_spent_minutes == 0

    # That plan is sent. An hour later the earlier assumptions still hold.
    record_plan(session, garage, result, "on_demand", _at(11))
    session.flush()
    later, _ = build_plan_view(session, garage, _at(12))
    assert later.presumed_done == ("Golf azul",)
    assert "1. 12:00–13:00 · Seat León" in render_plan(later)[0]

    # Once the mechanic says how a car is going, the records decide, not the assumption.
    _progress(session, garage.id, leon.id, "time_spent_minutes", _at(12, 5))
    told, _ = build_plan_view(session, garage, _at(12, 10))
    assert "12:10–13:00 y 15:00–17:10 · Seat León" in render_plan(told)[0]

    # A new day starts from the records alone.
    tomorrow, _ = build_plan_view(session, garage, datetime(2027, 2, 9, 6, 30, tzinfo=UTC))
    assert tomorrow.presumed_done == () and not tomorrow.assumes_progress
    assert "Golf azul" in render_plan(tomorrow)[0]


def test_end_of_day_check_asks_about_the_plan_in_force(session: Session):
    garage = make_garage(session)
    golf = make_job(session, garage, "Golf azul", estimate_minutes=120, promised_date=TODAY)
    leon = make_job(session, garage, "Seat León", estimate_minutes=120, plate="1234 BCD")
    clio = make_job(session, garage, "Clio blanco", estimate_minutes=120, plate="5678 FGH")
    golf.vehicle.plate = "9012 JKL"
    _, result = build_plan_view(session, garage, EARLY)
    record_plan(session, garage, result, "morning", EARLY)
    session.flush()
    # Mid-morning the mechanic reports on the Golf, and a new plan goes out at 12:00.
    _progress(session, garage.id, golf.id, "time_spent_minutes", _at(10))
    _, result = build_plan_view(session, garage, _at(12))
    record_plan(session, garage, result, "on_demand", _at(12))
    # After it, only a date change on the León: that is not news about the work.
    _progress(session, garage.id, leon.id, "promised_date", _at(16))

    text = render_eod_check(build_eod_view(session, garage, _at(18, 5)))
    assert text is not None
    asked = text.split("*¿Cómo quedaron?*\n")[1].split("\n\n")[0].splitlines()
    # The León's planned time has gone by without a word, so it is asked about first. The
    # Golf's report came before the plan in force: he has not said how it ended. The Clio
    # no longer fitted in that plan, so there is nothing to ask about it.
    assert asked == ["• Seat León", "• Golf azul"]
    assert clio.id not in result.finish_dates or "Clio blanco" not in "".join(asked)
