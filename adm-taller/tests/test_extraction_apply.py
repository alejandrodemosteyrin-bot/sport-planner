"""Applying model output to the database: validation, holding, audit trail, undo."""

from __future__ import annotations

from datetime import date

from sqlalchemy import select
from sqlalchemy.orm import Session

from admtaller.extraction.apply import apply_actions, undo_last_batch
from admtaller.extraction.schema import normalize_plate
from admtaller.models import Clarification, Closure, Job, JobEvent, Message, Part, Vehicle
from admtaller.planner_messages.render import render_confirmation
from tests.conftest import NOW, TODAY, make_garage, make_job
from tests.helpers import act


def inbound(session: Session, garage_id: int, body: str = "audio") -> int:
    message = Message(garage_id=garage_id, direction="in", type="text", body=body, created_at=NOW)
    session.add(message)
    session.flush()
    return message.id


def run(session: Session, garage, actions, message_id=None, **kw):
    message_id = message_id or inbound(session, garage.id)
    return apply_actions(
        session, garage, actions, message_id=message_id, now=NOW, today=TODAY, **kw
    )


def test_new_car_with_part_ordered_in_one_note(session: Session):
    garage = make_garage(session)
    result = run(
        session,
        garage,
        [
            act(
                "create_job",
                nickname="Golf azul",
                make="Volkswagen",
                model="Golf",
                color="azul",
                work_needed="cambiar pastillas delanteras",
                estimate_minutes=120,
                promised_date="2027-02-11",
            ),
            act(
                "add_part",
                part_description="pastillas delanteras",
                part_status="ordered",
                expected_date="2027-02-10",
            ),
        ],
    )
    job = session.scalars(select(Job)).one()
    assert job.vehicle.nickname == "Golf azul" and job.vehicle.make == "Volkswagen"
    assert job.estimate_minutes == 120 and job.promised_date == date(2027, 2, 11)
    assert job.status == "waiting_parts"  # a part on order blocks the job
    assert job.parts[0].status == "ordered" and job.parts[0].expected_date == date(2027, 2, 10)
    text = render_confirmation(result.changes, TODAY)
    assert "Nuevo: Golf azul" in text and "pedido, llega el miércoles" in text
    assert "deshacer" in text


def test_update_existing_and_part_arrival_puts_car_back_in_plan(session: Session):
    garage = make_garage(session)
    job = make_job(
        session,
        garage,
        "Golf azul",
        status="waiting_parts",
        started=True,
        estimate_minutes=120,
        parts=[{"description": "pastillas", "status": "ordered"}],
    )
    result = run(
        session,
        garage,
        [act("update_part", job.id, part_description="pastillas", part_status="arrived")],
    )
    session.refresh(job)
    assert job.parts[0].status == "arrived" and job.parts[0].arrived_at == NOW
    assert job.status == "in_progress"  # it had been started, so it resumes
    kinds = [c.kind for c in result.changes]
    assert kinds == ["part_updated", "job_ready"]


def test_two_cars_in_one_note(session: Session):
    garage = make_garage(session)
    golf = make_job(session, garage, "Golf azul", estimate_minutes=120)
    leon = make_job(session, garage, "Seat León", estimate_minutes=60)
    result = run(
        session,
        garage,
        [
            act("log_time", golf.id, minutes=60, remaining_minutes=30),
            act("close_job", leon.id, outcome="done"),
        ],
    )
    session.refresh(golf)
    session.refresh(leon)
    assert golf.time_spent_minutes == 60 and golf.remaining_minutes == 30
    assert golf.status == "in_progress" and golf.started
    assert leon.status == "done" and leon.closed_at == NOW
    assert result.touched_job_ids == {golf.id, leon.id}


def test_low_confidence_match_is_held_and_asked_not_applied(session: Session):
    garage = make_garage(session)
    leon = make_job(session, garage, "Seat León rojo", make="Seat")
    ibiza = make_job(session, garage, "Seat Ibiza", make="Seat")
    result = run(
        session,
        garage,
        [
            act(
                "update_job",
                leon.id,
                confidence=0.4,
                candidates=(leon.id, ibiza.id),
                status="in_progress",
                held_summary="x",
            )
        ],
    )
    session.refresh(leon)
    assert leon.status == "pending"  # never a silent wrong update
    assert result.changes == [] and result.held == 1
    assert "1. Seat León rojo" in result.question and "2. Seat Ibiza" in result.question
    clar = session.scalars(select(Clarification)).one()
    assert clar.status == "asked" and [o["job_id"] for o in clar.options] == [leon.id, ibiza.id]


def test_only_one_question_per_reply_the_rest_wait(session: Session):
    garage = make_garage(session)
    a = make_job(session, garage, "Clio blanco")
    b = make_job(session, garage, "Clio gris")
    result = run(
        session,
        garage,
        [
            act("update_job", a.id, confidence=0.3, candidates=(a.id, b.id), status="paused"),
            act("log_time", b.id, confidence=0.2, candidates=(a.id, b.id), minutes=30),
        ],
    )
    statuses = sorted(c.status for c in session.scalars(select(Clarification)))
    assert statuses == ["asked", "pending"]
    assert result.question.count("Dime el número") == 1


