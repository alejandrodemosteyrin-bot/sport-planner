"""End-to-end: a stored inbound message goes through the whole pipeline, with every
external service replaced by a fake."""

from __future__ import annotations

from datetime import date, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from admtaller.extraction.client import ExtractionError, ExtractionUnavailable
from admtaller.models import (
    Clarification,
    Direction,
    GarageStatus,
    Job,
    JobStatus,
    Message,
    MessageStatus,
    PlanSnapshot,
)
from admtaller.planner_messages import render
from admtaller.transcription.base import FakeTranscriber, TranscriptionError
from admtaller.whatsapp.client import LogClient
from admtaller.whatsapp.outbound import flush_outbox
from admtaller.worker.pipeline import due_messages, process_message
from tests.conftest import NOW, make_garage, make_job
from tests.fakes import FakeExtractor, make_deps, receive, sent_texts
from tests.helpers import act


def test_text_message_creates_a_job_and_confirms(session: Session):
    garage = make_garage(session)
    extractor = FakeExtractor(
        script=[
            [
                act(
                    "create_job",
                    nickname="Golf azul",
                    model="Golf",
                    color="azul",
                    work_needed="cambiar pastillas",
                    promised_date="2027-02-11",
                )
            ]
        ]
    )
    deps = make_deps(extractor)
    message = receive(session, garage, NOW, text="me ha entrado un golf azul para pastillas")

    process_message(session, message, deps, NOW)

    job = session.scalars(select(Job).where(Job.garage_id == garage.id)).one()
    assert job.vehicle.nickname == "Golf azul"
    assert job.promised_date == date(2027, 2, 11)
    assert job.estimate_minutes is None  # never invented
    assert message.status == MessageStatus.DONE
    assert message.llm_input_tokens == 900
    assert message.meta["actions"][0]["type"] == "create_job"

    (reply,) = sent_texts(deps)
    assert reply.startswith("*Apuntado*\n• Nuevo: Golf azul")
    assert "entrega el jueves" in reply
    assert "Me falta el tiempo de: Golf azul. ¿Cuánto calculas?" in reply
    out = session.scalars(select(Message).where(Message.direction == Direction.OUT)).one()
    assert out.status == MessageStatus.SENT and out.garage_id == garage.id
    assert out.meta["reply_to"] == message.id


def test_context_given_to_the_model_holds_only_this_garage(session: Session):
    mine = make_garage(session, name="Taller Paco")
    other = make_garage(session, name="Taller Luis")
    make_job(session, mine, "Golf azul", estimate_minutes=60)
    make_job(session, other, "Passat de Luis", estimate_minutes=60)
    receive(session, other, NOW, text="mensaje del otro taller")
    extractor = FakeExtractor(script=[[]])
    message = receive(session, mine, NOW, text="vale")

    process_message(session, message, make_deps(extractor), NOW)

    (ctx,) = extractor.contexts
    assert [j.nickname for j in ctx.open_jobs] == ["Golf azul"]
    assert all("otro taller" not in turn.text for turn in ctx.conversation)


def test_actions_on_another_garages_job_are_refused(session: Session):
    mine = make_garage(session)
    other = make_garage(session)
    theirs = make_job(session, other, "Passat de Luis", estimate_minutes=60)
    extractor = FakeExtractor(script=[[act("close_job", theirs.id, outcome="done")]])
    deps = make_deps(extractor)
    message = receive(session, mine, NOW, text="el passat está terminado")

    process_message(session, message, deps, NOW)

    assert theirs.status == JobStatus.PENDING
    assert "no pude apuntar" in sent_texts(deps)[0]


def test_voice_note_is_transcribed_and_audio_is_not_kept(session: Session):
    garage = make_garage(session)
    job = make_job(session, garage, "Golf azul", estimate_minutes=120)
    transcriber = FakeTranscriber(texts={b"OGG-BYTES": "el golf azul ya está terminado"})
    deps = make_deps(
        FakeExtractor(script=[[act("close_job", job.id, outcome="done")]]), transcriber
    )
    assert isinstance(deps.whatsapp, LogClient)
    deps.whatsapp.media["media-1"] = (b"OGG-BYTES", "audio/ogg")
    message = receive(session, garage, NOW, type="audio", media_id="media-1")

    process_message(session, message, deps, NOW)

    assert message.transcript == "el golf azul ya está terminado"
    assert message.body is None  # only the transcript is stored
    assert float(message.audio_seconds or 0) == 12.0
    assert job.status == JobStatus.DONE
    assert "Golf azul: terminado" in sent_texts(deps)[0]


