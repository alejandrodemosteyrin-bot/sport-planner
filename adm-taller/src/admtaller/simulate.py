"""A simulated week in one garage, written out for the owner to read and sign off.

What is real here: the records, the scheduling engine, the calendar (holidays, closures),
the confirmations, the plans and the end-of-day checks. Every message goes through the
same pipeline the worker runs.

What is scripted: the reading of each free-text message (which car, which fields). In
production the Claude API does that reading; here a script stands in for it so the week
can be replayed without any external service. Keywords ("plan", "repaso", "deshacer")
never go to the model, so those are fully real.

The simulation runs inside a database transaction that is rolled back at the end: it
leaves no data behind.
"""

from __future__ import annotations

import itertools
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from admtaller import db
from admtaller.config import Settings
from admtaller.extraction.apply import vehicle_label
from admtaller.extraction.client import ExtractionResult, Usage
from admtaller.extraction.prompt import ExtractionContext
from admtaller.extraction.schema import Action
from admtaller.models import (
    OPEN_JOB_STATUSES,
    Garage,
    Job,
    JobStatus,
    Mechanic,
    Part,
    PartStatus,
    Vehicle,
)
from admtaller.whatsapp.client import LogClient
from admtaller.whatsapp.inbound import Inbound, ingest
from admtaller.worker.pipeline import Deps, process_message

TZ = ZoneInfo("Europe/Madrid")
MONDAY = date(2027, 10, 11)  # Tuesday the 12th is a national holiday
DAY_NAMES = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


def _at(day: date, clock: str) -> datetime:
    hour, minute = (int(part) for part in clock.split(":"))
    return datetime.combine(day, time(hour, minute), tzinfo=TZ).astimezone(UTC)


def _day(offset: int) -> date:
    return date.fromordinal(MONDAY.toordinal() + offset)


# --- the scripted reading ------------------------------------------------------------------


@dataclass(frozen=True)
class Step:
    """One action as the model would return it, with cars named instead of numbered."""

    type: str
    car: str | None = None
    part: str | None = None
    confidence: float = 0.95
    text: str = ""
    candidates: tuple[str, ...] = ()
    fields: tuple[tuple[str, str], ...] = ()


def step(type: str, car: str | None = None, **kw: object) -> Step:
    part = kw.pop("part", None)
    confidence = kw.pop("confidence", 0.95)
    text = kw.pop("text", "")
    candidates = kw.pop("candidates", ())
    return Step(
        type=type,
        car=car,
        part=part if isinstance(part, str) else None,
        confidence=float(confidence),  # type: ignore[arg-type]
        text=str(text),
        candidates=tuple(candidates),  # type: ignore[arg-type]
        fields=tuple((name, str(value)) for name, value in kw.items()),
    )


@dataclass
class ScriptedReader:
    """Stands in for the Claude API: returns the next scripted reading."""

    session: Session
    garage_id: int
    queue: list[tuple[Step, ...]] = field(default_factory=list)

    def _job(self, nickname: str) -> Job:
        job = self.session.scalars(
            select(Job)
            .join(Vehicle, Vehicle.id == Job.vehicle_id)
            .where(
                Job.garage_id == self.garage_id,
                Vehicle.nickname == nickname,
                Job.status.in_(OPEN_JOB_STATUSES),
            )
        ).first()
        if job is None:
            raise LookupError(f"simulation script names a car that is not open: {nickname}")
        return job

    def _action(self, item: Step) -> Action:
        job = self._job(item.car) if item.car and item.type != "create_job" else None
        part_id = 0
        if job is not None and item.part:
            match = next((p for p in job.parts if item.part.lower() in p.description.lower()), None)
            if match is None:
                raise LookupError(f"simulation script names a missing part: {item.part}")
            part_id = match.id
        return Action.model_validate(
            {
                "type": item.type,
                "job_id": job.id if job else 0,
                "part_id": part_id,
                "confidence": item.confidence,
                "fields": [{"name": name, "value": value} for name, value in item.fields],
                "text": item.text,
                "candidate_job_ids": [self._job(name).id for name in item.candidates],
            }
        )

    def extract(self, ctx: ExtractionContext) -> ExtractionResult:
        steps = self.queue.pop(0)
        return ExtractionResult(
            actions=[self._action(item) for item in steps],
            usage=Usage(model="scripted"),
        )