def test_models_own_question_is_passed_through(session: Session):
    garage = make_garage(session)
    a = make_job(session, garage, "Seat León")
    b = make_job(session, garage, "Seat Ibiza")
    result = run(
        session,
        garage,
        [
            act(
                "ask_clarification",
                text="¿Qué Seat dices, el León o el Ibiza?",
                candidates=(a.id, b.id),
                held_summary="pastillas pedidas para el jueves",
            )
        ],
    )
    assert result.question.startswith("¿Qué Seat dices")
    assert session.scalars(select(Clarification)).one().held_summary.startswith("pastillas")


def test_invalid_values_are_rejected_or_dropped_never_guessed(session: Session):
    garage = make_garage(session)
    job = make_job(session, garage, "Golf azul")
    result = run(
        session,
        garage,
        [
            act("update_job", job.id, promised_date="2027-02-30", estimate_minutes=90),
            act("log_time", job.id, minutes="muchas"),
            act("close_job", job.id, outcome="exploded"),
            act("update_job", 999_999, status="paused"),
        ],
    )
    session.refresh(job)
    assert job.promised_date is None  # February 30 does not exist: dropped
    assert job.estimate_minutes == 90  # the valid field still applied
    assert job.status == "pending" and job.time_spent_minutes == 0
    assert len(result.rejected) == 3
    assert "no pude apuntar" in render_confirmation(result.changes, TODAY, rejected=3)


def test_cannot_touch_another_garages_job(session: Session):
    mine = make_garage(session, number="+34600000001")
    other = make_garage(session, name="Otro taller", number="+34600000002")
    theirs = make_job(session, other, "Audi negro")
    result = run(session, mine, [act("close_job", theirs.id, outcome="done")])
    session.refresh(theirs)
    assert theirs.status == "pending"
    assert result.rejected and "not found in this garage" in result.rejected[0]


def test_undo_reverts_the_whole_last_message(session: Session):
    garage = make_garage(session)
    job = make_job(session, garage, "Golf azul", estimate_minutes=120)
    first = inbound(session, garage.id)
    run(session, garage, [act("update_job", job.id, status="in_progress")], message_id=first)
    second = inbound(session, garage.id)
    run(
        session,
        garage,
        [
            act("update_job", job.id, promised_date="2027-02-12", plate="1234bcd"),
            act("add_part", job.id, part_description="discos", part_status="ordered"),
            act("create_job", nickname="Clio blanco"),
        ],
        message_id=second,
    )
    assert session.scalars(select(Part)).one().description == "discos"
    assert session.query(Vehicle).count() == 2

    third = inbound(session, garage.id, "deshacer")
    result = run(session, garage, [act("undo_last")], message_id=third)
    session.expire_all()
    job = session.get(Job, job.id)
    assert result.undone_count and result.undone_count > 0
    assert job.promised_date is None and job.vehicle.plate is None
    assert job.status == "in_progress"  # the earlier message is untouched
    assert session.query(Part).count() == 0 and session.query(Vehicle).count() == 1
    # Nothing left from that message; a second undo goes one message further back.
    assert undo_last_batch(session, garage.id) > 0
    session.expire_all()
    assert session.get(Job, job.id).status == "pending"
    assert undo_last_batch(session, garage.id) == 0


def test_closure_and_plan_request_and_reply(session: Session):
    garage = make_garage(session)
    result = run(
        session,
        garage,
        [
            act("set_closure", day="2027-02-15", reason="fiesta local"),
            act("request_plan"),
            act("reply", text="¡Buenos días, Paco!"),
        ],
    )
    assert session.scalars(select(Closure)).one().day == date(2027, 2, 15)
    assert result.plan_requested and result.reply_text == "¡Buenos días, Paco!"
    assert "Taller cerrado el lunes 15 feb" in render_confirmation(result.changes, TODAY)
    run(session, garage, [act("set_closure", day="2027-02-15", closed="false")])
    assert session.query(Closure).count() == 0


def test_every_change_is_in_the_audit_trail(session: Session):
    garage = make_garage(session)
    job = make_job(session, garage, "Golf azul")
    message_id = inbound(session, garage.id)
    run(
        session,
        garage,
        [act("update_job", job.id, status="in_progress", estimate_minutes=45)],
        message_id=message_id,
    )
    events = list(session.scalars(select(JobEvent).where(JobEvent.message_id == message_id)))
    fields = {e.field: (e.old_value, e.new_value) for e in events}
    assert fields["status"] == ("pending", "in_progress")
    assert fields["estimate_minutes"] == (None, 45)
    assert all(e.source == "ai" and e.garage_id == garage.id for e in events)


def test_plate_normalization():
    assert normalize_plate("1234bcd") == "1234 BCD"
    assert normalize_plate("1234-BCD") == "1234 BCD"
    assert normalize_plate("m 1234 ab") == "M 1234 AB"  # older provincial format kept as said