def test_transcription_down_retries_then_tells_the_mechanic(session: Session):
    garage = make_garage(session)
    transcriber = FakeTranscriber(fail_with=TranscriptionError("HTTP 503", transient=True))
    deps = make_deps(FakeExtractor(), transcriber, max_processing_attempts=3)
    assert isinstance(deps.whatsapp, LogClient)
    deps.whatsapp.media["media-1"] = (b"x", "audio/ogg")
    message = receive(session, garage, NOW, type="audio", media_id="media-1")

    process_message(session, message, deps, NOW)
    assert message.status == MessageStatus.QUEUED and sent_texts(deps) == []
    assert due_messages(session, NOW) == []  # waiting for its retry time
    later = NOW + timedelta(minutes=1)
    assert due_messages(session, later) == [message]

    process_message(session, message, deps, later)
    process_message(session, message, deps, later + timedelta(minutes=5))
    assert message.status == MessageStatus.FAILED
    assert sent_texts(deps) == [render.MSG_AUDIO_FAILED]
    assert transcriber.calls == 3


def test_later_messages_wait_behind_a_retry_of_the_same_garage(session: Session):
    garage = make_garage(session)
    other = make_garage(session)
    deps = make_deps(FakeExtractor(fail_with=ExtractionUnavailable("overloaded")))
    first = receive(session, garage, NOW, text="primero")
    second = receive(session, garage, NOW, text="segundo")
    elsewhere = receive(session, other, NOW, text="otro taller")

    process_message(session, first, deps, NOW)

    assert first.status == MessageStatus.QUEUED
    assert due_messages(session, NOW) == [elsewhere]
    assert second.status == MessageStatus.QUEUED


def test_claude_down_retries_then_says_the_message_is_saved(session: Session):
    garage = make_garage(session)
    deps = make_deps(
        FakeExtractor(fail_with=ExtractionUnavailable("HTTP 529")), max_processing_attempts=2
    )
    message = receive(session, garage, NOW, text="el golf necesita embrague")

    process_message(session, message, deps, NOW)
    process_message(session, message, deps, NOW + timedelta(minutes=1))

    assert message.status == MessageStatus.FAILED
    assert sent_texts(deps) == [render.MSG_PROCESSING_FAILED]
    assert session.scalars(select(Job)).all() == []


def test_refused_or_cut_off_answer_fails_without_retry(session: Session):
    garage = make_garage(session)
    deps = make_deps(FakeExtractor(fail_with=ExtractionError("cut off")))
    message = receive(session, garage, NOW, text="un mensaje larguísimo")

    process_message(session, message, deps, NOW)

    assert message.status == MessageStatus.FAILED and message.attempts == 1
    assert sent_texts(deps) == [render.MSG_COULD_NOT_PROCESS]


def test_deshacer_reverts_the_last_message_without_calling_the_model(session: Session):
    garage = make_garage(session)
    extractor = FakeExtractor(script=[[act("create_job", nickname="Clio blanco")]])
    deps = make_deps(extractor)
    process_message(
        session, receive(session, garage, NOW, text="ha entrado un clio blanco"), deps, NOW
    )
    assert session.scalars(select(Job)).all() != []

    undo = receive(session, garage, NOW, text="Deshacer")
    process_message(session, undo, deps, NOW)

    assert session.scalars(select(Job)).all() == []
    assert len(extractor.contexts) == 1  # the keyword never reached the model
    assert sent_texts(deps)[-1] == "Hecho: he deshecho lo último que apunté."


def test_ambiguous_car_is_asked_then_applied_once_answered(session: Session):
    garage = make_garage(session)
    white = make_job(session, garage, "Clio blanco", estimate_minutes=60)
    marta = make_job(session, garage, "Clio de Marta", estimate_minutes=60)
    extractor = FakeExtractor(
        script=[
            [
                act(
                    "close_job",
                    white.id,
                    confidence=0.4,
                    candidates=(white.id, marta.id),
                    outcome="done",
                    held_summary="que el Clio ya está terminado",
                )
            ],
            [act("close_job", marta.id, outcome="done")],
        ]
    )
    deps = make_deps(extractor)

    process_message(session, receive(session, garage, NOW, text="el clio ya está"), deps, NOW)

    assert white.status == marta.status == JobStatus.PENDING  # nothing applied on a guess
    question = sent_texts(deps)[0]
    assert "1. Clio blanco" in question and "2. Clio de Marta" in question
    pending = session.scalars(select(Clarification)).one()
    assert pending.status == "asked"

    process_message(session, receive(session, garage, NOW, text="el 2"), deps, NOW)

    asked = extractor.contexts[1].questions[0]
    assert asked.options == ((1, white.id, "Clio blanco"), (2, marta.id, "Clio de Marta"))
    assert asked.held_summary == "que el Clio ya está terminado"
    assert marta.status == JobStatus.DONE and white.status == JobStatus.PENDING
    assert pending.status == "resolved"