# --- the garage on Monday morning ----------------------------------------------------------


@dataclass(frozen=True)
class Car:
    nickname: str
    make: str
    model: str
    work: str
    estimate: int | None = None
    promised: date | None = None
    color: str | None = None
    owner: str | None = None
    spent: int = 0
    days_in_garage: int = 3
    parts: tuple[tuple[str, str, date | None], ...] = ()  # description, status, expected


OPENING_CARS: tuple[Car, ...] = (
    Car("Golf azul", "Volkswagen", "Golf", "cambiar embrague", 300, _day(2), "azul",
        spent=120, days_in_garage=6),
    Car("Clio de Marta", "Renault", "Clio", "pastillas y discos delanteros", 90, _day(0),
        owner="Marta"),
    Car("Berlingo blanca", "Citroën", "Berlingo", "cambiar la distribución", 240, _day(3),
        "blanco", days_in_garage=5,
        parts=(("kit de distribución", PartStatus.ORDERED, _day(0)),)),
    Car("Ibiza rojo", "SEAT", "Ibiza", "cambio de aceite y filtros", 45, None, "rojo"),
    Car("Passat gris", "Volkswagen", "Passat", "ruido en la suspensión, revisar", None, None,
        "gris", days_in_garage=8),
    Car("Transit de Frutas Leal", "Ford", "Transit", "embrague y volante motor", 420, _day(4),
        owner="Frutas Leal", days_in_garage=4,
        parts=(("kit de embrague y volante motor", PartStatus.ORDERED, _day(2)),)),
    Car("Corsa negro", "Opel", "Corsa", "neumáticos delanteros y alinear, para la ITV", 60,
        _day(3), "negro"),
    Car("León blanco", "SEAT", "León", "cambiar alternador y batería", 120, None, "blanco",
        days_in_garage=7, parts=(("alternador", PartStatus.NEEDED, None),)),
    Car("Megane gris", "Renault", "Megane", "el aire no enfría: buscar fuga y cargar gas", 90,
        None, "gris", days_in_garage=4),
    Car("Qashqai de Antonio", "Nissan", "Qashqai", "revisión de los 60.000 km", 150, _day(2),
        owner="Antonio"),
    Car("Focus azul", "Ford", "Focus", "amortiguadores traseros", 120, None, "azul",
        days_in_garage=9, parts=(("amortiguadores traseros", PartStatus.ARRIVED, None),)),
    Car("208 blanco", "Peugeot", "208", "fallo de encendido, diagnosis", 60, None, "blanco",
        days_in_garage=2),
    Car("Kangoo de Reformas Gil", "Renault", "Kangoo", "frenos traseros y latiguillos", 150,
        _day(4), owner="Reformas Gil"),
    Car("Panda rojo", "Fiat", "Panda", "cambiar el tubo de escape", 75, None, "rojo",
        days_in_garage=5, parts=(("tubo de escape", PartStatus.ORDERED, _day(3)),)),
)  # fmt: skip