def test_ignored_question_moves_to_the_review_and_expires_after_two_asks(session: Session):
    garage = make_garage(session)
    white = make_job(session, garage, "Clio blanco", estimate_minutes=60)
    marta = make_job(session, garage, "Clio de Marta", estimate_minutes=60)
    golf = make_job(session, garage, "Golf azul", estimate_minutes=60)
    held = act(
        "close_job",
        white.id,
        confidence=0.3,
        candidates=(white.id, marta.id),
        outcome="done",
        held_summary="que el Clio ya está",
    )
    extractor = FakeExtractor(
        script=[[held], [act("update_job", golf.id, priority="true")], [act("request_review")], []]
    )
    deps = make_deps(extractor)

    process_message(session, receive(session, garage, NOW, text="el clio ya está"), deps, NOW)
    process_message(session, receive(session, garage, NOW, text="el golf es urgente"), deps, NOW)
    item = session.scalars(select(Clarification)).one()
    assert item.status == "pending"  # not answered: wait for the review

    process_message(session, receive(session, garage, NOW, text="hacemos el repaso"), deps, NOW)
    review = sent_texts(deps)[-1]
    assert "*Me quedó una duda*" in review and "que el Clio ya está" in review
    assert item.status == "asked" and item.ask_count == 2

    process_message(session, receive(session, garage, NOW, text="vale"), deps, NOW)
    assert item.status == "expired"  # asked twice, never again


def test_plan_on_request_and_resent_when_an_update_reorders_it(session: Session):
    garage = make_garage(session)
    golf = make_job(session, garage, "Golf azul", estimate_minutes=120)
    ibiza = make_job(
        session, garage, "Ibiza rojo", estimate_minutes=120, promised_date=date(2027, 2, 12)
    )
    extractor = FakeExtractor(
        script=[[act("request_plan")], [act("update_job", golf.id, priority="true")], []]
    )
    deps = make_deps(extractor)

    process_message(session, receive(session, garage, NOW, text="buenos días"), deps, NOW)

    plan = sent_texts(deps)[0]
    assert plan.startswith("*Plan lunes 8 feb*")
    assert plan.index("Ibiza rojo") < plan.index("Golf azul")
    snapshot = session.scalars(select(PlanSnapshot)).one()
    assert snapshot.payload["slot_job_ids"] == [ibiza.id, golf.id]

    process_message(session, receive(session, garage, NOW, text="el golf es urgente"), deps, NOW)

    confirmation, new_plan = sent_texts(deps)[1:]
    assert "Golf azul: urgente" in confirmation
    assert new_plan.startswith(render.PLAN_CHANGED_LEAD)
    assert new_plan.index("Golf azul") < new_plan.index("Ibiza rojo")

    # A message that changes nothing does not resend the plan.
    process_message(session, receive(session, garage, NOW, text="vale"), deps, NOW)
    assert len(sent_texts(deps)) == 3


def test_plan_keyword_and_button_skip_the_model(session: Session):
    garage = make_garage(session)
    make_job(session, garage, "Golf azul", estimate_minutes=120)
    extractor = FakeExtractor()
    deps = make_deps(extractor)

    process_message(session, receive(session, garage, NOW, text="plan"), deps, NOW)
    process_message(
        session, receive(session, garage, NOW, type="button", text="ver_plan"), deps, NOW
    )
    process_message(
        session, receive(session, garage, NOW, type="button", text="ver_repaso"), deps, NOW
    )

    first, second, review = sent_texts(deps)
    assert first.startswith("*Plan lunes 8 feb*") and second.startswith("*Plan lunes 8 feb*")
    assert review == render.MSG_REVIEW_NOTHING or review.startswith("*Repaso")
    assert extractor.contexts == []