def _open_garage(session: Session) -> Garage:
    start = _at(MONDAY, "07:00")
    garage = Garage(
        name="Taller Simulado",
        region="AN",
        work_start=time(8, 0),
        work_end=time(18, 0),
        lunch_start=time(13, 0),
        lunch_end=time(15, 0),
        morning_send_time=time(7, 30),
        plan_price_eur=Decimal("96.00"),
        created_at=start,
    )
    garage.mechanics.append(Mechanic(name="Manolo", whatsapp_number="+34600000099"))
    session.add(garage)
    session.flush()
    for car in OPENING_CARS:
        created = datetime.fromtimestamp(start.timestamp() - car.days_in_garage * 86400, tz=UTC)
        vehicle = Vehicle(
            garage_id=garage.id,
            nickname=car.nickname,
            make=car.make,
            model=car.model,
            color=car.color,
            owner_name=car.owner,
        )
        blocked = any(status != PartStatus.ARRIVED for _, status, _ in car.parts)
        job = Job(
            garage_id=garage.id,
            vehicle=vehicle,
            work_needed=car.work,
            estimate_minutes=car.estimate,
            time_spent_minutes=car.spent,
            promised_date=car.promised,
            started=car.spent > 0,
            status=(
                JobStatus.WAITING_PARTS
                if blocked
                else JobStatus.IN_PROGRESS
                if car.spent
                else JobStatus.PENDING
            ),
            created_at=created,
            updated_at=created,
        )
        for description, status, expected in car.parts:
            job.parts.append(
                Part(
                    garage_id=garage.id,
                    description=description,
                    status=status,
                    expected_date=expected,
                    arrived_at=created if status == PartStatus.ARRIVED else None,
                    created_at=created,
                )
            )
        session.add_all([vehicle, job])
    session.flush()
    return garage


# --- the week ------------------------------------------------------------------------------

Say = tuple[int, str, str, tuple[Step, ...] | None]  # day offset, clock, words, reading


def _script() -> list[Say]:
    iso = date.isoformat
    return [
        # Monday
        (0, "07:50", "plan", None),
        (0, "09:40",
         "oye que ya ha llegado el kit de la distribución de la berlingo. y el clio de marta "
         "ya está, viene a por él a mediodía",
         (step("update_part", "Berlingo blanca", part="kit", part_status="arrived"),
          step("close_job", "Clio de Marta", outcome="done"))),
        (0, "11:15",
         "me ha entrado un tucson de loli que hace ruido al frenar, hay que mirarlo. "
         "lo quiere para el jueves",
         (step("create_job", nickname="Tucson de Loli", make="Hyundai", model="Tucson",
               owner_name="Loli", description="hace ruido al frenar", work_needed="revisar frenos",
               promised_date=iso(_day(3))),)),
        (0, "11:17", "hora y media",
         (step("update_job", "Tucson de Loli", estimate_minutes=90),)),
        (0, "13:05",
         "apunta también un fiesta gris, bombillas y escobillas, veinte minutos. y al golf le "
         "he metido dos horas esta mañana, me queda una",
         (step("create_job", nickname="Fiesta gris", make="Ford", model="Fiesta", color="gris",
               work_needed="cambiar bombillas y escobillas", estimate_minutes=20),
          step("log_time", "Golf azul", minutes=120, remaining_minutes=60))),
        (0, "17:40",
         "golf terminado. al qashqai le he metido hora y media, me queda una hora",
         (step("close_job", "Golf azul", outcome="done"),
          step("log_time", "Qashqai de Antonio", minutes=90, remaining_minutes=60))),
        (0, "18:05", "repaso", None),
        # Tuesday: national holiday
        (1, "10:30", "plan", None),
        # Wednesday
        (2, "07:55", "plan", None),
        (2, "08:30",
         "me acaba de entrar una sprinter de transportes vega que no arranca, es urgente, "
         "la necesitan hoy. calculo dos horas",
         (step("create_job", nickname="Sprinter de Transportes Vega", make="Mercedes",
               model="Sprinter", owner_name="Transportes Vega", description="no arranca",
               estimate_minutes=120, promised_date=iso(_day(2)), priority="true"),)),
        (2, "10:50",
         "sprinter lista, era el motor de arranque. y me dicen que lo de la transit no llega "
         "hasta el viernes",
         (step("close_job", "Sprinter de Transportes Vega", outcome="done"),
          step("update_part", "Transit de Frutas Leal", part="embrague",
               expected_date=iso(_day(4))))),
        (2, "12:40",
         "berlingo terminada. un a3 negro para aceite y pastillas de atrás, hora y media, "
         "para el viernes",
         (step("close_job", "Berlingo blanca", outcome="done"),
          step("create_job", nickname="A3 negro", make="Audi", model="A3", color="negro",
               work_needed="cambio de aceite y pastillas traseras", estimate_minutes=90,
               promised_date=iso(_day(4))))),
        (2, "16:20", "el blanco ya está",
         (step("ask_clarification", text="¿Qué coche blanco está terminado?",
               candidates=("León blanco", "208 blanco"),
               held_summary="coche blanco terminado"),)),
        (2, "16:22", "el 208",
         (step("close_job", "208 blanco", outcome="done"),)),
        (2, "17:50",
         "el qashqai de antonio terminado y entregado",
         (step("close_job", "Qashqai de Antonio", outcome="delivered"),)),
        (2, "18:05", "repaso", None),
        # Thursday
        (3, "07:50", "plan", None),
        (3, "09:10",
         "el lunes 18 cierro, que es la feria del pueblo",
         (step("set_closure", day=iso(_day(7)), reason="feria del pueblo", closed="true"),)),
        (3, "10:30",
         "ha llegado el escape del panda. y un c4 de pepe para prepararlo para la itv, "
         "hay que mirarlo entero",
         (step("update_part", "Panda rojo", part="escape", part_status="arrived"),
          step("create_job", nickname="C4 de Pepe", make="Citroën", model="C4",
               owner_name="Pepe", work_needed="revisión completa para la ITV"))),
        (3, "12:50", "el megane terminado",
         (step("close_job", "Megane gris", outcome="done"),)),
        (3, "12:52", "deshacer", None),
        (3, "12:54", "perdona, el que está terminado es el corsa, y el tucson también",
         (step("close_job", "Corsa negro", outcome="done"),
          step("close_job", "Tucson de Loli", outcome="done"))),
        (3, "15:30",
         "el alternador del león ya lo he pedido, llega el martes",
         (step("update_part", "León blanco", part="alternador", part_status="ordered",
               expected_date=iso(_day(8))),)),
        (3, "18:05", "repaso", None),
        # Friday
        (4, "07:50", "plan", None),
        (4, "09:00", "ha llegado lo de la transit",
         (step("update_part", "Transit de Frutas Leal", part="embrague",
               part_status="arrived"),)),
        (4, "09:20",
         "he hablado con los de frutas leal, la transit se la doy el miércoles",
         (step("update_job", "Transit de Frutas Leal", promised_date=iso(_day(9))),)),
        (4, "11:40",
         "un toledo verde que le patina el embrague, unas cinco horas, para el jueves que viene",
         (step("create_job", nickname="Toledo verde", make="SEAT", model="Toledo",
               color="verde", description="patina el embrague", work_needed="cambiar embrague",
               estimate_minutes=300, promised_date=iso(_day(10))),)),
        (4, "13:00",
         "kangoo terminada y entregada. el a3 también está, viene luego a por él",
         (step("close_job", "Kangoo de Reformas Gil", outcome="delivered"),
          step("close_job", "A3 negro", outcome="done"))),
        (4, "18:05", "repaso", None),
        (4, "18:08", "a la transit le he metido tres horas",
         (step("log_time", "Transit de Frutas Leal", minutes=180),)),
        (4, "18:10", "plan", None),
    ]  # fmt: skip


# --- writing it up -------------------------------------------------------------------------