def test_unsupported_and_image_messages_get_a_fixed_reply(session: Session):
    garage = make_garage(session)
    deps = make_deps(FakeExtractor())

    process_message(
        session, receive(session, garage, NOW, type="other", raw_type="document"), deps, NOW
    )
    process_message(session, receive(session, garage, NOW, type="image", media_id="m1"), deps, NOW)

    assert sent_texts(deps) == [render.MSG_UNSUPPORTED, render.MSG_IMAGE_STORED]


def test_stickers_and_reactions_are_stored_and_ignored(session: Session):
    garage = make_garage(session)
    message = receive(session, garage, NOW, type="other", raw_type="sticker")
    assert message.status == MessageStatus.IGNORED
    assert due_messages(session, NOW) == []


def test_voice_note_without_a_transcription_provider(session: Session):
    garage = make_garage(session)
    deps = make_deps(FakeExtractor(), transcriber=None)
    message = receive(session, garage, NOW, type="audio", media_id="media-1")

    process_message(session, message, deps, NOW)

    assert message.status == MessageStatus.FAILED
    assert sent_texts(deps) == [render.MSG_AUDIO_NOT_AVAILABLE]


def test_suspended_garage_is_held_and_told_once_a_day(session: Session):
    garage = make_garage(session, status=GarageStatus.SUSPENDED)
    extractor = FakeExtractor()
    deps = make_deps(extractor)

    first = receive(session, garage, NOW, text="el golf está listo")
    second = receive(session, garage, NOW + timedelta(hours=1), text="¿hola?")
    tomorrow = receive(session, garage, NOW + timedelta(days=1), text="¿hola?")

    assert {first.status, second.status, tomorrow.status} == {MessageStatus.HELD}
    assert due_messages(session, NOW + timedelta(days=1)) == []
    flush_outbox(session, deps.whatsapp, NOW + timedelta(days=1))
    assert sent_texts(deps) == [render.MSG_PAUSED, render.MSG_PAUSED]  # one per day
    assert extractor.contexts == []


def test_garage_suspended_after_the_message_was_queued_is_not_processed(session: Session):
    garage = make_garage(session)
    extractor = FakeExtractor()
    deps = make_deps(extractor)
    message = receive(session, garage, NOW, text="el golf está listo")
    garage.status = GarageStatus.SUSPENDED

    process_message(session, message, deps, NOW)

    assert message.status == MessageStatus.HELD
    assert extractor.contexts == [] and sent_texts(deps) == []


def test_changed_plan_is_resent_only_when_it_is_news(session: Session):
    garage = make_garage(session)
    make_job(session, garage, "Golf azul", estimate_minutes=300, promised_date=NOW.date())
    ibiza = make_job(session, garage, "Ibiza rojo", estimate_minutes=60)
    megane = make_job(session, garage, "Megane gris", estimate_minutes=90)
    opening = NOW - timedelta(hours=2, minutes=10)  # 07:50 in Madrid
    extractor = FakeExtractor(
        script=[
            [act("close_job", ibiza.id, outcome="done")],
            [act("update_job", megane.id, promised_date=NOW.date().isoformat())],
            [act("create_job", nickname="Sprinter", estimate_minutes=30, priority="true")],
        ]
    )
    deps = make_deps(extractor)

    process_message(session, receive(session, garage, opening, text="plan"), deps, opening)
    plan = sent_texts(deps)[0]
    assert "Golf azul" in plan and "Ibiza rojo" in plan and "Megane gris" not in plan

    # 10:00: the Ibiza is done early. The Megane now fits at the end of the day, but a car
    # with no date filling a gap is not worth a second plan.
    process_message(session, receive(session, garage, NOW, text="ibiza terminado"), deps, NOW)
    assert len(sent_texts(deps)) == 2 and "Ibiza rojo: terminado" in sent_texts(deps)[1]

    # The Megane is now promised for today: that is news, the plan goes out again.
    process_message(session, receive(session, garage, NOW, text="el megane para hoy"), deps, NOW)
    assert len(sent_texts(deps)) == 4
    assert sent_texts(deps)[3].startswith(render.PLAN_CHANGED_LEAD)
    assert "Megane gris" in sent_texts(deps)[3]

    # 17:20: an urgent car, but the day is all but over. No new plan.
    closing = NOW + timedelta(hours=7, minutes=20)
    process_message(session, receive(session, garage, closing, text="una sprinter"), deps, closing)
    assert len(sent_texts(deps)) == 5 and "Nuevo: Sprinter" in sent_texts(deps)[4]