INTRO = """\
# ADM Taller: a simulated week

One garage, one mechanic, {total} cars over one week ({opening} open on Monday morning,
{arrivals} more arriving during the week). Monday, October 11 to Friday, October 15, 2027.
Tuesday the 12th is a national holiday, and on Thursday the mechanic says he will close
the following Monday for the town fair.

Generated by `admtaller simulate-week`. Run it again after any change to the scheduling
rules and compare.

## How to read this

- Lines starting with **Mechanic** are what he sends on WhatsApp. Blocks underneath are
  what ADM Taller answers, exactly as he would see them.
- The records, the plan, the holidays and the wording of every answer come from the real
  code.
- **The reading of each free-text message is scripted.** In production the AI model works
  out which car a message is about and what changed. This simulation replaces that step
  with a script, so it shows what the assistant does once a message is understood. It does
  not show how well the model understands real voice notes. That needs the evaluation set
  and an API key.
- The words "plan", "repaso" and "deshacer" never go to the model. Those answers are fully
  real.
- In this simulation the mechanic asks for the plan and the end-of-day check himself.

## The rules the plan follows

- Urgent cars first, when the mechanic says a car is urgent.
- Then cars with a promised date, earliest date first. A car promised for today is never
  pushed behind a car promised for a later day.
- Then cars with no date, oldest first.
- Cars waiting for parts get no time and are listed separately, with the part and the
  day it is expected.
- No job gets a time the mechanic did not give. Cars without a time are listed and asked
  about, never scheduled.
- 15% of each day is left unplanned for the unexpected.
- A job that does not fit in what is left of the day moves to another day, and a smaller
  job fills the gap. A job that is already under way, or is longer than a full day, may
  run over into the next day.
- A car that can no longer be finished on its promised day lets the cars that still can
  go first, so one late car does not cause a second one.
- When the plan is worked out again during the day, it counts on the last plan having
  been followed up to that moment, and says so. Mechanics report when a job ends, not
  while they work. The records are not changed by this.
- A changed plan is sent again only when it is news: the order of today's cars changed,
  or a car with a promised date or an urgent car entered today's list. Not in the last
  hour of the day.

## What to check before signing off

1. Each morning plan: is this the order you would work in?
2. The warnings under "En riesgo": are they right, and early enough to call the customer?
3. The mid-day plans ("Con esto cambia el plan"): useful, or too many?
4. The end-of-day check ("Repaso"): does it ask about the right cars?
5. The wording: would a mechanic read this at 7:50 in the morning?
"""


def _block(text: str) -> str:
    return "```text\n" + text.strip("\n") + "\n```"


def _opening_table(session: Session, garage: Garage) -> str:
    rows = ["| Car | Work | Time | Promised | Parts |", "|---|---|---|---|---|"]
    jobs = session.scalars(select(Job).where(Job.garage_id == garage.id).order_by(Job.id))
    for job in jobs:
        left = job.remaining_minutes
        timing = "not given" if job.estimate_minutes is None else _minutes(job.estimate_minutes)
        if job.time_spent_minutes and left is not None:
            timing += f" ({_minutes(left)} left)"
        parts = "; ".join(
            f"{p.description}: {p.status}"
            + (f", expected {_short(p.expected_date)}" if p.expected_date else "")
            for p in job.parts
        )
        rows.append(
            f"| {vehicle_label(job.vehicle)} | {job.work_needed or ''} | {timing} | "
            f"{_short(job.promised_date)} | {parts or 'none'} |"
        )
    return "\n".join(rows)


def _minutes(total: int) -> str:
    hours, minutes = divmod(total, 60)
    if hours and minutes:
        return f"{hours} h {minutes} min"
    return f"{hours} h" if hours else f"{minutes} min"


def _short(day: date | None) -> str:
    return (
        "none" if day is None else f"{DAY_NAMES[day.weekday()][:3]} {day.strftime('%b')} {day.day}"
    )


def _outcome_table(session: Session, garage: Garage) -> tuple[str, dict[str, int]]:
    rows = [
        "| Car | Arrived | Promised | Result by Friday evening | Promise |",
        "|---|---|---|---|---|",
    ]
    counts = {"finished": 0, "open": 0, "kept": 0, "missed": 0, "moved": 0}
    week_end = _day(4)
    jobs = session.scalars(select(Job).where(Job.garage_id == garage.id).order_by(Job.id))
    for job in jobs:
        arrived = job.created_at.replace(tzinfo=UTC).astimezone(TZ).date()
        arrived_text = "before Monday" if arrived < MONDAY else DAY_NAMES[arrived.weekday()]
        if job.closed_at is not None:
            closed = job.closed_at.replace(tzinfo=UTC).astimezone(TZ).date()
            verb = "Delivered" if job.status == JobStatus.DELIVERED else "Finished"
            result = f"{verb} {DAY_NAMES[closed.weekday()]}"
            counts["finished"] += 1
            if job.promised_date is None:
                promise = "no date"
            elif closed <= job.promised_date:
                promise = "kept"
                counts["kept"] += 1
            else:
                promise = "late"
                counts["missed"] += 1
        else:
            counts["open"] += 1
            waiting = [p.description for p in job.parts if p.status != PartStatus.ARRIVED]
            if waiting:
                result = "Open, waiting for " + ", ".join(waiting)
            elif job.estimate_minutes is None:
                result = "Open, no time given yet"
            else:
                result = "Open"
            if job.promised_date is None:
                promise = "no date"
            elif job.promised_date > week_end:
                promise = "due next week"
            else:
                promise = "late"
                counts["missed"] += 1
        rows.append(
            f"| {vehicle_label(job.vehicle)} | {arrived_text} | {_short(job.promised_date)} | "
            f"{result} | {promise} |"
        )
    return "\n".join(rows), counts


def _simulate(session: Session) -> str:
    garage = _open_garage(session)
    session.commit()
    mechanic = garage.mechanics[0]
    whatsapp = LogClient()
    reader = ScriptedReader(session, garage.id)
    deps = Deps(settings=Settings(), whatsapp=whatsapp, extractor=reader)
    ids = itertools.count(1)
    script = _script()
    arrivals = sum(1 for *_, steps in script for item in steps or () if item.type == "create_job")

    out = [
        INTRO.format(
            total=len(OPENING_CARS) + arrivals, opening=len(OPENING_CARS), arrivals=arrivals
        ),
        "## Monday morning: what is in the garage\n",
        "Hours: Monday to Friday, 08:00 to 13:00 and 15:00 to 18:00. The plan keeps 15% of "
        "each day free for the unexpected, so it fills about 6 h 50 min of the 8 hours.\n",
        _opening_table(session, garage),
    ]

    current: int | None = None
    for offset, clock, words, steps in script:
        if offset != current:
            current = offset
            day = _day(offset)
            title = f"{DAY_NAMES[day.weekday()]}, {day.strftime('%B')} {day.day}"
            if offset == 1:
                title += " (national holiday)"
            out.append(f"\n## {title}\n")
        now = _at(_day(offset), clock)
        if steps is not None:
            reader.queue.append(steps)
        before = len(whatsapp.sent)
        message = ingest(
            session,
            Inbound(
                wa_id=f"wamid.sim{next(ids)}",
                from_number=mechanic.whatsapp_number,
                type="text",
                raw_type="text",
                body=words,
                media_id=None,
                media_mime=None,
            ),
            now,
        )
        if message is None:
            raise RuntimeError("simulation message was not accepted")
        session.flush()
        process_message(session, message, deps, now)
        scripted = "" if steps is None else " *(reading scripted)*"
        out.append(f"**Mechanic, {clock}**{scripted}: {words}\n")
        for entry in whatsapp.sent[before:]:
            out.append(_block(str(entry["body"])) + "\n")
        if reader.queue:
            raise RuntimeError(f"scripted reading was not used for: {words}")

    table, counts = _outcome_table(session, garage)
    out.append("\n## Friday evening: where every car ended up\n")
    out.append(table)
    out.append(
        f"\n{counts['finished']} cars finished, {counts['open']} still open. "
        f"Promised dates: {counts['kept']} kept, {counts['missed']} late.\n"
    )
    return "\n".join(out)


def run_simulated_week(
    output: str | Path, session_factory: Callable[[], Session] | None = None
) -> str:
    """Write the simulated week to `output`. Leaves nothing in the database."""
    if session_factory is not None:
        session = session_factory()
        try:
            text = _simulate(session)
        finally:
            session.rollback()
    else:
        connection = db.get_engine().connect()
        outer = connection.begin()
        session = sessionmaker(
            bind=connection, join_transaction_mode="create_savepoint", expire_on_commit=False
        )()
        try:
            text = _simulate(session)
        finally:
            session.close()
            outer.rollback()
            connection.close()
    path = Path(output)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return f"Wrote {path} ({len(text.splitlines())} lines). Nothing was saved to the database."
